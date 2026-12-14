from __future__ import annotations

import socket
import threading
from collections.abc import Iterator

import pytest

from webskrap.browser import geoip
from webskrap.config.models import SessionConfig
from webskrap.config.profile import ProxyConfig
from webskrap.config.profiles import get_profile
from webskrap.errors import ErrorCode, WebSkrapError


@pytest.fixture
def refusing_proxy() -> Iterator[tuple[str, list[bytes]]]:
    server = socket.create_server(("127.0.0.1", 0))
    requests: list[bytes] = []

    def serve() -> None:
        connection, _ = server.accept()
        with connection:
            data = b""
            while b"\r\n\r\n" not in data and (chunk := connection.recv(4096)):
                data += chunk
            requests.append(data)
            connection.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.getsockname()[1]}", requests
    server.close()
    thread.join(timeout=5)


def test_lookup_proxy_follows_the_browser_proxy() -> None:
    assert geoip.lookup_proxy(SessionConfig()) is None
    assert (
        geoip.lookup_proxy(SessionConfig(launch_args=["--proxy-server=http://10.0.0.1:8888"]))
        == "http://10.0.0.1:8888"
    )
    proxy = ProxyConfig(server="http://proxy:3128", username="u@x", password="p:/w")
    assert geoip.lookup_proxy(SessionConfig(proxy=proxy)) == "http://u%40x:p%3A%2Fw@proxy:3128"


@pytest.mark.parametrize("server", ["socks5://proxy:1080", "https://proxy:443"])
def test_lookup_refuses_proxies_urllib_cannot_tunnel(server: str) -> None:
    with pytest.raises(WebSkrapError) as excinfo:
        geoip.lookup_proxy(SessionConfig(proxy=ProxyConfig(server=server)))
    assert excinfo.value.code is ErrorCode.USAGE


def test_lookup_tunnels_through_the_proxy_with_its_credentials(
    refusing_proxy: tuple[str, list[bytes]],
) -> None:
    server, requests = refusing_proxy
    proxy = ProxyConfig(server=server, username="user", password="secret")

    with pytest.raises(WebSkrapError) as excinfo:
        geoip.localize(get_profile(None), SessionConfig(proxy=proxy))

    assert excinfo.value.code is ErrorCode.NAVIGATION
    assert "secret" not in str(excinfo.value)
    assert requests[0].startswith(b"CONNECT ipinfo.io:443 ")
    assert b"Proxy-Authorization: Basic dXNlcjpzZWNyZXQ=" in requests[0]


def test_localized_profile_takes_the_exit_timezone_and_language() -> None:
    profile = geoip.localized(
        get_profile("desktop-chrome"), {"timezone": "America/Sao_Paulo", "country": "BR"}
    )
    assert profile.timezone_id == "America/Sao_Paulo"
    assert profile.locale == "pt-BR"
    assert profile.navigator_languages == ["pt-BR", "pt"]
    assert profile.accept_language() == "pt-BR,pt;q=0.9"
    assert profile.name == "desktop-chrome"

    english = geoip.localized(get_profile(None), {"timezone": "Asia/Manila", "country": "PH"})
    assert english.navigator_languages == ["en-PH", "en"]


@pytest.mark.parametrize(
    "location",
    [
        {"country": "FR"},
        {"timezone": "Mars/Olympus", "country": "FR"},
        {"timezone": "Europe/Paris", "country": "fr"},
        {"timezone": "Europe/Paris", "country": "FR'; x"},
    ],
)
def test_localized_rejects_an_unusable_location(location: dict[str, str]) -> None:
    with pytest.raises(WebSkrapError) as excinfo:
        geoip.localized(get_profile(None), location)
    assert excinfo.value.code is ErrorCode.NAVIGATION


def test_geoip_raises_a_native_profile_mode_to_locale() -> None:
    assert SessionConfig(geoip=True).profile_mode == "locale"
    assert SessionConfig(geoip=True, profile_mode="full").profile_mode == "full"
    assert SessionConfig().profile_mode == "native"

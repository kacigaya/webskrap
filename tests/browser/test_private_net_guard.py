"""Private-network guard in a real browser, and Local Network Access as the T2 backstop."""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from webskrap import ResourcePolicy, SessionConfig, WebSkrapClient
from webskrap.driver import private_net
from webskrap.driver.cdp import CDPConnection, CDPError
from webskrap.driver.private_net import Isolation
from webskrap.errors import ErrorCode, WebSkrapError
from webskrap.scraping import client as client_module

pytestmark = pytest.mark.browser

GUARD_HOST = "guard.test"
REBIND_HOST = "rebind.test"
SLOW_HOST = "slow.test"
PUBLIC_ANSWER = "93.184.216.34"


class _Quiet(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def reply(self, body: bytes, content_type: str = "text/html; charset=utf-8") -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def _running(handler: type[BaseHTTPRequestHandler]) -> Iterator[ThreadingHTTPServer]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


POPUP_PAGE = """<html><title>Popups</title><body>
<button id="open" onclick="window.open('{private}')">open</button>
<a id="link" href="{private}" target="_blank">link</a>
<button id="noopener" onclick="window.open('{private}', '_blank', 'noopener')">noopener</button>
</body></html>"""


def _site(port: int, private_port: int) -> type[_Quiet]:
    private_target = f"http://127.0.0.1:{port}/"
    private_hit = f"http://127.0.0.1:{private_port}/hit"
    pages = {
        "/late": (
            b"<html><title>Late</title><body>Late page<script>setTimeout(() => {"
            + f"location.href = '{private_hit}';".encode()
            + b"}, 300);</script></body></html>"
        ),
        "/popup": POPUP_PAGE.format(private=private_hit).encode(),
        "/": b"<html><title>Guard</title><body>Guard page</body></html>",
        "/script": (
            b"<html><body>script<script>location.href = "
            + repr(private_target).encode()
            + b";</script></body></html>"
        ),
        "/frame": (
            b"<html><title>Frame</title><body>Still here"
            b'<iframe src="http://gone.invalid/"></iframe></body></html>'
        ),
        "/lite": b'<html><title>Lite</title><body>Lite page<img src="/pixel.png"></body></html>',
    }

    class Site(_Quiet):
        def do_GET(self) -> None:
            if self.path == "/to-private":
                self.send_response(302)
                self.send_header("Location", private_target)
                self.end_headers()
            elif self.path == "/pixel.png":
                self.reply(b"\x89PNG", "image/png")
            elif self.path in pages:
                self.reply(pages[self.path])
            else:
                self.send_response(404)
                self.end_headers()

    return Site


class _Secret(_Quiet):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"secret")


@pytest.fixture()
def private_host() -> Iterator[tuple[int, list[str]]]:
    hits: list[str] = []

    class Private(_Quiet):
        def do_GET(self) -> None:
            hits.append(self.path)
            self.reply(b"<html><title>Private</title><body>Private</body></html>")

    with _running(Private) as server:
        yield server.server_port, hits


@pytest.fixture()
def site(private_host: tuple[int, list[str]]) -> Iterator[int]:
    with _running(_site(0, private_host[0])) as server:
        server.RequestHandlerClass = _site(server.server_port, private_host[0])
        yield server.server_port


@pytest.fixture()
def guard_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    real = socket.getaddrinfo

    def lookup(
        host: str, port: object, *args: object, **kwargs: object
    ) -> list[tuple[object, ...]]:
        if host == SLOW_HOST:
            time.sleep(0.5)
        if host == REBIND_HOST:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]
        if host in (GUARD_HOST, SLOW_HOST):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_ANSWER, 0))]
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)


@pytest.fixture(params=["native", "pause-all"])
def isolation(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.param == "pause-all":
        monkeypatch.setattr(
            client_module, "isolation_for", lambda _config, _product: Isolation.PAUSE_ALL
        )


def _guarded(port: int, sandbox: bool, **changes: Any) -> SessionConfig:
    rules = ",".join(
        f"MAP {host} 127.0.0.1:{port}" for host in (GUARD_HOST, REBIND_HOST, SLOW_HOST)
    )
    fields: dict[str, Any] = {
        "channel": "chromium",
        "chromium_sandbox": sandbox,
        "private_net_guard": True,
        "launch_args": [
            f"--host-resolver-rules={rules}",
            f"--ip-address-space-overrides=127.0.0.1:{port}=public",
        ],
        **changes,
    }
    return SessionConfig(**fields)


@pytest.mark.asyncio
async def test_redirect_to_loopback_is_refused_as_private_network(
    site: int, guard_dns: None, isolation: None, sandbox_supported: bool
) -> None:
    async with WebSkrapClient(default_config=_guarded(site, sandbox_supported)) as client:
        with pytest.raises(WebSkrapError) as caught:
            await client.fetch(f"http://{GUARD_HOST}/to-private")

    assert caught.value.code is ErrorCode.PRIVATE_NETWORK


@pytest.mark.asyncio
async def test_script_navigation_to_loopback_is_refused(
    site: int, guard_dns: None, isolation: None, sandbox_supported: bool
) -> None:
    async with WebSkrapClient(default_config=_guarded(site, sandbox_supported)) as client:
        with pytest.raises(WebSkrapError) as caught:
            await client.fetch(f"http://{GUARD_HOST}/script")

    assert caught.value.code is ErrorCode.PRIVATE_NETWORK


@pytest.mark.asyncio
async def test_name_resolving_to_loopback_is_refused(
    site: int, guard_dns: None, isolation: None, sandbox_supported: bool
) -> None:
    async with WebSkrapClient(default_config=_guarded(site, sandbox_supported)) as client:
        with pytest.raises(WebSkrapError) as caught:
            await client.fetch(f"http://{REBIND_HOST}/")

    assert caught.value.code is ErrorCode.PRIVATE_NETWORK


@pytest.mark.asyncio
async def test_unresolvable_name_fails_closed_as_navigation(
    site: int, isolation: None, sandbox_supported: bool
) -> None:
    async with WebSkrapClient(default_config=_guarded(site, sandbox_supported)) as client:
        with pytest.raises(WebSkrapError) as caught:
            await client.fetch("http://nowhere.invalid/")

    assert caught.value.code is ErrorCode.NAVIGATION


@pytest.mark.asyncio
async def test_resolver_timeout_fails_closed_as_navigation(
    site: int, guard_dns: None, monkeypatch: pytest.MonkeyPatch, sandbox_supported: bool
) -> None:
    monkeypatch.setattr(private_net, "LOOKUP_TIMEOUT_S", 0.05)

    async with WebSkrapClient(default_config=_guarded(site, sandbox_supported)) as client:
        with pytest.raises(WebSkrapError) as caught:
            await client.fetch(f"http://{SLOW_HOST}/")

    assert caught.value.code is ErrorCode.NAVIGATION


@pytest.mark.asyncio
async def test_unresolvable_iframe_does_not_fail_the_page(
    site: int, guard_dns: None, isolation: None, sandbox_supported: bool
) -> None:
    async with WebSkrapClient(default_config=_guarded(site, sandbox_supported)) as client:
        result = await client.fetch(f"http://{GUARD_HOST}/frame")

    assert result.status == 200
    assert "Still here" in result.text


@pytest.mark.asyncio
async def test_lite_policy_keeps_the_guard_and_its_blocked_types(
    site: int, guard_dns: None, isolation: None, sandbox_supported: bool
) -> None:
    config = _guarded(site, sandbox_supported, resource_policy=ResourcePolicy.LITE)

    async with WebSkrapClient(default_config=config) as client:
        page = await client.fetch(f"http://{GUARD_HOST}/lite")
        with pytest.raises(WebSkrapError) as caught:
            await client.fetch(f"http://{GUARD_HOST}/to-private")

    assert "Lite page" in page.text
    assert caught.value.code is ErrorCode.PRIVATE_NETWORK


@pytest.mark.asyncio
async def test_opt_out_lets_the_redirect_through(
    site: int, guard_dns: None, sandbox_supported: bool
) -> None:
    config = _guarded(site, sandbox_supported, private_net_guard=False)

    async with WebSkrapClient(default_config=config) as client:
        result = await client.fetch(f"http://{GUARD_HOST}/to-private")

    assert result.final_url.startswith(f"http://127.0.0.1:{site}")
    assert "Guard page" in result.text


@pytest.mark.asyncio
async def test_refused_fetch_enable_aborts_before_navigation(
    site: int, guard_dns: None, monkeypatch: pytest.MonkeyPatch, sandbox_supported: bool
) -> None:
    original = CDPConnection.send

    async def refuse(self: CDPConnection, method: str, *args: Any, **kwargs: Any) -> Any:
        if method == "Fetch.enable":
            raise CDPError("CDP error -32000: refused")
        return await original(self, method, *args, **kwargs)

    monkeypatch.setattr(CDPConnection, "send", refuse)

    async with WebSkrapClient(default_config=_guarded(site, sandbox_supported)) as client:
        with pytest.raises(WebSkrapError, match="private network guard could not start") as caught:
            await client.fetch(f"http://{GUARD_HOST}/")

    assert caught.value.code is ErrorCode.INTERNAL


def _lna_page(secret_port: int) -> type[_Quiet]:
    body = (
        "<html><body><script>"
        f"fetch('http://127.0.0.1:{secret_port}/secret', {{mode: 'cors'}})"
        ".then((r) => r.text()).then((t) => { document.title = 'leak:' + t; })"
        ".catch(() => { document.title = 'blocked'; });"
        "</script></body></html>"
    ).encode()

    class Page(_Quiet):
        def do_GET(self) -> None:
            self.reply(body)

    return Page


async def _title_after_script(session: Any, url: str) -> str:
    page = await session.new_page()
    try:
        await page.goto(url, wait_until="load", timeout_s=30)
        for _ in range(100):
            title = await page.evaluate("document.title")
            if title:
                return str(title)
            await asyncio.sleep(0.1)
        return ""
    finally:
        await session.close_page(page)


@pytest.mark.parametrize(
    ("disable_lna", "expected"),
    [(False, "blocked"), (True, "leak:secret")],
    ids=["local-network-access", "control-without-lna"],
)
async def test_public_page_cannot_read_a_loopback_endpoint_through_cors(
    disable_lna: bool, expected: str, sandbox_supported: bool
) -> None:
    with _running(_Secret) as secret, _running(_lna_page(secret.server_port)) as page:
        args = [f"--ip-address-space-overrides=127.0.0.1:{page.server_port}=public"]
        if disable_lna:
            args.append("--disable-features=LocalNetworkAccessChecks")
        config = SessionConfig(
            channel="chromium", chromium_sandbox=sandbox_supported, launch_args=args
        )
        async with WebSkrapClient(default_config=config) as client:
            session = await client.session("lna", config=config)
            title = await _title_after_script(session, f"http://127.0.0.1:{page.server_port}/")

    assert title == expected


@pytest.mark.asyncio
async def test_private_hop_during_a_ready_selector_wait_is_reported_as_private_network(
    site: int,
    guard_dns: None,
    isolation: None,
    sandbox_supported: bool,
    private_host: tuple[int, list[str]],
) -> None:
    async with WebSkrapClient(default_config=_guarded(site, sandbox_supported)) as client:
        with pytest.raises(WebSkrapError) as caught:
            await client.fetch(
                f"http://{GUARD_HOST}/late", ready_selector="#never", timeout_ms=1500
            )

    assert caught.value.code is ErrorCode.PRIVATE_NETWORK
    assert isinstance(caught.value.__cause__, WebSkrapError)
    assert caught.value.__cause__.code is ErrorCode.TIMEOUT
    assert private_host[1] == []


async def _click(page: Any, selector: str) -> None:
    x, y = await page.evaluate(
        f"(() => {{ const r = document.querySelector('{selector}').getBoundingClientRect();"
        " return [r.x + r.width / 2, r.y + r.height / 2]; })()"
    )
    for kind in ("mousePressed", "mouseReleased"):
        await page.send(
            "Input.dispatchMouseEvent",
            {"type": kind, "x": x, "y": y, "button": "left", "clickCount": 1},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("button", ["open", "link", "noopener"])
@pytest.mark.parametrize("guarded", [True, False], ids=["guard", "control-without-guard"])
async def test_popups_never_reach_private_hosts(
    site: int,
    guard_dns: None,
    isolation: None,
    private_host: tuple[int, list[str]],
    button: str,
    guarded: bool,
    sandbox_supported: bool,
) -> None:
    port, hits = private_host
    config = _guarded(site, sandbox_supported, private_net_guard=guarded)

    async with WebSkrapClient(default_config=config) as client:
        session = await client.session(f"popup-{button}-{guarded}", config=config)
        page = await session.new_page()
        try:
            await page.goto(f"http://{GUARD_HOST}/popup", wait_until="load", timeout_s=30)
            await _click(page, f"#{button}")
            for _ in range(50 if not guarded else 20):
                if hits:
                    break
                await asyncio.sleep(0.1)
            targets = (await session.browser.connection.send("Target.getTargets"))["targetInfos"]
        finally:
            await session.close_page(page)

    private_pages = [
        target
        for target in targets
        if target["type"] == "page" and target["url"].startswith(f"http://127.0.0.1:{port}")
    ]
    if guarded:
        assert hits == []
        assert private_pages == []
    else:
        assert hits, "control: without the guard the popup must reach the private host"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["pooled", "dedicated"])
async def test_guard_with_popup_gate_keeps_ordinary_fetches_working(
    site: int,
    guard_dns: None,
    isolation: None,
    private_host: tuple[int, list[str]],
    path: str,
    sandbox_supported: bool,
) -> None:
    config = _guarded(site, sandbox_supported)

    async with WebSkrapClient(default_config=config) as client:
        if path == "pooled":
            result = await client.fetch(f"http://{GUARD_HOST}/")
        else:
            session = await client.session(f"dedicated-{path}", config=config)
            result = await session.fetch(f"http://{GUARD_HOST}/")

    assert "Guard page" in result.text
    assert private_host[1] == []

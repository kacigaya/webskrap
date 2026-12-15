"""Site map discovery in a real browser, against local fixture sites on 127.0.0.1."""

from __future__ import annotations

import base64
import gzip
import json
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

import pytest
from typer.testing import CliRunner

from webskrap import ProxyConfig, SessionConfig, WebSkrapClient
from webskrap.config.profiles import get_profile
from webskrap.interfaces.cli import app
from webskrap.scraping.site_fetch import read_resource

pytestmark = pytest.mark.browser


@dataclass(frozen=True)
class Reply:
    body: bytes | Callable[[str], bytes] = b""
    type: str = "text/html; charset=utf-8"
    status: int = 200
    location: str | None = None
    delay: float = 0.0


def _xml(*locs: str, lastmod: str | None = None) -> bytes:
    entries = "".join(
        f"<url><loc>{loc}</loc>" + (f"<lastmod>{lastmod}</lastmod>" if lastmod else "") + "</url>"
        for loc in locs
    )
    return f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</urlset>'.encode()


def _index(*locs: str) -> bytes:
    entries = "".join(f"<sitemap><loc>{loc}</loc></sitemap>" for loc in locs)
    return f'<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</sitemapindex>'.encode()


SITE = "http://site.test"
PAGE_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/150.0.0.0 Safari/537.36"
)


@contextmanager
def _proxy(routes: dict[str, Reply], username: str, password: str) -> Iterator[str]:
    expected = "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()

    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.headers.get("Proxy-Authorization") != expected:
                self.send_response(407)
                self.send_header("Proxy-Authenticate", 'Basic realm="webskrap"')
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            reply = routes.get(urlsplit(self.path).path, Reply(status=404, body=b"missing"))
            body = reply.body.replace(b"{base}", SITE.encode())
            self.send_response(reply.status)
            self.send_header("Content-Type", reply.type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


@contextmanager
def _serve(
    routes: dict[str, Reply],
    agents: dict[str, str] | None = None,
    times: dict[str, float] | None = None,
) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            reply = routes.get(self.path, Reply(status=404, body=b"missing", type="text/plain"))
            base = f"http://127.0.0.1:{self.server.server_port}"
            if agents is not None:
                agents[self.path] = self.headers.get("User-Agent", "")
            if times is not None:
                times.setdefault(self.path, time.monotonic())
            if reply.delay:
                time.sleep(reply.delay)
            self.send_response(reply.status)
            self.send_header("Content-Type", reply.type)
            if reply.location is not None:
                self.send_header("Location", reply.location.replace("{base}", base))
            self.end_headers()
            body = (
                reply.body(base)
                if callable(reply.body)
                else reply.body.replace(b"{base}", base.encode())
            )
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def _page(*hrefs: str) -> Reply:
    links = "".join(f'<a href="{href}">link</a>' for href in hrefs)
    return Reply(body=f"<html><title>Home</title><body>{links}</body></html>".encode())


def _map_config(sandbox: bool, **changes: Any) -> SessionConfig:
    return SessionConfig(channel="chromium", chromium_sandbox=sandbox, **changes)


def _urls(result: Any) -> list[tuple[str, str]]:
    return [(entry.url, entry.source) for entry in result.entries]


@pytest.mark.asyncio
async def test_robots_sitemap_lines_then_page_links_in_order(sandbox_supported: bool) -> None:
    routes = {
        "/robots.txt": Reply(
            body=b"User-agent: *\nDisallow: /private\nSitemap: {base}/sitemap.xml\n",
            type="text/plain",
        ),
        "/sitemap.xml": Reply(
            body=_xml("{base}/a", "{base}/private/x", lastmod="2026-01-02"),
            type="application/xml",
        ),
        "/": _page("/b", "/a", "/private/p"),
    }
    with _serve(routes) as base:
        async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
            result = await client.map(f"{base}/")

    assert _urls(result) == [
        (f"{base}/a", "sitemap"),
        (f"{base}/private/x", "sitemap"),
        (f"{base}/b", "page"),
        (f"{base}/private/p", "page"),
    ]
    assert result.entries[0].lastmod == "2026-01-02"
    assert result.stop_reason is None
    assert result.truncated is False


@pytest.mark.asyncio
async def test_sitemap_index_reads_child_sitemaps(sandbox_supported: bool) -> None:
    routes = {
        "/robots.txt": Reply(body=b"Sitemap: {base}/index.xml\n", type="text/plain"),
        "/index.xml": Reply(
            body=_index("{base}/one.xml", "{base}/two.xml"), type="application/xml"
        ),
        "/one.xml": Reply(body=_xml("{base}/p1"), type="application/xml"),
        "/two.xml": Reply(body=_xml("{base}/p2"), type="application/xml"),
    }
    with _serve(routes) as base:
        async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
            result = await client.map(f"{base}/", page_links=False)

    assert [entry.url for entry in result.entries] == [f"{base}/p1", f"{base}/p2"]


@pytest.mark.asyncio
async def test_gzip_sitemap_served_as_octet_stream_is_read(sandbox_supported: bool) -> None:
    routes = {
        "/robots.txt": Reply(body=b"Sitemap: {base}/sitemap.xml.gz\n", type="text/plain"),
        "/sitemap.xml.gz": Reply(
            body=lambda base: gzip.compress(_xml(f"{base}/zipped")),
            type="application/octet-stream",
        ),
    }
    with _serve(routes) as base:
        async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
            result = await client.map(f"{base}/", page_links=False)

    assert [entry.url for entry in result.entries] == [f"{base}/zipped"]


@pytest.mark.asyncio
async def test_falls_back_to_sitemap_xml_then_index(sandbox_supported: bool) -> None:
    routes = {
        "/robots.txt": Reply(body=b"User-agent: *\n", type="text/plain"),
        "/sitemap_index.xml": Reply(body=_index("{base}/only.xml"), type="application/xml"),
        "/only.xml": Reply(body=_xml("{base}/found"), type="application/xml"),
    }
    with _serve(routes) as base:
        async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
            result = await client.map(f"{base}/", page_links=False)

    assert [entry.url for entry in result.entries] == [f"{base}/found"]


@pytest.mark.asyncio
async def test_sitemap_redirect_to_disallowed_path_is_refused(sandbox_supported: bool) -> None:
    routes = {
        "/robots.txt": Reply(
            body=b"User-agent: *\nDisallow: /private\nSitemap: {base}/redirect.xml\n",
            type="text/plain",
        ),
        "/redirect.xml": Reply(status=302, location="{base}/private/map.xml", body=b""),
        "/private/map.xml": Reply(body=_xml("{base}/secret"), type="application/xml"),
    }
    with _serve(routes) as base:
        async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
            result = await client.map(f"{base}/", page_links=False)

    assert result.entries == []


@pytest.mark.asyncio
async def test_off_scope_sitemap_redirect_is_refused(sandbox_supported: bool) -> None:
    with _serve({"/secret.xml": Reply(body=_xml("{base}/leak"), type="application/xml")}) as other:
        routes = {
            "/robots.txt": Reply(body=b"Sitemap: {base}/redirect.xml\n", type="text/plain"),
            "/redirect.xml": Reply(status=302, location=f"{other}/secret.xml"),
            "/": _page("/home"),
        }
        with _serve(routes) as base:
            async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
                result = await client.map(f"{base}/")

    assert [entry.url for entry in result.entries] == [f"{base}/home"]


@pytest.mark.asyncio
async def test_off_scope_start_redirect_stops_with_reason(sandbox_supported: bool) -> None:
    with _serve({"/": _page("/leak")}) as other:
        routes = {
            "/robots.txt": Reply(body=b"Sitemap: {base}/sitemap.xml\n", type="text/plain"),
            "/sitemap.xml": Reply(body=_xml("{base}/a"), type="application/xml"),
            "/start": Reply(status=302, location=f"{other}/"),
        }
        with _serve(routes) as base:
            async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
                result = await client.map(f"{base}/start")

    assert [entry.url for entry in result.entries] == [f"{base}/a"]
    assert result.stop_reason == "start_off_scope"
    assert result.truncated is True


@pytest.mark.asyncio
async def test_robots_served_as_html_disallows_the_origin(sandbox_supported: bool) -> None:
    routes = {
        "/robots.txt": Reply(status=503, body=b"<html>Checking your browser</html>"),
        "/sitemap.xml": Reply(body=_xml("{base}/a"), type="application/xml"),
        "/": _page("/b"),
    }
    with _serve(routes) as base:
        async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
            result = await client.map(f"{base}/")

    assert result.entries == []
    assert result.stop_reason == "robots_unreachable"


@pytest.mark.asyncio
async def test_missing_robots_allows_everything(sandbox_supported: bool) -> None:
    routes = {
        "/sitemap.xml": Reply(body=_xml("{base}/a"), type="application/xml"),
        "/": _page("/private/b"),
    }
    with _serve(routes) as base:
        async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
            result = await client.map(f"{base}/")

    assert _urls(result) == [(f"{base}/private/b", "page"), (f"{base}/a", "sitemap")]


@pytest.mark.asyncio
async def test_page_links_are_collected_with_javascript_disabled(sandbox_supported: bool) -> None:
    routes = {"/": _page("/one", "/two")}
    with _serve(routes) as base:
        async with WebSkrapClient(
            default_config=_map_config(sandbox_supported, java_script_enabled=False)
        ) as client:
            result = await client.map(f"{base}/", sitemap=False)

    assert [entry.url for entry in result.entries] == [f"{base}/one", f"{base}/two"]


@pytest.mark.asyncio
async def test_limit_stops_discovery(sandbox_supported: bool) -> None:
    routes = {
        "/sitemap.xml": Reply(body=_xml("{base}/1", "{base}/2", "{base}/3"), type="application/xml")
    }
    with _serve(routes) as base:
        async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
            result = await client.map(f"{base}/", limit=2, page_links=False)

    assert len(result.entries) == 2
    assert result.stop_reason == "limit"


@pytest.mark.asyncio
async def test_deadline_hits_mid_sitemap_and_keeps_earlier_entries(
    sandbox_supported: bool,
) -> None:
    routes = {
        "/robots.txt": Reply(
            body=b"Sitemap: {base}/fast.xml\nSitemap: {base}/slow.xml\n", type="text/plain"
        ),
        "/fast.xml": Reply(body=_xml("{base}/early"), type="application/xml"),
        "/slow.xml": Reply(body=_xml("{base}/late"), type="application/xml", delay=60),
    }
    with _serve(routes) as base:
        async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
            result = await client.map(f"{base}/", page_links=False, max_seconds=8)

    assert [entry.url for entry in result.entries] == [f"{base}/early"]
    assert result.stop_reason == "deadline"


@pytest.mark.asyncio
async def test_helper_read_returns_the_resource_not_the_blank_page(
    sandbox_supported: bool,
) -> None:
    body = b"User-agent: *\nDisallow: /x\n"
    with _serve({"/robots.txt": Reply(body=body, type="text/plain")}) as base:
        async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
            session = await client.session("helper")

            async def allow(_url: str) -> None:
                return None

            resource = await read_resource(
                session, f"{base}/robots.txt", max_bytes=1024, check=allow, timeout_s=20
            )

    assert resource.error is None
    assert resource.status == 200
    assert resource.body == body


@pytest.mark.asyncio
async def test_helper_read_reports_a_refused_hop(sandbox_supported: bool) -> None:
    with _serve({"/robots.txt": Reply(body=b"x", type="text/plain")}) as base:
        async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
            session = await client.session("refused")

            async def refuse(_url: str) -> str:
                return "off_scope"

            resource = await read_resource(
                session, f"{base}/robots.txt", max_bytes=1024, check=refuse, timeout_s=20
            )

    assert resource.error == "off_scope"
    assert resource.body == b""


def test_cli_map_prints_one_json_object(sandbox_supported: bool) -> None:
    routes = {
        "/robots.txt": Reply(body=b"Sitemap: {base}/sitemap.xml\n", type="text/plain"),
        "/sitemap.xml": Reply(body=_xml("{base}/cli"), type="application/xml"),
    }
    with _serve(routes) as base:
        result = CliRunner().invoke(
            app,
            [
                "map",
                f"{base}/",
                "--channel",
                "chromium",
                "--no-page-links",
                *([] if sandbox_supported else ["--no-sandbox"]),
            ],
        )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert [entry["url"] for entry in payload["entries"]] == [f"{base}/cli"]
    assert payload["stop_reason"] is None


@pytest.mark.asyncio
async def test_map_answers_the_proxy_challenge_for_robots_and_sitemaps(
    sandbox_supported: bool,
) -> None:
    routes = {
        "/robots.txt": Reply(body=b"Sitemap: {base}/sitemap.xml\n", type="text/plain"),
        "/sitemap.xml": Reply(body=_xml("{base}/behind-proxy"), type="application/xml"),
    }
    with _proxy(routes, "user", "secret") as proxy:
        config = SessionConfig(
            channel="chromium",
            chromium_sandbox=sandbox_supported,
            proxy=ProxyConfig(server=proxy, username="user", password="secret"),
        )
        async with WebSkrapClient(default_config=config) as client:
            result = await client.map(f"{SITE}/", page_links=False)

    assert [entry.url for entry in result.entries] == [f"{SITE}/behind-proxy"]


@pytest.mark.asyncio
async def test_helper_reads_carry_the_page_user_agent(sandbox_supported: bool) -> None:
    routes = {
        "/robots.txt": Reply(body=b"Sitemap: {base}/sitemap.xml\n", type="text/plain"),
        "/sitemap.xml": Reply(body=_xml("{base}/a"), type="application/xml"),
        "/": _page("/b"),
    }
    agents: dict[str, str] = {}
    with _serve(routes, agents) as base:
        config = SessionConfig(
            channel="chromium", chromium_sandbox=sandbox_supported, profile_mode="full"
        )
        profile = get_profile(None).model_copy(update={"user_agent": PAGE_AGENT})
        async with WebSkrapClient(default_config=config) as client:
            await client.map(f"{base}/", profile=profile)

    assert agents["/robots.txt"]
    assert agents["/robots.txt"] == agents["/"] == agents["/sitemap.xml"]


@pytest.mark.asyncio
async def test_html_not_found_for_robots_does_not_stop_discovery(sandbox_supported: bool) -> None:
    routes = {
        "/robots.txt": Reply(status=404, body=b"<html>Not found</html>"),
        "/sitemap.xml": Reply(body=_xml("{base}/a"), type="application/xml"),
    }
    with _serve(routes) as base:
        async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
            result = await client.map(f"{base}/", page_links=False)

    assert [entry.url for entry in result.entries] == [f"{base}/a"]


@pytest.mark.asyncio
async def test_helper_read_fetches_no_favicon_before_robots(sandbox_supported: bool) -> None:
    routes = {"/robots.txt": Reply(body=b"User-agent: *\nDisallow: /\n", type="text/plain")}
    agents: dict[str, str] = {}
    with _serve(routes, agents) as base:
        async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
            result = await client.map(f"{base}/", page_links=False)

    assert result.entries == []
    assert set(agents) == {"/robots.txt"}


@pytest.mark.asyncio
async def test_non_ascii_robots_rule_blocks_the_percent_encoded_hop(
    sandbox_supported: bool,
) -> None:
    routes = {
        "/robots.txt": Reply(body="User-agent: *\nDisallow: /café\n".encode(), type="text/plain"),
        "/start": Reply(status=302, location="{base}/caf%C3%A9"),
    }
    agents: dict[str, str] = {}
    with _serve(routes, agents) as base:
        async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
            result = await client.map(f"{base}/start")

    assert result.stop_reason == "start_robots"
    assert "/caf%C3%A9" not in agents


@pytest.mark.asyncio
async def test_crawl_delay_paces_map_requests_to_the_origin(sandbox_supported: bool) -> None:
    routes = {
        "/robots.txt": Reply(
            body=b"User-agent: *\nCrawl-delay: 1\nSitemap: {base}/sitemap.xml\n", type="text/plain"
        ),
        "/sitemap.xml": Reply(body=_xml("{base}/a"), type="application/xml"),
    }
    times: dict[str, float] = {}
    with _serve(routes, times=times) as base:
        async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
            result = await client.map(f"{base}/", page_links=False)

    assert [entry.url for entry in result.entries] == [f"{base}/a"]
    assert times["/sitemap.xml"] - times["/robots.txt"] >= 0.9


@pytest.mark.asyncio
async def test_crawl_delay_past_the_deadline_ends_discovery(sandbox_supported: bool) -> None:
    routes = {
        "/robots.txt": Reply(
            body=b"User-agent: *\nCrawl-delay: 30\nSitemap: {base}/sitemap.xml\n", type="text/plain"
        ),
        "/sitemap.xml": Reply(body=_xml("{base}/a"), type="application/xml"),
    }
    agents: dict[str, str] = {}
    with _serve(routes, agents) as base:
        async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
            result = await client.map(f"{base}/", page_links=False, max_seconds=3)

    assert result.stop_reason == "deadline"
    assert result.entries == []
    assert "/sitemap.xml" not in agents


@pytest.mark.asyncio
async def test_unreachable_robots_stops_map_with_a_reason(sandbox_supported: bool) -> None:
    routes = {
        "/robots.txt": Reply(status=503, body=b"busy", type="text/plain"),
        "/sitemap.xml": Reply(body=_xml("{base}/a"), type="application/xml"),
        "/": _page("/b"),
    }
    with _serve(routes) as base:
        async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
            result = await client.map(f"{base}/")

    assert result.entries == []
    assert result.stop_reason == "robots_unreachable"


@pytest.mark.asyncio
async def test_fallback_sitemap_is_read_after_page_links(sandbox_supported: bool) -> None:
    routes = {
        "/robots.txt": Reply(body=b"User-agent: *\nCrawl-delay: 3\n", type="text/plain"),
        "/": _page("/p"),
        "/sitemap.xml": Reply(body=_xml("{base}/s"), type="application/xml"),
    }
    times: dict[str, float] = {}
    with _serve(routes, times=times) as base:
        async with WebSkrapClient(default_config=_map_config(sandbox_supported)) as client:
            result = await client.map(f"{base}/", max_seconds=15)

    assert _urls(result) == [(f"{base}/p", "page"), (f"{base}/s", "sitemap")]
    assert result.stop_reason is None
    assert times["/sitemap.xml"] > times["/"]

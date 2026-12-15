from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, call

import pytest

from webskrap.config.models import SessionConfig
from webskrap.errors import RECOVERY_HINTS, ErrorCode, WebSkrapError
from webskrap.interfaces import mcp_server
from webskrap.scraping.fetch_runtime import FetchRuntime
from webskrap.scraping.results import CrawlPage, MapEntry, MapResult, json_size

SITE = "https://site.test/"
CAP = 64 * 1024


@pytest.fixture(autouse=True)
def public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "webskrap.security.urls._resolved_addresses", lambda _host: ["93.184.216.34"]
    )


@pytest.fixture(autouse=True)
def opt_out_of_private_net(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WEBSKRAP_ALLOW_PRIVATE_NET", raising=False)


class _FakeCrawl:
    def __init__(self, pages: list[CrawlPage], stop: str) -> None:
        self._pages = iter(pages)
        self._stop = stop
        self.stop_reason: str | None = None

    async def __aenter__(self) -> _FakeCrawl:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    def __aiter__(self) -> _FakeCrawl:
        return self

    async def __anext__(self) -> CrawlPage:
        try:
            return next(self._pages)
        except StopIteration:
            self.stop_reason = self._stop
            raise StopAsyncIteration from None


class _FakeSession:
    def __init__(
        self,
        *,
        entries: list[MapEntry] | None = None,
        pages: list[CrawlPage] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.entries = entries or []
        self.pages = pages or []
        self.error = error
        self.map_calls: list[dict[str, Any]] = []
        self.crawl_calls: list[dict[str, Any]] = []

    async def map(self, url: str, **options: Any) -> MapResult:
        self.map_calls.append({"url": url, **options})
        if self.error is not None:
            raise self.error
        kept = self.entries[: options["limit"]]
        truncated = len(self.entries) > options["limit"]
        return MapResult(
            url=url,
            entries=kept,
            total=len(kept),
            truncated=truncated,
            stop_reason="limit" if truncated else None,
        )

    def crawl(self, url: str, **options: Any) -> _FakeCrawl:
        self.crawl_calls.append({"url": url, **options})
        if self.error is not None:
            raise self.error
        return _FakeCrawl(self.pages, "frontier_empty")


class _Site:
    def __init__(self) -> None:
        self.session = _FakeSession()
        self.borrows: list[SessionConfig] = []
        self.failing: set[str] = set()
        self.report_progress = AsyncMock()
        self.ctx = SimpleNamespace(
            request_context=SimpleNamespace(lifespan_context=FetchRuntime()),
            report_progress=self.report_progress,
        )


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> _Site:
    state = _Site()

    @asynccontextmanager
    async def use(
        _runtime: FetchRuntime, name: str | None, config: SessionConfig, _profile: Any
    ) -> AsyncIterator[_FakeSession]:
        state.borrows.append(config)
        if config.channel in state.failing:
            raise RuntimeError(f"Chromium distribution '{config.channel}' is not found at /opt/x")
        yield state.session

    monkeypatch.setattr(FetchRuntime, "use", use)
    return state


def _entries(count: int, prefix: str = "https://site.test/p/") -> list[MapEntry]:
    return [MapEntry(url=f"{prefix}{index}", source="sitemap") for index in range(count)]


def _page(url: str, content: str = "body", **fields: Any) -> CrawlPage:
    return CrawlPage(url=url, depth=0, status=200, title="Title", content=content, **fields)


def test_map_and_crawl_are_registered_read_only_and_open_world() -> None:
    tools = {tool.name: tool for tool in asyncio.run(mcp_server.mcp.list_tools())}

    for name in ("map", "crawl"):
        tool = tools[name]
        assert tool.title
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.open_world_hint is True
        assert "session" not in tool.input_schema["properties"]

    map_properties = tools["map"].input_schema["properties"]
    assert map_properties["limit"]["default"] == 200
    assert map_properties["offset"]["default"] == 0
    assert map_properties["max_seconds"]["default"] == 60
    crawl_properties = tools["crawl"].input_schema["properties"]
    assert crawl_properties["max_pages"]["default"] == 10
    assert crawl_properties["max_depth"]["default"] == 2
    assert crawl_properties["max_chars"]["default"] == 2000
    assert crawl_properties["max_seconds"]["default"] == 120
    assert crawl_properties["output"]["default"] == "markdown"


def test_instructions_route_to_map_crawl_and_markdown() -> None:
    assert "- map:" in mcp_server.INSTRUCTIONS
    assert "- crawl:" in mcp_server.INSTRUCTIONS
    assert "markdown=true" in mcp_server.INSTRUCTIONS


def test_map_filters_before_it_pages(site: _Site) -> None:
    site.session = _FakeSession(
        entries=_entries(250) + [MapEntry(url="https://site.test/target/late", source="page")]
    )

    result = asyncio.run(mcp_server.map_site(SITE, contains="target", limit=200, ctx=site.ctx))

    assert [entry["url"] for entry in result["entries"]] == ["https://site.test/target/late"]
    assert result["total"] == 1
    assert result["next_offset"] is None
    assert result["truncated"] is False


def test_map_pages_with_next_offset(site: _Site) -> None:
    site.session = _FakeSession(entries=_entries(450))

    first = asyncio.run(mcp_server.map_site(SITE, limit=200, ctx=site.ctx))
    second = asyncio.run(
        mcp_server.map_site(SITE, offset=first["next_offset"], limit=200, ctx=site.ctx)
    )
    third = asyncio.run(mcp_server.map_site(SITE, offset=400, limit=200, ctx=site.ctx))

    assert (len(first["entries"]), first["next_offset"], first["truncated"]) == (200, 200, True)
    assert (second["offset"], second["next_offset"]) == (200, 400)
    assert (len(third["entries"]), third["next_offset"], third["truncated"]) == (50, None, False)
    assert third["total"] == 450


def test_map_pages_stay_under_the_output_cap_without_gaps(site: _Site) -> None:
    urls = [f"https://site.test/{'x' * 300}/{index}" for index in range(1000)]
    site.session = _FakeSession(entries=[MapEntry(url=url, source="sitemap") for url in urls])

    collected: list[str] = []
    offset: int | None = 0
    pages = 0
    while offset is not None:
        page = asyncio.run(mcp_server.map_site(SITE, offset=offset, limit=5000, ctx=site.ctx))
        assert json_size(page) <= CAP
        if pages == 0:
            assert page["stop_reason"] == "output_cap"
        collected.extend(entry["url"] for entry in page["entries"])
        offset = page["next_offset"]
        pages += 1

    assert collected == urls
    assert pages > 1


def test_map_clamps_large_values_and_rejects_bad_ones(site: _Site) -> None:
    site.session = _FakeSession(entries=_entries(10))

    page = asyncio.run(mcp_server.map_site(SITE, limit=10_000, max_seconds=10_000, ctx=site.ctx))

    assert len(page["entries"]) == 10
    assert site.session.map_calls[0]["limit"] == mcp_server.MAX_MAP_ENTRIES
    assert site.session.map_calls[0]["max_seconds"] == mcp_server.MAX_SITE_SECONDS
    for kwargs in ({"limit": 0}, {"offset": -1}, {"max_seconds": 0}):
        with pytest.raises(WebSkrapError) as caught:
            asyncio.run(mcp_server.map_site(SITE, ctx=site.ctx, **kwargs))
        assert caught.value.code is ErrorCode.USAGE


def test_crawl_clamps_pages_and_characters(site: _Site) -> None:
    site.session = _FakeSession(pages=[_page(SITE, content="a" * 10_000)])

    result = asyncio.run(mcp_server.crawl_site(SITE, max_pages=99, max_chars=50_000, ctx=site.ctx))

    assert site.session.crawl_calls[0]["max_pages"] == mcp_server.MAX_CRAWL_PAGES
    (page,) = result["pages"]
    assert len(page["content"]) == mcp_server.MAX_CRAWL_CHARS
    assert page["truncated"] is True


def test_crawl_cuts_a_long_page_to_the_default_limit(site: _Site) -> None:
    site.session = _FakeSession(pages=[_page(SITE, content="b" * 3000)])

    (page,) = asyncio.run(mcp_server.crawl_site(SITE, ctx=site.ctx))["pages"]

    assert len(page["content"]) == 2000
    assert page["truncated"] is True


def test_crawl_rejects_bad_arguments_before_borrowing(site: _Site) -> None:
    for kwargs in ({"max_pages": 0}, {"output": "pdf"}, {"max_seconds": 0}, {"max_depth": -1}):
        with pytest.raises(WebSkrapError) as caught:
            asyncio.run(mcp_server.crawl_site(SITE, ctx=site.ctx, **kwargs))
        assert caught.value.code is ErrorCode.USAGE
    assert site.borrows == []


def test_crawl_stops_before_the_output_cap(site: _Site) -> None:
    pages = [_page(f"https://site.test/{index}", content="c" * 8000) for index in range(20)]
    site.session = _FakeSession(pages=pages)

    result = asyncio.run(mcp_server.crawl_site(SITE, max_pages=25, max_chars=8000, ctx=site.ctx))

    assert result["stop_reason"] == "output_cap"
    assert 0 < len(result["pages"]) < len(pages)
    assert json_size(result) <= CAP
    assert [page["url"] for page in result["pages"]] == [
        page.url for page in pages[: len(result["pages"])]
    ]


def test_crawl_reports_each_page_and_keeps_errors(site: _Site) -> None:
    error = {"code": "blocked", "message": "challenge"}
    site.session = _FakeSession(pages=[_page(SITE, error=error), _page(f"{SITE}a", content="ok")])

    result = asyncio.run(mcp_server.crawl_site(SITE, max_pages=5, ctx=site.ctx))

    assert [page["error"] for page in result["pages"]] == [error, None]
    assert result["stop_reason"] == "frontier_empty"
    assert site.report_progress.await_args_list == [call(1, 5), call(2, 5)]


@pytest.mark.parametrize("tool", [mcp_server.map_site, mcp_server.crawl_site])
def test_site_tools_refuse_private_hosts_without_the_opt_out(site: _Site, tool: Any) -> None:
    with pytest.raises(WebSkrapError, match="private or local"):
        asyncio.run(tool("http://127.0.0.1:8000/", ctx=site.ctx))
    assert site.borrows == []


@pytest.mark.parametrize(("opt_out", "guarded"), [(False, True), (True, False)])
def test_site_tools_set_the_private_net_guard(
    site: _Site, monkeypatch: pytest.MonkeyPatch, opt_out: bool, guarded: bool
) -> None:
    if opt_out:
        monkeypatch.setenv("WEBSKRAP_ALLOW_PRIVATE_NET", "1")

    asyncio.run(mcp_server.map_site(SITE, ctx=site.ctx))
    asyncio.run(mcp_server.crawl_site(SITE, ctx=site.ctx))

    assert [config.private_net_guard for config in site.borrows] == [guarded, guarded]


def test_each_site_call_borrows_one_unnamed_headless_session(site: _Site) -> None:
    site.session = _FakeSession(pages=[_page(SITE), _page(f"{SITE}a"), _page(f"{SITE}b")])

    asyncio.run(mcp_server.map_site(SITE, ctx=site.ctx))
    asyncio.run(mcp_server.crawl_site(SITE, ctx=site.ctx))

    assert len(site.borrows) == 2
    for config in site.borrows:
        assert config.channel == "chrome"
        assert config.headless is True
        assert config.user_data_dir is None


def test_site_tools_fall_back_to_chromium_when_chrome_is_missing(site: _Site) -> None:
    site.failing = {"chrome", "msedge"}

    asyncio.run(mcp_server.map_site(SITE, ctx=site.ctx))

    assert [config.channel for config in site.borrows] == ["chrome", "msedge", "chromium"]


def test_site_tool_failures_carry_their_code_and_hint(site: _Site) -> None:
    site.session = _FakeSession(
        error=WebSkrapError("DataDome served a bot challenge", code=ErrorCode.BLOCKED)
    )

    with pytest.raises(WebSkrapError) as caught:
        asyncio.run(mcp_server.crawl_site(SITE, ctx=site.ctx))

    assert caught.value.code is ErrorCode.BLOCKED
    assert "[code: blocked]" in str(caught.value)
    assert RECOVERY_HINTS[ErrorCode.BLOCKED] in str(caught.value)


@contextmanager
def _local_site(routes: dict[str, bytes]) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            body = routes.get(self.path)
            if body is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            base = f"http://127.0.0.1:{self.server.server_port}"
            self.send_response(200)
            kind = "application/xml" if self.path.endswith(".xml") else "text/html; charset=utf-8"
            self.send_header("Content-Type", kind)
            body = body.replace(b"{base}", base.encode())
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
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


def _html(title: str, links: tuple[str, ...] = ()) -> bytes:
    anchors = "".join(f'<a href="{{base}}{href}">{href}</a>' for href in links)
    return (
        f"<html><head><title>{title}</title></head>"
        f"<body><h1>Heading {title}</h1><p>Body {title}</p>{anchors}</body></html>"
    ).encode()


@pytest.mark.browser
async def test_map_lists_a_local_site_through_the_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEBSKRAP_ALLOW_PRIVATE_NET", "1")
    sitemap = b'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    sitemap += b"<url><loc>{base}/c</loc></url></urlset>"
    routes = {
        "/": _html("Home", ("/a", "/b")),
        "/a": _html("A"),
        "/b": _html("B"),
        "/sitemap.xml": sitemap,
    }
    runtime = FetchRuntime()
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=runtime))
    try:
        with _local_site(routes) as base:
            result = await mcp_server.map_site(f"{base}/", ctx=ctx)
    finally:
        await runtime.close()

    urls = {entry["url"] for entry in result["entries"]}
    assert {f"{base}/a", f"{base}/b", f"{base}/c"} <= urls
    assert result["total"] == len(result["entries"])


@pytest.mark.browser
async def test_crawl_reads_a_local_site_through_the_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEBSKRAP_ALLOW_PRIVATE_NET", "1")
    routes = {
        "/": _html("Home", ("/a", "/b")),
        "/a": _html("A", ("/c",)),
        "/b": _html("B"),
        "/c": _html("C"),
    }
    runtime = FetchRuntime()
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(lifespan_context=runtime),
        report_progress=AsyncMock(),
    )
    try:
        with _local_site(routes) as base:
            result = await mcp_server.crawl_site(f"{base}/", max_pages=10, ctx=ctx)
    finally:
        await runtime.close()

    urls = [page["url"] for page in result["pages"]]
    assert urls == [f"{base}/", f"{base}/a", f"{base}/b", f"{base}/c"]
    assert result["stop_reason"] == "frontier_empty"
    assert "# Heading Home" in result["pages"][0]["content"]
    assert all(page["error"] is None for page in result["pages"])
    assert ctx.report_progress.await_count == 4


@pytest.mark.parametrize("tool", [mcp_server.map_site, mcp_server.crawl_site])
@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_site_tools_reject_non_finite_deadlines(site: _Site, tool: Any, value: float) -> None:
    with pytest.raises(WebSkrapError, match="finite") as caught:
        asyncio.run(tool(SITE, max_seconds=value, ctx=site.ctx))
    assert caught.value.code is ErrorCode.USAGE
    assert site.borrows == []


@pytest.mark.parametrize("tool", [mcp_server.map_site, mcp_server.crawl_site])
def test_site_tools_do_not_echo_an_overlong_url(site: _Site, tool: Any) -> None:
    url = SITE + "x" * 70_000
    with pytest.raises(WebSkrapError) as caught:
        asyncio.run(tool(url, ctx=site.ctx))
    assert caught.value.code is ErrorCode.USAGE
    assert len(str(caught.value)) < 200
    assert site.borrows == []


@pytest.mark.parametrize("tool", [mcp_server.map_site, mcp_server.crawl_site])
@pytest.mark.parametrize("url", ["data:text/html,hi", "about:blank"])
def test_site_tools_reject_non_web_urls_before_borrowing(site: _Site, tool: Any, url: str) -> None:
    with pytest.raises(WebSkrapError) as caught:
        asyncio.run(tool(url, ctx=site.ctx))
    assert caught.value.code is ErrorCode.USAGE
    assert site.borrows == []


def test_output_budget_counts_the_text_copy_the_sdk_sends() -> None:
    value = {"pages": [{"content": "a" * 1000}]}
    assert json_size(value) > 2 * 1000

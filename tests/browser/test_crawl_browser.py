"""Site crawls in a real browser, against local fixture sites on 127.0.0.1."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from webskrap import SessionConfig, WebSkrapClient
from webskrap.interfaces.cli import app

pytestmark = pytest.mark.browser


@dataclass(frozen=True)
class Reply:
    body: bytes = b""
    type: str = "text/html; charset=utf-8"
    status: int = 200
    location: str | None = None
    delay: float = 0.0
    headers: tuple[tuple[str, str], ...] = field(default_factory=tuple)


@contextmanager
def _site(
    routes: dict[str, Reply], hits: list[tuple[str, str, float]] | None = None
) -> Iterator[str]:
    log = hits if hits is not None else []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            host = self.headers.get("Host", "").split(":")[0]
            log.append((host, self.path, time.monotonic()))
            reply = routes.get(
                f"{host}{self.path}",
                routes.get(self.path, Reply(status=404, body=b"missing", type="text/plain")),
            )
            port = self.server.server_port
            base = f"http://127.0.0.1:{port}"
            if reply.delay:
                time.sleep(reply.delay)
            self.send_response(reply.status)
            self.send_header("Content-Type", reply.type)
            for name, value in reply.headers:
                self.send_header(name, value)
            if reply.location is not None:
                self.send_header(
                    "Location",
                    reply.location.replace("{base}", base).replace("{port}", str(port)),
                )
            self.end_headers()
            body = reply.body.replace(b"{base}", base.encode())
            self.wfile.write(body.replace(b"{port}", str(port).encode()))

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def _html(*hrefs: str, title: str = "Page", text: str = "Body text") -> Reply:
    links = "".join(f'<a href="{href}">link</a>' for href in hrefs)
    body = f"<html><head><title>{title}</title></head><body><p>{text}</p>{links}</body></html>"
    return Reply(body=body.encode())


def _robots(text: str) -> Reply:
    return Reply(body=text.encode(), type="text/plain")


def _config(sandbox: bool, **changes: Any) -> SessionConfig:
    return SessionConfig(channel="chromium", chromium_sandbox=sandbox, **changes)


def _summary(pages: Any) -> list[tuple[str, int, str | None]]:
    return [(page.url, page.depth, page.error and page.error["code"]) for page in pages]


@pytest.mark.asyncio
async def test_links_across_depths_are_crawled_breadth_first(sandbox_supported: bool) -> None:
    routes = {
        "/": _html("/a", "/b", title="Home"),
        "/a": _html("/c", title="A"),
        "/b": _html("/d", "/a", title="B"),
        "/c": _html("/e", title="C"),
        "/d": _html(title="D"),
    }
    with _site(routes) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(f"{base}/", max_depth=2, output="text")

    assert _summary(result.pages) == [
        (f"{base}/", 0, None),
        (f"{base}/a", 1, None),
        (f"{base}/b", 1, None),
        (f"{base}/c", 2, None),
        (f"{base}/d", 2, None),
    ]
    assert result.pages[0].title == "Home"
    assert "Body text" in result.pages[0].content
    assert result.stop_reason == "frontier_empty"


@pytest.mark.asyncio
async def test_markdown_is_the_default_output(sandbox_supported: bool) -> None:
    routes = {"/": _html(title="Guide", text="Read me")}
    with _site(routes) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(f"{base}/")

    assert "Read me" in result.pages[0].content
    assert "<p>" not in result.pages[0].content


@pytest.mark.asyncio
async def test_redirect_in_scope_is_read_once(sandbox_supported: bool) -> None:
    routes = {
        "/": _html("/old", "/landing"),
        "/old": Reply(status=302, location="{base}/landing"),
        "/landing": _html(title="Landing"),
    }
    with _site(routes) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(f"{base}/", output="html")

    assert [(page.url, page.final_url) for page in result.pages] == [
        (f"{base}/", f"{base}/"),
        (f"{base}/old", f"{base}/landing"),
    ]


@pytest.mark.asyncio
async def test_redirect_to_another_port_is_refused(sandbox_supported: bool) -> None:
    with _site({"/": _html(title="Other")}) as other:
        routes = {"/": _html("/go", title="Home"), "/go": Reply(status=302, location=f"{other}/")}
        with _site(routes) as base:
            async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
                result = await client.crawl(f"{base}/", output="html")

    assert result.pages[1].error == {"code": "off_scope", "message": "outside the crawl scope"}
    assert result.pages[1].title == ""
    assert "Other" not in str(result.pages[1].model_dump())
    assert result.stop_reason == "frontier_empty"


@pytest.mark.asyncio
async def test_redirect_to_a_disallowed_path_is_refused(sandbox_supported: bool) -> None:
    routes = {
        "/robots.txt": _robots("User-agent: *\nDisallow: /private\n"),
        "/": _html("/go"),
        "/go": Reply(status=302, location="{base}/private/x"),
        "/private/x": _html(title="Secret"),
    }
    with _site(routes) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(f"{base}/", output="html")

    assert result.pages[1].error == {
        "code": "robots",
        "message": "disallowed by robots.txt",
    }
    assert all(page.title != "Secret" for page in result.pages)


@pytest.mark.asyncio
async def test_redirect_to_an_origin_without_cached_robots_reads_its_robots(
    sandbox_supported: bool,
) -> None:
    hits: list[tuple[str, str, float]] = []
    routes = {
        "/robots.txt": _robots("User-agent: *\nDisallow: /blocked\n"),
        "/": _html("/go"),
        "/go": Reply(status=302, location="http://app.localhost:{port}/landing"),
        "/landing": _html(title="Landing"),
    }
    with _site(routes, hits) as base:
        port = base.rsplit(":", 1)[1]
        routes["/go"] = Reply(status=302, location=f"http://app.localhost:{port}/landing")
        start = base.replace("127.0.0.1", "localhost")
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(
                f"{start}/", include_subdomains=True, output="html", max_depth=1
            )

    assert any(host == "app.localhost" and path == "/robots.txt" for host, path, _ in hits)
    assert result.pages[1].error is None
    assert result.pages[1].final_url == f"http://app.localhost:{port}/landing"


@pytest.mark.asyncio
async def test_script_navigation_to_a_disallowed_path_is_refused(sandbox_supported: bool) -> None:
    routes = {
        "/robots.txt": _robots("User-agent: *\nDisallow: /private\n"),
        "/": Reply(body=b"<html><body><script>location.href='/private/x';</script></body></html>"),
        "/private/x": _html(title="Secret"),
    }
    with _site(routes) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(f"{base}/", output="html")

    assert result.pages[0].error == {"code": "robots", "message": "disallowed by robots.txt"}
    assert result.pages[0].title == ""
    assert result.stop_reason == "frontier_empty"


@pytest.mark.asyncio
async def test_script_navigation_in_scope_is_read(sandbox_supported: bool) -> None:
    routes = {
        "/": Reply(body=b"<html><body><script>location.href='/next';</script></body></html>"),
        "/next": _html(title="Next"),
    }
    with _site(routes) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(f"{base}/", output="html")

    assert result.pages[0].error is None
    assert result.pages[0].final_url == f"{base}/next"
    assert result.pages[0].title == "Next"


@pytest.mark.asyncio
async def test_robots_txt_disallowed_links_are_not_fetched(sandbox_supported: bool) -> None:
    hits: list[tuple[str, str, float]] = []
    routes = {
        "/robots.txt": _robots("User-agent: *\nDisallow: /private\n"),
        "/": _html("/private/x", "/open"),
        "/open": _html(title="Open"),
        "/private/x": _html(title="Hidden"),
    }
    with _site(routes, hits) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(f"{base}/", output="html")

    assert [page.url for page in result.pages] == [f"{base}/", f"{base}/open"]
    assert all(path != "/private/x" for _, path, _ in hits)


@pytest.mark.asyncio
async def test_binary_links_are_skipped_without_a_request(sandbox_supported: bool) -> None:
    hits: list[tuple[str, str, float]] = []
    routes = {
        "/": _html("/paper.pdf", "/image.PNG", "/ok"),
        "/ok": _html(title="Ok"),
        "/paper.pdf": Reply(body=b"%PDF", type="application/pdf"),
    }
    with _site(routes, hits) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(f"{base}/", output="html")

    assert [page.url for page in result.pages] == [f"{base}/", f"{base}/ok"]
    assert all(path not in ("/paper.pdf", "/image.PNG") for _, path, _ in hits)


@pytest.mark.skipif(sys.platform != "linux", reason="download folder redirect is Linux-only")
@pytest.mark.asyncio
async def test_attachment_link_saves_no_file(
    sandbox_supported: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_home = tmp_path / "config"
    config_home.mkdir()
    downloads = tmp_path / "downloads"
    (config_home / "user-dirs.dirs").write_text(f'XDG_DOWNLOAD_DIR="{downloads}"\n')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    routes = {
        "/": _html("/file"),
        "/file": Reply(
            body=b"attached bytes",
            type="application/octet-stream",
            headers=(("Content-Disposition", 'attachment; filename="file.bin"'),),
        ),
    }
    with _site(routes) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(f"{base}/", output="html")

    assert result.pages[1].error is not None and result.pages[1].error["code"] == "navigation"
    assert not downloads.exists() or not any(downloads.iterdir())


@pytest.mark.asyncio
async def test_include_paths_with_a_redirecting_robots_txt(sandbox_supported: bool) -> None:
    routes = {
        "/robots.txt": Reply(status=301, location="{base}/static/robots.txt"),
        "/static/robots.txt": _robots("User-agent: *\nDisallow: /docs/private\n"),
        "/docs/": _html("/docs/a", "/blog/post"),
        "/docs/a": _html(title="A"),
        "/blog/post": _html(title="Blog"),
    }
    with _site(routes) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(f"{base}/docs/", include_paths=("/docs",), output="html")

    assert [page.url for page in result.pages] == [f"{base}/docs/", f"{base}/docs/a"]


@pytest.mark.asyncio
async def test_javascript_off_still_collects_links(sandbox_supported: bool) -> None:
    routes = {"/": _html("/a", title="Home"), "/a": _html(title="A")}
    with _site(routes) as base:
        async with WebSkrapClient(
            default_config=_config(sandbox_supported, java_script_enabled=False)
        ) as client:
            result = await client.crawl(f"{base}/", output="html")

    assert [page.url for page in result.pages] == [f"{base}/", f"{base}/a"]


@pytest.mark.asyncio
async def test_max_pages_stops_the_crawl(sandbox_supported: bool) -> None:
    routes = {"/": _html(*(f"/p{n}" for n in range(6)))}
    routes.update({f"/p{n}": _html(title=f"P{n}") for n in range(6)})
    with _site(routes) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(f"{base}/", max_pages=3, output="html")

    assert len(result.pages) == 3
    assert result.stop_reason == "max_pages"


@pytest.mark.asyncio
async def test_max_seconds_cuts_a_slow_page(sandbox_supported: bool) -> None:
    routes = {"/": _html("/slow"), "/slow": Reply(body=b"<html></html>", delay=3)}
    with _site(routes) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            started = time.monotonic()
            result = await client.crawl(f"{base}/", max_seconds=1, output="html")

    assert result.stop_reason == "deadline"
    assert result.pages[-1].error is not None and result.pages[-1].error["code"] == "timeout"
    assert time.monotonic() - started < 10


@pytest.mark.asyncio
async def test_crawl_delay_is_cut_by_the_deadline(sandbox_supported: bool) -> None:
    routes = {
        "/robots.txt": _robots("User-agent: *\nCrawl-delay: 30\n"),
        "/": _html("/a", "/b"),
        "/a": _html(title="A"),
        "/b": _html(title="B"),
    }
    with _site(routes) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            started = time.monotonic()
            result = await client.crawl(f"{base}/", max_seconds=2, output="html")

    assert result.stop_reason == "deadline"
    assert [page.url for page in result.pages] == [f"{base}/"]
    assert result.pages[-1].error is not None and result.pages[-1].error["code"] == "timeout"
    assert time.monotonic() - started < 10


@pytest.mark.asyncio
async def test_early_break_leaves_no_open_tab(sandbox_supported: bool) -> None:
    routes = {"/": _html("/a", "/b"), "/a": _html(title="A"), "/b": _html(title="B")}
    with _site(routes) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            session = await client.session("crawl-break", config=_config(sandbox_supported))
            async with session.crawl(f"{base}/", output="html") as crawl:
                async for _ in crawl:
                    break
            left = await _crawl_tabs(session, base)
            await session.close()

    assert left == []


async def _crawl_tabs(session: Any, base: str) -> list[str]:
    deadline = time.monotonic() + 5
    while True:
        result = await session.browser.connection.send("Target.getTargets")
        left = [
            target["url"]
            for target in result["targetInfos"]
            if target["type"] == "page" and target["url"].startswith(base)
        ]
        if not left or time.monotonic() >= deadline:
            return left
        await asyncio.sleep(0.1)


@pytest.mark.asyncio
async def test_two_crawls_share_a_session_without_interfering(sandbox_supported: bool) -> None:
    routes = {"/": _html("/a", title="Home"), "/a": _html(title="A")}
    with _site(routes) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            session = await client.session("crawl-two", config=_config(sandbox_supported))

            async def collect(max_pages: int) -> list[str]:
                async with session.crawl(f"{base}/", max_pages=max_pages, output="html") as crawl:
                    return [page.url async for page in crawl]

            first, second = await asyncio.gather(collect(5), collect(1))

    assert first == [f"{base}/", f"{base}/a"]
    assert second == [f"{base}/"]


def test_cli_crawl_prints_json_lines_and_a_summary(sandbox_supported: bool) -> None:
    routes = {"/": _html("/a", title="Home", text="Hello"), "/a": _html(title="A")}
    with _site(routes) as base:
        result = CliRunner().invoke(
            app,
            [
                "crawl",
                f"{base}/",
                "--channel",
                "chromium",
                "--output",
                "text",
                "--max-chars",
                "4",
                *([] if sandbox_supported else ["--no-sandbox"]),
            ],
        )

    assert result.exit_code == 0, result.output
    lines = [line for line in result.output.splitlines() if line.startswith("{")]
    pages = [json.loads(line) for line in lines[:-1]]
    assert [page["url"] for page in pages] == [f"{base}/", f"{base}/a"]
    assert pages[0]["content"] == "Hell" and pages[0]["truncated"] is True
    assert json.loads(lines[-1]) == {"stop_reason": "frontier_empty"}


async def _helper_state(session: Any) -> tuple[int, int]:
    targets = await session.browser.connection.send("Target.getTargets")
    pages = [target for target in targets["targetInfos"] if target["type"] == "page"]
    return len(pages), _pending_judges()


def _pending_judges() -> int:
    return sum(1 for task in asyncio.all_tasks() if "_judge" in repr(task.get_coro()))


async def _wait_for_pages(session: Any, count: int, timeout_s: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if (await _helper_state(session))[0] <= count:
            return True
        await asyncio.sleep(0.1)
    return False


@pytest.mark.asyncio
async def test_hop_checks_die_with_their_page(sandbox_supported: bool) -> None:
    hits: list[tuple[str, str, float]] = []
    routes = {
        "/robots.txt": _robots("User-agent: *\n"),
        "/": Reply(status=302, location="http://app.localhost:{port}/landing"),
        "app.localhost/robots.txt": Reply(body=b"User-agent: *\n", type="text/plain", delay=3),
        "/landing": _html(title="Landing"),
    }
    with _site(routes, hits) as base:
        start = base.replace("127.0.0.1", "localhost")
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            session = await client.session("crawl-hops", config=_config(sandbox_supported))
            before = await _helper_state(session)
            async with session.crawl(
                f"{start}/", include_subdomains=True, timeout_ms=500, output="html"
            ) as crawl:
                pages = [page async for page in crawl]
            judges = _pending_judges()
            closed = await _wait_for_pages(session, before[0])
            await session.close()

    assert pages[0].error is not None
    assert any(host == "app.localhost" and path == "/robots.txt" for host, path, _ in hits)
    assert judges == 0
    assert closed


@pytest.mark.asyncio
async def test_deadline_during_enqueue_keeps_the_page_and_stops(sandbox_supported: bool) -> None:
    routes = {
        "/": _html("http://app.localhost:{port}/x", title="Home"),
        "app.localhost/robots.txt": Reply(body=b"User-agent: *\n", type="text/plain", delay=5),
    }
    with _site(routes) as base:
        start = base.replace("127.0.0.1", "localhost")
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(
                f"{start}/",
                include_subdomains=True,
                max_seconds=1.5,
                output="html",
            )

    assert [page.url for page in result.pages] == [f"{start}/"]
    assert result.pages[0].error is None and result.pages[0].title == "Home"
    assert result.stop_reason == "deadline"


@pytest.mark.asyncio
async def test_a_queued_url_already_reached_by_redirect_is_not_fetched_again(
    sandbox_supported: bool,
) -> None:
    hits: list[tuple[str, str, float]] = []
    routes = {
        "/": _html("/go", "/landing", "/next"),
        "/go": Reply(status=302, location="{base}/landing"),
        "/landing": _html(title="Landing"),
        "/next": _html(title="Next"),
    }
    with _site(routes, hits) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(f"{base}/", max_pages=3, output="html")

    assert [page.url for page in result.pages] == [f"{base}/", f"{base}/go", f"{base}/next"]
    assert sum(1 for _, path, _ in hits if path == "/landing") == 1


@pytest.mark.asyncio
async def test_crawl_delay_applies_to_the_destination_origin_of_a_redirect(
    sandbox_supported: bool,
) -> None:
    hits: list[tuple[str, str, float]] = []
    routes = {
        "/robots.txt": _robots("User-agent: *\nCrawl-delay: 1\n"),
        "/": _html("/go", "http://app.localhost:{port}/other"),
        "/go": Reply(status=302, location="http://app.localhost:{port}/landing"),
        "/landing": _html(title="Landing"),
        "/other": _html(title="Other"),
    }
    with _site(routes, hits) as base:
        start = base.replace("127.0.0.1", "localhost")
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(
                f"{start}/", include_subdomains=True, output="html", max_depth=1
            )

    stamps = {path: at for host, path, at in hits if path != "/robots.txt"}
    assert [page.error for page in result.pages] == [None, None, None]
    assert stamps["/go"] - stamps["/"] >= 0.9
    assert stamps["/other"] - stamps["/landing"] >= 0.9


@pytest.mark.asyncio
async def test_an_excluded_seed_is_never_requested(sandbox_supported: bool) -> None:
    hits: list[tuple[str, str, float]] = []
    routes = {"/docs/x": _html(title="Docs")}
    with _site(routes, hits) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(f"{base}/docs/x", exclude_paths=("/docs",), output="html")

    assert result.pages == []
    assert result.stop_reason == "frontier_empty"
    assert all(path != "/docs/x" for _, path, _ in hits)


@pytest.mark.asyncio
async def test_a_robots_disallowed_seed_is_never_requested(sandbox_supported: bool) -> None:
    hits: list[tuple[str, str, float]] = []
    routes = {
        "/robots.txt": _robots("User-agent: *\nDisallow: /private\n"),
        "/private/x": _html(title="Secret"),
    }
    with _site(routes, hits) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(f"{base}/private/x", output="html")

    assert result.pages == []
    assert result.stop_reason == "frontier_empty"
    assert all(path != "/private/x" for _, path, _ in hits)


@pytest.mark.asyncio
async def test_crawl_delay_is_waited_before_the_fetch_not_inside_navigation(
    sandbox_supported: bool,
) -> None:
    hits: list[tuple[str, str, float]] = []
    routes = {
        "/robots.txt": _robots("User-agent: *\nCrawl-delay: 3\n"),
        "/": _html("/a", title="Home"),
        "/a": _html(title="A"),
    }
    with _site(routes, hits) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(f"{base}/", timeout_ms=1500, output="html")

    assert [page.error for page in result.pages] == [None, None]
    stamps = {path: at for _, path, at in hits}
    assert stamps["/a"] - stamps["/"] >= 2.5


@pytest.mark.asyncio
async def test_redirect_to_a_delayed_origin_is_deferred_and_requeued(
    sandbox_supported: bool,
) -> None:
    hits: list[tuple[str, str, float]] = []
    routes = {
        "/robots.txt": _robots("User-agent: *\nCrawl-delay: 2\n"),
        "/": _html("/go"),
        "/go": Reply(status=302, location="http://app.localhost:{port}/landing"),
        "/landing": _html(title="Landing"),
    }
    with _site(routes, hits) as base:
        start = base.replace("127.0.0.1", "localhost")
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(
                f"{start}/",
                include_subdomains=True,
                timeout_ms=1500,
                output="html",
                max_depth=1,
            )

    assert [page.error for page in result.pages] == [None, None]
    assert result.pages[1].url == f"http://app.localhost:{start.rsplit(':', 1)[1]}/landing"
    assert result.pages[1].title == "Landing"
    assert result.stop_reason == "frontier_empty"
    stamps = {path: at for host, path, at in hits if host == "app.localhost"}
    assert stamps["/landing"] - stamps["/robots.txt"] >= 1.8


@pytest.mark.asyncio
async def test_unreachable_robots_yields_one_seed_error(sandbox_supported: bool) -> None:
    hits: list[tuple[str, str, float]] = []
    routes = {
        "/robots.txt": Reply(status=503, body=b"busy", type="text/plain"),
        "/": _html("/a"),
        "/a": _html(title="A"),
    }
    with _site(routes, hits) as base:
        async with WebSkrapClient(default_config=_config(sandbox_supported)) as client:
            result = await client.crawl(f"{base}/", output="html")

    assert [page.url for page in result.pages] == [f"{base}/"]
    assert result.pages[0].error == {
        "code": "robots_unreachable",
        "message": "robots.txt could not be read (status 503), so no page was fetched",
    }
    assert result.stop_reason == "frontier_empty"
    assert all(path != "/" for _, path, _ in hits)

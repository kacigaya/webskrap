from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from webskrap import ErrorCode, SessionConfig, WebSkrapClient, WebSkrapError
from webskrap.interfaces.cli import _crawl_exit_status
from webskrap.scraping import site_policy
from webskrap.scraping.crawl import Crawl, crawl_options
from webskrap.scraping.results import MAX_CRAWL_ERROR_CHARS, CrawlPage, FetchResult, Link
from webskrap.scraping.site_fetch import Resource

Outcome = FetchResult | BaseException | Callable[[], Awaitable[FetchResult]]
ORIGIN = "https://site.test"


def _absolute(href: str) -> str:
    return href if "://" in href or ":" in href.split("/")[0] else ORIGIN + href


def _result(
    url: str,
    *,
    links: tuple[str, ...] = (),
    title: str = "Title",
    text: str = "<html><body>body</body></html>",
    content_type: str = "text/html; charset=utf-8",
    status: int = 200,
) -> FetchResult:
    return FetchResult(
        url=url,
        final_url=url,
        status=status,
        ok=status < 400,
        headers={"content-type": content_type} if content_type else {},
        text=text,
        title=title,
        cookies=[],
        timings={},
        links=[Link(href=_absolute(href), text="") for href in links],
        links_total=len(links),
    )


def _page(*links: str, title: str = "Title") -> FetchResult:
    return _result(ORIGIN + "/", links=links, title=title)


class _Site:
    def __init__(self, pages: dict[str, Outcome]) -> None:
        self.config = SessionConfig()
        self.browser = None
        self.guard = None
        self._context_id = None
        self.pages = pages
        self.fetched: list[str] = []
        self.open_tabs = 0
        self.max_open = 0

    async def fetch(self, url: str, *, _hops: Any = None, **_: Any) -> FetchResult:
        self.fetched.append(url)
        self.open_tabs += 1
        self.max_open = max(self.max_open, self.open_tabs)
        try:
            if _hops is not None and (refusal := await _hops.check(url)) is not None:
                _hops.refusal = refusal
                raise WebSkrapError("navigation was refused", code=ErrorCode.NAVIGATION)
            outcome = self.pages.get(url, _result(url, text="<html></html>", title="missing"))
            if callable(outcome):
                outcome = await outcome()
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome.model_copy(update={"url": url, "final_url": url})
        finally:
            self.open_tabs -= 1


def _robots(monkeypatch: pytest.MonkeyPatch, docs: dict[str, Resource] | None = None) -> None:
    table = docs or {}

    async def read(sess: Any, url: str, **_: Any) -> Resource:
        return table.get(url, Resource(status=404, content_type="text/plain"))

    monkeypatch.setattr(site_policy, "read_resource", read)


def _options(start: str = f"{ORIGIN}/", **changes: Any) -> Any:
    values: dict[str, Any] = {"output": "html", "max_pages": 50, "max_depth": 2}
    values.update(changes)
    return crawl_options(start, **values)


async def _run(
    site: _Site, start: str = f"{ORIGIN}/", **changes: Any
) -> tuple[list[CrawlPage], Crawl]:
    crawler = Crawl(site, _options(start=start, **changes))
    pages: list[CrawlPage] = []
    async with crawler:
        async for page in crawler:
            pages.append(page)
    return pages, crawler


def _urls(pages: list[CrawlPage]) -> list[tuple[str, int]]:
    return [(page.url, page.depth) for page in pages]


@pytest.mark.asyncio
async def test_breadth_first_finishes_each_depth_before_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _robots(monkeypatch)
    site = _Site(
        {
            f"{ORIGIN}/": _page("/a", "/b"),
            f"{ORIGIN}/a": _page("/c"),
            f"{ORIGIN}/b": _page("/d", "/c"),
            f"{ORIGIN}/c": _page("/e"),
        }
    )

    pages, crawler = await _run(site, max_depth=2)

    assert _urls(pages) == [
        (f"{ORIGIN}/", 0),
        (f"{ORIGIN}/a", 1),
        (f"{ORIGIN}/b", 1),
        (f"{ORIGIN}/c", 2),
        (f"{ORIGIN}/d", 2),
    ]
    assert crawler.stop_reason == "frontier_empty"
    assert f"{ORIGIN}/e" not in site.fetched


@pytest.mark.asyncio
async def test_seen_urls_are_reserved_when_queued(monkeypatch: pytest.MonkeyPatch) -> None:
    _robots(monkeypatch)
    site = _Site({f"{ORIGIN}/": _page("/x", "/x", "/x#frag", "/")})

    pages, _ = await _run(site)

    assert [page.url for page in pages] == [f"{ORIGIN}/", f"{ORIGIN}/x"]


@pytest.mark.asyncio
async def test_frontier_cap_drops_extra_links(monkeypatch: pytest.MonkeyPatch) -> None:
    _robots(monkeypatch)
    links = tuple(f"/p{n}" for n in range(30))
    site = _Site({f"{ORIGIN}/": _page(*links)})
    crawler = Crawl(site, _options(max_pages=1))

    async with crawler:
        pages = [page async for page in crawler]

    assert len(pages) == 1
    assert crawler._dropped == 20
    assert len(crawler._frontier) == 10
    assert crawler.stop_reason == "max_pages"


@pytest.mark.asyncio
async def test_max_pages_counts_attempts_including_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    _robots(monkeypatch)
    site = _Site(
        {
            f"{ORIGIN}/": _page("/a", "/b", "/c"),
            f"{ORIGIN}/a": WebSkrapError("navigation failed", code=ErrorCode.NAVIGATION),
            f"{ORIGIN}/b": _page(),
        }
    )

    pages, crawler = await _run(site, max_pages=2)

    assert [page.error is None for page in pages] == [True, False]
    assert crawler.stop_reason == "max_pages"
    assert site.fetched == [f"{ORIGIN}/", f"{ORIGIN}/a"]


@pytest.mark.asyncio
async def test_skipped_links_are_not_attempts_or_yielded(monkeypatch: pytest.MonkeyPatch) -> None:
    _robots(
        monkeypatch,
        {
            f"{ORIGIN}/robots.txt": Resource(
                status=200,
                content_type="text/plain",
                body=b"User-agent: *\nDisallow: /private\n",
            )
        },
    )
    site = _Site(
        {
            f"{ORIGIN}/docs/": _page(
                "/report.pdf",
                "/private/x",
                "/docs/a",
                "https://other.test/",
                "mailto:a@site.test",
                "/data.CSV",
            ),
        }
    )

    pages, crawler = await _run(
        site, start=f"{ORIGIN}/docs/", include_paths=("/docs",), max_pages=1
    )

    assert [page.url for page in pages] == [f"{ORIGIN}/docs/"]
    assert site.fetched == [f"{ORIGIN}/docs/"]
    assert crawler.stop_reason == "max_pages"


@pytest.mark.asyncio
async def test_excluded_path_wins_over_include(monkeypatch: pytest.MonkeyPatch) -> None:
    _robots(monkeypatch)
    site = _Site({f"{ORIGIN}/docs/": _page("/docs/a", "/docs/secret/b", "/docs-old")})

    pages, _ = await _run(
        site,
        start=f"{ORIGIN}/docs/",
        include_paths=("/docs",),
        exclude_paths=("/docs/secret",),
        max_depth=1,
    )

    assert [page.url for page in pages] == [f"{ORIGIN}/docs/", f"{ORIGIN}/docs/a"]


@pytest.mark.asyncio
async def test_non_html_response_yields_nothing_and_follows_no_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _robots(monkeypatch)
    site = _Site(
        {
            f"{ORIGIN}/": _page("/feed"),
            f"{ORIGIN}/feed": _result(
                f"{ORIGIN}/feed", links=("/never",), content_type="application/json"
            ),
        }
    )

    pages, crawler = await _run(site)

    assert [page.url for page in pages] == [f"{ORIGIN}/"]
    assert f"{ORIGIN}/never" not in site.fetched
    assert site.fetched == [f"{ORIGIN}/", f"{ORIGIN}/feed"]


@pytest.mark.asyncio
async def test_xhtml_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    _robots(monkeypatch)
    site = _Site({f"{ORIGIN}/": _result(f"{ORIGIN}/", content_type="application/xhtml+xml")})

    pages, _ = await _run(site)

    assert len(pages) == 1 and pages[0].error is None


@pytest.mark.asyncio
async def test_page_errors_are_yielded_and_the_crawl_continues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _robots(monkeypatch)
    site = _Site(
        {
            f"{ORIGIN}/": _page("/boom", "/ok"),
            f"{ORIGIN}/boom": RuntimeError("socket closed"),
            f"{ORIGIN}/ok": _page(title="Fine"),
        }
    )

    pages, crawler = await _run(site)

    assert pages[1].error == {"code": "internal", "message": "socket closed"}
    assert pages[2].title == "Fine" and pages[2].error is None
    assert crawler.stop_reason == "frontier_empty"


@pytest.mark.asyncio
async def test_blocked_streak_stops_after_five_in_a_row(monkeypatch: pytest.MonkeyPatch) -> None:
    _robots(monkeypatch)
    blocked = {
        f"{ORIGIN}/{n}": WebSkrapError("bot challenge", code=ErrorCode.BLOCKED) for n in range(8)
    }
    site = _Site({f"{ORIGIN}/": _page(*(f"/{n}" for n in range(8))), **blocked})

    pages, crawler = await _run(site)

    assert crawler.stop_reason == "blocked_streak"
    assert len(pages) == 6
    assert all(page.error == {"code": "blocked", "message": "bot challenge"} for page in pages[1:])


@pytest.mark.asyncio
async def test_a_success_resets_the_blocked_streak(monkeypatch: pytest.MonkeyPatch) -> None:
    _robots(monkeypatch)
    blocked = {
        f"{ORIGIN}/{n}": WebSkrapError("bot challenge", code=ErrorCode.BLOCKED)
        for n in range(8)
        if n not in (2, 5)
    }
    site = _Site({f"{ORIGIN}/": _page(*(f"/{n}" for n in range(8))), **blocked})

    _, crawler = await _run(site)

    assert crawler.stop_reason == "frontier_empty"


@pytest.mark.asyncio
async def test_start_page_refused_off_scope_stops_the_crawl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _robots(monkeypatch)

    class _Refused(_Site):
        async def fetch(self, url: str, *, _hops: Any, **kwargs: Any) -> FetchResult:
            _hops.refusal = "off_scope"
            raise WebSkrapError("navigation was refused", code=ErrorCode.NAVIGATION)

    pages, crawler = await _run(_Refused({}))

    assert crawler.stop_reason == "start_off_scope"
    assert pages[0].error == {"code": "off_scope", "message": "outside the crawl scope"}


@pytest.mark.asyncio
async def test_refused_hop_reports_its_code_not_the_error_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _robots(monkeypatch)

    class _Refusing(_Site):
        async def fetch(self, url: str, *, _hops: Any, **kwargs: Any) -> FetchResult:
            if url == f"{ORIGIN}/":
                return await super().fetch(url, _hops=_hops, **kwargs)
            _hops.refusal = "robots"
            raise WebSkrapError("navigation was refused: robots", code=ErrorCode.NAVIGATION)

    pages, _ = await _run(_Refusing({f"{ORIGIN}/": _page("/go")}))

    assert pages[1].error == {"code": "robots", "message": "disallowed by robots.txt"}


@pytest.mark.asyncio
async def test_deadline_cuts_a_page_then_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    _robots(monkeypatch)

    async def slow() -> FetchResult:
        await asyncio.sleep(5)
        return _page()

    site = _Site({f"{ORIGIN}/": _page("/slow"), f"{ORIGIN}/slow": slow})

    pages, crawler = await _run(site, max_seconds=0.2)

    assert crawler.stop_reason == "deadline"
    assert pages[-1].url == f"{ORIGIN}/slow"
    assert pages[-1].error is not None and pages[-1].error["code"] == "timeout"


@pytest.mark.asyncio
async def test_crawl_delay_waits_inside_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    _robots(
        monkeypatch,
        {
            f"{ORIGIN}/robots.txt": Resource(
                status=200, content_type="text/plain", body=b"User-agent: *\nCrawl-delay: 30\n"
            )
        },
    )
    site = _Site({f"{ORIGIN}/": _page("/a")})

    pages, crawler = await _run(site, max_seconds=0.2)

    assert crawler.stop_reason == "deadline"
    assert [page.url for page in pages] == [f"{ORIGIN}/"]
    assert pages[-1].error is not None and pages[-1].error["code"] == "timeout"


@pytest.mark.asyncio
async def test_early_break_ends_the_crawl_and_leaves_no_tab_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _robots(monkeypatch)
    site = _Site({f"{ORIGIN}/": _page("/a", "/b")})

    async with Crawl(site, _options()) as crawler:
        async for page in crawler:
            assert page.url == f"{ORIGIN}/"
            break
        held = crawler

    assert site.open_tabs == 0
    assert held.stop_reason is None
    with pytest.raises(StopAsyncIteration):
        await held.__anext__()


@pytest.mark.asyncio
async def test_two_crawls_on_one_session_keep_separate_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _robots(monkeypatch)
    site = _Site(
        {
            f"{ORIGIN}/": _page("/shared"),
            f"{ORIGIN}/shared": _page(),
            f"{ORIGIN}/docs": _page("/docs/one"),
            f"{ORIGIN}/docs/one": _page(),
        }
    )

    first, second = await asyncio.gather(_run(site), _run(site, max_pages=1))

    assert [page.url for page in first[0]] == [f"{ORIGIN}/", f"{ORIGIN}/shared"]
    assert [page.url for page in second[0]] == [f"{ORIGIN}/"]
    assert second[1].stop_reason == "max_pages"
    assert first[1].stop_reason == "frontier_empty"


def test_crawl_options_reject_bad_arguments() -> None:
    with pytest.raises(WebSkrapError) as usage:
        crawl_options(f"{ORIGIN}/", max_pages=0)
    assert usage.value.code is ErrorCode.USAGE
    for changes in (
        {"max_depth": -1},
        {"max_seconds": 0},
        {"output": "pdf"},
        {"include_paths": tuple(f"/{n}" for n in range(21))},
    ):
        with pytest.raises(WebSkrapError):
            crawl_options(f"{ORIGIN}/", **changes)
    with pytest.raises(WebSkrapError):
        crawl_options("data:text/html,hi")


def test_crawl_page_caps_title_and_error_message() -> None:
    page = CrawlPage(
        url=f"{ORIGIN}/",
        depth=0,
        title="t" * 5000,
        error={"code": "navigation", "message": "m" * 5000},
    )

    assert len(page.title) == 1024
    assert page.error is not None and len(page.error["message"]) == MAX_CRAWL_ERROR_CHARS


@pytest.mark.asyncio
async def test_output_cap_cuts_the_page_that_crosses_it(monkeypatch: pytest.MonkeyPatch) -> None:
    _robots(monkeypatch)
    site = _Site({f"{ORIGIN}/": _result(f"{ORIGIN}/", title="T" * 10, text="x" * 10)})
    crawler = Crawl(site, _options(), max_total_chars=15)

    async with crawler:
        pages = [page async for page in crawler]

    assert [len(page.title) + len(page.content) for page in pages] == [10 + 5]
    assert pages[0].truncated is True
    assert crawler.stop_reason == "output_cap"


@pytest.mark.asyncio
async def test_output_cap_counts_cumulative_size_and_error_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _robots(monkeypatch)
    site = _Site(
        {
            f"{ORIGIN}/": _page("/a", "/b", "/c"),
            f"{ORIGIN}/a": _result(f"{ORIGIN}/a", text="a" * 40),
            f"{ORIGIN}/b": WebSkrapError("e" * 30, code=ErrorCode.NAVIGATION),
            f"{ORIGIN}/c": _result(f"{ORIGIN}/c", text="c" * 40),
        }
    )
    crawler = Crawl(site, _options(), max_total_chars=100)

    async with crawler:
        pages = [page async for page in crawler]

    assert [page.url for page in pages] == [f"{ORIGIN}/", f"{ORIGIN}/a", f"{ORIGIN}/b"]
    assert [page.truncated for page in pages] == [False, False, True]
    assert crawler.stop_reason == "output_cap"
    assert pages[-1].error is not None and len(pages[-1].error["message"]) == 20
    total = sum(len(p.title) + len(p.content) for p in pages)
    total += sum(len(p.error["message"]) for p in pages if p.error)
    assert total == 100


@pytest.mark.asyncio
async def test_output_cap_with_many_oversized_titles(monkeypatch: pytest.MonkeyPatch) -> None:
    _robots(monkeypatch)
    links = tuple(f"/t{n}" for n in range(20))
    site = _Site(
        {
            f"{ORIGIN}/": _page(*links),
            **{f"{ORIGIN}/t{n}": _result(f"{ORIGIN}/t{n}", title="T" * 5000) for n in range(20)},
        }
    )
    crawler = Crawl(site, _options(), max_total_chars=3000)

    async with crawler:
        pages = [page async for page in crawler]

    assert crawler.stop_reason == "output_cap"
    assert sum(len(page.title) for page in pages) <= 3000
    assert pages[-1].truncated is True


@pytest.mark.asyncio
async def test_a_crawl_can_be_entered_only_once_and_iterated_only_inside_the_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _robots(monkeypatch)
    site = _Site({f"{ORIGIN}/": _page()})
    crawler = Crawl(site, _options())

    with pytest.raises(WebSkrapError):
        await crawler.__anext__()
    async with crawler:
        pass
    with pytest.raises(WebSkrapError):
        async with crawler:
            pass


@pytest.mark.asyncio
async def test_client_crawl_refuses_more_than_a_thousand_pages() -> None:
    async with WebSkrapClient() as client:
        with pytest.raises(WebSkrapError) as usage:
            await client.crawl(f"{ORIGIN}/", max_pages=1001)
    assert usage.value.code is ErrorCode.USAGE


@pytest.mark.parametrize(
    ("failures", "status"),
    [
        ([], 4),
        (["timeout", "timeout"], 3),
        (["blocked"], 11),
        (["private_network", "private_network"], 12),
        (["robots", "navigation"], 4),
        (["off_scope"], 4),
    ],
)
def test_cli_exit_status_follows_the_failure_kind(failures: list[str], status: int) -> None:
    assert _crawl_exit_status(failures) == status


@pytest.mark.asyncio
async def test_links_to_an_unreachable_origin_are_skipped_and_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _robots(
        monkeypatch,
        {"http://site.test/robots.txt": Resource(status=503, content_type="text/plain")},
    )
    site = _Site({f"{ORIGIN}/": _page("http://site.test/x", "/a")})

    pages, crawler = await _run(site)

    assert [page.url for page in pages] == [f"{ORIGIN}/", f"{ORIGIN}/a"]
    assert crawler._skipped_unreachable == 1
    assert crawler.stop_reason == "frontier_empty"

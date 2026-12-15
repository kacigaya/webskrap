"""Breadth-first crawl of one site for :meth:`WebSkrapSession.crawl`.

Each page is one :meth:`WebSkrapSession.fetch` with its own hop gate, so the
page's tab closes before the next one opens. The frontier, the seen set and
the robots cache belong to one :class:`Crawl`, so two crawls on one session
never share them.
"""

from __future__ import annotations

import asyncio
import posixpath
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

from webskrap.config.models import WaitUntil
from webskrap.driver.cdp_setup import HopGate
from webskrap.errors import ErrorCode, WebSkrapError, classify
from webskrap.scraping.results import CrawlPage, FetchResult, Link
from webskrap.scraping.site_fetch import Session
from webskrap.scraping.site_policy import HopPolicy, origin_of
from webskrap.scraping.site_urls import PathFilter, Scope, normalize
from webskrap.security.urls import validate_url


class CrawlSession(Session, Protocol):
    """The parts of a :class:`WebSkrapSession` that a crawl reads pages with."""

    async def fetch(
        self,
        url: str,
        *,
        wait_until: WaitUntil,
        timeout_ms: float | None,
        text_only: bool,
        include_links: bool,
        max_links: int,
        ready_selector: str | None,
        _hops: HopGate,
    ) -> FetchResult:
        """Read one page, as :meth:`WebSkrapSession.fetch` does."""
        ...


OUTPUTS = ("markdown", "text", "html")
MAX_LINKS = 2000
FRONTIER_FACTOR = 10
BLOCKED_STREAK = 5
_HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})
_BINARY_EXTENSIONS = frozenset(
    {
        "7z",
        "aac",
        "apk",
        "avi",
        "avif",
        "bin",
        "bmp",
        "bz2",
        "csv",
        "deb",
        "dmg",
        "doc",
        "docx",
        "exe",
        "flac",
        "gif",
        "gz",
        "ico",
        "iso",
        "jpeg",
        "jpg",
        "m4a",
        "m4v",
        "mkv",
        "mov",
        "mp3",
        "mp4",
        "msi",
        "odp",
        "ods",
        "odt",
        "ogg",
        "pdf",
        "png",
        "ppt",
        "pptx",
        "rar",
        "rpm",
        "svg",
        "tar",
        "tgz",
        "tif",
        "tiff",
        "wav",
        "webm",
        "webp",
        "xls",
        "xlsx",
        "xz",
        "zip",
    }
)
_HOP_CODES = {
    "off_scope": "outside the crawl scope",
    "robots": "disallowed by robots.txt",
    "private_network": "navigation to a private or local address was blocked",
}
_DEADLINE_MESSAGE = "the crawl deadline was reached"
_CRAWL_DELAY = "crawl_delay"


@dataclass(frozen=True)
class CrawlOptions:
    """Validated arguments of one crawl."""

    start: str
    max_pages: int
    max_depth: int
    path_filter: PathFilter
    include_subdomains: bool
    respect_robots: bool
    output: str
    max_seconds: float | None
    wait_until: WaitUntil
    timeout_ms: float | None
    ready_selector: str | None


def crawl_options(
    url: str,
    *,
    max_pages: int = 50,
    max_depth: int = 2,
    include_paths: tuple[str, ...] | list[str] = (),
    exclude_paths: tuple[str, ...] | list[str] = (),
    include_subdomains: bool = False,
    respect_robots: bool = True,
    output: str = "markdown",
    max_seconds: float | None = None,
    wait_until: WaitUntil = "domcontentloaded",
    timeout_ms: float | None = None,
    ready_selector: str | None = None,
) -> CrawlOptions:
    """Validate crawl arguments; see :meth:`WebSkrapSession.crawl`.

    Raises:
        WebSkrapError: If an argument is out of range (``usage``).
    """
    start = normalize(validate_url(url))
    if start is None:
        msg = f"crawl needs an http or https URL: {url!r}"
        raise WebSkrapError(msg, code=ErrorCode.USAGE)
    if max_pages < 1:
        raise WebSkrapError("max_pages must be at least 1", code=ErrorCode.USAGE)
    if max_depth < 0:
        raise WebSkrapError("max_depth must be 0 or more", code=ErrorCode.USAGE)
    if max_seconds is not None and max_seconds <= 0:
        raise WebSkrapError("max_seconds must be positive", code=ErrorCode.USAGE)
    if output not in OUTPUTS:
        raise WebSkrapError("output must be one of: markdown, text, html", code=ErrorCode.USAGE)
    try:
        path_filter = PathFilter(tuple(include_paths), tuple(exclude_paths))
    except ValueError as exc:
        raise WebSkrapError(str(exc), code=ErrorCode.USAGE) from exc
    return CrawlOptions(
        start=start,
        max_pages=max_pages,
        max_depth=max_depth,
        path_filter=path_filter,
        include_subdomains=include_subdomains,
        respect_robots=respect_robots,
        output=output,
        max_seconds=max_seconds,
        wait_until=wait_until,
        timeout_ms=timeout_ms,
        ready_selector=ready_selector,
    )


def _binary(url: str) -> bool:
    extension = posixpath.splitext(urlsplit(url).path)[1].lower()
    return extension[1:] in _BINARY_EXTENSIONS


class Crawl:
    """Async context manager and iterator over the pages of one crawl.

    Use it as ``async with session.crawl(url) as crawl: async for page in crawl``.
    Iteration yields each :class:`~webskrap.scraping.results.CrawlPage` as it
    finishes. Leaving the block ends the crawl, also after a ``break``.

    Attributes:
        stop_reason: Why the crawl ended, once it has: ``max_pages``,
            ``frontier_empty``, ``deadline``, ``blocked_streak``,
            ``start_off_scope`` or ``output_cap``. None while it runs.
    """

    def __init__(
        self,
        session: CrawlSession,
        options: CrawlOptions,
        *,
        max_total_chars: int | None = None,
    ) -> None:
        """Hold ``options``; nothing is read until the crawl is entered."""
        self._session = session
        self._options = options
        self._cap = max_total_chars
        self._used = 0
        self._policy: HopPolicy | None = None
        self._deadline: float | None = None
        self._frontier: deque[tuple[str, int]] = deque()
        self._seen: set[str] = set()
        self._finals: set[str] = set()
        self._attempts = 0
        self._streak = 0
        self._dropped = 0
        self._skipped_unreachable = 0
        self._pending: CrawlPage | None = None
        self._deferred: str | None = None
        self._deferred_once: set[str] = set()
        self._entered = False
        self._closed = False
        self.stop_reason: str | None = None

    async def __aenter__(self) -> Crawl:
        """Start the deadline and queue the start URL if it is eligible."""
        if self._entered:
            raise WebSkrapError("a crawl can be entered only once", code=ErrorCode.USAGE)
        self._entered = True
        options = self._options
        if options.max_seconds is not None:
            self._deadline = time.monotonic() + options.max_seconds
        policy = HopPolicy(
            self._session,
            Scope.from_url(options.start, include_subdomains=options.include_subdomains),
            deadline=self._deadline,
            path_filter=options.path_filter,
            respect_robots=options.respect_robots,
        )
        self._policy = policy
        if _binary(options.start):
            return self
        reason = await policy.refusal(options.start, start_page=False)
        origin = origin_of(options.start)
        if reason is None:
            self._frontier.append((options.start, 0))
            self._seen.add(options.start)
        elif origin in policy.unreachable:
            message = _UNREACHABLE_MESSAGE.format(reason=policy.unreachable[origin])
            self._pending = _error_page(options.start, 0, "robots_unreachable", message)
        return self

    async def __aexit__(self, *_: object) -> None:
        """End the crawl; no page is open between iterations."""
        self._closed = True

    def __aiter__(self) -> Crawl:
        """Return the crawl itself."""
        return self

    async def __anext__(self) -> CrawlPage:
        """Read the next page that yields one, or stop the iteration."""
        self._active()
        while not self._closed and self.stop_reason is None:
            page = await self._advance()
            if page is not None:
                return page
        raise StopAsyncIteration

    async def _advance(self) -> CrawlPage | None:
        if self._pending is not None:
            page, self._pending = self._pending, None
            return self._emit(page, "frontier_empty")
        if not self._frontier:
            return self._stop("frontier_empty")
        if self._attempts >= self._options.max_pages:
            return self._stop("max_pages")
        if self._expired():
            return self._stop("deadline")
        url, depth = self._frontier.popleft()
        if url in self._finals:
            return None
        self._attempts += 1
        self._deferred = None
        gate = HopGate(lambda target: self._judge(target, requested=url, start=depth == 0))
        timer = asyncio.timeout(self._remaining())
        try:
            async with timer:
                await self._prepare(origin_of(url))
                result = await self._fetch(url, depth, gate)
                page = await self._render(url, depth, result)
        except Exception as exc:
            if timer.expired() or self._expired():
                return self._emit(_error_page(url, depth, "timeout", _DEADLINE_MESSAGE), "deadline")
            if gate.refusal == _CRAWL_DELAY and self._deferred is not None:
                return self._defer(depth)
            return self._failed(url, depth, exc, gate)
        if page is None:
            return None
        if depth < self._options.max_depth:
            return await self._follow(page, result.links, depth)
        return self._emit(page, "deadline" if self._expired() else None)

    async def _judge(self, target: str, *, requested: str, start: bool) -> str | None:
        policy = self._active()
        refusal = await policy.refusal(target, start_page=start)
        if refusal is not None:
            return refusal
        normalized = normalize(target) or target
        if normalized != requested and policy.wait_before(origin_of(normalized)) > 0:
            self._deferred = normalized
            return _CRAWL_DELAY
        return None

    async def _prepare(self, origin: str) -> None:
        policy = self._active()
        if policy.respect_robots:
            await policy.rules(origin)
        await asyncio.sleep(policy.wait_before(origin))
        policy.mark(origin)

    def _defer(self, depth: int) -> None:
        target, self._deferred = self._deferred, None
        if target is not None:
            if target not in self._deferred_once:
                self._deferred_once.add(target)
                self._attempts -= 1
            self._seen.add(target)
            self._frontier.appendleft((target, depth))
        return None

    async def _fetch(self, url: str, depth: int, gate: HopGate) -> FetchResult:
        options = self._options
        return await self._session.fetch(
            url,
            wait_until=options.wait_until,
            timeout_ms=options.timeout_ms,
            text_only=options.output == "text",
            include_links=True,
            max_links=MAX_LINKS,
            ready_selector=options.ready_selector,
            _hops=gate,
        )

    async def _render(self, url: str, depth: int, result: FetchResult) -> CrawlPage | None:
        self._streak = 0
        media = result.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media and media not in _HTML_TYPES:
            return None
        final = normalize(result.final_url) or url
        if final in self._finals:
            return None
        self._finals.add(final)
        if self._options.output == "markdown":
            content = await asyncio.to_thread(result.markdown)
        else:
            content = result.text
        return CrawlPage(
            url=url,
            final_url=final,
            depth=depth,
            status=result.status,
            title=result.title,
            content=content,
        )

    async def _follow(self, page: CrawlPage, links: list[Link], depth: int) -> CrawlPage:
        try:
            async with asyncio.timeout(self._remaining()):
                for link in links:
                    await self._enqueue(link.href, depth + 1)
        except TimeoutError:
            return self._emit(page, "deadline")
        return self._emit(page, "deadline" if self._expired() else None)

    def _failed(self, url: str, depth: int, exc: Exception, gate: HopGate) -> CrawlPage:
        if gate.refusal in _HOP_CODES:
            code, message = gate.refusal, _HOP_CODES[gate.refusal]
        else:
            code, message = classify(exc).value, str(exc)
        self._streak = self._streak + 1 if code == "blocked" else 0
        stop = None
        if depth == 0 and code == "off_scope":
            stop = "start_off_scope"
        elif self._streak >= BLOCKED_STREAK:
            stop = "blocked_streak"
        return self._emit(_error_page(url, depth, code, message), stop)

    async def _pace(self, origin: str) -> None:
        policy = self._active()
        await asyncio.sleep(policy.wait_before(origin))
        policy.mark(origin)

    async def _enqueue(self, href: str, depth: int) -> None:
        url = normalize(href)
        if url is None or url in self._seen or url in self._finals or _binary(url):
            return
        reason = await self._active().refusal(url, start_page=False)
        if reason is not None:
            if origin_of(url) in self._active().unreachable:
                self._skipped_unreachable += 1
            return
        if len(self._frontier) >= FRONTIER_FACTOR * self._options.max_pages:
            self._dropped += 1
            return
        self._seen.add(url)
        self._frontier.append((url, depth))

    def _emit(self, page: CrawlPage, stop: str | None = None) -> CrawlPage:
        if self._cap is not None:
            page = self._capped(page, self._cap)
        if stop is not None:
            self._stop(stop)
        return page

    def _capped(self, page: CrawlPage, cap: int) -> CrawlPage:
        message = (page.error or {}).get("message", "")
        size = len(page.title) + len(page.content) + len(message)
        if self._used + size <= cap:
            self._used += size
            return page
        room = cap - self._used
        title = page.title[:room]
        room -= len(title)
        content = page.content[:room]
        room -= len(content)
        update: dict[str, Any] = {"title": title, "content": content, "truncated": True}
        if page.error is not None:
            update["error"] = {**page.error, "message": message[:room]}
        self._used = cap
        self._stop("output_cap")
        return page.model_copy(update=update)

    def _stop(self, reason: str) -> None:
        if self.stop_reason is None:
            self.stop_reason = reason
        return None

    def _active(self) -> HopPolicy:
        if self._policy is None:
            msg = "enter the crawl with 'async with' before iterating"
            raise WebSkrapError(msg, code=ErrorCode.USAGE)
        return self._policy

    def _expired(self) -> bool:
        return self._deadline is not None and time.monotonic() >= self._deadline

    def _remaining(self) -> float | None:
        if self._deadline is None:
            return None
        return max(0.0, self._deadline - time.monotonic())


_UNREACHABLE_MESSAGE = "robots.txt could not be read ({reason}), so no page was fetched"


def _error_page(url: str, depth: int, code: str, message: str) -> CrawlPage:
    return CrawlPage(url=url, depth=depth, error={"code": code, "message": message})

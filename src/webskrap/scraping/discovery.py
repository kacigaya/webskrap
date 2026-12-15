"""Site discovery for :meth:`WebSkrapSession.map`: robots.txt, sitemaps and page links.

Every read goes through :func:`~webskrap.scraping.site_fetch.read_resource`, so
its requests and redirect hops meet the scope, robots and private-network
checks. One monotonic deadline bounds all of it. The caps here are the
discovery caps; :mod:`webskrap.scraping.sitemap` enforces the per-document ones.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Literal, Protocol

from webskrap.driver.cdp_setup import HopGate
from webskrap.errors import ErrorCode, WebSkrapError
from webskrap.scraping import robots, sitemap
from webskrap.scraping.results import FetchResult, MapEntry, MapResult
from webskrap.scraping.site_fetch import Session, read_resource
from webskrap.scraping.site_policy import HopPolicy, origin_of, path_and_query
from webskrap.scraping.site_urls import Scope, normalize
from webskrap.security.urls import validate_url


class _Fetcher(Session, Protocol):
    async def fetch(
        self,
        url: str,
        *,
        text_only: bool,
        include_links: bool,
        max_links: int,
        _hops: HopGate,
    ) -> FetchResult: ...


MAX_DOCUMENTS = 50
PAGE_LINKS = 2000
_PARSE_CHUNK = 1 << 16
_SITEMAP_FALLBACKS = ("/sitemap.xml", "/sitemap_index.xml")


class _Stop(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _parse(body: bytes) -> sitemap.SitemapParser:
    parser = sitemap.SitemapParser()
    try:
        plain = sitemap.decompress(body, sitemap.MAX_DECOMPRESSED_BYTES)
    except ValueError:
        return parser
    text = plain.decode("utf-8", errors="replace")
    for start in range(0, len(text), _PARSE_CHUNK):
        parser.feed(text[start : start + _PARSE_CHUNK])
        if parser.limited:
            break
    parser.close()
    return parser


class _Discovery:
    def __init__(
        self,
        session: _Fetcher,
        start: str,
        *,
        limit: int,
        include_subdomains: bool,
        deadline: float | None,
    ) -> None:
        self.session = session
        self.start = start
        self.policy = HopPolicy(
            session,
            Scope.from_url(start, include_subdomains=include_subdomains),
            deadline=deadline,
        )
        self.limit = limit
        self.entries: dict[str, MapEntry] = {}
        self.documents = 0

    async def _pace(self, origin: str) -> None:
        wait = self.policy.wait_before(origin)
        if self.policy.passes_deadline(wait):
            raise TimeoutError
        await asyncio.sleep(wait)
        self.policy.mark(origin)

    def _add(
        self, href: str, source: Literal["sitemap", "page"], lastmod: str | None = None
    ) -> None:
        url = normalize(href)
        if url is None or url in self.entries or not self.policy.scope.contains(url):
            return
        self.entries[url] = MapEntry(url=url, source=source, lastmod=lastmod)
        if len(self.entries) >= self.limit:
            raise _Stop("limit")

    async def run(self, *, sitemap_reads: bool, page_links: bool) -> str | None:
        origin = origin_of(self.start)
        try:
            rules = await self.policy.rules(origin)
            if origin in self.policy.unreachable:
                return "robots_unreachable"
            declared = self._declared_sitemaps(rules) if sitemap_reads else []
            if declared:
                await self._read_sitemaps(deque((url, 0) for url in declared), fallback=False)
            reason = await self._page_links() if page_links else None
            if reason is None and sitemap_reads and not declared:
                first = f"{origin}{_SITEMAP_FALLBACKS[0]}"
                await self._read_sitemaps(deque([(first, 0)]), fallback=True)
            return reason
        except _Stop as stop:
            return stop.reason

    def _declared_sitemaps(self, rules: robots.RobotsRules) -> list[str]:
        return [
            url for url in map(normalize, rules.sitemaps) if url and self.policy.scope.contains(url)
        ]

    async def _sitemap_document(self, url: str) -> sitemap.SitemapParser | None:
        """Return the parsed sitemap, or None when no sitemap document was served."""
        self.policy.check_deadline()
        await self._pace(origin_of(url))
        try:
            resource = await read_resource(
                self.session,
                url,
                max_bytes=sitemap.MAX_READ_BYTES,
                check=lambda target: self.policy.refusal(target, start_page=False),
                timeout_s=self.policy.budget(self.session.config.navigation_timeout_ms / 1000),
            )
        except TimeoutError:
            return None
        if resource.error is not None or resource.status is None:
            return None
        if not 200 <= resource.status < 300 or "html" in resource.content_type:
            return None
        return await asyncio.to_thread(_parse, resource.body)

    async def _read_sitemaps(self, queue: deque[tuple[str, int]], *, fallback: bool) -> None:
        origin = origin_of(self.start)
        first = f"{origin}{_SITEMAP_FALLBACKS[0]}"
        known = {url for url, _ in queue}
        while queue:
            self.policy.check_deadline()
            url, depth = queue.popleft()
            if self.documents >= MAX_DOCUMENTS:
                raise _Stop("documents")
            self.documents += 1
            parsed = await self._sitemap_document(url)
            if parsed is None:
                if fallback and url == first:
                    queue.appendleft((f"{origin}{_SITEMAP_FALLBACKS[1]}", 0))
                continue
            for loc, lastmod in parsed.urls:
                self._add(loc, "sitemap", lastmod)
            if depth >= sitemap.MAX_INDEX_DEPTH:
                continue
            for child in parsed.sitemaps:
                child_url = normalize(child)
                if (
                    child_url is None
                    or child_url in known
                    or not self.policy.scope.contains(child_url)
                ):
                    continue
                if len(queue) >= sitemap.MAX_PENDING_URLS:
                    raise _Stop("pending")
                known.add(child_url)
                queue.append((child_url, depth + 1))

    async def _page_links(self) -> str | None:
        origin = origin_of(self.start)
        if not (await self.policy.rules(origin)).allows(path_and_query(self.start)):
            return None
        gate = HopGate(lambda target: self.policy.refusal(target, start_page=True))
        self.policy.check_deadline()
        await self._pace(origin)
        try:
            page = await self.session.fetch(
                self.start,
                text_only=True,
                include_links=True,
                max_links=PAGE_LINKS,
                _hops=gate,
            )
        except WebSkrapError:
            if gate.refusal == "off_scope":
                return "start_off_scope"
            if gate.refusal == "robots":
                return "start_robots"
            raise
        for link in page.links:
            self._add(link.href, "page")
        return None


async def discover(
    session: _Fetcher,
    url: str,
    *,
    limit: int,
    include_subdomains: bool,
    sitemap: bool,
    page_links: bool,
    max_seconds: float | None,
) -> MapResult:
    """Run map discovery for ``url`` on ``session``; see :meth:`WebSkrapSession.map`."""
    if limit < 1:
        msg = "limit must be at least 1"
        raise WebSkrapError(msg, code=ErrorCode.USAGE)
    start = normalize(validate_url(url))
    if start is None:
        msg = f"map needs an http or https URL: {url!r}"
        raise WebSkrapError(msg, code=ErrorCode.USAGE)
    deadline = None if max_seconds is None else time.monotonic() + max_seconds
    state = _Discovery(
        session,
        start,
        limit=limit,
        include_subdomains=include_subdomains,
        deadline=deadline,
    )
    reason: str | None = None
    try:
        async with asyncio.timeout_at(deadline):
            reason = await state.run(sitemap_reads=sitemap, page_links=page_links)
    except TimeoutError:
        reason = "deadline"
    entries = list(state.entries.values())
    return MapResult(
        url=url,
        entries=entries,
        total=len(entries),
        truncated=reason is not None,
        stop_reason=reason,
    )

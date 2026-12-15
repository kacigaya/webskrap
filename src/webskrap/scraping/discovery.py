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
from urllib.parse import urlsplit

from webskrap.driver.cdp_setup import HopGate
from webskrap.errors import ErrorCode, WebSkrapError
from webskrap.scraping import robots, sitemap
from webskrap.scraping.results import FetchResult, MapEntry, MapResult
from webskrap.scraping.site_fetch import Resource, Session, read_resource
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


MAX_ORIGINS = 32
MAX_DOCUMENTS = 50
PAGE_LINKS = 2000
ROBOTS_TIMEOUT_S = 10.0
_PARSE_CHUNK = 1 << 16
_SITEMAP_FALLBACKS = ("/sitemap.xml", "/sitemap_index.xml")
_UNREACHABLE_STATUSES = frozenset({401, 403, 429, 503})
_CHALLENGE_HEADERS = {"cf-mitigated": ("challenge",), "x-amzn-waf-action": ("challenge", "captcha")}


class _Stop(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _path_and_query(url: str) -> str:
    parts = urlsplit(url)
    return parts.path + (f"?{parts.query}" if parts.query else "")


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


def _robots_rules(resource: Resource) -> robots.RobotsRules:
    """Return the rules a robots.txt read allows, per the RFC 9309 status rules."""
    status = resource.status
    challenged = any(
        resource.headers.get(name) in values for name, values in _CHALLENGE_HEADERS.items()
    )
    if resource.error is not None or status is None or challenged:
        return robots.RobotsRules.disallow_all()
    if status in _UNREACHABLE_STATUSES:
        return robots.RobotsRules.disallow_all()
    if 400 <= status < 500:
        return robots.RobotsRules.allow_all()
    if 200 <= status < 300:
        if "html" in resource.content_type.lower():
            return robots.RobotsRules.allow_all()
        return robots.RobotsRules.parse(resource.body.decode("utf-8", errors="replace"))
    return robots.RobotsRules.disallow_all()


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
        self.scope = Scope.from_url(start, include_subdomains=include_subdomains)
        self.limit = limit
        self.deadline = deadline
        self.origins: dict[str, robots.RobotsRules] = {}
        self.last_request: dict[str, float] = {}
        self.entries: dict[str, MapEntry] = {}

    def _budget(self, cap: float) -> float:
        if self.deadline is None:
            return cap
        return min(cap, max(0.0, self.deadline - time.monotonic()))

    def _check_deadline(self) -> None:
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise TimeoutError

    async def _pace(self, origin: str) -> None:
        rules = self.origins.get(origin)
        last = self.last_request.get(origin)
        if rules is None or rules.crawl_delay is None or last is None:
            return
        wait = last + rules.crawl_delay - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)

    def _add(
        self, href: str, source: Literal["sitemap", "page"], lastmod: str | None = None
    ) -> None:
        url = normalize(href)
        if url is None or url in self.entries or not self.scope.contains(url):
            return
        self.entries[url] = MapEntry(url=url, source=source, lastmod=lastmod)
        if len(self.entries) >= self.limit:
            raise _Stop("limit")

    async def run(self, *, sitemap_reads: bool, page_links: bool) -> str | None:
        try:
            if sitemap_reads:
                await self._sitemaps()
            if page_links:
                return await self._page_links()
        except _Stop as stop:
            return stop.reason
        return None

    async def _scope_refusal(self, url: str) -> str | None:
        normalized = normalize(url)
        return None if normalized is not None and self.scope.contains(normalized) else "off_scope"

    async def _hop_refusal(self, url: str, *, start_page: bool) -> str | None:
        normalized = normalize(url)
        if normalized is None:
            return "off_scope"
        if not self.scope.contains(normalized):
            moved = self.scope.follow_redirect(normalized) if start_page else None
            if moved is None:
                return "off_scope"
            self.scope = moved
        rules = await self._rules(_origin(normalized))
        return None if rules.allows(_path_and_query(normalized)) else "robots"

    async def _rules(self, origin: str) -> robots.RobotsRules:
        known = self.origins.get(origin)
        if known is not None:
            return known
        if len(self.origins) >= MAX_ORIGINS:
            return robots.RobotsRules.disallow_all()
        self._check_deadline()
        try:
            resource = await read_resource(
                self.session,
                f"{origin}/robots.txt",
                max_bytes=robots.MAX_TEXT_BYTES,
                check=self._scope_refusal,
                timeout_s=self._budget(ROBOTS_TIMEOUT_S),
            )
        except TimeoutError:
            rules = robots.RobotsRules.disallow_all()
        else:
            rules = _robots_rules(resource)
        self.origins[origin] = rules
        self.last_request[origin] = time.monotonic()
        return rules

    async def _sitemap_document(self, url: str) -> sitemap.SitemapParser | None:
        """Return the parsed sitemap, or None when no sitemap document was served."""
        self._check_deadline()
        await self._pace(_origin(url))
        try:
            resource = await read_resource(
                self.session,
                url,
                max_bytes=sitemap.MAX_READ_BYTES,
                check=lambda target: self._hop_refusal(target, start_page=False),
                timeout_s=self._budget(self.session.config.navigation_timeout_ms / 1000),
            )
        except TimeoutError:
            return None
        self.last_request[_origin(url)] = time.monotonic()
        if resource.error is not None or resource.status is None:
            return None
        if not 200 <= resource.status < 300 or "html" in resource.content_type:
            return None
        return await asyncio.to_thread(_parse, resource.body)

    async def _sitemaps(self) -> None:
        origin = _origin(self.start)
        rules = await self._rules(origin)
        seeds = [url for url in map(normalize, rules.sitemaps) if url and self.scope.contains(url)]
        fallback = not seeds
        first = f"{origin}{_SITEMAP_FALLBACKS[0]}"
        queue: deque[tuple[str, int]] = deque([(url, 0) for url in seeds] or [(first, 0)])
        known = {url for url, _ in queue}
        documents = 0
        while queue:
            self._check_deadline()
            url, depth = queue.popleft()
            if documents >= MAX_DOCUMENTS:
                raise _Stop("documents")
            documents += 1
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
                if child_url is None or child_url in known or not self.scope.contains(child_url):
                    continue
                if len(queue) >= sitemap.MAX_PENDING_URLS:
                    raise _Stop("pending")
                known.add(child_url)
                queue.append((child_url, depth + 1))

    async def _page_links(self) -> str | None:
        origin = _origin(self.start)
        if not (await self._rules(origin)).allows(_path_and_query(self.start)):
            return None
        gate = HopGate(lambda target: self._hop_refusal(target, start_page=True))
        self._check_deadline()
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
            self.last_request[origin] = time.monotonic()
            if gate.refusal == "off_scope":
                return "start_off_scope"
            if gate.refusal == "robots":
                return "start_robots"
            raise
        self.last_request[origin] = time.monotonic()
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

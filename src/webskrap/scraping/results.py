"""Fetch and search results and bounded text output."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, PrivateAttr, field_validator

from webskrap.config.search import SearchEngine
from webskrap.driver.text_search import text_window
from webskrap.scraping.markdown import tree_to_markdown
from webskrap.scraping.markup import Element, parse_html

#: Response headers kept in the shaped CLI/MCP fetch payload. Everything else
#: -- notably ``set-cookie``, ``cookie``, ``authorization`` and ``proxy-*`` --
#: is dropped so a model-facing payload does not carry session secrets.
SHAPED_RESPONSE_HEADERS: frozenset[str] = frozenset(
    {
        "content-type",
        "content-length",
        "content-encoding",
        "last-modified",
        "etag",
        "cache-control",
        "expires",
        "location",
        "server",
        "x-request-id",
    }
)


class Link(BaseModel):
    """One outbound anchor: its resolved absolute URL and its visible label."""

    href: str
    text: str


class FetchResult(BaseModel):
    """What one fetch produced.

    ``text`` is page HTML unless the fetch asked for ``text_only``. ``ok`` is
    an HTTP-status judgement (2xx/3xx), not a promise that the page is what you
    wanted. ``cookies`` are the whole context's, not just this page's.
    :meth:`css` and :meth:`css_first` query ``text`` as HTML, and
    :meth:`markdown` converts it.
    """

    url: str
    final_url: str
    status: int | None
    ok: bool
    headers: dict[str, str]
    text: str
    text_only: bool = False
    title: str
    cookies: list[dict[str, Any]]
    timings: dict[str, float]
    screenshot_path: Path | None = None
    # Strategy that dismissed a cookie consent notice ("cmp" or "text"), or
    # None when nothing was declined.
    cookie_notice_declined: str | None = None
    # Outbound links, collected only when the fetch asked for them. Empty and
    # zero otherwise, so an empty list does not distinguish "no links" from
    # "not requested" -- ``links_total`` is the count before the cap applied.
    links: list[Link] = Field(default_factory=list)
    links_total: int = 0
    _document: tuple[str, Element] | None = PrivateAttr(default=None)
    _markdown: tuple[tuple[str, str, bool], str] | None = PrivateAttr(default=None)

    def css(self, selector: str) -> list[Element]:
        """Return elements of ``text`` that match ``selector``, in document order.

        ``text`` is parsed once with :func:`~webskrap.scraping.markup.parse_html`, and
        the tree is reused until ``text`` changes, also by :meth:`markdown`, so
        treat the returned elements as read-only. Text from a ``text_only``
        fetch is not HTML, so query a fetch without it. See
        :mod:`webskrap.scraping.markup` for the supported selectors.

        Raises:
            ValueError: If ``selector`` is empty or uses unsupported syntax.
        """
        return self._root().css(selector)

    def css_first(self, selector: str) -> Element | None:
        """Return the first element of ``text`` that matches ``selector``, or ``None``.

        Raises:
            ValueError: If ``selector`` is empty or uses unsupported syntax.
        """
        return self._root().css_first(selector)

    def markdown(self, main_content: bool = True) -> str:
        """Convert ``text`` to Markdown, resolving relative URLs against ``final_url``.

        See :func:`~webskrap.scraping.markdown.html_to_markdown` for the rules.
        The result is cached per ``text``, ``final_url`` and ``main_content``.

        Raises:
            ValueError: If the fetch asked for ``text_only``, so ``text`` is not HTML.
        """
        if self.text_only:
            raise ValueError("markdown needs HTML; fetch without text_only")
        key = (self.text, self.final_url, main_content)
        if self._markdown is None or self._markdown[0] != key:
            parsed = self._document
            document = parsed[1] if parsed and parsed[0] is self.text else parse_html(self.text)
            self._markdown = (
                key,
                tree_to_markdown(document, len(self.text), self.final_url, main_content),
            )
        return self._markdown[1]

    def _root(self) -> Element:
        if self._document is None or self._document[0] is not self.text:
            self._document = (self.text, parse_html(self.text))
        return self._document[1]


class SearchHit(BaseModel):
    """One organic result: where it points, what it is called, and its blurb.

    ``url`` is the destination itself, with the engine's click-tracking
    redirect already unwrapped. Google throttles that, so some Google hits
    keep a ``google.com/goto`` link. ``snippet`` is empty when the engine
    showed none.
    """

    title: str
    url: str
    snippet: str = ""


class SearchResult(BaseModel):
    """What one search produced.

    ``url`` is the results page that was loaded; ``ok`` and ``status`` judge
    that page's HTTP response, not whether anything was found. ``hits`` is
    capped by the caller's ``max_results`` and ``hits_total`` counts what the
    page held before the cap, so a short list is distinguishable from a short
    page.
    """

    query: str
    engine: SearchEngine
    url: str
    final_url: str
    status: int | None
    ok: bool
    hits: list[SearchHit] = Field(default_factory=list)
    hits_total: int = 0
    timings: dict[str, float] = Field(default_factory=dict)
    # Strategy that dismissed a cookie consent notice on the results page, or
    # None when nothing was declined.
    cookie_notice_declined: str | None = None


def shape_fetch_result(result: FetchResult, max_chars: int, offset: int = 0) -> dict[str, Any]:
    """Flatten a result into the JSON payload the CLI and MCP tools return.

    Text is windowed to ``max_chars`` characters from ``offset``.
    ``text_length``, ``text_offset`` and ``text_truncated`` report what was cut,
    and ``next_text_offset`` is what to pass back for the rest, so a clipped
    page can be read through rather than fetched again. ``links`` is empty
    unless the fetch collected them. Cookies are left out, and headers are
    filtered to :data:`SHAPED_RESPONSE_HEADERS` so session secrets such as
    ``set-cookie`` never reach a model-facing payload.
    """
    window = text_window(result.text or "", max_chars, offset)
    shaped_headers = {
        name: value
        for name, value in result.headers.items()
        if name.lower() in SHAPED_RESPONSE_HEADERS
    }
    return {
        "url": result.url,
        "final_url": result.final_url,
        "status": result.status,
        "ok": result.ok,
        "title": result.title,
        "headers": shaped_headers,
        "text": window.text,
        "text_length": window.length,
        "text_offset": window.offset,
        "text_truncated": window.truncated,
        "next_text_offset": window.next_offset,
        "links": [link.model_dump() for link in result.links],
        "links_total": result.links_total,
        "links_truncated": result.links_total > len(result.links),
        "elapsed_ms": round(result.timings.get("elapsed_ms", 0.0), 1),
        "cookie_notice_declined": result.cookie_notice_declined,
    }


def shape_search_result(result: SearchResult) -> dict[str, Any]:
    """Flatten a search into the JSON payload the CLI and MCP tools return.

    Hits are already capped by the search itself; ``hits_truncated`` says
    whether the cap hid any, so a caller knows a larger ``max_results`` would
    return more without loading the page again to find out.
    """
    return {
        "query": result.query,
        "engine": result.engine.value,
        "url": result.url,
        "final_url": result.final_url,
        "status": result.status,
        "ok": result.ok,
        "hits": [hit.model_dump() for hit in result.hits],
        "hits_total": result.hits_total,
        "hits_truncated": result.hits_total > len(result.hits),
        "elapsed_ms": round(result.timings.get("elapsed_ms", 0.0), 1),
        "cookie_notice_declined": result.cookie_notice_declined,
    }


class MapEntry(BaseModel):
    """One URL that :meth:`WebSkrapSession.map` found, and where it came from."""

    url: str
    source: Literal["sitemap", "page"]
    lastmod: str | None = None


class MapResult(BaseModel):
    """The URLs of a site, in discovery order.

    ``truncated`` is True when discovery stopped at a cap or the deadline;
    ``stop_reason`` names it (``limit``, ``deadline``, ``documents``,
    ``pending``, ``start_off_scope``, ``start_robots`` or ``robots_unreachable``),
    or is None.
    """

    url: str
    entries: list[MapEntry] = Field(default_factory=list)
    total: int
    truncated: bool
    stop_reason: str | None = None


MAX_CRAWL_TITLE_CHARS = 1024
MAX_CRAWL_ERROR_CHARS = 512


class CrawlPage(BaseModel):
    """One page that :meth:`WebSkrapSession.crawl` read, or why it could not.

    ``error`` holds ``code`` and ``message`` when the page failed; the title and
    content are then empty. ``final_url`` is the normalized URL the browser
    settled on, after redirects. ``title`` and the error message are cut to
    their caps on creation.
    """

    url: str
    final_url: str | None = None
    depth: int
    status: int | None = None
    title: str = ""
    content: str = ""
    truncated: bool = False
    error: dict[str, str] | None = None

    @field_validator("title")
    @classmethod
    def _cap_title(cls, value: str) -> str:
        return value[:MAX_CRAWL_TITLE_CHARS]

    @field_validator("error")
    @classmethod
    def _cap_error(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is None:
            return None
        return {**value, "message": value.get("message", "")[:MAX_CRAWL_ERROR_CHARS]}


class CrawlResult(BaseModel):
    """The pages of a crawl, in the order they were read, and why it stopped.

    ``stop_reason`` is one of ``max_pages``, ``frontier_empty``, ``deadline``,
    ``blocked_streak``, ``start_off_scope`` or ``output_cap``.
    """

    pages: list[CrawlPage] = Field(default_factory=list)
    stop_reason: str


def json_size(value: Any) -> int:
    """Return the UTF-8 bytes an MCP tool result of ``value`` takes.

    The SDK sends the structured JSON and an indented text copy of it, so both
    count against the budget.
    """
    compact = json.dumps(value, ensure_ascii=False)
    indented = json.dumps(value, ensure_ascii=False, indent=2)
    return len(compact.encode("utf-8")) + len(indented.encode("utf-8"))


def shape_map_result(
    result: MapResult, *, contains: str | None, offset: int, limit: int, budget: int
) -> dict[str, Any]:
    """Filter, window and fit a map into the JSON payload the MCP ``map`` tool returns.

    ``contains`` keeps the URLs with that substring, then ``offset`` and ``limit``
    pick the page. The page is the longest run of entries whose payload fits
    ``budget`` bytes. ``next_offset`` continues after the last entry returned, or
    is None when no matching entry follows it.
    """
    matches = [entry for entry in result.entries if contains is None or contains in entry.url]
    window = matches[offset : offset + limit]

    def payload(count: int) -> dict[str, Any]:
        after = offset + count
        next_offset = after if after < len(matches) else None
        capped = count < len(window)
        return {
            "url": result.url,
            "entries": [entry.model_dump() for entry in window[:count]],
            "total": len(matches),
            "offset": offset,
            "next_offset": next_offset,
            "truncated": result.truncated or next_offset is not None,
            "stop_reason": "output_cap" if capped else result.stop_reason,
        }

    low, high = 0, len(window)
    while low < high:
        middle = (low + high + 1) // 2
        if json_size(payload(middle)) <= budget:
            low = middle
        else:
            high = middle - 1
    return payload(low)


def shape_crawl_page(page: CrawlPage, max_chars: int) -> dict[str, Any]:
    """Return a crawled page as its JSON object, with content cut to ``max_chars``."""
    content = page.content[:max_chars]
    return page.model_dump() | {
        "content": content,
        "truncated": page.truncated or len(content) < len(page.content),
    }

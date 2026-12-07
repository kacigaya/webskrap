"""Web search through the stealth browser: build a results URL, parse the page.

WebSkrap does not call a search API. A search loads an engine's HTML results
page in the same session a fetch uses, so proxies, consent dismissal and
persistent profiles apply unchanged, and parses the markup here in Python.
Parsing on this side rather than in page JavaScript keeps the extractors
testable against saved fixtures, and a markup change is a one-function fix in
the engine's entry of :data:`_ENGINES`.

Engines
- DuckDuckGo HTML (``ddg``): the no-JavaScript endpoint. Result links go
  through ``duckduckgo.com/l/?uddg=<url>``; the destination is unwrapped.
- Bing (``bing``): links go through ``bing.com/ck/a?u=a1<base64url>``; the
  destination is decoded. The cookie notice is declined like any other page.
- Google is deliberately absent. From a fresh headless session it answers
  with a consent wall or a CAPTCHA, and its markup changes too often to keep
  an extractor honest.

Both engines serve a challenge page from an address they distrust. That is
reported as :attr:`~webskrap.errors.ErrorCode.BLOCKED` rather than as zero
hits, so a caller does not mistake a bot check for an unanswerable query.
"""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from urllib.parse import parse_qs, quote_plus, urlsplit

from webskrap.config.search import SearchEngine
from webskrap.errors import ErrorCode, WebSkrapError
from webskrap.scraping.markup import Element, parse_html
from webskrap.scraping.results import SearchHit

__all__ = ["parse_results", "search_url"]

_WHITESPACE = re.compile(r"\s+")


def _text(element: Element) -> str:
    """Return ``element``'s text, children joined by spaces, whitespace collapsed."""
    return _clean(" ".join(c if isinstance(c, str) else _text(c) for c in element.children))


def _clean(text: str) -> str:
    return _WHITESPACE.sub(" ", text).strip()


def _ddg_unwrap(href: str) -> str:
    """Return the destination behind a ``duckduckgo.com/l/?uddg=`` redirect.

    Hrefs on the HTML endpoint are scheme-relative (``//duckduckgo.com/...``).
    Anything that is not the redirect endpoint comes back as given.
    """
    if href.startswith("//"):
        href = "https:" + href
    try:
        parts = urlsplit(href)
    except ValueError:
        return href
    if parts.netloc.endswith("duckduckgo.com") and parts.path.startswith("/l/"):
        return parse_qs(parts.query).get("uddg", [""])[0]
    return href


def _ddg_blocked(root: Element) -> bool:
    return root.css_first("form#challenge-form") is not None


def _ddg_hits(root: Element) -> Iterator[SearchHit]:
    for result in root.css("div.result"):
        if "result--ad" in result.attrs.get("class", "").split():
            continue
        anchor = result.css_first("a.result__a")
        if anchor is None:
            continue
        snippet = result.css_first(".result__snippet")
        yield SearchHit(
            title=_text(anchor),
            url=_ddg_unwrap(anchor.attrs.get("href", "")),
            snippet=_text(snippet) if snippet else "",
        )


def _bing_unwrap(href: str) -> str:
    """Return the destination behind a ``bing.com/ck/a?u=a1<base64url>`` redirect.

    The ``u`` parameter is a two-character version prefix followed by the
    URL-safe base64 of the destination, without padding. Anything that does
    not decode comes back as given rather than failing the whole page.
    """
    try:
        parts = urlsplit(href)
    except ValueError:
        return href
    if not (parts.netloc.endswith("bing.com") and parts.path == "/ck/a"):
        return href
    encoded = parse_qs(parts.query).get("u", [""])[0]
    if not encoded.startswith("a1"):
        return href
    payload = encoded[2:]
    try:
        return base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return href


def _bing_blocked(root: Element) -> bool:
    # A results page always carries the list, even when it holds only a
    # "no results" item; a challenge page does not.
    return root.css_first("ol#b_results") is None


def _bing_hits(root: Element) -> Iterator[SearchHit]:
    for item in root.css("li.b_algo"):
        heading = item.css_first("h2")
        anchor = heading.css_first("a") if heading else None
        if anchor is None:
            continue
        caption = item.css_first("p")
        yield SearchHit(
            title=_text(anchor),
            url=_bing_unwrap(anchor.attrs.get("href", "")),
            snippet=_text(caption) if caption else "",
        )


@dataclass(frozen=True, slots=True)
class _EngineSpec:
    """Everything engine-specific: where to ask, how to read the answer."""

    endpoint: str
    hits: Callable[[Element], Iterator[SearchHit]]
    blocked: Callable[[Element], bool]


_ENGINES: dict[SearchEngine, _EngineSpec] = {
    SearchEngine.DDG: _EngineSpec(
        endpoint="https://html.duckduckgo.com/html/",
        hits=_ddg_hits,
        blocked=_ddg_blocked,
    ),
    SearchEngine.BING: _EngineSpec(
        endpoint="https://www.bing.com/search",
        hits=_bing_hits,
        blocked=_bing_blocked,
    ),
}


def search_url(engine: SearchEngine, query: str) -> str:
    """Return the results page URL for ``query`` on ``engine``.

    Raises:
        WebSkrapError: With code ``usage`` if the query is blank.
    """
    cleaned = _clean(query)
    if not cleaned:
        raise WebSkrapError("query must not be empty", code=ErrorCode.USAGE)
    return f"{_ENGINES[engine].endpoint}?q={quote_plus(cleaned)}"


def parse_results(engine: SearchEngine, html: str) -> list[SearchHit]:
    """Extract the organic hits from a results page.

    Ads are skipped, whitespace is collapsed, redirect wrappers are unwrapped,
    and a destination seen twice is kept once, in first-seen order. Only
    ``http`` and ``https`` destinations are returned.

    Raises:
        WebSkrapError: With code ``blocked`` if the page is a bot challenge
            rather than a results page.
    """
    spec = _ENGINES[engine]
    root = parse_html(html)
    if spec.blocked(root):
        raise WebSkrapError(
            f"{engine.value} answered with a bot challenge instead of results",
            code=ErrorCode.BLOCKED,
        )
    seen: set[str] = set()
    hits: list[SearchHit] = []
    for hit in spec.hits(root):
        try:
            scheme = urlsplit(hit.url).scheme
        except ValueError:
            continue
        if scheme not in ("http", "https") or hit.url in seen:
            continue
        seen.add(hit.url)
        hits.append(hit)
    return hits

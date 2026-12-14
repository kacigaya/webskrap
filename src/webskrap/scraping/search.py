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
- Google (``google``): results are read from ``#rso``, one per link that
  holds an ``<h3>``. Links go through ``/goto?url=<token>``, and the token
  is opaque, so :func:`resolve_redirects` asks Google where each one leads.
  A headless session usually gets Google's reCAPTCHA instead of results.

Every engine serves a challenge page from an address it distrusts. That is
reported as :attr:`~webskrap.errors.ErrorCode.BLOCKED` rather than as zero
hits, so a caller does not mistake a bot check for an unanswerable query.
"""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, quote_plus, urljoin, urlsplit

from webskrap.config.search import SearchEngine
from webskrap.driver.cdp import CDPPage
from webskrap.errors import ErrorCode, WebSkrapError
from webskrap.scraping.markup import Element, parse_html
from webskrap.scraping.results import SearchHit

__all__ = ["parse_results", "resolve_redirects", "search_url"]

#: How long :func:`resolve_redirects` may wait out Google's throttle.
REDIRECT_BUDGET_S = 8.0
#: How long the redirect events may trail the script that caused them.
REDIRECT_EVENT_WAIT_S = 2.0
_GOOGLE = "https://www.google.com/"
_GOOGLE_REDIRECT = _GOOGLE + "goto?"
# Return, for each link, the same-origin URL that answered with a redirect, or
# null. Google answers some links with a wait page that names the next link
# and the delay before it may be asked; asking early gets HTTP 400.
_RESOLVE_SCRIPT = r"""async ({urls, budget}) => {
  const deadline = Date.now() + budget;
  const unescape = (text) =>
    text.replace(/\\x([0-9a-f]{2})/gi, (_, hex) => String.fromCharCode(parseInt(hex, 16)));
  const follow = async (url) => {
    for (let hop = 0; hop < 4; hop++) {
      const response = await fetch(url, {redirect: 'manual'});
      if (response.type === 'opaqueredirect') return url;
      if (response.status !== 200) return null;
      const page = await response.text();
      const next = /redirectUrl='([^']+)'/.exec(page);
      const delay = /delayMillis=(\d+)/.exec(page);
      if (!next || !delay || Date.now() + Number(delay[1]) > deadline) return null;
      const target = new URL(unescape(next[1]), location.href);
      if (target.origin !== location.origin) return null;
      await new Promise((done) => setTimeout(done, Number(delay[1])));
      url = target.href;
    }
    return null;
  };
  return Promise.all(urls.map((url) => follow(url).catch(() => null)));
}"""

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


def _google_unwrap(href: str) -> str:
    """Return the absolute link behind a Google result ``href``.

    The older ``/url?q=<url>`` form is unwrapped. A ``/goto?url=<token>``
    link stays a Google link, because only Google can read the token.
    """
    try:
        url = urljoin(_GOOGLE, href)
        parts = urlsplit(url)
    except ValueError:
        return href
    if parts.netloc == "www.google.com" and parts.path == "/url":
        query = parse_qs(parts.query)
        for key in ("q", "url"):
            target = query.get(key, [""])[0]
            if target.startswith(("http://", "https://")):
                return target
    return url


def _google_blocked(root: Element) -> bool:
    # Results, "no results" and the consent overlay all render inside #search.
    return root.css_first("#search") is None


def _google_hits(root: Element) -> Iterator[SearchHit]:
    results = root.css_first("#rso")
    if results is None:
        return
    for anchor in results.css("a"):
        heading = anchor.css_first("h3")
        if heading is None:
            continue
        # Class names are generated, so climb to the widest block that holds
        # this heading and no other, and take the snippet there.
        block = anchor
        while (
            block.parent is not None
            and block.parent is not results
            and len(block.parent.css("a h3")) == 1
        ):
            block = block.parent
        snippet = block.css_first(".VwiC3b, [data-sncf]")
        yield SearchHit(
            title=_text(heading),
            url=_google_unwrap(anchor.attrs.get("href", "")),
            snippet=_text(snippet) if snippet else "",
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
    SearchEngine.GOOGLE: _EngineSpec(
        endpoint=_GOOGLE + "search",
        hits=_google_hits,
        blocked=_google_blocked,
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


def _web_url(url: str) -> bool:
    try:
        return urlsplit(url).scheme in ("http", "https")
    except ValueError:
        return False


async def resolve_redirects(page: CDPPage, hits: list[SearchHit]) -> list[SearchHit]:
    """Replace Google's ``/goto`` links in ``hits`` with their destinations.

    The results page requests each link with ``redirect: 'manual'``, so the
    session's own proxy and cookies apply and the browser stops at Google's
    redirect without loading the destination. Chromium reports the
    redirect target in ``Network.requestWillBeSent``.

    After two or three links Google throttles: it answers with a wait page
    whose delay doubles for each further link. Those delays are waited out
    while they fit in :data:`REDIRECT_BUDGET_S`. A link that does not resolve
    in time stays a Google link. A destination seen twice is kept once.
    """
    wrapped = list(dict.fromkeys(hit.url for hit in hits if hit.url.startswith(_GOOGLE_REDIRECT)))
    if not wrapped:
        return hits
    finals: list[Any] = []
    expected: set[str] = set()
    redirects: dict[str, str] = {}

    def redirected(_method: str, params: dict[str, Any]) -> bool:
        source = params.get("redirectResponse", {}).get("url")
        target = params.get("request", {}).get("url", "")
        if source in expected and _web_url(target):
            redirects[source] = target
        return expected <= redirects.keys()

    events = page.record("Network.requestWillBeSent")
    try:
        with suppress(WebSkrapError):
            finals = await page.evaluate(
                _RESOLVE_SCRIPT, {"urls": wrapped, "budget": REDIRECT_BUDGET_S * 1000}
            )
            expected.update(final for final in finals if isinstance(final, str))
            if expected:
                await events.wait(
                    redirected, timeout_s=REDIRECT_EVENT_WAIT_S, what="Google redirects"
                )
    finally:
        events.stop()
    targets = {
        url: redirects[final]
        for url, final in zip(wrapped, finals, strict=False)
        if final in redirects
    }
    seen: set[str] = set()
    resolved: list[SearchHit] = []
    for hit in hits:
        url = targets.get(hit.url, hit.url)
        if url not in seen:
            seen.add(url)
            resolved.append(hit.model_copy(update={"url": url}))
    return resolved

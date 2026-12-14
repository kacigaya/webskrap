"""Search URL building and results-page parsing against saved fixtures.

The fixtures under ``tests/fixtures/search`` are trimmed copies of what each
engine served, kept so a parser change is checked without a network. When an
engine changes its markup, refresh the fixture and fix the one extractor.
"""

from __future__ import annotations

import base64
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import pytest

from webskrap import SessionConfig, WebSkrapClient
from webskrap.config.search import SearchEngine
from webskrap.driver.cdp import EventRecorder
from webskrap.errors import ErrorCode, WebSkrapError
from webskrap.scraping import search as search_module
from webskrap.scraping.results import SearchHit
from webskrap.scraping.search import (
    _bing_unwrap,
    _ddg_unwrap,
    _google_unwrap,
    parse_results,
    resolve_redirects,
    search_url,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "search"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("engine", "expected"),
    [
        pytest.param(
            SearchEngine.DDG,
            "https://html.duckduckgo.com/html/?q=example+domain",
            id="ddg",
        ),
        pytest.param(
            SearchEngine.BING,
            "https://www.bing.com/search?q=example+domain",
            id="bing",
        ),
        pytest.param(
            SearchEngine.GOOGLE,
            "https://www.google.com/search?q=example+domain",
            id="google",
        ),
    ],
)
def test_search_url_encodes_the_query(engine: SearchEngine, expected: str) -> None:
    assert search_url(engine, "example domain") == expected


def test_search_url_collapses_whitespace_and_escapes_reserved_characters() -> None:
    assert search_url(SearchEngine.DDG, "  a&b   c=d\n") == (
        "https://html.duckduckgo.com/html/?q=a%26b+c%3Dd"
    )


@pytest.mark.parametrize("query", ["", "   ", "\n\t"])
def test_search_url_rejects_a_blank_query(query: str) -> None:
    with pytest.raises(WebSkrapError) as excinfo:
        search_url(SearchEngine.DDG, query)

    assert excinfo.value.code is ErrorCode.USAGE


def test_ddg_hits_are_unwrapped_deduplicated_and_ad_free() -> None:
    hits = parse_results(SearchEngine.DDG, _fixture("ddg.html"))

    assert hits == [
        SearchHit(
            title="Example Domain",
            url="https://example.com/",
            snippet="This domain is for use in illustrative examples in documents.",
        ),
        SearchHit(
            title="Example Domains - IANA",
            url="https://www.iana.org/help/example-domains",
            snippet=(
                "As described in RFC 2606 & RFC 6761, a number of domains such as "
                "example.com are maintained for documentation purposes."
            ),
        ),
        SearchHit(
            title="Example.com - Wikipedia",
            url="https://en.wikipedia.org/wiki/Example.com",
            snippet="Example.com is a second-level domain reserved by IANA.",
        ),
        SearchHit(title="Example Org", url="https://example.org/", snippet=""),
    ]


def test_ddg_no_results_page_is_empty_not_blocked() -> None:
    assert parse_results(SearchEngine.DDG, _fixture("ddg_no_results.html")) == []


def test_ddg_challenge_page_is_reported_as_blocked() -> None:
    with pytest.raises(WebSkrapError) as excinfo:
        parse_results(SearchEngine.DDG, _fixture("ddg_challenge.html"))

    assert excinfo.value.code is ErrorCode.BLOCKED
    assert "ddg" in str(excinfo.value)


@pytest.mark.parametrize(
    ("href", "expected"),
    [
        pytest.param(
            "//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa%3Fb%3D1%26c%3D2&rut=abc",
            "https://example.com/a?b=1&c=2",
            id="scheme-relative-redirect",
        ),
        pytest.param(
            "https://duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2F",
            "https://example.com/",
            id="absolute-redirect",
        ),
        pytest.param(
            "https://example.com/direct",
            "https://example.com/direct",
            id="direct-link",
        ),
        pytest.param(
            "//duckduckgo.com/l/?rut=abc",
            "",
            id="redirect-without-destination",
        ),
        pytest.param(
            "https://duckduckgo.com/?q=not+a+redirect",
            "https://duckduckgo.com/?q=not+a+redirect",
            id="other-duckduckgo-page",
        ),
    ],
)
def test_ddg_unwrap(href: str, expected: str) -> None:
    assert _ddg_unwrap(href) == expected


def test_bing_hits_are_decoded_deduplicated_and_ad_free() -> None:
    hits = parse_results(SearchEngine.BING, _fixture("bing.html"))

    assert hits == [
        SearchHit(
            title="Example Domain",
            url="https://example.com/",
            snippet=(
                "Jul 20, 2018 · This domain is for use in illustrative examples in documents. "
                "You may use this domain in literature without prior coordination or asking "
                "for …"
            ),
        ),
        SearchHit(
            title="Example Domains - IANA",
            url="https://www.iana.org/help/example-domains",
            snippet=(
                "As described in RFC 2606 & RFC 6761, a number of domains such as "
                "example.com are maintained for documentation purposes."
            ),
        ),
        SearchHit(
            title="Example.com - Wikipedia",
            url="https://en.wikipedia.org/wiki/Example.com",
            snippet="",
        ),
    ]


def test_bing_no_results_page_is_empty_not_blocked() -> None:
    assert parse_results(SearchEngine.BING, _fixture("bing_no_results.html")) == []


def test_bing_challenge_page_is_reported_as_blocked() -> None:
    with pytest.raises(WebSkrapError) as excinfo:
        parse_results(SearchEngine.BING, _fixture("bing_challenge.html"))

    assert excinfo.value.code is ErrorCode.BLOCKED


@pytest.mark.parametrize(
    ("href", "expected"),
    [
        pytest.param(
            "https://www.bing.com/ck/a?!&&p=x&u=a1aHR0cHM6Ly9leGFtcGxlLmNvbS8&ntb=1",
            "https://example.com/",
            id="unpadded-redirect",
        ),
        pytest.param(
            "https://www.bing.com/ck/a?u=a1aHR0cHM6Ly9leGFtcGxlLmNvbS9hP2I9MSZjPTI",
            "https://example.com/a?b=1&c=2",
            id="query-in-destination",
        ),
        pytest.param(
            "https://example.com/direct",
            "https://example.com/direct",
            id="direct-link",
        ),
        pytest.param(
            "https://www.bing.com/ck/a?u=zzaHR0cHM6Ly9leGFtcGxlLmNvbS8",
            "https://www.bing.com/ck/a?u=zzaHR0cHM6Ly9leGFtcGxlLmNvbS8",
            id="unknown-version-prefix",
        ),
        pytest.param(
            "https://www.bing.com/ck/a?u=a1%%%not-base64",
            "https://www.bing.com/ck/a?u=a1%%%not-base64",
            id="undecodable-payload",
        ),
    ],
)
def test_bing_unwrap(href: str, expected: str) -> None:
    assert _bing_unwrap(href) == expected


def test_non_http_destinations_are_dropped() -> None:
    html = """
    <ol id="b_results">
      <li class="b_algo"><h2><a href="javascript:void(0)">Script</a></h2></li>
      <li class="b_algo"><h2><a href="mailto:someone@example.com">Mail</a></h2></li>
      <li class="b_algo"><h2><a href="http://example.com/plain">Plain</a></h2></li>
    </ol>
    """

    assert parse_results(SearchEngine.BING, html) == [
        SearchHit(title="Plain", url="http://example.com/plain")
    ]


def test_unclosed_and_void_tags_do_not_swallow_later_results() -> None:
    # A <br> with no closing tag and a <p> left open are both routine in
    # engine markup; neither may attach the next result to the previous one.
    html = """
    <div id="links" class="results">
      <div class="result"><h2><a class="result__a" href="https://a.example/">A<br>one</a></h2>
        <div class="result__snippet"><p>first
      </div></div>
      <div class="result"><h2><a class="result__a" href="https://b.example/">B</a></h2></div>
    </div>
    """

    hits = parse_results(SearchEngine.DDG, html)

    assert [hit.url for hit in hits] == ["https://a.example/", "https://b.example/"]
    assert hits[0].title == "A one"
    assert hits[0].snippet == "first"


@pytest.mark.parametrize("engine", list(SearchEngine))
@pytest.mark.parametrize("wrapped", [False, True])
def test_malformed_result_url_keeps_valid_neighbors(engine: SearchEngine, wrapped: bool) -> None:
    href = "http://[broken"
    if wrapped:
        if engine is SearchEngine.DDG:
            href = "https://duckduckgo.com/l/?uddg=" + quote(href, safe="")
        elif engine is SearchEngine.GOOGLE:
            href = "/url?q=" + quote(href, safe="")
        else:
            payload = base64.urlsafe_b64encode(href.encode()).decode().rstrip("=")
            href = "https://www.bing.com/ck/a?u=a1" + payload
    if engine is SearchEngine.DDG:
        template = '<div class="result"><a class="result__a" href="{}">hit</a></div>'
    elif engine is SearchEngine.GOOGLE:
        template = '<div><a href="{}"><h3>hit</h3></a></div>'
    else:
        template = '<li class="b_algo"><h2><a href="{}">hit</a></h2></li>'
    html = template.format(href) + template.format("https://example.com/")
    if engine is SearchEngine.GOOGLE:
        html = f'<div id="search"><div id="rso">{html}</div></div>'
    else:
        html = f'<ol id="b_results">{html}</ol>'

    assert parse_results(engine, html) == [
        SearchHit(title="hit", url="https://example.com/", snippet="")
    ]


def test_google_hits_keep_the_goto_link_and_skip_ads_and_widgets() -> None:
    hits = parse_results(SearchEngine.GOOGLE, _fixture("google.html"))

    assert hits == [
        SearchHit(
            title="Example Domain",
            url="https://www.google.com/goto?url=CAESbwHEIkXXexample1",
            snippet="This domain is for use in illustrative examples in documents.",
        ),
        SearchHit(
            title="Example Domains - IANA",
            url="https://www.iana.org/help/example-domains",
            snippet=(
                "As described in RFC 2606 & RFC 6761, a number of domains such as "
                "example.com are maintained for documentation purposes."
            ),
        ),
        SearchHit(title="Example.com - Wikipedia", url="https://en.wikipedia.org/wiki/Example.com"),
    ]


def test_google_no_results_page_is_empty_not_blocked() -> None:
    assert parse_results(SearchEngine.GOOGLE, _fixture("google_no_results.html")) == []


def test_google_challenge_page_is_reported_as_blocked() -> None:
    with pytest.raises(WebSkrapError) as excinfo:
        parse_results(SearchEngine.GOOGLE, _fixture("google_challenge.html"))

    assert excinfo.value.code is ErrorCode.BLOCKED
    assert "google" in str(excinfo.value)


@pytest.mark.parametrize(
    ("href", "expected"),
    [
        pytest.param("/goto?url=CAES1", "https://www.google.com/goto?url=CAES1", id="goto"),
        pytest.param(
            "/url?q=https://example.com/a%3Fb%3D1&sa=U", "https://example.com/a?b=1", id="url-q"
        ),
        pytest.param(
            "/url?sa=t&url=https%3A%2F%2Fexample.com%2F", "https://example.com/", id="url-url"
        ),
        pytest.param(
            "/url?q=javascript:alert(1)",
            "https://www.google.com/url?q=javascript:alert(1)",
            id="url-not-web",
        ),
        pytest.param("https://example.com/direct", "https://example.com/direct", id="direct"),
    ],
)
def test_google_unwrap(href: str, expected: str) -> None:
    assert _google_unwrap(href) == expected


class _RedirectPage:
    """Answer each ``/goto`` request with the redirect event Chromium reports."""

    def __init__(self, targets: dict[str, str]) -> None:
        self.targets = targets
        self.handlers: list[Any] = []
        self.requested: list[str] = []

    def record(self, *methods: str) -> EventRecorder:
        return EventRecorder(self, methods, session_id=None)  # type: ignore[arg-type]

    def on(self, _method: str, handler: Any, *, session_id: str | None) -> None:
        self.handlers.append(handler)

    def off(self, _method: str, handler: Any, *, session_id: str | None) -> None:
        self.handlers.remove(handler)

    async def evaluate(self, _script: str, arg: dict[str, Any]) -> list[str | None]:
        self.requested = arg["urls"]
        for url in self.requested:
            if url in self.targets:
                event = {"redirectResponse": {"url": url}, "request": {"url": self.targets[url]}}
                for handler in list(self.handlers):
                    handler(event)
        return [url if url in self.targets else None for url in self.requested]


async def test_resolve_redirects_follows_goto_links_and_drops_duplicates(monkeypatch) -> None:
    monkeypatch.setattr(search_module, "REDIRECT_EVENT_WAIT_S", 0.2)
    goto = "https://www.google.com/goto?url="
    page = _RedirectPage(
        {goto + "A": "https://example.com/", goto + "B": "https://example.com/", goto + "C": "x:"}
    )
    hits = [
        SearchHit(title="A", url=goto + "A"),
        SearchHit(title="Direct", url="https://example.org/"),
        SearchHit(title="B", url=goto + "B"),
        SearchHit(title="C", url=goto + "C"),
        SearchHit(title="D", url=goto + "D"),
    ]

    resolved = await resolve_redirects(page, hits)  # type: ignore[arg-type]

    assert page.requested == [goto + c for c in "ABCD"]
    assert page.handlers == []
    assert [(hit.title, hit.url) for hit in resolved] == [
        ("A", "https://example.com/"),
        ("Direct", "https://example.org/"),
        ("C", goto + "C"),
        ("D", goto + "D"),
    ]


async def test_resolve_redirects_leaves_other_engines_alone() -> None:
    hits = [SearchHit(title="A", url="https://example.com/")]
    assert await resolve_redirects(object(), hits) is hits  # type: ignore[arg-type]


class _GotoHandler(BaseHTTPRequestHandler):
    """Serve a results origin whose ``/goto`` links act like Google's."""

    def do_GET(self) -> None:
        token = parse_qs(urlsplit(self.path).query).get("url", [""])[0]
        if not self.path.startswith("/goto"):
            self._reply(200, "<html><body>results</body></html>")
        elif token in REDIRECTS:
            self.send_response(302)
            self.send_header("Location", REDIRECTS[token])
            self.end_headers()
        elif token in WAIT_PAGES:
            self._reply(200, WAIT_PAGES[token])
        else:
            self._reply(404, "")

    def _reply(self, status: int, body: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args: object) -> None:
        pass


REDIRECTS = {
    "direct": "https://dest.example.test/direct",
    "after-wait": "https://dest.example.test/after-wait",
}
WAIT_PAGES = {
    "wait": "<script>var delayMillis=150;var redirectUrl='/goto?url\\x3dafter-wait';</script>",
    "too-long": "<script>var delayMillis=60000;var redirectUrl='/goto?url\\x3ddirect';</script>",
    "elsewhere": "<script>var delayMillis=10;var redirectUrl='https://x.test/goto?url';</script>",
}


@pytest.mark.browser
async def test_resolve_redirects_waits_out_the_throttle_within_budget(
    monkeypatch, sandbox_supported
) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _GotoHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(search_module, "_GOOGLE_REDIRECT", origin + "/goto?")
    monkeypatch.setattr(search_module, "REDIRECT_BUDGET_S", 2.0)
    tokens = ["direct", "wait", "too-long", "elsewhere"]
    hits = [SearchHit(title=token, url=f"{origin}/goto?url={token}") for token in tokens]
    try:
        config = SessionConfig(channel="chromium", chromium_sandbox=sandbox_supported)
        async with WebSkrapClient(default_config=config) as client:
            page = await (await client.session("goto")).new_page()
            await page.goto(origin + "/", wait_until="load", timeout_s=10)
            started = time.monotonic()
            resolved = await resolve_redirects(page, hits)
    finally:
        server.shutdown()
        server.server_close()

    assert [hit.url for hit in resolved] == [
        "https://dest.example.test/direct",
        "https://dest.example.test/after-wait",
        f"{origin}/goto?url=too-long",
        f"{origin}/goto?url=elsewhere",
    ]
    assert time.monotonic() - started < 5

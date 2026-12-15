# Plan: Markdown output, map and crawl

Status: approved after six design review rounds.
Base: `origin/main` at `79824bf`.

## Goal

Add three features that cover the main gap with hosted crawl APIs. WebSkrap
stays a local library with no new production dependency:

1. Markdown output for a fetched page.
2. `map`: list the URLs of a site without fetching every page.
3. `crawl`: fetch the pages of a site breadth-first, with hard limits.

## Non-goals

- LLM extraction (JSON schema, questions). The calling agent does that.
- PDF, DOCX or other document parsing.
- A hosted service, job queue or result store.
- A public suffix list. Scope uses host and port.
- Search-based URL discovery for `map` (`site:` queries).
- First release: parallel crawling, regular-expression or glob filters,
  sitemap seeding inside `crawl`, a `delay_s` option, per-call CAPTCHA
  options on `crawl` (the session's `SessionConfig.solve_*` still apply),
  a `session` parameter on MCP `map` and `crawl`, and complex Markdown tables.
- Network guard for `browser_*` sessions (see Phase 0 limits).

## Current state (verified)

- `WebSkrapSession.fetch` (`scraping/session.py:182`) returns `FetchResult`
  with HTML (`outerHTML` after scripts) or `innerText` of the top document
  only (`session.py:71-83`). Links are collected only when JavaScript is on
  (`session.py:293`), though the extract script itself runs with JavaScript
  off. `max_links=None` disables collection.
- After a failed navigation the page is `chrome-error://`, and `fetch`
  returns that page's text with the earlier status (`session.py:288-305`).
- `FetchResult` has no record of whether `text` is HTML or text
  (`results.py:43-93`), and every result carries all context cookies.
- `markup.py` decodes character references with HTML rules
  (`convert_charrefs=True`, `markup.py:289`); `&#x80;` becomes `€`.
  `Element.text` is a property and includes `script` and `style` text.
- `fetch_many` is sequential (`client.py:265-275`). Named `FetchRuntime`
  borrowers can share one session at the same time
  (`fetch_runtime.py:119-130`).
- MCP checks only the first URL against private addresses
  (`mcp_server.py:442`). `_resolve_blocked` returns False when resolution
  fails (`urls.py:91-97`, tested at `tests/security/test_urls.py:117`).
  `validate_mcp_url` also serves `browser_*` (`mcp_browser.py:208,268,310`).
- `cdp_setup.intercept` (`cdp_setup.py:271-318`) sends one `Fetch.enable`
  with either `*` (proxy auth) or the blocked resource types; a second
  `Fetch.enable` would replace it. `on_paused` continues every non-blocked
  request. When `_routes(config)` is true, every page, iframe and worker is
  auto-attached with `waitForDebuggerOnStart` (`cdp_setup.py:94,152-218`).
- `browser_*` sessions are detached browsers. Tools attach per call and
  disconnect; only a proxy-auth helper process stays (`browser/proxy_auth.py`).
- `FetchRuntime` compares options with `model_dump` (`fetch_runtime.py:58`).
  `resource_policy` is not per-call (`fetch_runtime.py:22`).
- MCP `fetch` and `stealth_fetch` default `text_only=True`
  (`mcp_server.py:258`).
- MCP server instructions are 2,980 characters; a test requires fewer than
  3,000 (`tests/interfaces/test_mcp.py:590-594`).
- `urllib.robotparser` ignores `*` and `$`.
- No code calls `Browser.setDownloadBehavior`. A session that owns the
  browser uses the default context (`session.py:514`).

## Phase 0: MCP private-network guard (security prerequisite)

### Scope

The guard covers MCP `fetch`, `stealth_fetch`, `map` and `crawl`. These
tools hold their CDP connection while a page is open and close the page
before they return. MCP warm fetch sessions keep the browser but close each
page, so the same holds.

`browser_*` sessions are out of scope: their pages live between calls with
no connection. This is an existing limit; document it in `guide.md` and the
MCP instructions. A helper-process guard (like `proxy_auth`) is a later PR.

### Threats

- T1, direct: the page, a redirect hop or a script navigation of the top
  document goes to a private address. Its content is returned.
- T2, indirect: page script reads a private endpoint that allows CORS and
  writes the answer into the DOM. The content is returned.
- T3, blind: a request to a private address whose answer the page cannot
  read (an image, a no-CORS request). Side effects only.

### Design

- `SessionConfig.private_net_guard: bool = False`, so `_same_options` keeps
  working. The MCP server sets it to True unless `WEBSKRAP_ALLOW_PRIVATE_NET`
  is set. The Python API and CLI leave it off (operator-trusted, as today).
- The guard runs on the page's own CDP session only. It does not make
  `_routes(config)` true, so it starts no auto-attach of iframes or workers
  and does not change the stealth path.
- One `Fetch.enable` per page, and per routed iframe target when routing is
  already on (proxy auth, `lite`): its patterns are the blocked resource
  types plus `Document` (or `*` with proxy auth). `on_paused` branches: a
  blocked type fails as today; a `Document` request goes to the guard;
  anything else continues.
- Setup fails closed: if the guard's `Fetch.enable` on the page fails, the
  fetch aborts before navigation with `internal` and the message "private
  network guard could not start". `private_network` stays for failed hops,
  because its hint names the opt-out variable. In Outcome B and
  in any routed session with the guard on, a target whose routing fails is
  closed, not resumed (today `_prepare_target` suppresses the error and
  resumes it, `cdp_setup.py:209-225`). Tests: a rejected `Fetch.enable` on
  the page and on an iframe target, and a rejected auto-attach command.
- The callback is synchronous (`cdp.py:176-182`). It schedules one task per
  paused `Document` request. The task resolves the host with
  `loop.getaddrinfo`. Lookups of the same host share one future and one
  cached answer for 60 s; each waiter uses
  `asyncio.wait_for(asyncio.shield(future), 2)`, so one waiter's timeout
  does not cancel the lookup for the others. Exactly one of
  `Fetch.continueRequest` or `Fetch.failRequest` (`AddressUnreachable`) is
  sent per pause.
- Only main-frame hops (`frameId` equal to the page's target id) are
  recorded. A failed iframe document is failed and ignored, so a dead ad
  frame does not fail a good page. Same rule in Outcome B. Test: a page with
  an unresolvable iframe still returns its content.
- Fail closed: an IP literal in a non-public range, any non-public answer, a
  resolution error, a timeout, or an exception in the task fail the request.
  `validate_mcp_url` also fails closed on resolution errors, with its own
  message ("host did not resolve"). Update `test_urls.py:117`. This also
  changes `browser_*`: hosts that only a proxy can resolve now fail there.
- If a main-frame hop failed, the fetch raises `private_network` instead of
  returning the `chrome-error://` page. `ErrorCode.PRIVATE_NETWORK` gets exit
  status 12 and a hint naming `WEBSKRAP_ALLOW_PRIVATE_NET`
  (`errors.py:20-36,89-104`).
- With a proxy, the guard still resolves names locally and fails closed. The
  proxy may resolve names differently; document this.
- Remaining limit: DNS rebinding between the guard's lookup and Chromium's.
  `--host-resolver-rules` stays the strong control.

### Exit criterion: Local Network Access spike

T2 and T3 go through subresources, iframes and workers, which this guard
does not pause. Phase 0 does not ship until a spike answers this for every
channel WebSkrap can launch, including fallbacks (`chrome`, then `msedge`,
then `chromium`, `channels.py:29-34`), headless and on a virtual display:

- Does Chromium's Local Network Access block a public page (and its
  out-of-process iframe and dedicated worker) from a CORS-enabled `fetch()`
  to `127.0.0.1` and an RFC 1918 address, without a prompt?
- If not by default, does a launch switch or feature flag that WebSkrap can
  set for MCP launches make it block?

Outcome A: blocked (by default or with a flag WebSkrap sets). The page-only
`Document` guard plus Local Network Access is the design. T3 is documented.
Outcome A applies per channel, version and mode. The spike records, per
channel and per mode (headless, headed or virtual display), the lowest
browser version and the launch switches with which T2 is blocked. A channel
and mode with no verified result, a version below its recorded minimum, or
an unreadable version uses Outcome B.

The outcome belongs to the launched browser, not to `SessionConfig`: the
version is known only after launch, and pooled browsers are matched by
config (`fetch_runtime.py:58-59`). The launch already reads
`Browser.getVersion` (`launch.py:247`) but discards the result; it now keeps
the result on the browser object, so no second read is needed. It sets the
outcome once per browser
there, before `prepare_browser` sets up worker routing
(`cdp_setup.py:143-163`), and every page of that browser reuses it.

The choice is made inside each launch attempt, from the resolved channel and
version, because MCP fetches retry other channels through
`with_channel_fallback` (`mcp_server.py:178-200`). Unit tests: a fallback
from `chrome` to `chromium`, and a version below the minimum, each select
the right outcome.

The spike also confirms that a page's main-frame `frameId` equals its target
id, which the main-frame hop rule relies on.

The spike also looks for a launch switch that marks the loopback fixture
origin as public (Chromium has had `--ip-address-space-overrides` for this),
so the T2 test runs offline. If none works, the T2 test for Outcome A is a
live test, marked like the other live tests.

Outcome B: not blocked. MCP launches with `private_net_guard` pause every
request type, including auto-attached iframes and workers. That is the
path proxy-auth sessions already use. Before shipping, measure page loads
and re-run the fingerprint doctor check and the official live test keys.

### Measurement and tests

- Measure cold and warm page loads with many distinct hosts, guard on and
  off, on the existing loopback benchmark. Record the result in the PR.
- Tests: redirect hop to `127.0.0.1`, script navigation to a private host,
  a host that resolves to loopback, a host that does not resolve, a resolver
  timeout, the guard with `resource_policy="lite"` (merged patterns), the
  `private_network` error instead of error-page text, the opt-in variable,
  and the T2 case as a regression test for the chosen outcome.

## Phase 1: Markdown

### Converter

New module `scraping/markdown.py`, pure Python on `markup.parse_html`:

```python
def html_to_markdown(html: str, *, base_url: str | None = None,
                     main_content: bool = True) -> str
```

- Base URL: the document's first `<base href>`, resolved against `base_url`.
- Root: with `main_content`, the first `main` or `[role=main]`, else a single
  `article`, else `body`. If the chosen root has under 200 characters of text
  and `body` has more, use `body`.
- Always drop `script`, `style`, `noscript`, `template`, `svg`, `canvas`,
  `iframe`, `object`, `head`, and elements with `hidden` or
  `aria-hidden="true"`. With `main_content`: drop `nav` and
  `[role=navigation]` everywhere; drop `header`, `footer`, `aside`,
  `[role=banner]` and `[role=contentinfo]` when they are not inside `main`,
  `[role=main]` or `article`; a `header` inside one of those keeps only its
  headings. (Live check, 2026-12-15: a site put its language list in a `header`
  and its page tabs in `nav` elements inside `main`.)
- Blocks: `h1`-`h6`, `p`, `br`, `hr`, `blockquote`, nested `ul`/`ol`/`li`,
  `pre` to fenced code (fence longer than the longest backtick run inside;
  language from `class="language-x"`), `dl`/`dt`/`dd`. Tables: a GFM pipe
  table only when every row has the same cell count, no cell has `colspan`
  or `rowspan`, and no table is nested; pipes in cells are escaped.
  Otherwise each row becomes one line with cells joined by ` | `.
- Inline: `strong`/`b`, `em`/`i`, `code` (backtick run longer than any run
  inside), `a`, `img`. Targets are resolved with `urljoin`; only `http`,
  `https` and `mailto` are kept, otherwise the text stays without a link.
  Targets with spaces or parentheses are written as `<...>` with `<` and `>`
  percent-encoded. `data:` images are dropped.
- Whitespace collapses outside `pre`. At most one blank line between blocks.
  Escape `\`, `*`, `_`, `` ` ``, `[`, `]` in text, and a leading `#`, `>`,
  `-`, `+` or `1.` at the start of a line.
- Deliberate limit: CSS visibility is unknown, so text hidden with CSS stays.

### API

- `FetchResult` gains `text_only: bool = False`, set by `fetch`.
- `FetchResult.markdown(main_content: bool = True) -> str` converts `text`
  with `final_url` as base. It raises `ValueError` when `text_only` is set.
  The cache key is `(text, final_url, main_content)`. `css()` is unchanged.
- No new `fetch` parameter. The resource policy stays as configured.
- Export `html_to_markdown` from `webskrap`.

### CLI and MCP

- CLI `fetch --markdown`: fetch HTML, print Markdown as `text`. Combined
  with `--text-only` it is a usage error (exit code 2).
- MCP `fetch` and `stealth_fetch`: `markdown: bool = False`. When true, it
  overrides `text_only` (whose default is True), fetches HTML, converts, and
  windows the Markdown with `max_chars` and `offset`. The resource policy is
  not changed, so warm sessions keep their options.
- Tests cover both MCP tools and both CLI output modes.

## Phase 2: Map

### API

```python
async def WebSkrapSession.map(url, *, limit=5000, include_subdomains=False,
                              sitemap=True, page_links=True,
                              max_seconds=None) -> MapResult
async def WebSkrapClient.map(url, ..., config=None, profile=None) -> MapResult
class MapEntry(BaseModel): url: str; source: Literal["sitemap", "page"]; lastmod: str | None
class MapResult(BaseModel): url: str; entries: list[MapEntry]; total: int
                            truncated: bool; stop_reason: str | None
```

Entry order is deterministic: sitemap order, then page link order.

`max_seconds` sets one monotonic deadline over robots, sitemap and page
reads, like crawl. When it passes, `map` returns the entries found so far
with `stop_reason="deadline"`.

### Reading robots.txt and sitemaps

Spike first. Decision rule: use `Network.loadNetworkResource` only if the
spike shows that the guard sees each of its requests and redirect hops.
Otherwise use the helper page. Experimental CDP status is acceptable; a
guard bypass is not.

- `Network.loadNetworkResource` with the page's `frameId`, then `IO.read` in
  chunks until the byte cap, then `IO.close`. The cap bounds what WebSkrap
  reads; the spike measures what Chromium transfers after an early close.
- Helper page: open a page on the target origin with `served_page`
  (`cdp_setup.py:438-459`), which answers the document request from CDP with
  a blank page and no network request. Changes: fulfil only that document
  request, and take a browser `context_id`. The helper sends
  `Network.setBypassServiceWorker` so no worker answers its requests. It
  enables `Fetch` for all resource types; that costs no stealth, because the
  page is WebSkrap's own blank document. It then runs `fetch()` in the
  isolated world with a stream reader, a byte cap and `AbortController`.
- Both: no navigation, so no download, settle, consent or challenge logic.
- Hop checks: every request and redirect hop of a sitemap read passes the
  shared hop check (see "Hop check"). A robots.txt read that WebSkrap starts, and its redirect
  hops, are exempt from robots rules and path filters, not from scope or the
  private-network guard.
- The spike checks: gzip served as `application/octet-stream`, HTTP
  `Content-Encoding`, redirects, 404, a 50 MB body, proxy authentication,
  cached responses and early cancellation.

### Sitemap parsing

- A small `html.parser.HTMLParser` subclass with `convert_charrefs=False`,
  fed in chunks, in `asyncio.to_thread`.
- Character references use XML rules in `handle_charref` and
  `handle_entityref`: the five XML named entities and numeric references
  (`&#x80;` stays U+0080). An unknown named entity or an invalid code point
  (0, surrogates, above U+10FFFF) is kept as literal text.
- CDATA comes through `unknown_decl`. An offline check on Python 3.11.15
  and 3.14.7 confirmed that it returns CDATA bodies.
- Tags match on local name (the part after `:`), so `sm:loc` works. An entry
  is a `loc` or `lastmod` whose direct parent on the tag stack is `url` or
  `sitemap`, so `image:loc` inside `image:image` is ignored. An unclosed tag
  can drop entries; it never adds wrong ones.
- Text is joined across `handle_data` and reference calls until the end tag.
- No DTD is read, so entity expansion cannot happen.
- Limits per document: element depth 16, 2,048 characters per field, the
  entry limit. Parsing stops at the first limit.
- Gzip, detected by magic bytes: `zlib.decompressobj(wbits=31)` with
  `max_length` set to the remaining budget, feeding `unconsumed_tail` until
  it is empty and starting a new object on `unused_data`. A truncated stream
  or a zero budget with input left stops with an error for that document.
- Caps: 10 MB read and 10 MB decompressed per document, 50 documents, index
  depth 3, 50,000 pending sitemap URLs.

### Discovery order

1. Read the origin's robots.txt. If it is unreachable (network error, timeout,
   challenge, 401, 403, 429 or 5xx), stop with `robots_unreachable`.
2. Collect `Sitemap:` lines in scope. Read them breadth-first, with their
   children, within the caps.
3. If `page_links` and robots.txt allows the start URL, fetch it with links
   (see "Links") under the hop check, and add in-scope links.
4. Only if robots.txt declared no sitemap, try `/sitemap.xml`, then
   `/sitemap_index.xml`, and add their entries after the page links.
5. Each request to an origin waits out that origin's Crawl-delay first, counting
   the robots.txt read as a request. A wait that would pass `max_seconds` stops
   discovery with `deadline`.
6. Normalize, dedupe, stop at `limit`. `stop_reason` names the cap that ended
   discovery, or None.

Entry order: declared sitemap entries, then page links, then fallback sitemap
entries.

`map` lists URLs that robots.txt disallows, because it does not fetch them.

## Phase 3: Crawl (Python API and CLI)

### API

```python
def WebSkrapSession.crawl(url, *, max_pages=50, max_depth=2,
                          include_paths=(), exclude_paths=(),
                          include_subdomains=False, respect_robots=True,
                          output="markdown", max_seconds=None,
                          wait_until="domcontentloaded", timeout_ms=None,
                          ready_selector=None) -> Crawl
class Crawl:  # async context manager and async iterator of CrawlPage
    stop_reason: str | None
async def WebSkrapClient.crawl(url, ..., max_total_chars=50_000_000,
                               config=None, profile=None) -> CrawlResult
class CrawlPage(BaseModel):
    url: str; final_url: str | None; depth: int; status: int | None
    title: str; content: str; truncated: bool; error: dict[str, str] | None
class CrawlResult(BaseModel): pages: list[CrawlPage]; stop_reason: str
```

- Use: `async with session.crawl(url) as crawl: async for page in crawl:`.
  Leaving the block closes the crawl's page and ends the crawl, so an early
  `break` leaks nothing. `crawl.stop_reason` holds the reason. Each `Crawl`
  has its own state, so two crawls on one session do not interfere; they
  share cookies, by design.
- The client returns a `CrawlResult`. `max_pages` is capped at 1,000.
  `max_total_chars` bounds the summed length of `title`, `content` and error
  messages: the page that crosses it is cut to the remainder with
  `truncated=True`, and the crawl stops with `output_cap`. Docs recommend the
  session form for large crawls.
- In both forms, `title` is cut to 1,024 characters and an error message to
  512.
- `output` is `"markdown"`, `"text"` or `"html"`.
- Pages run one at a time. Parallel crawling is deferred.
- `CrawlPage` has flat fields: no cookies, no headers, no discovered links.
- Stop reasons: `max_pages`, `frontier_empty`, `deadline`,
  `blocked_streak`, `start_off_scope`, `output_cap`.

### Links

- The links script runs with JavaScript off if Chromium allows isolated-world
  evaluation under `Emulation.setScriptExecutionDisabled`; the extract script
  already does. A spike confirms it. If it does, remove the JavaScript
  condition at `session.py:293`, and every crawl collects links in-page with
  a cap of 2,000.
- If it does not, a crawl with JavaScript off fetches HTML and reads
  `a[href]` with `markup.parse_html`, resolved against `<base href>`; there,
  `output="text"` is a usage error.

### Hop check (shared by map and crawl)

Scope and robots hold before each hop, not after the page loads.

- Map and crawl pages enable the `Document` pattern of the Phase 0 handler
  even without the private-net guard. Like the guard, this starts no
  auto-attach. Each main-frame `Document` hop (start, redirect, script
  navigation) is checked: scheme, scope, path filters, then robots rules for
  its origin. The private-net check runs too when the guard is on.
  The robots.txt reads that WebSkrap itself starts, and their redirect hops,
  skip path filters and robots rules (so `include_paths=["/docs"]` cannot
  block them), but not scope or the private-net check. The exemption is per
  request, not per URL: a crawled link to `/robots.txt` follows the normal
  rules.
- The per-crawl check is a private callable parameter passed through
  `fetch`, `_open_page`, `prepare_page` and `intercept`, because scope and
  robots state differ per crawl and `SessionConfig` cannot carry it.
- The check runs in a task while the hop stays paused. For an origin with no
  cached robots.txt, the task reads it first (through the helper), capped
  at 10 s and inside the deadline, then decides. A timed-out robots read
  counts as unreachable.
- A failed hop is sent `Fetch.failRequest` and recorded. The page then
  becomes a `CrawlPage` error with the hop's code (`off_scope`, `robots`,
  `private_network`), never text from the error page. `off_scope` and
  `robots` are `CrawlPage` error codes only, not `ErrorCode` members.
- Iframes are not scope- or robots-checked.

### Frontier

- Breadth-first by depth: finish depth `n` before depth `n + 1`.
- A URL is reserved in the seen-set when queued. The frontier holds at most
  `10 * max_pages` URLs; extra links are dropped and counted.
- `max_pages` counts attempts, not successes. Skipped URLs (scope, robots,
  filters, extension) are not attempts and are not yielded.
- One monotonic deadline from `max_seconds` covers robots reads, delays and
  pages: each runs under `asyncio.timeout(remaining)`. A page cut by the
  deadline yields an error entry, then the crawl stops with `deadline`.
- A page error (`blocked`, `timeout`, `navigation`) becomes a `CrawlPage`
  with `error={"code", "message"}`; the crawl continues. Five `blocked`
  errors in a row stop the crawl with `blocked_streak`.
- Skip URLs whose path ends in a known binary extension. Skip a response
  whose `content-type` is not HTML or XHTML.

### Downloads

The spike first records today's headless and virtual-display behaviour for a
`Content-Disposition: attachment` URL. Callers can drive their own pages
(`new_page`, `human_click`, `session.py:137,447`), so a session-wide deny is
a public API change.

- If downloads are already denied or dropped today: send
  `Browser.setDownloadBehavior` `deny` at both context creation sites
  (`client.py:480`, `fetch_runtime.py:181-199`), with `browserContextId` for
  an owned context and without it for the default context.
- If downloads work today: deny permanently only in contexts that map and
  crawl create for themselves (`WebSkrapClient.map`/`crawl` temporary
  sessions and the fresh MCP contexts). Nothing is restored, so overlapping
  crawls cannot race. A map or crawl on a caller-owned session leaves its download
  behaviour as the caller set it; the docs say so.
- `browser_*` sessions are unchanged.

### Scope and URL rules (shared by map and crawl)

- Only `http` and `https`; `validate_url` alone allows `data:` and
  `about:blank`.
- Use `urlsplit`. Lower-case scheme and host, strip one trailing dot from
  the host, drop the fragment, keep the query, empty path to `/`. Upper-case
  percent-escape hex digits in the path. Reject credentials, invalid ports,
  backslashes and URLs over 2,048 characters. Browser-produced `a.href`
  values are already canonical, so no IDNA or dot-segment rewriting.
- Scope key: host plus port, where a default port (80 for `http`, 443 for
  `https`) counts as "default". `http://h/` and `https://h/` match;
  `http://h:8080/` matches only port 8080 on either scheme.
- `include_subdomains`: hosts equal to the base host or ending in `.` + base
  host, where the base host has a leading `www.` removed.
- Start redirects: the scope follows a start-page redirect to the same host
  with another scheme, or to the same host with `www.` added or removed. Any
  other off-scope start redirect stops with `start_off_scope`.
- Dedupe on the normalized request URL and on the normalized `final_url`.
- `include_paths` and `exclude_paths`: at most 20 each, 256 characters
  each. A prefix matches on a segment boundary (`/docs` matches `/docs` and
  `/docs/x`, not `/docs-old`). `exclude_paths` wins.

### robots.txt

- One cache entry per scheme, host and port, read before the first request
  to that origin, capped at 500 KiB. At most 32 origins per crawl or map.
- Own matcher per RFC 9309: groups for user agent `*` are merged; `*`
  wildcard; `$` end anchor; the match path includes the query; rule and path
  are compared after normalizing percent-encoding (decode unreserved
  characters, upper-case hex); longest match wins; `Allow` wins a tie.
- A challenge page counts as unreachable, whatever its status. Then status
  4xx: allow all. Status 5xx, network error or unreachable: disallow the
  origin and record one error.
- `Crawl-delay` (non-standard) is honored, capped at 30 s, inside the
  deadline. Each page waits out its origin's delay before its navigation
  starts, and the robots.txt read counts as a request. A hop never sleeps: a
  redirect to an origin still inside its delay fails that hop with
  `crawl_delay`, and the destination is re-queued at the same depth. That
  refused hop yields no page and refunds its attempt the first time a
  destination is deferred; a repeat deferral counts, which bounds redirect
  loops.
- An unreachable start-origin robots.txt yields one `robots_unreachable`
  error for the seed and stops with `frontier_empty`. Links into such an origin
  are skipped and counted, not reported.
- `respect_robots=False` skips all of this.

### CLI

- `webskrap map URL [--limit N] [--include-subdomains] [--no-sitemap]
  [--no-page-links] [--max-seconds]`: one JSON object.
- `webskrap crawl URL [--max-pages] [--max-depth] [--include-path]...
  [--exclude-path]... [--include-subdomains] [--ignore-robots]
  [--output markdown|text|html] [--max-seconds] [--max-chars]`: JSON Lines on
  stdout, flushed per page (streamed through the session form, so no total
  cap), then one summary line with `stop_reason`. Exit 0 when at least one
  page succeeded.

## Phase 4: MCP map and crawl

Ships after Phase 0 and Phase 3 are released.

- No `session` parameter: each call borrows an unnamed pooled session with a
  fresh context, so calls never share crawl state or cookies. A headed or
  virtual-display call launches its own browser (`fetch_runtime.py:152-157`);
  the docs state that cost.
- `map` tool: `max_seconds` default 60, cap 300. Discovery runs to a ceiling
  of 5,000 entries or the deadline, independent of the page size. Then the `contains` substring filter
  applies, then `offset` and `limit` (default 200, cap 5,000). The result has
  `total` after filtering. Each call repeats discovery; the docs say so, and
  that entries can shift if the site changes. Serialized output cap 64 KiB.
  Test: a `contains` match beyond the first 200 entries.
- `crawl` tool: `max_pages` default 10, cap 25; `max_chars` per page default
  2,000; `max_seconds` default 120, cap 300; aggregate payload cap 64 KiB.
  The result has `stop_reason`, including `output_cap`.
- Each call takes one `FetchRuntime` slot and fetches its pages one at a
  time, so there is no nested slot acquisition.
- Progress with `ctx.report_progress(done, max_pages)`.
- Instructions: add `map`/`crawl`, `markdown=true` and the `browser_*` guard
  limit to the text, and shorten "In a browser session" so the total stays
  under 3,000.

## Tests

- Phase 0: the cases listed in Phase 0.
- Markdown: headings, nested lists, code fences with backticks, tables
  (simple, ragged, colspan), link schemes and escaping, `<base href>`,
  boilerplate inside and outside `article`, the near-empty fallback, broken
  markup, the `text_only` error, the cache key with a changed `final_url`.
- Sitemaps: urlset, index, CDATA, XML references (`&#x80;`, `&amp;`, an
  unknown named entity, invalid code points), references split across
  chunks, prefixed and default namespaces, `image:loc`, an unclosed tag,
  gzip (concatenated members, truncated stream, decompression bomb, zero
  budget), every cap, malformed input.
- URL rules: IPv6 literals, default and explicit ports, trailing dots,
  backslashes, credentials, scheme upgrade, `www.` handling, subdomains,
  segment-boundary prefixes, percent-escape case.
- robots.txt matcher: RFC 9309 examples, group merging, wildcards, `$`,
  queries, percent-encoding, tie rules, challenge versus 4xx, 5xx.
- Crawl and map with a local fixture site under `tests/fixtures/`: links,
  redirects (in scope, off scope, to a disallowed path, to an origin with no
  cached robots.txt), a script navigation, a sitemap that redirects to a
  disallowed path, robots.txt, a binary link, a `Content-Disposition:
  attachment` link, a page without JavaScript, `max_pages`, `max_seconds`,
  `max_total_chars` (one oversized page, a cumulative overflow, and many
  pages with oversized titles), a slow
  `Crawl-delay` against the deadline, `include_paths=["/docs"]` with a
  robots.txt that redirects, a map that hits `max_seconds` mid-sitemap,
  a blocked streak, two concurrent crawls
  on one session, and an early `break` leaving no open tabs.
- MCP: concurrent `crawl` and `fetch` calls sharing slots.
- Guards: CLI schema, MCP tool list and annotations, the instruction length
  test, `__all__`, and `tests/test_package_structure.py`.

## Docs

`README.md`, `src/webskrap/interfaces/guide.md`, docs site pages under
`web/content/`, `.agents/skills/webskrap/SKILL.md`, `CHANGELOG.md`
`Unreleased`, and verified facts in `AGENTS.md`.

## Delivery

Five PRs: Phase 0, Markdown, map, crawl (Python and CLI), MCP map and crawl.
Each passes the full offline gate:
`uv run --locked --extra dev pytest -q -m 'not live' --cov=webskrap
--cov-report=term --cov-fail-under=85`, Ruff, format, three-platform Pyright,
Bandit, build and Twine.

## Decisions

1. Markdown in the Python fetch API: method only.
2. Crawl: a `Crawl` object on the session (own state, context-managed), and
   a capped `CrawlResult` on the client.
3. `map` obeys robots.txt for its own requests and lists disallowed URLs.
4. MCP crawl: default 10 pages, cap 25, 2,000 characters each, 64 KiB total.
5. Phase 0: a page-only `Document` guard for T1. T2 and T3 depend on the
   Local Network Access spike, which is a Phase 0 exit criterion for every
   launchable channel. Where Local Network Access does not block T2, MCP
   pauses every request type (Outcome B), with fail-closed setup. Review
   added the spike requirement, channel coverage, fail-closed setup and
   per-version verification at launch, decided after channel fallback.
6. Sitemaps: `HTMLParser` with XML reference decoding. The `&#x80;` case
   is handled by `convert_charrefs=False` and XML rules.
7. Phase 0 does not cover `browser_*` sessions.

## Spike results, 2026-12-15

Linux ARM64, sandbox on. Google Chrome 158.0.8127.88 (`chrome`) and Chrome
for Testing 158.0.8127.36 (`chromium`). Edge is not installed on the test
host, so `msedge` is unverified and uses Outcome B.

### Local Network Access (Phase 0 exit criterion)

- A public page could not read a CORS-enabled
  endpoint on loopback or on the host's RFC 1918 address in any of 24 cells:
  2 channels, headless and virtual display, main document, dedicated worker
  and cross-site iframe. No request reached the server.
- Headless reports `LocalNetworkAccessPermissionDenied`. On a virtual
  display the main-document and loopback worker requests stay pending until
  the script times out, which fits an unanswered permission prompt.
- Controls: with `--disable-features=LocalNetworkAccessChecks` the loopback
  secret leaked in every cell, so the setup detects a leak. CDP
  `Browser.grantPermissions` for `localNetworkAccess` did not lift the block.
- Result: Outcome A for `chrome` and `chromium` at version 158, headless and
  virtual display. Recorded minimum: 158 for both. Headed mode on a real
  display was not tested; it uses Outcome B until it is.
- Offline test: `--ip-address-space-overrides=127.0.0.1:PORT=public` makes a
  loopback fixture page public; headless results match the public-page runs.
  The T2 regression test can run offline (compare outcomes, not messages).
- The main frame's `frameId` equals the page's target id (116 of 116 checks).

### Reading robots.txt and sitemaps (Phase 2)

- `Network.loadNetworkResource` returns status, headers, decoded bodies for
  `Content-Encoding: gzip`, and raw bytes for gzip served as
  `application/octet-stream`. Page-level `Fetch` never paused its requests or
  redirect hops. By the decision rule, map uses the helper page with in-page
  `fetch()`.
- In-page `fetch()` is paused by `Fetch` as resource type `XHR`. After an
  abort at 1 MiB the server wrote about 0.9 MB more, then stopped.
- `served_page` works on an `http` origin. A secure page cannot fetch a
  plain-`http` local resource (`ERR_BLOCKED_BY_LOCAL_NETWORK_ACCESS_CHECKS`).

### Links with JavaScript off (Phase 3)

- With `java_script_enabled=False`, page scripts do not run, but isolated-world
  `page.evaluate` and the links script do. Only the condition at
  `session.py:293` drops the links. Decision: remove that condition; delete
  the HTML link fallback from the plan.

### Downloads today (Phase 3)

- `session.fetch` on a `Content-Disposition: attachment` URL raises
  `ERR_ABORTED`, but Chrome still saves the file to `~/Downloads`, headless
  and on a virtual display. `Page.downloadWillBegin` fires on the page
  session.
- By the plan's rule, map and crawl deny downloads in the contexts they
  create. A fetch through the MCP server can also save a file to the
  operator's `~/Downloads` today; that is a separate fix to decide.

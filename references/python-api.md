# Python API

Read this reference for Python API work. Confirm signatures and defaults in
`src/webskrap/scraping/client.py`, `src/webskrap/scraping/session.py` and
`src/webskrap/config/models.py` before changing code.

## Fetch or session

Use `WebSkrapClient` as an async context manager. `client.fetch()` handles a
one-shot request. Use `client.session()` when cookies, storage, manual page
work, headed debugging, or interactions must persist.

```python
import asyncio

from webskrap import WebSkrapClient


async def main() -> None:
    async with WebSkrapClient() as client:
        result = await client.fetch("https://example.com", include_links=True)
    print(result.status, result.final_url, result.title)
    print(result.text[:200])


asyncio.run(main())
```

Pick the browser with `SessionConfig(channel=...)`: `chrome`, `msedge`, or
`chromium`/`None` for the Chrome for Testing build from `webskrap install`.

## Load only what the task needs
The default resource policy is `auto`. Text-only fetches skip images, fonts
and media. HTML fetches, screenshots and interactive pages load all resources.
Set `resource_policy="all"`, `"lite"`, or `"documents"` to override this choice.
Use `documents` only when removing CSS preserves the required result.
Fetches wait for `domcontentloaded`. Use `networkidle`, screenshots and full
snapshots only when the task needs them.

## Python batches

Use `client.fetch_many(urls)` to fetch a finite batch in order with one browser:

```python
async with WebSkrapClient() as client:
    results = await client.fetch_many(
        ["https://example.com", "https://example.org"], text_only=True
    )
```

Each batch shares cookies and storage, then closes its browser. Separate batches
and `client.fetch()` calls use fresh sessions. An explicit `user_data_dir` can
still share state on disk. Empty batches do not launch a browser. The first page
error stops the batch and raises; no partial list is returned. Ordinary HTTP
errors remain results with `ok=False`. `screenshot=True` uses a separate generated
PNG filename for each page.

For large inputs, per-page options, or state across batches, create a session
with `session = await client.session("batch")`. Call `await session.fetch(url)`
for each URL. Close it with `await client.close_session("batch")`, or let the
client context close it. Session names belong to one client. Use separate
sessions for unrelated callers.

`WebSkrapClient(share_browser=True)` runs headless sessions with the same config
and profile in one Chromium, each in its own context. This cuts memory when many
sessions stay open. A browser crash then ends all of them.

## Long-running scripts

A service manager stops a script with SIGTERM. Python then exits without the
client's cleanup. On Linux, Chromium exits with the script, but the temporary
profile directory, with its cookies and storage, stays on disk. Turn the signal
into a normal exit from the `async with` block:

```python
import asyncio
import signal

from webskrap import WebSkrapClient


async def main() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    async with WebSkrapClient(share_browser=True) as client:
        session = await client.session("watch")
        while not stop.is_set():
            await session.fetch("https://example.com", text_only=True)
            try:
                await asyncio.wait_for(stop.wait(), 300)
            except TimeoutError:
                pass


asyncio.run(main())
```

Wait on the event, not on `asyncio.sleep`, so the script stops at once.
`add_signal_handler` is not available on Windows.

## Pages you drive yourself

`session.new_page()` returns a CDP page with the session's profile and policies
applied. Close it with `session.close_page(page)`.

```python
async with WebSkrapClient() as client:
    session = await client.session("manual")
    page = await session.new_page()
    response = await page.goto("https://example.com", wait_until="load", timeout_s=30)
    title = await page.evaluate("document.title")
    await session.human_click(page, "a")
    await session.close_page(page)
```

- `page.goto()` returns the CDP `Response` object, for example `status` and
  `headers`.
- `page.evaluate()` runs in an isolated world. It shares the DOM with the page
  but not the page's JavaScript globals.
- `session.human_click()` and `session.human_type()` take a CSS selector or a
  snapshot ref.
- `page.send(method, params)` sends any other CDP command to the page.

## Consent and links

`client.fetch()` and `session.fetch()` accept `ready_selector`, an optional
CSS selector or snapshot ref that must become visible after consent dismissal and before
extraction. Its wait uses `timeout_ms` or `navigation_timeout_ms` separately from
navigation. A missing selector raises a timeout. A blank selector is a usage error.

Known challenge pages (DataDome, Cloudflare, HUMAN, Akamai, Fastly, AWS WAF, and reCAPTCHA or hCaptcha on a 403, 429 or 503 page) and provider block pages (Cloudflare, Akamai) raise `WebSkrapError` with
`code=ErrorCode.BLOCKED`, even when served with HTTP 200. `error.hint`
holds a kind-specific hint. Ordinary HTTP errors
still return `FetchResult(ok=False)`. Detection uses active provider markers and
headers; it does not identify every challenge or solve verification widgets.

Cookie rejection is opt-in for Python callers. The CLI and MCP server enable it
by default.

```python
config = SessionConfig(decline_cookies=True, decline_cookies_timeout_ms=2_000)
```

`FetchResult.cookie_notice_declined` reports `"cmp"`, `"text"`, or `None`.
`session.decline_cookies(page)` applies the same handling to a page controlled
by the caller.

`SessionConfig(solve_cloudflare=True)`, or `session.fetch(url, solve_cloudflare=True)`
for one call, clicks Cloudflare's Turnstile checkbox on its "Just a moment"
page and waits up to 60 seconds for the real page. `solve_datadome=True` does
the same for DataDome's slider CAPTCHA, and `solve_perimeterx=True` for HUMAN's
Press & Hold button. `solve_recaptcha=True` clicks a reCAPTCHA v2 or hCaptcha
checkbox on a 403, 429 or 503 page. For a checkbox inside a form,
`await browser_session.solve_captcha(page)` clicks it and returns
`captcha.state`. Use them responsibly.

The same flags apply to pages that changed after they loaded. `human_click` and
`human_type` first clear what is drawn over the page: with `solve_datadome` a
DataDome slider and with `solve_perimeterx` HUMAN's Press & Hold, checked again
when the click point is covered. Those solves raise `ErrorCode.CHALLENGE_SOLVED`
(exit 13) without performing the action, because the refused request is not
replayed: repeat the triggering action, then this one. With `solve_cloudflare`
or `solve_recaptcha` a drawn checkbox is ticked and the action then runs. An
image challenge raises `blocked`. Each enabled flag costs one lookup when nothing
is drawn; `solve_perimeterx` reads the whole DOM, so it grows with the page. Each
challenge found can wait up to 60 seconds beyond the action timeout.
`await session.solve_challenges(page)` runs the same checks at the caller's own
points and returns `True` when it solved a slider or Press & Hold.

Link collection is opt-in with `include_links=True` and capped by `max_links`.
Links resolve against the final URL. Duplicate and `javascript:` targets are
dropped. `links_total` is the count before the cap. Links are collected with
JavaScript off too.

## Select elements

`result.css(selector)` returns matching `Element` objects in document order.
`result.css_first(selector)` returns the first match or `None`. Elements have
`tag`, `attrs`, `parent`, `children`, `text`, `css()`, and `css_first()`.
`parse_html(html)` returns the document root for any HTML string.

Selectors: type, `*`, `#id`, `.class`, `[a]`, `[a=v]`, `~=`, `|=`, `^=`,
`$=`, `*=`, descendant, `>`, and `,`. Other syntax raises `ValueError`. The
parser reads `result.text` offline. Do not query `text_only` results; they
are plain text. It
does not insert implied elements such as `tbody`.

## Search

`client.search(query, engine=..., max_results=...)` and
`session.search(...)` load the engine's results page through the same fetch
path, so `SessionConfig` proxy, consent, and profile settings apply. Engines
are `SearchEngine.BING` (default), `SearchEngine.DDG` and
`SearchEngine.GOOGLE`. Google needs `virtual_display=True` or a headed browser.

```python
from webskrap import SearchEngine, WebSkrapClient

async with WebSkrapClient() as client:
    result = await client.search("example domain", engine=SearchEngine.BING, max_results=5)
for hit in result.hits:
    print(hit.title, hit.url, hit.snippet)
```

`SearchResult.hits` is capped by `max_results`; `hits_total` counts the page.
Destinations are unwrapped from the engine's click redirects and deduplicated.
Some Google hits keep `google.com/goto` URLs after the 8-second resolution
budget. A bot challenge raises `WebSkrapError` with code `blocked`; nothing is
retried.

## Markdown, map and crawl

`result.markdown(main_content=True)` converts fetched HTML against the final
URL; it raises `ValueError` on a `text_only` result. `html_to_markdown(html,
base_url=...)` does the same for any HTML string. `main_content=False` keeps the whole body.

`client.map(url)` or `session.map(url)` returns a `MapResult`. It reads
robots.txt, the in-scope sitemaps it names, then the start page's links, and
guesses `/sitemap.xml` and `/sitemap_index.xml` only when robots.txt names
none. Only the start page is loaded, so listed URLs can be disallowed.
`stop_reason` is `None` or names the cap or failure, such as `limit`,
`deadline` or `robots_unreachable`.

`client.crawl(url)` returns a `CrawlResult`, capped by `max_total_chars`. To
stream a large crawl:

```python
async with session.crawl(url) as crawl:
    async for page in crawl:
        print(page.error or page.content)
print(crawl.stop_reason)
```

Crawls are breadth-first, one page at a time, and obey robots.txt and its
Crawl-delay (at most 30 s) before each fetch. Each redirect is checked before
it is sent; a refused hop yields a `CrawlPage` whose `error.code` is
`off_scope`, `robots` or `private_network`. An unreachable start robots.txt
yields one `robots_unreachable` error. Five `blocked` pages in a row stop the
crawl. `output` is `markdown` (default), `text` or `html`.

## Detection-sensitive pages

Headed Chrome is the strongest available mode for strict detection surfaces:

```python
config = SessionConfig(channel="chrome", headless=False)
```

For fingerprint-statistics or WebRTC leak-test pages, prefer native browser
controls over JavaScript patches:

```python
config = SessionConfig(
    channel="chrome",
    headless=True,
    profile_mode="locale",
    reduce_fingerprint_surface=True,
    virtual_display=True,
    webrtc_ip_handling_policy="disable_non_proxied_udp",
)
```

`profile_mode` sets how much of the `BrowserProfile` pages see:

- `"native"` (default): nothing. The browser shows its own identity.
- `"locale"`: locale, timezone, color scheme, reduced motion and extra headers.
  On Linux, locale and timezone come from the browser environment.
- `"full"`: also viewport, screen, device scale, touch and user agent, as
  WebSkrap 2.x did. Each override is a surface that a page can cross-check.

`device_scale_factor` (1 to 4, default None) renders more device pixels per
CSS pixel through `--force-device-scale-factor`, for sharper screenshots and
live views. WebSkrap scales the headless screen and the virtual display by
the same factor, so `screen` keeps its CSS size. Pages still see the new
`devicePixelRatio` and `resolution` media query, so leave it off on
detection-sensitive pages. It works without `profile_mode="full"`.

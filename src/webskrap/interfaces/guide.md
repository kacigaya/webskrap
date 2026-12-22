# WebSkrap guide

## Which tool

| Goal | Call |
| --- | --- |
| Find URLs for a topic | `search`, then `stealth_fetch` the hits worth reading |
| Read one page | `stealth_fetch` (preferred) or `fetch` |
| Read a page and follow its links | `stealth_fetch` with `include_links=true` |
| Read a long page | `stealth_fetch`, then repeat with `offset=next_text_offset` |
| List a site's URLs | `map`, then page with `next_offset`; filter with `contains` |
| Read several pages of one site | `crawl`, Markdown per page, capped in total |
| Release a warm fetch session | `fetch_session_close` |
| Click, type, log in, multi-step flow | `browser_open` -> `browser_snapshot` -> `browser_interact` -> `browser_wait_for` |
| See and interact with visual targets | `browser_open` -> `browser_view` -> `browser_mouse` |
| Check why something failed | `doctor` |

`fetch` and `stealth_fetch` use the same stealth browser. `stealth_fetch` adds
fingerprint, WebRTC, user-agent and persistent-profile control, and is the one
to reach for by default. Unnamed headless fetches with matching browser settings
can share Chromium while they overlap. Each gets its own cookies and storage.
The browser of the last unnamed fetch stays open for 30 seconds, so the next
matching fetch skips the launch. Only one idle browser is kept.
MCP fetch tools deny file downloads, so an attachment response saves nothing.
Headed and virtual-display fetches use separate browsers. An explicit
`user_data_dir` uses a separate browser and keeps its on-disk state.

`map` and `crawl` take one unnamed session per call. Headless calls share pooled
Chromium, and each call gets a fresh context, so no cookies or crawl state carry
over. A headed or virtual-display call launches its own browser, which costs
seconds. They take no `session` argument.

For repeated extraction, pass `session="crawl"` to either fetch tool. The
browser stays warm and cookies/storage are shared within that name.
Compatible headless fetches, named or not, share Chromium. Each name has its own
cookies and storage, and each unnamed fetch gets a fresh context. Closing one
name releases its context. Closing the last name releases Chromium, unless an
unnamed fetch is still running. A browser crash affects every fetch and name in
that browser. If Chromium cannot confirm context cleanup, that browser stops
accepting new fetches. Close its remaining names to release it.
Use the same profile and config on every call. `timeout_ms`, `decline_cookies`,
output options and `wait_until` may vary. Other changes are rejected until you call
`fetch_session_close(session="crawl")`. At most eight fetches run at once and
eight named fetch sessions stay open. A busy session cannot be closed. These
sessions end when the MCP server stops and are separate from `browser_*`
sessions. Persistent `user_data_dir` files survive closing.

Both fetch tools default to `domcontentloaded` and `resource_policy="all"`:
page scripts can see a blocked image or font, which a real browser never
blocks. `auto` skips images, fonts and media for text, which is faster on pages
that do not check. The two tools share warm sessions, so they share the
default. Explicit
`all`, `lite`, or `documents` policies take priority. Use `documents` only when
removing CSS preserves the required result. Use `ready_selector` for deferred
content. Reserve `networkidle`, screenshots and full snapshots for tasks that
need them. Cookie rejection stays on; disable it only for known pages where it
is unnecessary. Routing disables the HTTP cache and does not intercept
service-worker-owned requests.

Pass `ready_selector="#content"` to either fetch tool when the requested content
arrives later. It must become visible after consent dismissal; the wait uses
`timeout_ms` separately from navigation and may vary between warm-session calls.
Empty HTTP error bodies can make Chromium render its own error page. Fetch returns
that page's text or HTML, with the origin response's status, headers, and final URL.
DNS and TLS failures still raise `navigation` errors.

Known challenge and block pages return `blocked`, including HTTP 200 pages:

- Challenges: DataDome, Cloudflare "Just a moment", Akamai's sec-cpt page,
  Fastly's Client Challenge (a `/_fs-ch-*/script.js` loader), and AWS WAF's
  challenge or CAPTCHA action (`x-amzn-waf-action`).
- Blocks: DataDome's hard-block page inside its provider frame, Cloudflare's
  own error pages for codes 1005-1010, 1012, 1015 and
  1020, a site-styled Cloudflare 403 page that shows the response's Ray ID,
  and an Akamai edge page (`server: AkamaiGHost`, HTTP 400 or 403) with an
  Akamai reference number.

DataDome device checks, the Akamai sec-cpt page, Fastly's Client Challenge,
and the AWS WAF challenge action can reload the page from their own script. WebSkrap waits up to 15 seconds
for that reload and then reads the real page. It reports `blocked` if a challenge
or refusal remains. A plain 403, 404 or 202 without these provider markers is not a block: it
returns `ok: false` or `ok: true` as usual. The localized title of a block
page is never a signal.

`solve_cloudflare=True` (CLI `--solve-cloudflare`) handles Cloudflare's "Just
a moment" page, like Scrapling's option of the same name. It is off by default;
without it a Cloudflare challenge fails fast with `blocked`. With it, WebSkrap
waits on the challenge page. When Cloudflare draws its Turnstile checkbox, the
cursor wanders for 1.5 to 3 seconds, follows a curved path to the checkbox and
clicks with a mouse-like button hold. The checkbox position is read from the
widget's own DOM before each click. If the page has not cleared 20 seconds
later, WebSkrap clicks again, at most three times. The checkbox gets up to 60
seconds from when it first appears, on top of `timeout_ms`. Success is reported
only after the real page loads and no challenge is detected on it; otherwise
the call fails with `blocked`.

It works in headless, headed and `virtual_display` modes. A click only answers
the widget: Cloudflare still scores the browser and the exit IP, so a headless
browser or a flagged IP can still be refused. No token is read, copied or
injected, and no outside solving service is used. Other CAPTCHAs, such as
image and audio puzzles, are reported as `blocked` and never touched.

`solve_datadome=True` (CLI `--solve-datadome`) handles DataDome's slider
CAPTCHA. It is off by default; without it a DataDome CAPTCHA fails fast with
`blocked`. With it, WebSkrap waits on the CAPTCHA page. When DataDome draws
its slider, the cursor wanders for 3 to 5 seconds, moves to the handle, grabs
it and drags it onto the slot in 35 small moves: slow, then faster, then slow
again, with a little jitter. The handle and slot positions are read from the
CAPTCHA frame's DOM before each drag. If the page has not cleared 10 seconds
later, WebSkrap drags again, at most three times. The slider gets up to 60
seconds from when it first appears, on top of `timeout_ms`. Success is reported
only after the real page loads and no challenge is detected on it; otherwise
the call fails with `blocked`.

A drag only answers the slider: DataDome still scores the browser, the exit IP
and the gesture. A hard block has no slider and stays `blocked`. Headed and
`virtual_display` browsers passed in live runs; a headless browser can get the
hard block instead. No cookie or token is read, copied or injected, no outside
solving service is used, and DataDome's audio and image puzzles are never
touched.

Challenges can also be drawn over a page that already loaded, after a
single-page app's background request is refused. `browser_interact` takes the
`solve_*` flags for this. With `solve_datadome` or `solve_perimeterx` it clears
DataDome's slider or HUMAN's Press & Hold before acting and again when the click
point is covered. After such a solve it does not perform the action and returns
`challenge_solved`, because the refused request is not replayed: repeat the
action that triggered it, then this one. With `solve_cloudflare` or
`solve_recaptcha` it ticks a drawn checkbox, and the action runs. Python callers
use `session.solve_challenges(page)` at their own points; it returns `True` when
it solved a slider or Press & Hold.

`solve_perimeterx=True` (CLI `--solve-perimeterx`) handles the Press & Hold
challenge of HUMAN Security (formerly PerimeterX). It is off by default;
without it the challenge page fails fast with `blocked`. With it, WebSkrap
waits on the challenge page. When HUMAN draws its button, the cursor follows a
curved path to it, presses, and holds with a small hand tremor until the
button's progress fill is complete, then lets go. The button is read from the
challenge frame's DOM before each hold. If the page has not cleared 8 seconds
later, WebSkrap holds again, at most three times. The button gets up to 60
seconds from when it first appears, on top of `timeout_ms`. Success is
reported only after the real page loads and no challenge is detected on it;
otherwise the call fails with `blocked`.

A hold only answers the widget: HUMAN still scores the browser and the exit
IP. In live runs it refused every completed hold from a flagged IP, in every
browser mode, and accepted the first hold from a cleaner exit. No cookie or
token is read, copied or injected, and no outside solving service is used.

`solve_recaptcha=True` (CLI `--solve-recaptcha`) clicks the "I'm not a robot"
checkbox of reCAPTCHA v2 or hCaptcha on a page that blocks the site: a 403,
429 or 503 response that carries the widget. It is off by default; without it
such a page fails fast with `blocked`. With it, WebSkrap waits for the widget,
moves the cursor like a person and clicks the checkbox. When the provider
trusts the browser, the box ticks and the page's own callback continues to the
real page. If the page has not cleared 15 seconds later, WebSkrap clicks again,
at most twice within 60 seconds. When the provider opens an image challenge
instead, WebSkrap leaves it alone and the call fails with `blocked` at once.

For a checkbox inside a form, fill the form, then call `browser_solve_captcha`
(CLI `webskrap browser solve-captcha`) before you submit it. Its
`captcha.state` is `checked`, `challenge`, `gone`, `timeout` or `not_found`.

The click only answers the checkbox: the provider still scores the browser and
the exit IP, and a datacenter IP usually gets the image challenge. reCAPTCHA
v3 and invisible widgets have no checkbox and are not handled. No token is
read, copied or injected, and no outside solving service is used.

Use them responsibly: only on sites whose terms and applicable law allow
automated access, and at a polite rate. Passing a challenge does not grant
permission to collect data you may not collect.

`profile_mode="native"` keeps the browser's own identity across documents and
workers. `virtual_display=True` runs headed on Xvfb (Linux), CoreGraphics
(macOS), or a preconfigured Virtual Display Driver monitor (Windows). The
last two need a logged-in desktop and share it with other apps.
This avoids headless-specific values without replacing JavaScript APIs.
It does not guarantee that a site will accept the browser or its exit IP.

`profile_mode="full"` emulates a device for layout and compatibility tests.
For a recognized user-agent platform, it also sets the document's
`navigator.platform`. Desktop profiles resize the browser window to fit the
viewport where Chromium supports `Browser.setContentsSize`. Full emulation
does not replace every host value: workers keep their native platform, shared
workers keep their native user agent, and cross-process iframes keep their
real screen and pixel ratio. Prefer native mode when these values must agree.
`mask_headless_user_agent=True` changes the browser-wide UA but removes
high-entropy client hints in Chromium. It is not equivalent to headed mode.

The hint depends on the kind. For a block, change the exit IP or try
`virtual_display=True`. For a challenge, try `virtual_display=True`, headed
mode, or a persistent `user_data_dir`. Where a virtual display can start, the
hint names `virtual_display=True` first. Errors carry no page text, IP addresses,
Ray IDs or reference IDs. Detection cannot identify every challenge or
guarantee that later interactions will succeed. Stop automatic retries on
`blocked`.

DataDome detection reads the active cross-origin frame. That frame can move
from a device check to a CAPTCHA or refusal while its parent's `src` stays
unchanged. A refusal has no CAPTCHA to complete. For a manual challenge,
use a headed persistent browser and keep its profile and proxy. Complete the
CAPTCHA yourself on that display, then continue in the same session. A remote
host needs a desktop connection; Xvfb alone does not provide one. Load all
resources when a person must see a CAPTCHA. The `lite` and `documents`
policies intentionally block resources that its widget can need.

Some sites refuse a datacenter exit IP whatever the browser does. There, only a
residential or mobile exit IP helps.

`search` loads Bing's results page (`engine="bing"`, the default),
DuckDuckGo's HTML page (`engine="ddg"`) or Google's (`engine="google"`) in the
same stealth browser and returns the organic hits with their click-tracking
unwrapped. Google answers a headless browser with its reCAPTCHA, so use it with
`virtual_display=True` or `headless=False`. Google throttles its result links, so after an 8-second budget some Google hits stay `google.com/goto` links. Some exit
addresses get a bot challenge from DuckDuckGo; that is the `blocked` error, and
the answer is the other engine, a persistent `user_data_dir`, or another exit
IP, not a retry.

## A session, start to finish

1. `browser_open(url=...)` -- starts or reuses a detached headless Chromium.
2. `browser_snapshot()` -- returns the accessibility tree with `[ref=eN]` handles.
   Iframe content has refs like `f12345e15`.
3. `browser_interact(action="fill", target="e12", values=["hello"])`.
4. `browser_wait_for(text="Welcome")` -- not another snapshot.
5. Use `browser_find(text="Next action")` for the next control. Read a snapshot
   only when you need broader context.
6. `browser_close()` -- deletes the profile. Open with `keep_data=true` to keep
   cookies and logins for the next open; `delete_data=true` then deletes them.

Headless only over MCP. Every tool acts on the session's current tab.
`browser_tabs(action="list")` shows the tabs; `new` (with an optional `url`)
opens one, `select` with an `index` makes an older one current, and `close`
closes the current one or the one at `index`. A popup becomes current until
it closes.

## Vision and coordinate input

`browser_view(session="visual")` returns an inline `image/png` image block,
a text block with metadata, and the same metadata in `structuredContent`:
`url`, `title`, `width`, `height`, `scroll_x`, `scroll_y`, `mime_type`, and
`coordinate_system: "viewport-css-pixels"`. It writes no file. Use it with an
image-capable model and client; `browser_screenshot` remains the file/export tool.

Open with `browser_open(session="visual", url=...)`, inspect
`browser_view(session="visual")`, then call:

```json
{"action": "click", "x": 120, "y": 80, "session": "visual"}
```

with `browser_mouse`. Choose coordinates from the observed target. For a focused
input, `browser_insert_text(text="hello 世界", session="visual")` inserts literal
text; `browser_press(key="Enter", session="visual")` sends a key. Insertion emits
an input event, not individual keydown/keyup events. Use `browser_interact` with
`action="type"` when a control requires individual keystrokes.

Mouse actions are `click`, `dblclick`, `move`, `scroll`, and `drag`. All require
`x` and `y`. `button` is `left` (default), `middle`, or `right`, for click,
double-click, or drag only. Drag also requires `end_x` and `end_y`. Scroll accepts
`delta_x` and `delta_y` in CSS pixels, targeting the element under the pointer;
positive `delta_y` scrolls down. Invalid, non-finite, unused, or out-of-viewport
arguments return a `usage` error before mouse input is sent.

Use the original PNG dimensions: each image pixel is one CSS pixel, independent
of device scale. `(0,0)` is the viewport's top-left. Map any resized preview back
to `width`/`height`, and do not add scroll offsets. Full-page screenshots do not
share this mouse coordinate mapping.

Prefer refs/selectors for identifiable controls. Coordinate clicks hit whatever
is visible at the point. After an action, wait for the expected change, then take
a fresh view before choosing more coordinates. Wheel input can finish after the
call returns. Run dependent actions sequentially in each session. The image
shows the page, including canvas and frames, not browser chrome, OS dialogs,
or a live desktop stream. Headless rendering needs no Xvfb.

## What each call returns

| Tool | Keys |
| --- | --- |
| `fetch`, `stealth_fetch` | `url`, `final_url`, `status`, `ok`, `title`, `headers`, `text`, `text_length`, `text_offset`, `text_truncated`, `next_text_offset`, `links`, `links_total`, `links_truncated`, `elapsed_ms`, `cookie_notice_declined` |
| `search` | `query`, `engine`, `url`, `final_url`, `status`, `ok`, `hits` (`title`, `url`, `snippet`), `hits_total`, `hits_truncated`, `elapsed_ms`, `cookie_notice_declined` |
| `browser_open` | `session`, `pid`, `port`, `reused`, `chromium_sandbox`; with `url`, also the `browser_goto` keys |
| `browser_goto` | `status`, `url`, `title`, `blocked` (null or `code`, `provider`, `kind`, `hint`), `cookie_notice_declined` with `decline_cookies=true` |
| `browser_text` | `url`, `title`, `text`, `text_length`, `text_offset`, `text_truncated`, `next_text_offset`; with `pattern`: `matches` (`line`, `text`, `before`, `after`), `matches_total`, `matches_truncated`, `text_length` |
| `browser_find` | Snapshot window fields plus `matches_total`, `matches_truncated` |
| `browser_snapshot` | `url`, `title`, `snapshot`, `snapshot_length`, `snapshot_offset`, `snapshot_truncated`, `next_snapshot_offset` |
| `browser_interact`, `browser_press`, `browser_mouse`, `browser_insert_text` | `url`, `title` |
| `browser_wait_for` | `url`, `title`, `matched` |
| `browser_solve_captcha` | `url`, `title`, `captcha` (`provider`, `state`: `checked`, `challenge`, `gone`, `timeout`, `not_found`) |
| `browser_eval` | `result`, `result_length`, `result_truncated`, and `result_json` when clipped |
| `browser_watch` | `url`, a private live viewer link with optional `allow_scroll` or `allow_control`, and `expires_in_s` (15 minutes). Open the session with `device_scale_factor=2` for a sharper view. |
| `browser_view` | Inline PNG plus `url`, `title`, `width`, `height`, `scroll_x`, `scroll_y`, `coordinate_system`, `mime_type` |
| `browser_screenshot` | `url`, `title`, `path`, and `clip` with `target` |
| `browser_close` | `closed` |
| `browser_list` | `sessions` |
| `map` | `url`, `entries` (`url`, `source`, `lastmod`), `total`, `offset`, `next_offset`, `truncated`, `stop_reason` |
| `crawl` | `pages` (`url`, `final_url`, `depth`, `status`, `title`, `content`, `truncated`, `error`), `stop_reason` |
| `browser_tabs` | `tabs` (`index`, `url`, `title`, `current`); `new` with a `url` adds `status`, `url`, `title` |

## Cost

| Lever | Effect |
| --- | --- |
| `max_chars` | Defaults to 8000 characters. Use offsets to read more. |
| `offset` | Pages text or snapshots. Fetch tools navigate again; session text stays open. |
| `resource_policy="lite"` | Skips images, fonts and media. |
| `text_only=true` | Readable text instead of markup. On by default. |
| `markdown=true` | Markdown instead of markup, windowed like text. Overrides `text_only`. |
| `depth` | Defaults to 6; use null for unlimited snapshot depth. |
| `include_links=false` | On by default; links cost more than the text on some pages. |
| `max_results` | A search returns 10 hits by default; `hits_total` says how many the page had. |
| `limit` (`map`) | 200 URLs per page, at most 5,000. Discovery always runs to 5,000 URLs or `max_seconds`. |
| `max_pages` (`crawl`) | 10 pages by default, at most 25. `max_chars` per page defaults to 2,000, at most 8,000. |
| Output cap | `map` and `crawl` stop before their result (structured JSON plus its text copy) passes 64 KiB and report `stop_reason: output_cap`. |

## When it fails

| Code | Do this |
| --- | --- |
| `no_session` | `browser_open` first. |
| `session_unreachable` | `browser_close`, then `browser_open`. |
| `stale_ref` | Find again; the node was removed or its document changed. |
| `timeout` | Raise `timeout_ms`, weaken `wait_until`, or `browser_wait_for` first. |
| `navigation` | Check the URL and that the host resolves. |
| `browser_launch` | Run `webskrap install`. Fetch and search already fall back from `chrome` to Edge and bundled Chromium. |
| `sandbox` | Check user namespaces and AppArmor for the browser executable; restore sandbox support. |
| `path_rejected` | Paths are relative to a confined root. |
| `private_network` | A redirect or script navigation reached a private or local address, so the page was not returned. Use a public URL. The operator can set `WEBSKRAP_ALLOW_PRIVATE_NET=1` on the server. |
| `blocked` | A challenge or block page loaded. Follow the hint: `virtual_display=True`, another exit IP, or a persistent `user_data_dir`. For Cloudflare's checkbox, `solve_cloudflare=True`; for DataDome's slider, `solve_datadome=True`; for HUMAN's Press & Hold, `solve_perimeterx=True`; for a reCAPTCHA or hCaptcha checkbox, `solve_recaptcha=True`. If the hint says the flag was on and did not clear it, do not retry with it. |
| `challenge_solved` | A DataDome slider or HUMAN Press & Hold covered the page and was solved, so the action was not performed. The refused request was not replayed: repeat the action that triggered it, then this one. |
| `usage` | Re-read the argument's documented values. |

## Limits

Screenshots are written under `./webskrap-output` and persistent profiles under
`~/.webskrap/profiles` (`WEBSKRAP_OUTPUT_DIR` and `WEBSKRAP_MCP_PROFILE_DIR` move
those roots). Absolute paths and traversal are rejected. The sandbox switch is an
environment variable and never a tool argument, so a page cannot argue a model
into disabling it. The only CAPTCHA handling is the opt-in Turnstile click, DataDome slider drag, HUMAN Press & Hold and reCAPTCHA/hCaptcha checkbox click; no
login-wall bypass. Use it responsibly.

`fetch`, `stealth_fetch`, `search`, `map` and `crawl` refuse private and local targets
unless the server runs with `WEBSKRAP_ALLOW_PRIVATE_NET=1`. The guard judges each host by
the addresses it resolves to. It judges every page navigation and redirect. On
Chromium builds without Local Network Access, it also judges every request of the
page, its iframes and workers. On Chrome 158 and later, Chromium blocks the other
requests itself. The server resolves names itself and fails closed: a name that
does not resolve, or does not answer within 2 seconds, is refused. Answers are
cached for 60 seconds. A blocked main-frame hop raises `private_network`; a
blocked iframe fails without failing the page. Limits: `browser_*` sessions check
only the URL they open. DNS rebinding can change the answer after the check. With
a proxy, the server still resolves names, so the proxy may reach another address.
Blind requests (an image or a no-CORS request) to a private address are not
verified on Chrome 158 and later.

## Python batch fetching

Use `await client.fetch_many(urls)` for a finite batch. It runs URLs in order
with one browser and returns a list of `FetchResult` objects. Cookies and storage
are shared within the batch. The browser closes after success, error, or
cancellation. Empty batches do not launch a browser. The first page error raises
and stops the batch; no partial list is returned. Ordinary HTTP errors remain
results with `ok=False`.

Separate batches and `client.fetch()` calls use fresh sessions. An explicit
`user_data_dir` can still share state on disk. For large inputs, per-page options,
or state across batches, use `client.session()` and `session.fetch()`. Close the
session after use. Use separate sessions for unrelated callers.

## Targeted accessibility reads

Use `browser_find(text="Save changes")` when you know the accessible name.
It returns matching semantic lines and ancestor paths in `snapshot`, plus
`matches_total` and `matches_truncated`. Pass a returned ref to
`browser_interact(action="click", target="e15")`.

Use exactly one of `text` (case-insensitive substring) or `regex` (Python
syntax, such as `(?i)save`). Searches cover names, roles, states, visible text
and non-password field values. They exclude link URL metadata and structural
refs. Link URLs are JSON-quoted to keep them on one snapshot line. Regex has
a 200-character limit and a two-second worker timeout per frame. `max_matches` defaults to 20 and
accepts 1 through 50. No matches returns an empty snapshot.

`browser_snapshot(target="e15", depth=2)` reads one subtree. A unique CSS
selector also works in the main frame. Scoped depth starts at that element.
Omit target to read the page. Depth 0 or null means unlimited.
`boxes=true` adds `[box=x,y,width,height]` in top-level viewport CSS pixels,
rounded to integers. Boxes cost text and layout reads; request them only when
needed. Offscreen boxes can have negative coordinates.

Both tools keep the existing snapshot character-window fields. Use
`max_chars`, then repeat the same request with `next_snapshot_offset` if needed.
Offsets describe the current DOM, not a cached version. A window may split a
line or ref; read its continuation before using it. Find's match count precedes
character truncation. Ancestor paths can include gaps in siblings.

Refs identify DOM nodes, including across repeated reads and SPA updates that
keep those nodes. Removed nodes and navigation make refs stale. Actions do not
attach snapshots. Wait for the expected state, then request only the context
needed for the next action. Password input values are omitted. Other visible
field values and page text can contain sensitive data; these tools are not a
secret scanner.

Snapshots use isolated-world DOM reads, not Chromium's native accessibility
domain. Common role/name rules are supported; this is not a complete browser
accessibility audit. Open Shadow DOM and available same-site/cross-site frames
are walked. Closed shadow roots and frames nested inside an out-of-process
frame keep the existing driver limits. CSS scope selectors do not pierce
shadow roots; use a returned ref there. No incremental cache or diff is kept.

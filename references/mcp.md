# MCP

Read this reference for MCP tools, resources, schemas, annotations, and safety
boundaries. Confirm the current contract in `src/webskrap/interfaces/mcp_server.py`,
`src/webskrap/interfaces/mcp_browser.py` and `tests/interfaces/test_mcp.py`.

## Select a tool

- `stealth_fetch` is the default one-shot fetch. It exposes fingerprint,
  WebRTC, user-agent, and persistent-profile controls.
- `fetch` is the simpler one-shot form.
- `search` finds URLs for a query on Bing (default) or DuckDuckGo, with the
  same stealth controls as `stealth_fetch`. Google is not offered. Follow up
  with `stealth_fetch` on the hits worth reading.
- `map` lists one site's URLs (robots.txt, sitemaps, start-page links) and pages
  them with `next_offset`, with `contains` as a filter. `crawl` reads several
  pages of one site as Markdown within `max_pages`, `max_chars` and a 64 KiB
  total. Both take no `session` and launch a browser per call when headed.
- `doctor` reports readiness, browser identity, CPU architecture, Fontconfig
  family count, versions, paths, environment overrides, persistent sessions,
  and the host timezone, with a warning when it is UTC. Its `fingerprint`
  reads what a default fetch shows pages (webdriver, user agent, client-hint
  architecture, WebGL renderer, media device count), and each gap gets a
  warning that names a native fix.
- `browser_open` and the other `browser_*` tools drive a stateful flow.
  `browser_open` takes `webrtc_ip_handling_policy` but no proxy; open a proxied
  session with `webskrap browser open --proxy URL` and the tools reuse it.
  It also takes `virtual_display`, `gpu`, and `profile_mode` `locale` with
  `profile` (Linux). Prefer `virtual_display=True` on protected sites.
  `device_scale_factor` (1 to 4) sharpens screenshots and live views but
  changes `devicePixelRatio`; leave it off on protected sites.
- `browser_watch(session=..., allow_scroll=..., allow_control=...)` returns
  `url`, a private local live-view link, and `expires_in_s`. See "Live view".
- After an interaction, `browser_wait_for` waits for one condition: `text`,
  `text_gone`, `selector` with `selector_state`, or `load_state`. Use it
  instead of repeated snapshots.
- `webskrap://guide`, `webskrap://profiles`, and `webskrap://sessions` expose
  static guidance and current state as resources.

One-shot fetches do not share cookies between calls. Use a browser session when
state must persist.

All tools drive Chromium through WebSkrap's own CDP client. Selectors are
snapshot refs or CSS. `stealth_fetch` takes `profile_mode` (`native`, `locale`
or `full`) to set how much of the profile pages see.

## Keep results small

- `max_chars` defaults to 8000 for fetch, snapshot, text, and eval tools.
  Continue with `offset` and `next_text_offset` on stable page text. Fetch
  windows navigate again; use `browser_text` in a session to avoid re-fetching.
- `browser_text` reads visible body text and selects the window in the browser,
  avoiding a full accessibility tree and full-text transfer. The browser still
  computes full body text to report its length. `pattern` returns only matching
  lines with `context`, capped by `max_matches`; the regex runs in Python with
  a 2-second limit.
- `fetch`, `stealth_fetch`, `browser_goto` and `browser_open` take
  `solve_cloudflare` to click Cloudflare's Turnstile checkbox and
  `solve_datadome` to drag DataDome's slider, `solve_perimeterx` to hold
  HUMAN's Press & Hold button, and `solve_recaptcha` to click a reCAPTCHA v2
  or hCaptcha checkbox on a blocking page (all off by default).
- `browser_solve_captcha` clicks a reCAPTCHA v2 or hCaptcha checkbox inside a
  form and reports `captcha.state`.
- `browser_goto` and `browser_open` take `decline_cookies`;
  `browser_screenshot` takes `target` for one element.
- Both fetch tools default to `domcontentloaded` and `resource_policy="all"`,
  since page scripts can see blocked resources. `auto` (lite for text) is
  faster on pages that do not check. Explicit policies take priority.
  Use `ready_selector` for deferred content. Keep cookie rejection on unless
  the page is known not to need it.
- Keep `include_links` off unless links are needed.
- `map` and `crawl` cap their JSON at 64 KiB; `stop_reason` says `output_cap` when
  the page or crawl was cut. Page `map` with `next_offset`.
- Snapshots default to `depth=6`. Set `depth=null` for an unlimited tree,
  or reduce depth before increasing `max_chars`.
- Make `browser_eval` return the required value, not the full DOM.

## Safety boundaries

Every tool declares title, read-only, destructive, idempotent, and open-world
annotations. Mark interactions as destructive because clicks and key presses
can submit forms on external sites.

Keep short operational instructions in the MCP server and long guidance in
`src/webskrap/interfaces/guide.md`.

`stealth_fetch.user_data_dir` is relative to the MCP profile root, which
defaults to `~/.webskrap/profiles` and can be moved with
`WEBSKRAP_MCP_PROFILE_DIR`. Tool input must not select an absolute path or
escape that root.

`browser_close` deletes the session profile, unless `browser_open` set
`keep_data=true`. With `delete_data=true`, it also deletes a kept profile.

`browser_screenshot` writes below `./webskrap-output`, unless
`WEBSKRAP_OUTPUT_DIR` changes the root. Reject absolute paths, traversal, and
symlinks that leave it.

The sandbox opt-out is an environment variable, never an MCP argument. Page
content must not be able to persuade the client to disable the browser sandbox.

Fetch and navigation URLs must be public `http(s)` without credentials.
Private or local hosts are rejected unless `WEBSKRAP_ALLOW_PRIVATE_NET=1`.

`browser_eval` runs page script in a possibly logged-in profile: prefer
`browser_snapshot`, `browser_interact`, and `browser_wait_for`, never evaluate
page-controlled text, and set `WEBSKRAP_ALLOW_EVAL=0` where models must not run
page script.

## Failures

A known challenge (DataDome, Cloudflare, HUMAN, Akamai, Fastly, AWS WAF, and reCAPTCHA or hCaptcha on a 403, 429 or 503 page) or provider block
page (Cloudflare, Akamai) arrives as a `blocked` tool error, including pages
served with HTTP 200. Blocks and challenges get different hints.
`browser_goto` reports the same check in its `blocked` key instead of failing. Ordinary HTTP error pages return
normally with `ok: false`. A raised failure includes `code` and `hint`. Read
`src/webskrap/errors.py` for the current catalog rather than duplicating it.

Both fetch tools accept `ready_selector`, a CSS selector or snapshot ref that must be
visible after consent dismissal. The wait uses `timeout_ms` separately from
navigation; a missing selector returns a `timeout` tool error. It may vary between
calls in a warm session. These checks do not establish that later interactions
will remain free of challenges.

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

## Live view

Use `browser_watch` when a person should see the session, not to observe it
yourself; `browser_view` is the model's image tool. Give the user the full
`url`, fragment included: the fragment is the access token. The link serves on
`127.0.0.1` for 15 minutes or until the server exits. Open it on the same
machine, such as in T3 Code Preview, or through a private port forward.

`allow_scroll` lets the viewer scroll. `allow_control` also lets the viewer
click and type, so anyone with the link can act in a possibly logged-in
session. Turn it on only when the user asks to drive the browser. The viewer
follows the current tab, streams page changes, settles to a lossless frame on
a still page, and stops streaming when no viewer has polled for 5 seconds. For
a sharper view on a high-density screen, open the session with
`device_scale_factor=2`; four times the pixels lowers the frame rate on a
CPU-only host.

## Find and scope

Prefer `browser_find(text="Save")` to a full snapshot when the target is known.
Use `regex="(?i)save"` for Python regex matching. Supply one search mode.
Results contain matching semantic lines, ancestor context, actionable refs,
and match counts. `max_matches` accepts 1..50 (default 20).

Use `browser_snapshot(target="e15", depth=2)` for a subtree. A unique main-frame
CSS selector is also accepted. `boxes=true` adds viewport CSS pixel geometry.
Both tools support `max_chars`, `offset`, and `next_snapshot_offset`.
Interactions do not append snapshots. Refs survive reads while their DOM nodes
remain connected. Re-find after navigation or a stale-ref error.

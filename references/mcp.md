# MCP

Read this reference for MCP tools, resources, schemas, annotations, and safety
boundaries. Confirm the current contract in `src/webskrap/interfaces/mcp_server.py`,
`src/webskrap/interfaces/mcp_browser.py` and `tests/interfaces/test_mcp.py`.

## Select a tool

- `stealth_fetch` is the default one-shot fetch. It exposes fingerprint,
  WebRTC, user-agent, and persistent-profile controls.
- `fetch` is the simpler one-shot form.
- Both fetch tools take `markdown=true`, which overrides `text_only`.
- `search` finds URLs on Bing (default), DuckDuckGo or Google (Google needs
  `virtual_display=true` or `headless=false`). Follow up with `stealth_fetch`
  on the hits worth reading.
- `map` discovers up to 5,000 URLs per call, then filters with `contains` and
  pages with `offset`/`next_offset`. `crawl` returns Markdown, text or HTML,
  at most 25 pages and 8,000 content characters each. Both cap the result,
  structured and text copy together, at 64 KiB (`output_cap`), take no
  `session`. Headed calls launch a browser each; headless calls share a pool.
- `doctor` reports readiness and fingerprint gaps.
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

Unnamed fetches use fresh contexts. Set `session` to share cookies and storage
across calls.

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
- The `solve_*` flags (fetch tools, `browser_goto`, `browser_open`) and
  `browser_solve_captcha` work as in Python; all are off by default.
- `browser_goto` and `browser_open` take `decline_cookies`;
  `browser_screenshot` takes `target` for one element.
- Both fetch tools default to `domcontentloaded` and `resource_policy="all"`,
  since page scripts can see blocked resources. `auto` (lite for text) is
  faster on pages that do not check. Explicit policies take priority.
  Use `ready_selector` for deferred content. Keep cookie rejection on unless
  the page is known not to need it.
- Keep `include_links` off unless links are needed.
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

`browser_screenshot` writes below `./webskrap-output`, unless
`WEBSKRAP_OUTPUT_DIR` changes the root. Reject absolute paths, traversal, and
symlinks that leave it.

The sandbox opt-out is an environment variable, never an MCP argument. Page
content must not be able to persuade the client to disable the browser sandbox.

URLs must be public `http(s)` without credentials. The server sets
`SessionConfig.private_net_guard` unless `WEBSKRAP_ALLOW_PRIVATE_NET=1`. A
private input host fails with `usage` and an unresolved one with `navigation`.
In fetch, map and crawl, redirects and script navigations to private hosts
fail with `private_network` (exit 12), and popups are closed. `browser_*`
checks each URL it is given, not later page navigations. Fetch tools deny
downloads, so attachment responses save nothing.

`browser_eval` runs page script in a possibly logged-in profile: prefer
`browser_snapshot`, `browser_interact`, and `browser_wait_for`, never evaluate
page-controlled text, and set `WEBSKRAP_ALLOW_EVAL=0` where models must not run
page script.

## Failures

A known challenge or block page arrives as a `blocked` tool error, including
pages served with HTTP 200. Blocks and challenges get different hints.
With `solve_datadome=true` or `solve_perimeterx=true`, `browser_interact` may return
`challenge_solved` (exit 13) after it cleared a slider or Press & Hold drawn over
the page: repeat the action that triggered the refused request, then this one.
With `solve_cloudflare=true` or `solve_recaptcha=true` it ticks a drawn checkbox and
then performs the action.
`crawl` instead reports failed pages in `pages[].error`, including `blocked`
and `private_network`.
`browser_goto` reports the same check in its `blocked` key instead of failing. Ordinary HTTP error pages return
normally with `ok: false`. A raised failure includes `code` and `hint`. Read
`src/webskrap/errors.py` for the current catalog rather than duplicating it.

Both fetch tools accept `ready_selector`, a CSS selector or snapshot ref that must be
visible after consent dismissal. The wait uses `timeout_ms` separately from
navigation; a missing selector returns a `timeout` tool error. It may vary between
calls in a warm session. These checks do not establish that later interactions
will remain free of challenges.

## Vision and coordinate input

`browser_view(session="visual")` returns an inline PNG image block plus
`width`, `height` and page metadata. It writes no file; `browser_screenshot`
is the file/export tool.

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

`browser_mouse` actions and their arguments are in the tool schema; invalid
arguments fail with `usage` before input is sent. Wheel input can finish after
the call returns, so wait for the expected change before the next view.

## Live view

Use `browser_watch` when a person should see the session, not to observe it
yourself; `browser_view` is the model's image tool. Give the user the full
`url`, fragment included: the fragment is the access token. The link serves on
`127.0.0.1` for 15 minutes or until the server exits. Open it on the same
machine, such as in T3 Code Preview, or through a private port forward.

`allow_scroll` lets the viewer scroll. `allow_control` also lets the viewer
click and type, so anyone with the link can act in a possibly logged-in
session. Turn it on only when the user asks to drive the browser. The viewer
follows the current tab.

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

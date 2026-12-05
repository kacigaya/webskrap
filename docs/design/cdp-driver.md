# Own CDP driver

Status: the only driver since 3.0. Patchright and Playwright are removed.

## Goal

WebSkrap 2.x drove Chromium through Patchright, a patched Playwright. This
project replaced that stack with WebSkrap's own Chrome DevTools Protocol (CDP)
client, in stages. Each stage must match Patchright on detection before the
next stage starts.

Reasons:

1. Fewer dependencies. The driver needs no Playwright, no Patchright, no
   Node.js process, and no WebSocket library.
2. Full control of every CDP command that the browser receives.
3. No wait for Patchright to follow each Playwright release.

## Stages

1. CDP core and a one-shot fetch backend. **Done on this branch.**
2. Measure against Patchright on the same host and IP. **Done; see below.**
3. Port persistent browser sessions. **In progress; see the stage 3 plan.**
4. Remove Playwright and Patchright in v3.0.0. **In progress; see the v3 plan.**

Stop at the first stage that does not match Patchright on detection.

## Stage 3 plan

`webskrap browser open` already starts Chromium itself with
`--remote-debugging-port`. Each later command is a new process that attaches,
acts on the current page, and detaches. Only the attach step and the page
operations change. The launch, profile, and session state stay as they are.

A new process cannot reattach to a pipe, so sessions use a WebSocket on the
loopback port. The browser already listens there today. The client is a small
RFC 6455 implementation on `asyncio` streams. It sends no `Origin` header, so
`--remote-allow-origins` stays unset.

The driver is chosen at `browser open --driver cdp` and stored in the session
state. Every later action uses that driver, because snapshot refs from one
driver do not resolve in the other. Patchright stays the default.

1. **3a: attach and page operations. Done.** WebSocket transport. Attach to the
   last page target. Navigation, history, reload, text, main-world `eval`,
   view, screenshot, key press, text insertion, mouse, and waits for text,
   CSS selectors, and load states. Raw Patchright calls in `browser_cli.py`
   and `mcp_server.py` move into `browser_session` functions, so call sites
   do not depend on the driver.
2. **3b: snapshot and element actions. Done.** Build the snapshot with a DOM walk
   in an isolated world, as Playwright's injected script does, and map each
   listed element to its `backendNodeId` with `DOM.describeNode`. Refs are
   `e<backendNodeId>`. They stay valid while the node lives and across
   connections, with no marker written into the page. Port the element
   actions, including the human cursor path and keystroke timing from
   `human.py`, to `Input.dispatch*` events.

   `Accessibility.getFullAXTree` was measured first and rejected. Once it
   runs, Chromium keeps its accessibility mode on: a 3000-button DOM burst
   took 136 to 145 ms instead of 122 to 128 ms (median of 5, 4 runs).
   `Accessibility.disable` did not restore it, and it sometimes survived a
   navigation. A page can time that, so the domain stays unused.
3. **3c: MCP and search. Done.** Add a `driver` option to the MCP `browser_open`
   tool and to `search`. Run `scripts/driver_parity.py` again with sessions.

Each step ends with tests, the full pipeline, and a commit. Measure
`Accessibility.getFullAXTree` for detection before 3b ships, because neither
Patchright nor Playwright uses that domain.

## v3 plan

v3.0.0 drives Chromium only through WebSkrap's own CDP client. Decisions:

- **Browser install.** `webskrap install` downloads Chrome for Testing, the
  build Google publishes for automation, for Linux (x64 and ARM64), macOS and
  Windows. Installed Chrome and Edge channels keep working.
- **Windows.** Windows launches with a loopback debugging port and attaches
  with the WebSocket client. Linux and macOS keep the debugging pipe.
- **Features.** Cookie-banner dismissal, proxy credentials, `storage_state`,
  and profile emulation (viewport, user agent, locale, timezone, media) move
  to CDP. The `firefox` and `webkit` browsers, the `driver` option and the
  `patchright_*` options go away.
- **Python API.** `WebSkrapClient`, its sessions, `fetch` and `search` keep
  their names and arguments. Playwright objects, such as
  `WebSkrapSession.context` and `Page` arguments, are replaced by CDP ones.

Phases, each ending with tests, the full pipeline and a commit. Phases 1 to 5
are done:

1. Launch: the Chrome for Testing installer, executable lookup, and the
   Windows port launch.
2. Client: `WebSkrapClient` and `WebSkrapSession` on CDP, with profile
   emulation, proxy credentials, `storage_state`, JavaScript and service
   worker switches, consent dismissal, and the human click and type helpers.
   Warm MCP fetch sessions run on it.
3. Sessions, CLI and MCP: CDP only; the driver options are removed.
4. Doctor and diagnostics on CDP.
5. Remove the dependencies, port the tests, and update the documentation,
   with a 2.x to 3.0 migration guide.
6. Parity runs, review, pull request, release.

## Package layout

| Package | Responsibility |
| --- | --- |
| `driver/` | CDP connection, transports, page setup, DOM actions, and snapshots |
| `browser/` | Browser discovery, process lifecycle, persistent sessions, and navigation |
| `display/` | Virtual display backends: Linux Xvfb, macOS CoreGraphics, Windows Virtual Display Driver |
| `scraping/` | Python client, fetch sessions, search, and result models |
| `challenges/` | Challenge detection and opt-in handling |
| `config/` | Session configuration, profiles, and value parsing |
| `interfaces/` | CLI commands and MCP tools |
| `security/` | URL policy, path confinement, and process identity |

```text
src/webskrap/
├── __init__.py     # Public Python API
├── errors.py       # Shared error types and codes
├── py.typed
├── browser/       # Browser discovery, process lifecycle, sessions, navigation
├── challenges/    # Challenge detection and opt-in handling
├── config/        # Session settings, profiles, and value parsing
├── driver/        # CDP connection, launch, targets, page setup, snapshots
├── display/       # Virtual displays: Linux Xvfb, macOS CoreGraphics, Windows
├── interfaces/    # CLI, MCP tools, and the MCP guide resource text
├── scraping/      # Client, fetch sessions, search, result models, HTML parsing
└── security/      # URL policy, path confinement, and process identity
```

Import public symbols from `webskrap`. The former flat internal modules
(`webskrap.client`, `webskrap.models`, `webskrap.cdp`, and others) are gone.
CLI commands and MCP tool names remain unchanged. Tests mirror the package
layout. Tests that call third-party sites live in `tests/live/`.

## Design

`src/webskrap/driver/cdp.py` owns the connection, event routing, and page
commands. `src/webskrap/driver/launch.py` starts and closes Chromium.
`src/webskrap/driver/targets.py` attaches to running browsers and tracks tab
selection. `src/webskrap/browser/session_state.py` owns the state files and
locks for named sessions. `src/webskrap/browser/process.py` checks process
identity and stops browser process trees.

The driver uses the following mechanisms.

- **Transport.** On Linux and macOS, Chromium starts with
  `--remote-debugging-pipe`. It reads
  NUL-terminated JSON on file descriptor 3 and writes on descriptor 4.
  `os.posix_spawn` maps the descriptors. The browser opens no TCP port, so no
  other local process can attach. Windows cannot map the descriptors, so there
  Chromium opens a loopback debugging port and WebSkrap attaches with its own
  WebSocket client.
- **Connection.** `CDPConnection` sends commands with increasing ids, matches
  replies, and routes events by session id and method. When the pipe closes,
  all pending commands fail with a launch or sandbox error.
- **Pages.** `CDPBrowser.new_page` creates a target and attaches to it with a
  flat session.
- **Scripts.** `CDPPage.evaluate` runs `Runtime.evaluate` in an isolated
  world. It keeps one world per document and makes a new one after a
  navigation destroys the old one. The driver never sends `Runtime.enable` or
  `Console.enable`. Page code cannot see or patch the objects that the scripts
  use. The page's Content Security Policy does not block these scripts.
- **Launch flags.** The command line is short: the pipe, the profile, first-run
  suppression, `--disable-field-trial-config`, and
  `SessionConfig.browser_args()`. That includes
  `--disable-blink-features=AutomationControlled`, because no driver patch
  hides `navigator.webdriver`.

`src/webskrap/scraping/client.py` owns `WebSkrapClient`.
`src/webskrap/scraping/session.py` owns `WebSkrapSession`. `src/webskrap/driver/cdp_setup.py` prepares every page before it navigates:

- `Emulation` and `Network.setExtraHTTPHeaders`: the profile, as
  `SessionConfig.profile_mode` asks. Nothing is overridden by default.
- `Fetch`: only when a resource policy blocks resource types (then only for
  those types), or when proxy credentials are set. Credentials go only to
  challenges whose source is the proxy.
- With proxy credentials, every request stays paused, not only the requests
  until the first challenge is answered. Measured in 3.1 on loopback, 300
  script requests through a password proxy: a median load of 2296 and
  2327 ms against 2188 and 2187 ms without a password, about 0.4 ms per
  request. After the first answer Chromium reuses the cached credentials
  for frames and workers too, so pausing less would work, but then a new
  challenge (a proxy restart, another realm) would meet no handler and fail
  the request. Revisit if a real proxy shows a larger cost.
- Persistent sessions disconnect after each action, so `proxy_auth.py` runs
  as a detached helper that stays connected. It enables `Fetch` on the
  browser target (session id None), which pauses requests from every page,
  frame and worker; measured in 3.1, a cross-site iframe's requests reach it
  too. It gets the credentials on stdin, prints `ready`, and exits when the
  DevTools socket closes. Session actions use no `Fetch`, so they do not
  compete with it. Its PID is in `state.json`; an action fails with
  `session_unreachable` when the helper is gone, instead of meeting a 407.
- `Emulation.setUserAgentOverride` carries `userAgentMetadata` built from the
  profile user agent (`models.user_agent_metadata`). Measured before: with a
  profile user agent, `navigator.userAgentData` had empty brands and platform,
  and requests had no `Sec-CH-UA` headers. The GREASE brand and the brand
  order use Chromium's algorithm seeded by the major version; it matches
  real Chrome 120 and 124 headers and Chrome for Testing 156.
- `Target.setAutoAttach` with `waitForDebuggerOnStart`: only when one of the
  above has work to do. Each cross-site iframe and worker starts paused and
  gets the same setup. Then `Runtime.runIfWaitingForDebugger` lets it run.
  Iframes get `Fetch` too, and auto-attach for their own children. Dedicated
  workers need only the identity, because their frame's `Fetch` already sees
  their requests. A browser-level auto-attach, filtered to shared and service
  workers, covers those. Measured before this step: with `profile_mode="full"`
  a cross-site iframe reported the `HeadlessChrome` user agent, UTC and
  `en-US`, and `lite` let its images and fonts through.
- Chromium refuses `Emulation.setDeviceMetricsOverride` below top-level
  pages ("only top-level targets"), so iframes keep the real screen size and
  pixel ratio. A shared worker keeps the browser's own `navigator.userAgent`.
  Workers refuse the locale, touch and media overrides; they inherit the
  locale from the document that started them.
- `Storage.setCookies` and a throwaway page restore `storage_state` once per
  session.

## Measured results

These runs compared Patchright with the CDP driver in 2.15, before
Patchright was removed.

Host: Linux ARM64, bundled Chromium, sandbox off, same IP for both drivers.

Local probe page (`scripts/compare_drivers.py`, removed in 3.0). It checks `navigator.webdriver`,
the console `Runtime.enable` probe, the user agent, client-hint brands,
`window.chrome`, plugins, languages, screen, window, WebGL, and automation
globals.

| Mode | Signals | Patchright median | CDP median |
| --- | --- | --- | --- |
| headless | identical | 1527 ms | 977 ms |
| virtual display | identical | 1798 ms | 1233 ms |

Public demos (the targets of the live test suite), same wait for both drivers:

| Demo | Mode | Patchright | CDP |
| --- | --- | --- | --- |
| deviceandbrowserinfo | headless | `isBot: true` (headless signals) | same |
| deviceandbrowserinfo | virtual display | `isBot: false`, no CDP or webdriver flag | same |
| bot.sannysoft.com | virtual display | WebGL vendor and renderer fail | same |
| bot.incolumitas.com | virtual display | `WEBDRIVER` fails | same |

Protected pages (`scripts/driver_parity.py`), 3 fresh-profile runs per driver
and mode, 30 to 90 s per run. Runs alternate which driver goes first.

| Target | Mode | Patchright | CDP |
| --- | --- | --- | --- |
| Cloudflare challenge (scrapingcourse.com, 2 pages), wait only | headless, virtual display | 0/3 each, checkbox stays | same |
| Same, with a checkbox click (`--click`) | headless | 0/3 each, checkbox returns | same |
| Same, with a checkbox click (`--click`) | virtual display | 3/3 each, median 8.8 s | 3/3 each, median 7.3 to 8.2 s |
| Cloudflare Turnstile (peet.ws) | headless, virtual display | 3/3 token | 3/3 token |
| reCAPTCHA v3 demo | headless, virtual display | 3/3, score 0.9 | 3/3, score 0.9 |
| DataDome website (`--datadome-url`) | headless, virtual display | same page as CDP every run | same page as Patchright every run |

DataDome answered both drivers the same way on every run. Screenshots show
what that is on this datacenter (VPS) IP: an "access restricted" block page
in headless mode, and the slider captcha with a headed browser. Both come
from the same `/captcha/` iframe with `t=fe`, so the iframe URL cannot tell
them apart; an earlier version of the parity script counted every run as a
captcha and is corrected. The captcha is not solved.
Since 3.0.1 the script reads the iframe's own document instead: DataDome
marks it `dd-response-page--captcha` or `dd-response-page--hard-block`.

Cloudflare needs the "Verify you are human" checkbox clicked; waiting alone
never clears it. `--click` moves both drivers along the same curved path
through CDP input events. The click clears the challenge in a headed
browser on a virtual display, but not in headless mode.

Persistent sessions (stage 3b), headless, 2 runs per driver: open, goto
deviceandbrowserinfo.com, snapshot, a human hover on a ref, then read the
verdict. Both drivers report the same: `isBot` (headless mode) and weak
signals, with no CDP, webdriver or Playwright flag.

Protected pages through persistent sessions (stage 3c,
`scripts/driver_parity.py --via session`), headless, 3 runs per driver; each
poll is a fresh attach, as with CLI commands and MCP tool calls:

| Target | Patchright | CDP |
| --- | --- | --- |
| Cloudflare Turnstile (peet.ws) | 3/3 token | 3/3 token |
| reCAPTCHA v3 demo | 3/3, score 0.9 | 3/3, score 0.9 |
| DataDome website | same page as CDP every run | same page as Patchright every run |
| Cloudflare challenge, no click | 0/3, challenge stays | 0/3, challenge stays |

Result: the CDP driver matches Patchright on every signal measured. It is
about 30 to 35 percent faster per cold fetch. It does not beat Patchright on
detection. The remaining failures come from the host (no GPU, headless mode),
not from the driver.

One difference was found and fixed. Chromium builds apply their testing field
trials by default, and one trial trims `navigator.languages` to one entry.
Playwright passes `--disable-field-trial-config`, so the CDP driver now does
the same.

## Limits

- One page per fetch. No auto-attach to workers, so a resource policy does not
  cover requests that they make.
- Selectors are CSS or snapshot refs. Playwright engines such as `text=` and
  `role=` do not work.
- `PLAYWRIGHT_BROWSERS_PATH` is still read, including `0` (package-local
  browsers), so a browser that 2.x downloaded is found.
- DuckDuckGo answers with a bot challenge from this host's IP; Bing serves
  results.
- The snapshot leaves out `generic` wrappers and Playwright's
  `[cursor=pointer]` marks. Roles and names cover the ARIA implicit-role
  table and the common accessible-name rules, not the full specification.
- Since 3.1 the snapshot walks into iframes. Refs in a frame are
  `f<key>e<backendNodeId>`, where the key is a CRC32 of the frame id modulo
  100000. A fresh connection finds the frame again from the key. Frames
  nested in a cross-site frame are not walked, because auto-attach runs on
  the page target only. CSS selectors match in the main frame only.
- A frame ref element is scrolled into view with `scrollIntoView`, not with
  the mouse wheel, because its iframe can be out of view too.
- As in Playwright's strict mode, a CSS selector that matches several elements
  is refused; use a ref.
- A `networkidle` wait in a persistent session, on an already loaded page,
  means 500 ms with no request in flight that the command saw start and no
  new resource-timing entry, because the live lifecycle event fired before
  the command attached. A request that began earlier and still runs is
  invisible until it ends.
- Each command acts on the newest open page. CDP lists targets in no defined
  order, so the session directory keeps the creation order in
  `cdp-pages.json` (target ids only). Several pages opened while no command
  runs have no known order.
- `eval` runs with a user gesture, so it can open one popup per call. Its
  results use the 2.x shapes: `ref: <Window>`, `ref: <Node>`, and
  `[Circular]`.
- `CDPPage.evaluate` runs in an isolated world; use
  `browser_session.evaluate` for the page's own globals.
- Main-world evaluation is visible to the page. Polling a check in the main
  world while a Cloudflare challenge runs kept the challenge from clearing
  after the checkbox click; the same check in an isolated world cleared it
  (3.0 parity run). Keep `browser eval` for reads that need page globals.

## Conditions for more work

- Parity held on Cloudflare and DataDome over 3 runs per mode (stage 2 gate
  met). On this datacenter host, neither driver clears the Cloudflare
  challenge pages without a click or in headless mode, and DataDome blocks
  headless runs and shows its captcha to headed ones. So stage 3 gains speed and
  control, not stealth. A residential IP or a GPU host is the next lever for
  detection.
- Proxy credentials pause every request through `Fetch`, so they cost a round
  trip per request. Measure before adding more request interception.

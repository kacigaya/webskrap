"""Recognize challenge and block pages, and wait for the ones that clear.

These checks deliberately use provider-specific elements and headers. Mentioning
a CAPTCHA in an article, embedding Turnstile, or receiving a plain HTTP 403 does
not establish that a provider replaced the requested page.

Two kinds are told apart, because they need different fixes:

- A *challenge* asks the browser to prove itself (DataDome, Cloudflare's "Just a
  moment", HUMAN's (PerimeterX) Press & Hold, Akamai's sec-cpt page, Fastly's
  Client Challenge, AWS WAF's challenge action). A more browser-like run can
  pass it. With ``solve_cloudflare``, Cloudflare's checkbox is clicked by
  :mod:`webskrap.challenges.turnstile`; with ``solve_datadome``, DataDome's slider is
  dragged by :mod:`webskrap.challenges.datadome`; with ``solve_perimeterx``, HUMAN's
  button is held by :mod:`webskrap.challenges.perimeterx`; with ``solve_recaptcha``, a
  reCAPTCHA v2 or hCaptcha checkbox on a 403, 429 or 503 page is clicked by
  :mod:`webskrap.challenges.recaptcha`. No other challenge is interacted with, and no
  token is read or copied.
- A *block* refuses the client outright (a Cloudflare block page, an Akamai
  edge reference page). Only a different exit IP or fingerprint helps.

Challenges can also appear after the page loaded. :func:`guarded` runs an
action with the enabled ones cleared first: DataDome's slider and HUMAN's
Press & Hold, drawn over a single-page app after one of its requests was
refused, and a Turnstile, reCAPTCHA or hCaptcha checkbox drawn in the page.

A block is reported only when the provider's own response markers agree with
the page: Cloudflare's ``server`` header with its error-page structure or the
response's Ray ID, or Akamai's ``AkamaiGHost`` server with an edge reference
number. An origin's own 403 or 404 behind the same CDN carries neither.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

from webskrap import display
from webskrap.driver.cdp import CDPError, CDPPage, EventRecorder
from webskrap.errors import ErrorCode, WebSkrapError

BlockKind = Literal["challenge", "block"]

#: How long a self-clearing interstitial gets to reload into the requested page.
INTERSTITIAL_TIMEOUT_S = 15.0
RELOAD_GRACE_S = 10.0
_POLL_S = 0.25
_CLEAR_POLL_S = 0.5
_PROVIDERS = ("DataDome", "Cloudflare", "Akamai", "Fastly", "PerimeterX", "reCAPTCHA", "hCaptcha")
_SOLVERS = {
    "Cloudflare": ("solve_cloudflare", "clicks its Turnstile checkbox"),
    "DataDome": ("solve_datadome", "drags its slider"),
    "PerimeterX": ("solve_perimeterx", "holds its Press & Hold button"),
    "reCAPTCHA": ("solve_recaptcha", "clicks its checkbox"),
    "hCaptcha": ("solve_recaptcha", "clicks its checkbox"),
}


class ScriptRunner(Protocol):
    """Anything that runs a page script and returns its JSON value."""

    async def evaluate(self, expression: str, arg: Any = None, /) -> Any:
        """Run ``expression`` with ``arg`` and return its JSON value."""
        ...


@dataclass(frozen=True)
class Detection:
    """A recognized challenge or block page. Holds no page-controlled text."""

    provider: str
    kind: BlockKind
    #: True for interstitials whose own script reloads into the page.
    reloads: bool = False

    @property
    def message(self) -> str:
        """Return the one-line error message for this detection."""
        if self.kind == "block":
            return f"{self.provider} blocked this client instead of serving the requested page"
        return f"{self.provider} served a bot challenge instead of the requested page"

    def hint(
        self, *, browser_session: bool = False, solving: Mapping[str, bool] | None = None
    ) -> str:
        """Return the recovery hint; ``browser_session`` targets the browser tools.

        ``solving`` holds the ``solve_*`` flags of the attempt: a flag already on
        is reported as tried instead of suggested again.
        """
        if browser_session:
            if self.kind == "block":
                return "Reopen the session through another exit IP (webskrap browser open --proxy)."
            hint = (
                "Complete it in a headed session (webskrap browser open --headed) and keep the "
                "profile."
            )
        else:
            hint = blocked_hint(self.kind)
        solver = _SOLVERS.get(self.provider) if self.kind == "challenge" else None
        if solver is not None:
            flag, action = solver
            if (solving or {}).get(flag):
                hint += f" {flag}=True was on and did not clear it."
            else:
                hint += f" {flag}=True {action}."
        return hint

    def payload(self, solving: Mapping[str, bool] | None = None) -> dict[str, str]:
        """Return the machine-readable form the browser tools report."""
        return {
            "code": str(ErrorCode.BLOCKED),
            "provider": self.provider,
            "kind": self.kind,
            "hint": self.hint(browser_session=True, solving=solving),
        }

    def error(self, solving: Mapping[str, bool] | None = None) -> WebSkrapError:
        """Return the ``blocked`` error for this detection."""
        return WebSkrapError(self.message, code=ErrorCode.BLOCKED, hint=self.hint(solving=solving))


def blocked_hint(kind: BlockKind) -> str:
    """Return the fetch-tool recovery hint for a ``kind`` detection on this host.

    ``virtual_display=True`` comes first where it can run: a headed browser on
    a private virtual display passed checks that headless and locale profiles
    did not, at no cost in exit IPs.
    """
    ready = display.available()
    if kind == "block":
        if ready:
            return (
                "Try virtual_display=True, or change the exit IP (proxy). "
                "Retrying unchanged will not help."
            )
        return (
            "Change the exit IP (proxy), or try virtual_display=True (needs Xvfb on Linux "
            "or the Virtual Display Driver on Windows). Retrying unchanged will not help."
        )
    if ready:
        return "Try virtual_display=True, headed mode, or a persistent user_data_dir."
    return (
        "Try headed mode, virtual_display=True (needs Xvfb on Linux or the Virtual "
        "Display Driver on Windows), or a persistent user_data_dir."
    )


# Return only fixed provider names, never page text, URLs, IDs or tokens.
# An Akamai reference is <kind>.<8 hex>.<10-digit time>.<hex counter>.
# Cloudflare block codes: 1005-1010 (ASN, IP, country, browser signature bans),
# 1012 (access denied), 1015 (rate limited) and 1020 (firewall rule).
_DETECT_SCRIPT = r"""({status, ray, cloudflare, akamai}) => {
  const found = (provider, kind, reloads = false) => ({provider, kind, reloads});
  const here = new URL(location.href);
  if (here.hostname === 'geo.captcha-delivery.com'
      && /^\/(captcha|interstitial)\//.test(here.pathname)) {
    if (here.searchParams.get('t') === 'b'
        || document.querySelector('[data-dd-response-page="hard-block"]'))
      return found('DataDome', 'block');
    return found('DataDome', 'challenge', here.pathname.startsWith('/interstitial/'));
  }
  let datadome = null;
  for (const element of document.querySelectorAll('script[src], iframe[src]')) {
    let url;
    try { url = new URL(element.getAttribute('src'), document.baseURI); }
    catch { continue; }
    if (element.tagName === 'SCRIPT' && url.hostname === 'ct.captcha-delivery.com'
        && /^\/[ci]\.js$/.test(url.pathname))
      datadome = found('DataDome', 'challenge', url.pathname === '/i.js');
    if (element.tagName === 'IFRAME' && url.hostname === 'geo.captcha-delivery.com'
        && /^\/(captcha|interstitial)\//.test(url.pathname))
      return found('DataDome', url.searchParams.get('t') === 'b' ? 'block' : 'challenge',
        url.pathname.startsWith('/interstitial/'));
    if (element.tagName === 'SCRIPT'
        && url.pathname.startsWith('/cdn-cgi/challenge-platform/')
        && /^Just a moment[.!\s]*$/i.test(document.title.trim()))
      return found('Cloudflare', 'challenge');
  }
  if (datadome) return datadome;
  if (document.getElementById('px-captcha')) return found('PerimeterX', 'challenge');
  const pxApp = [...document.querySelectorAll('script:not([src])')]
    .some((script) => script.textContent.includes('_pxAppId'));
  for (const script of document.querySelectorAll('script[src]')) {
    let url;
    try { url = new URL(script.getAttribute('src'), document.baseURI); }
    catch { continue; }
    if (/^captcha\.px-(cdn|cloud)\.net$/.test(url.hostname)
        || (pxApp && /^\/[A-Za-z0-9]{4,16}\/captcha\/captcha\.js$/.test(url.pathname)))
      return found('PerimeterX', 'challenge');
  }
  if (status === 403 || status === 429 || status === 503) {
    for (const element of document.querySelectorAll(
        '.g-recaptcha, .h-captcha, iframe[src], script[src]')) {
      if (element.classList.contains('g-recaptcha')) return found('reCAPTCHA', 'challenge');
      if (element.classList.contains('h-captcha')) return found('hCaptcha', 'challenge');
      let url;
      try { url = new URL(element.getAttribute('src'), document.baseURI); }
      catch { continue; }
      const google = url.hostname === 'www.google.com' || url.hostname === 'www.recaptcha.net';
      const hcaptcha = url.hostname === 'hcaptcha.com' || url.hostname.endsWith('.hcaptcha.com');
      if (element.tagName === 'IFRAME' && google
          && /^\/recaptcha\/(api2|enterprise)\/anchor$/.test(url.pathname))
        return found('reCAPTCHA', 'challenge');
      if (element.tagName === 'IFRAME' && hcaptcha && url.pathname.startsWith('/captcha/'))
        return found('hCaptcha', 'challenge');
      const render = url.searchParams.get('render');
      if (element.tagName === 'SCRIPT' && google && (!render || render === 'explicit')
          && /^\/recaptcha\/(api|enterprise)\.js$/.test(url.pathname))
        return found('reCAPTCHA', 'challenge');
      if (element.tagName === 'SCRIPT' && url.hostname === 'js.hcaptcha.com'
          && url.pathname === '/1/api.js')
        return found('hCaptcha', 'challenge');
    }
  }
  if (document.getElementById('sec-if-cpt-container')) return found('Akamai', 'challenge', true);
  for (const script of document.querySelectorAll('script[src]')) {
    let url;
    try { url = new URL(script.getAttribute('src'), document.baseURI); }
    catch { continue; }
    if (/^\/_fs-ch-[A-Za-z0-9_-]+\/script\.js$/.test(url.pathname))
      return found('Fastly', 'challenge', true);
  }
  const text = document.body ? document.body.textContent : '';
  if (cloudflare && (status === 403 || status === 429)) {
    const codes = document.querySelectorAll(
      '#cf-error-details .cf-error-code, #cf-error-details h1 span');
    for (const code of codes) {
      if (/^10(0[5-9]|10|12|15|20)$/.test(code.textContent.trim()))
        return found('Cloudflare', 'block');
    }
    // A site's custom block page still names the Ray ID Cloudflare sent.
    if (status === 403 && ray && text.includes(ray)) return found('Cloudflare', 'block');
  }
  if (akamai && (status === 400 || status === 403)
      && /\b\d{1,3}\.[0-9a-f]{8}\.\d{10}\.[0-9a-f]{1,8}\b/.test(text))
    return found('Akamai', 'block');
  return null;
}"""


def _header(headers: Mapping[str, str], name: str) -> str:
    return next((value for key, value in headers.items() if key.lower() == name), "").strip()


def _cloudflare_ray(headers: Mapping[str, str]) -> str | None:
    """Return the Ray ID of a ``CF-Ray: <16 hex>-<colo>`` header, else None."""
    ray = _header(headers, "cf-ray").split("-", 1)[0].lower()
    return ray if len(ray) == 16 and all(c in "0123456789abcdef" for c in ray) else None


async def detect(
    page: ScriptRunner,
    headers: Mapping[str, str],
    status: int | None = None,
    *,
    deadline: float | None = None,
) -> Detection | None:
    """Return the challenge or block page ``page`` shows, or None.

    ``headers`` and ``status`` belong to the response of the document on
    screen. Detection is a snapshot, not a guarantee that no later challenge
    will appear.
    """
    if _header(headers, "cf-mitigated").lower() == "challenge":
        return Detection("Cloudflare", "challenge")
    waf_action = _header(headers, "x-amzn-waf-action").lower()
    if waf_action in ("challenge", "captcha"):
        return Detection("AWS WAF", "challenge", reloads=waf_action == "challenge")
    server = _header(headers, "server").lower()
    found = await page.evaluate(
        _DETECT_SCRIPT,
        {
            "status": status,
            "ray": _cloudflare_ray(headers),
            "cloudflare": server == "cloudflare",
            "akamai": server == "akamaighost",
        },
    )
    if not isinstance(found, dict):
        return None
    provider, kind = found.get("provider"), found.get("kind")
    if provider not in _PROVIDERS or kind not in ("challenge", "block"):
        return None
    detection = Detection(provider, kind, reloads=bool(found.get("reloads")))
    if provider == "DataDome" and isinstance(page, CDPPage):
        budget = page.default_timeout_s
        if deadline is not None:
            budget = max(0.0, min(budget, deadline - time.monotonic()))
        with suppress(TimeoutError):
            return await asyncio.wait_for(_datadome_frame(page, detection), budget)
    return detection


async def _datadome_frame(page: CDPPage, fallback: Detection) -> Detection:
    """Read the active provider frame, whose URL can differ from its element's src."""
    # Reuse the browser's frame handling, including out-of-process iframes.
    from webskrap.driver import cdp_dom

    with suppress(WebSkrapError):
        for frame in await cdp_dom.frames(page):
            url = urlsplit(frame.url)
            if url.hostname != "geo.captcha-delivery.com" or not url.path.startswith(
                ("/captcha/", "/interstitial/")
            ):
                continue
            found = await frame.page.evaluate(_DETECT_SCRIPT, {})
            if isinstance(found, dict) and found.get("provider") == "DataDome":
                kind = found.get("kind")
                if kind in ("block", "challenge"):
                    return Detection("DataDome", kind, reloads=bool(found.get("reloads")))
    return fallback


async def raise_for_challenge(
    page: ScriptRunner,
    headers: Mapping[str, str],
    status: int | None = None,
    *,
    deadline: float | None = None,
    solving: Mapping[str, bool] | None = None,
) -> None:
    """Raise ``blocked`` for a recognized challenge or block page.

    Ordinary error pages and embedded verification widgets are left alone.
    The exception contains no page-controlled text, IPs, Ray IDs, reference
    IDs or session tokens; its hint depends on the kind and on ``solving``,
    the attempt's ``solve_*`` flags.
    """
    found = await detect(page, headers, status, deadline=deadline)
    if found is not None:
        raise found.error(solving)


def response_headers(response: Mapping[str, Any]) -> dict[str, str]:
    """Return a CDP response's headers with lowercased names."""
    return {str(key).lower(): str(value) for key, value in response.get("headers", {}).items()}


def response_status(response: Mapping[str, Any]) -> int | None:
    """Return a CDP response's status, or None for loads without one."""
    status = response.get("status")
    return int(status) if isinstance(status, int | float) else None


def record_documents(page: CDPPage) -> EventRecorder:
    """Start recording what :func:`settle` needs; start it before navigating."""
    return page.record("Page.lifecycleEvent", "Page.frameNavigated", "Network.responseReceived")


def _main_document(
    events: EventRecorder, frame_id: str
) -> tuple[str | None, dict[str, Any] | None]:
    """Return the last committed main-frame loader and its document response."""
    loader = None
    for method, params in events.events:
        frame = params.get("frame", {})
        if method == "Page.frameNavigated" and frame.get("id") == frame_id:
            loader = frame.get("loaderId")
    for method, params in reversed(events.events):
        if (
            method == "Network.responseReceived"
            and params.get("type") == "Document"
            and loader is not None
            and params.get("loaderId") == loader
        ):
            return loader, params.get("response", {})
    return loader, None


async def settle(
    page: CDPPage,
    events: EventRecorder,
    response: dict[str, Any],
    *,
    wait_until: str,
    deadline: float,
    solve_cloudflare: bool = False,
    solve_datadome: bool = False,
    solve_perimeterx: bool = False,
    solve_recaptcha: bool = False,
) -> dict[str, Any]:
    """Let a self-clearing interstitial reload into the requested page.

    DataDome's device check, Akamai's sec-cpt page, Fastly's Client Challenge
    and AWS WAF's challenge run their own script and reload the URL; nothing
    here interacts with them.
    Waits at most :data:`INTERSTITIAL_TIMEOUT_S` and never past ``deadline``.
    ``events`` comes from :func:`record_documents`.

    With ``solve_cloudflare``, Cloudflare's "Just a moment" page is waited on
    too, and its checkbox, once drawn, is clicked by
    :class:`webskrap.challenges.turnstile.Checkbox`. A drawn checkbox gets its own
    :data:`webskrap.challenges.turnstile.TIMEOUT_S`, past ``deadline`` if need be.
    ``solve_datadome`` does the same for DataDome's slider CAPTCHA with
    :class:`webskrap.challenges.datadome.Slider`, and ``solve_perimeterx`` for HUMAN's
    Press & Hold button with :class:`webskrap.challenges.perimeterx.Hold`, and
    ``solve_recaptcha`` for a reCAPTCHA v2 or hCaptcha checkbox with
    :class:`webskrap.challenges.recaptcha.Tick`, whose image challenge ends the wait at
    once. Once a widget
    has been seen, a clear detection on the same document waits up to
    :data:`RELOAD_GRACE_S` for the reload the provider starts after a pass,
    since its markers can disappear before the new document commits.

    Returns:
        The response of the document now on screen, once :func:`detect` finds
        no reloading interstitial there. When the interstitial is still there,
        that is its own response, and :func:`detect` reports it.
    """
    from webskrap.challenges.datadome import Slider
    from webskrap.challenges.perimeterx import Hold
    from webskrap.challenges.recaptcha import Tick
    from webskrap.challenges.turnstile import Checkbox

    base_limit = limit = min(deadline, time.monotonic() + INTERSTITIAL_TIMEOUT_S)
    # Start from the document on screen: it may already have replaced the one
    # goto answered for, whose headers would keep reporting the interstitial.
    current_loader, document = _main_document(events, page.target_id)
    current = document if document is not None else response
    kinds: dict[Detection | None, type[Checkbox | Slider | Hold | Tick]] = {
        Detection(provider, "challenge"): kind
        for provider, kind, enabled in (
            ("Cloudflare", Checkbox, solve_cloudflare),
            ("DataDome", Slider, solve_datadome),
            ("PerimeterX", Hold, solve_perimeterx),
            ("reCAPTCHA", Tick, solve_recaptcha),
            ("hCaptcha", Tick, solve_recaptcha),
        )
        if enabled
    }
    solvers: dict[type, Checkbox | Slider | Hold | Tick] = {}
    widget_loader: str | None = None
    clear_since: float | None = None
    while True:
        try:
            found = await detect(
                page, response_headers(current), response_status(current), deadline=limit
            )
        except CDPError:
            found = Detection("", "challenge", reloads=True)  # the document is being replaced
        waiting = found is not None and found.reloads
        kind = kinds.get(found)
        if kind is not None:
            solver = solvers[kind] = solvers.get(kind) or kind(page)
            attempts = solver.attempts
            await solver.step()
            if solver.seen:
                limit = max(base_limit, solver.deadline)
            if solver.attempts > attempts:
                widget_loader = current_loader
            waiting = True
            clear_since = None
        elif found is None and widget_loader is not None and widget_loader == current_loader:
            clear_since = clear_since or time.monotonic()
            waiting = time.monotonic() - clear_since < RELOAD_GRACE_S
        if not waiting or time.monotonic() >= limit:
            return current
        await asyncio.sleep(_POLL_S)
        loader, document = _main_document(events, page.target_id)
        if loader != current_loader and document is not None:
            current_loader, current = loader, document
            with suppress(WebSkrapError):
                await page.wait_lifecycle(events, loader, wait_until, limit, "the reloaded page")


async def guarded(
    page: CDPPage, act: Callable[[], Awaitable[None]], solving: Mapping[str, bool]
) -> None:
    """Run ``act`` on ``page`` with the challenges ``solving`` enables cleared first.

    See :func:`clear`. A cover is looked for again when ``act`` finds its click
    point covered. With every ``solve_*`` flag off, ``act`` runs unchanged.

    Raises:
        WebSkrapError: ``challenge_solved`` after a cover was cleared, without
            running or finishing ``act``, since the request the provider
            refused is not replayed; ``blocked`` when a challenge did not
            clear; otherwise whatever ``act`` raised.
    """
    if await clear(page, solving):
        raise _solved()
    try:
        await act()
    except WebSkrapError as exc:
        covered = exc.code is ErrorCode.USAGE and "covers the click point" in str(exc)
        if not covered or not await clear(page, solving):
            raise
        raise _solved() from exc


async def clear(page: CDPPage, solving: Mapping[str, bool]) -> bool:
    """Solve the challenges ``solving`` enables that ``page`` shows now.

    DataDome's slider and HUMAN's Press & Hold cover the page after a refused
    request; they are solved until gone. A drawn Turnstile, reCAPTCHA or
    hCaptcha checkbox is ticked until it is gone or ticked. Costs one lookup
    per enabled flag when nothing is drawn; HUMAN's reads the whole DOM. Each
    challenge found gets its own solver deadline.

    Returns:
        True when a cover was cleared: the request it refused was not replayed.

    Raises:
        WebSkrapError: ``blocked`` when a challenge did not clear in time, or
            a reCAPTCHA or hCaptcha image challenge opened.
    """
    for flag, kind, pending, covers in _clearable():
        if solving.get(flag) and await _clear_one(page, kind, pending, solving) and covers:
            return True
    return False


class _Solver(Protocol):
    deadline: float

    async def step(self) -> None: ...


_Pending = Callable[[CDPPage], Awaitable[str | None]]


def _clearable() -> tuple[tuple[str, Callable[[CDPPage], _Solver], _Pending, bool], ...]:
    """Return each ``solve_*`` flag's solver, pending check and whether it covers the page."""
    from webskrap.challenges import datadome, perimeterx, recaptcha, turnstile

    async def slider(page: CDPPage) -> str | None:
        return "DataDome" if await datadome.locate(page) is not None else None

    async def hold(page: CDPPage) -> str | None:
        return "PerimeterX" if await perimeterx.measure(page) is not None else None

    async def checkbox(page: CDPPage) -> str | None:
        return "Cloudflare" if await turnstile.locate(page) is not None else None

    async def unticked(page: CDPPage) -> str | None:
        widget = await recaptcha.locate(page)
        if widget is None:
            return None
        unticked = widget.box is not None and not widget.checked
        return widget.provider if widget.challenged or unticked else None

    return (
        ("solve_datadome", datadome.Slider, slider, True),
        ("solve_perimeterx", perimeterx.Hold, hold, True),
        ("solve_cloudflare", turnstile.Checkbox, checkbox, False),
        ("solve_recaptcha", recaptcha.Tick, unticked, False),
    )


async def _clear_one(
    page: CDPPage,
    kind: Callable[[CDPPage], _Solver],
    pending: _Pending,
    solving: Mapping[str, bool],
) -> bool:
    """Step ``kind`` on ``page`` while ``pending`` finds it; False when nothing was there.

    A lookup also finds nothing while frames are being replaced, so it counts
    as clear only after two in a row.
    """
    provider = await pending(page)
    if provider is None:
        return False
    solver = kind(page)
    absent = 0
    while time.monotonic() < solver.deadline:
        if not absent:
            await solver.step()
        await asyncio.sleep(_CLEAR_POLL_S)
        absent = absent + 1 if await pending(page) is None else 0
        if absent == 2:
            return True
    raise Detection(provider, "challenge").error(solving)


def _solved() -> WebSkrapError:
    msg = "a challenge covered the page and is gone; the request it refused was not replayed"
    return WebSkrapError(msg, code=ErrorCode.CHALLENGE_SOLVED)

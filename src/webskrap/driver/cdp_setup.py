"""Per-page and per-browser setup for sessions on the CDP driver.

:func:`prepare_page` runs on every page a session opens, before it navigates:
profile emulation (see :meth:`SessionConfig.emulation_commands`), the
JavaScript and service-worker switches, resource blocking and proxy
credentials. :func:`apply_storage_state` restores cookies and
``localStorage`` once, when a session starts.

The same setup covers targets the page starts: out-of-process iframes and
their workers attach paused, get the setup, and then run. Without it a
cross-site iframe reports the browser's own user agent, timezone and
languages, and loads what the resource policy blocks. Dedicated workers of a
page's own frames need only the identity; the frame's ``Fetch`` already sees
their requests. :func:`prepare_browser` does the same for shared and service
workers, which belong to the browser, not to a page.

Chromium refuses the device-metrics override below top-level pages, so an
iframe still reports the real screen size and pixel ratio. A shared worker
keeps the browser's own ``navigator.userAgent``; it is read before the
override arrives. ``mask_headless_user_agent`` sets the user agent for the
whole browser. Workers also keep their native ``navigator.platform``.
Desktop full profiles resize the browser window to fit the requested viewport.

The private-network guard (:mod:`webskrap.driver.private_net`) judges hosts
through the same ``Fetch`` routing.

Proxy credentials are answered only to challenges whose source is the proxy.
A website asking for HTTP authentication gets the browser's default answer,
so the proxy password never reaches a site.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from webskrap.config.models import ResourcePolicy, SessionConfig
from webskrap.config.profile import BrowserProfile
from webskrap.config.user_agent import user_agent_metadata
from webskrap.driver import cdp_dom
from webskrap.driver.cdp import CDPConnection, CDPError, CDPPage
from webskrap.driver.launch import CDPBrowser
from webskrap.driver.popups import PopupGate
from webskrap.driver.private_net import PrivateNetGuard
from webskrap.errors import ErrorCode, WebSkrapError

#: CDP resource types each policy blocks.
BLOCKED_TYPES: dict[ResourcePolicy, tuple[str, ...]] = {
    ResourcePolicy.AUTO: (),
    ResourcePolicy.ALL: (),
    ResourcePolicy.LITE: ("Image", "Font", "Media"),
    ResourcePolicy.DOCUMENTS: ("Image", "Font", "Media", "Stylesheet"),
}

_BLOCK_WORKERS = """if (navigator.serviceWorker) navigator.serviceWorker.register =
  async () => { throw new DOMException('Service workers are blocked', 'SecurityError'); };"""

#: Emulation Chromium runs on top-level pages only.
_TOP_LEVEL_ONLY = frozenset({"Emulation.setDeviceMetricsOverride"})
#: Emulation Chromium refuses on workers. A worker takes its locale from
#: whoever started it, so the locale override is refused there too.
_NOT_ON_WORKERS = _TOP_LEVEL_ONLY | {
    "Emulation.setTouchEmulationEnabled",
    "Emulation.setEmulatedMedia",
    "Emulation.setLocaleOverride",
}
_BROWSER_WORKER_TYPES = frozenset({"shared_worker", "service_worker"})
_WORKER_TYPES = _BROWSER_WORKER_TYPES | {"worker"}

# A blank document served for an origin while its localStorage is restored.
_BLANK_PAGE = base64.b64encode(b"<!doctype html><title></title>").decode()
_background: set[asyncio.Task[None]] = set()

#: Requests a page's own script makes; a helper page with a check lets only these through.
_SCRIPTED_REQUESTS = frozenset({"XHR", "Fetch"})
#: Judges one request URL: None allows it, otherwise returns a refusal code.
HopJudge = Callable[[str], Awaitable[str | None]]


@dataclass
class HopGate:
    """Judges the main-frame document hops of one page; keeps the first refusal.

    The judging tasks belong to the page: :meth:`close` cancels and awaits any
    still running, such as a robots read that outlived the page.
    """

    check: HopJudge
    refusal: str | None = None
    tasks: set[asyncio.Task[None]] = field(default_factory=set)

    def spawn(self, work: Coroutine[Any, Any, None]) -> None:
        """Run ``work`` as a task owned by this gate."""
        task = asyncio.create_task(work)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def close(self) -> None:
        """Cancel the owned tasks and wait until each has finished."""
        for task in tuple(self.tasks):
            task.cancel()
        await asyncio.gather(*tuple(self.tasks), return_exceptions=True)


def _spawn(work: Coroutine[Any, Any, None]) -> None:
    """Run ``work`` as a task, kept referenced until it finishes."""
    task = asyncio.create_task(work)
    _background.add(task)
    task.add_done_callback(_background.discard)


async def prepare_page(
    page: CDPPage,
    config: SessionConfig,
    profile: BrowserProfile,
    guard: PrivateNetGuard | None = None,
    hops: HopGate | None = None,
) -> None:
    """Apply ``config`` and ``profile`` to a fresh page before it navigates."""
    await page.enable_events()
    page.default_timeout_s = config.default_timeout_ms / 1000
    if config.profile_mode == "full" and not profile.is_mobile:
        await _fit_window(page, profile)
    commands = await _emulation(page.connection, config, profile)
    for method, params in commands:
        await page.send(method, params)
    await _prepare_document(page, config)
    await _route(page, config, guard, page.target_id, hops)
    if commands or _routes(config, guard) or _document_switches(config):
        await cdp_dom.start_auto_attach(
            page,
            _on_attached(page.connection, page.default_timeout_s, config, commands, guard),
        )


async def _fit_window(page: CDPPage, profile: BrowserProfile) -> None:
    """Fit a desktop viewport inside a real browser window before emulation."""
    window = await page.connection.send("Browser.getWindowForTarget", {"targetId": page.target_id})
    try:
        await page.connection.send(
            "Browser.setContentsSize",
            {
                "windowId": window["windowId"],
                "width": profile.viewport.width,
                "height": profile.viewport.height,
            },
        )
    except CDPError as exc:
        # Older Chromium versions lack this experimental browser command.
        if not str(exc).startswith("CDP error -32601:"):
            raise


#: The brand each channel's browser reports next to ``Chromium``.
_CHANNEL_BRANDS: dict[str | None, str] = {"chrome": "Google Chrome", "msedge": "Microsoft Edge"}


async def _emulation(
    connection: CDPConnection, config: SessionConfig, profile: BrowserProfile
) -> list[tuple[str, dict[str, Any]]]:
    """Return ``config``'s emulation commands, with client hints for a profile UA.

    The hints need the running browser's version, so ``Browser.getVersion``
    is asked only when a user agent is overridden.
    """
    metadata = None
    if config.profile_mode == "full" and profile.user_agent:
        version = await connection.send("Browser.getVersion")
        full_version = str(version.get("product", "")).rpartition("/")[2]
        metadata = user_agent_metadata(
            profile.user_agent,
            brand=_CHANNEL_BRANDS.get(config.channel),
            full_version=full_version,
        )
    return config.emulation_commands(profile, user_agent_metadata=metadata)


async def apply_identity(page: CDPPage, config: SessionConfig, profile: BrowserProfile) -> None:
    """Send the session's emulation (user agent, locale, timezone) to a helper page.

    Only the emulation of :func:`prepare_page` is sent; the page gets no routing,
    so its requests keep the identity the session's pages present.
    """
    for method, params in await _emulation(page.connection, config, profile):
        await page.send(method, params)


async def prepare_browser(
    browser: CDPBrowser,
    config: SessionConfig,
    profile: BrowserProfile,
    guard: PrivateNetGuard | None = None,
) -> None:
    """Give shared and service workers the session's identity and routing.

    They are browser targets: only this browser-level auto-attach sets them
    up. Each one waits for the debugger until it is set up.
    """
    connection = browser.connection
    commands = await _emulation(connection, config, profile)
    if not commands and not _routes(config, guard) and guard is None:
        return
    timeout_s = config.default_timeout_ms / 1000
    handler = _on_attached(connection, timeout_s, config, commands, guard, browser_level=True)
    filters = [{"type": "shared_worker"}, {"type": "service_worker"}]
    gate = None
    if guard is not None:
        gate = browser.popups = PopupGate(connection)
        for info in (await connection.send("Target.getTargets"))["targetInfos"]:
            if info.get("type") == "page":
                gate.adopt(str(info["targetId"]))
        filters.append({"type": "page"})
        await intercept(connection, None, guard=guard)

    def dispatch(params: dict[str, Any]) -> None:
        if gate is not None and params.get("targetInfo", {}).get("type") == "page":
            gate.attached(params)
        else:
            handler(params)

    connection.on("Target.attachedToTarget", dispatch, session_id=None)
    await connection.send(
        "Target.setAutoAttach",
        {
            "autoAttach": True,
            "waitForDebuggerOnStart": True,
            "flatten": True,
            "filter": [*filters, {"exclude": True}],
        },
    )


def _on_attached(
    connection: CDPConnection,
    timeout_s: float,
    config: SessionConfig,
    commands: list[tuple[str, dict[str, Any]]],
    guard: PrivateNetGuard | None = None,
    *,
    browser_level: bool = False,
) -> Callable[[dict[str, Any]], None]:
    """Return a ``Target.attachedToTarget`` handler that sets up and resumes targets.

    ``commands`` are the page's emulation commands, from :func:`_emulation`.
    A page's auto-attach also reports its service workers, which the
    browser-level handler holds paused too. Held by two sessions, a worker
    answers no setup command until both resume it, so two setups wait for
    each other forever: page-level handlers only resume these workers.
    """

    def attached(params: dict[str, Any]) -> None:
        info = params.get("targetInfo", {})
        kind = info.get("type")
        child = CDPPage(connection, params["sessionId"], info.get("targetId", ""))
        child.default_timeout_s = timeout_s
        if kind in _BROWSER_WORKER_TYPES and not browser_level:
            _spawn(_resume(child))
        else:
            _spawn(_prepare_target(child, kind, config, commands, guard))

    return attached


async def _prepare_target(
    child: CDPPage,
    kind: str | None,
    config: SessionConfig,
    commands: list[tuple[str, dict[str, Any]]],
    guard: PrivateNetGuard | None,
) -> None:
    """Set up one attached iframe or worker, then let it run.

    The target waits until ``Runtime.runIfWaitingForDebugger``, which is sent
    even when setup fails, so a target that closed early never hangs a page.
    With the guard on, a target whose routing fails is closed instead: it must
    never run unrouted.
    """
    closed = False
    try:
        try:
            await _route_target(child, kind, config, commands, guard)
        except WebSkrapError:
            if config.private_net_guard:
                closed = True
                await _close_target(child)
                return
        with suppress(WebSkrapError):
            skipped = _NOT_ON_WORKERS if kind in _WORKER_TYPES else _TOP_LEVEL_ONLY
            for method, params in commands:
                if method not in skipped:
                    await child.send(method, params)
    finally:
        if not closed:
            await _resume(child)


async def _route_target(
    child: CDPPage,
    kind: str | None,
    config: SessionConfig,
    commands: list[tuple[str, dict[str, Any]]],
    guard: PrivateNetGuard | None,
) -> None:
    """Route an attached iframe or worker; a frame also gets its own auto-attach.

    Outcome A guards only pages, so a target gets the guard only when it pauses
    every request.
    """
    target_guard = guard if guard is not None and guard.pauses_all else None
    if kind == "iframe":
        # Routing first: a refused override must not let blocked types through.
        await _prepare_document(child, config)
        await _route(child, config, target_guard)
        handler = _on_attached(child.connection, child.default_timeout_s, config, commands, guard)
        await cdp_dom.start_auto_attach(child, handler)
    elif kind in _BROWSER_WORKER_TYPES:
        await _route(child, config, target_guard)


async def _close_target(child: CDPPage) -> None:
    with suppress(WebSkrapError):
        await child.connection.send(
            "Target.closeTarget", {"targetId": child.target_id}, timeout_s=5
        )


async def _resume(child: CDPPage) -> None:
    with suppress(WebSkrapError):
        await child.send("Runtime.runIfWaitingForDebugger")


def _document_switches(config: SessionConfig) -> bool:
    return not config.java_script_enabled or config.service_workers == "block"


async def _prepare_document(page: CDPPage, config: SessionConfig) -> None:
    """Apply the JavaScript and service-worker switches to a page or iframe."""
    if not config.java_script_enabled:
        await page.send("Emulation.setScriptExecutionDisabled", {"value": True})
    if config.service_workers == "block":
        # Bypassing only routes requests around existing workers. As in
        # Playwright, registration is refused too; this is a page-visible
        # patch, so it runs only for callers who ask for "block".
        await page.send("Network.setBypassServiceWorker", {"bypass": True})
        await page.send("Page.addScriptToEvaluateOnNewDocument", {"source": _BLOCK_WORKERS})


def proxy_credentials(config: SessionConfig) -> tuple[str, str] | None:
    """Return the proxy's username and password, or None when it has none."""
    proxy = config.proxy
    if proxy is None or not (proxy.username or proxy.password):
        return None
    return proxy.username or "", proxy.password or ""


def _routes(config: SessionConfig, guard: PrivateNetGuard | None) -> bool:
    """True when :func:`_route` has anything to do for ``config`` and ``guard``."""
    return (
        bool(BLOCKED_TYPES[config.resource_policy])
        or proxy_credentials(config) is not None
        or (guard is not None and guard.pauses_all)
    )


async def _route(
    page: CDPPage,
    config: SessionConfig,
    guard: PrivateNetGuard | None = None,
    top: str | None = None,
    hops: HopGate | None = None,
) -> None:
    """Block resource types, answer proxy authentication and judge hosts through ``Fetch``."""
    await intercept(
        page.connection,
        page.session_id,
        blocked=BLOCKED_TYPES[config.resource_policy],
        credentials=proxy_credentials(config),
        guard=guard,
        top=top,
        hops=hops,
    )


async def intercept(
    connection: CDPConnection,
    session_id: str | None,
    *,
    blocked: tuple[str, ...] = (),
    credentials: tuple[str, str] | None = None,
    guard: PrivateNetGuard | None = None,
    top: str | None = None,
    hops: HopGate | None = None,
) -> None:
    """Fail ``blocked`` resource types, judge hosts and answer proxy authentication.

    ``session_id`` None intercepts at the browser target, which covers every
    page, frame and worker of the browser. Without credentials or a guard only
    the blocked types are paused, so other requests never wait on this process.
    With credentials every request is paused, because ``Fetch`` reports
    authentication only for requests it intercepts. A guard that pauses all
    requests judges every one; otherwise it judges ``Document`` requests.
    ``top`` is the page's target id: a document whose frame is ``top`` is the
    main frame, and its non-public hop is recorded on the guard. ``hops`` judges
    the same main-frame documents, and pauses them even without a guard.

    Raises:
        WebSkrapError: ``internal`` when the guard or ``hops`` is on and ``Fetch`` refuses.
    """
    if not blocked and credentials is None and guard is None and hops is None:
        return

    def spawn(method: str, params: dict[str, Any]) -> None:
        _spawn(_send_quietly(connection, session_id, method, params))

    def on_paused(params: dict[str, Any]) -> None:
        request = {"requestId": params["requestId"]}
        kind = params.get("resourceType")
        if kind in blocked:
            spawn("Fetch.failRequest", {**request, "errorReason": "BlockedByClient"})
        elif (guard is not None and (guard.pauses_all or kind == "Document")) or (
            hops is not None and kind == "Document"
        ):
            judging = _judge(connection, session_id, guard, hops, params, top)
            if hops is not None:
                hops.spawn(judging)
            else:
                _spawn(judging)
        else:
            spawn("Fetch.continueRequest", request)

    connection.on("Fetch.requestPaused", on_paused, session_id=session_id)
    params: dict[str, Any]
    if credentials is not None or (guard is not None and guard.pauses_all):
        params = {"patterns": [{"urlPattern": "*"}]}
    else:
        kinds = (*blocked, "Document") if guard is not None or hops is not None else blocked
        params = {"patterns": [{"urlPattern": "*", "resourceType": kind} for kind in kinds]}
    if credentials is not None:
        connection.on(
            "Fetch.authRequired",
            lambda params: _answer_auth(connection, session_id, credentials, params),
            session_id=session_id,
        )
        params["handleAuthRequests"] = True
    try:
        await connection.send("Fetch.enable", params, session_id=session_id)
    except WebSkrapError as exc:
        if guard is None and hops is None:
            raise
        msg = (
            "private network guard could not start"
            if guard is not None
            else "navigation check could not start"
        )
        raise WebSkrapError(msg, code=ErrorCode.INTERNAL) from exc


def _answer_auth(
    connection: CDPConnection,
    session_id: str | None,
    credentials: tuple[str, str] | None,
    params: dict[str, Any],
) -> None:
    challenge = params.get("authChallenge", {})
    if credentials is not None and challenge.get("source") == "Proxy":
        username, password = credentials
        answer = {"response": "ProvideCredentials", "username": username, "password": password}
    else:
        answer = {"response": "Default"}
    _spawn(
        _send_quietly(
            connection,
            session_id,
            "Fetch.continueWithAuth",
            {"requestId": params["requestId"], "authChallengeResponse": answer},
        )
    )


async def _judge(
    connection: CDPConnection,
    session_id: str | None,
    guard: PrivateNetGuard | None,
    hops: HopGate | None,
    params: dict[str, Any],
    top: str | None,
) -> None:
    """Continue or fail one paused request, exactly once."""
    request = {"requestId": params["requestId"]}
    url = params.get("request", {}).get("url", "")
    failure = {**request, "errorReason": "AddressUnreachable"}
    main_document = params.get("resourceType") == "Document" and params.get("frameId") == top
    record: str | None = None
    if session_id is None:
        record = params.get("frameId")
    elif main_document:
        record = top
    try:
        if guard is not None and not await _guard_allows(guard, url, record):
            await _send_quietly(connection, session_id, "Fetch.failRequest", failure)
            return
        if hops is not None and main_document:
            refusal = await _judged(hops.check, url)
            if refusal is not None:
                hops.refusal = hops.refusal or refusal
                blocked = {**request, "errorReason": "BlockedByClient"}
                await _send_quietly(connection, session_id, "Fetch.failRequest", blocked)
                return
    except asyncio.CancelledError:
        await asyncio.shield(_send_quietly(connection, session_id, "Fetch.failRequest", failure))
        raise
    await _send_quietly(connection, session_id, "Fetch.continueRequest", request)


async def _guard_allows(guard: PrivateNetGuard, url: str, record: str | None) -> bool:
    try:
        return await guard.allows(url, record)
    except Exception:  # noqa: BLE001 - a request that cannot be judged fails closed
        return False


async def _judged(check: HopJudge, url: str) -> str | None:
    try:
        return await check(url)
    except Exception:  # noqa: BLE001 - a request that cannot be judged fails closed
        return "internal"


async def _send_quietly(
    connection: CDPConnection, session_id: str | None, method: str, params: dict[str, Any]
) -> None:
    # The page may navigate or close while a request is paused; its id is then
    # gone and the browser answers with an error nobody needs.
    with suppress(WebSkrapError):
        await connection.send(method, params, session_id=session_id)


def load_storage_state(state: Path | dict[str, Any]) -> dict[str, Any]:
    """Return a Playwright-format storage state from a dict or a JSON file.

    Raises:
        WebSkrapError: ``usage`` when the file cannot be read or is not a
            ``{"cookies": [...], "origins": [...]}`` object.
    """
    if isinstance(state, Path):
        try:
            state = json.loads(state.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            msg = f"storage_state could not be read: {exc}"
            raise WebSkrapError(msg, code=ErrorCode.USAGE) from exc
    msg = "storage_state must be an object with cookies and origins"
    if not isinstance(state, dict):
        raise WebSkrapError(msg, code=ErrorCode.USAGE)
    cookies = state.get("cookies", [])
    origins = state.get("origins", [])
    if not isinstance(cookies, list) or not isinstance(origins, list):
        raise WebSkrapError(msg, code=ErrorCode.USAGE)
    if not all(_valid_cookie(cookie) for cookie in cookies):
        msg = "storage_state cookies need string name and value, and a domain"
        raise WebSkrapError(msg, code=ErrorCode.USAGE)
    if not all(_valid_origin(origin) for origin in origins):
        msg = (
            "storage_state origins need an http(s) origin and localStorage entries "
            "with string name and value"
        )
        raise WebSkrapError(msg, code=ErrorCode.USAGE)
    return state


def _strings(entry: dict[str, Any], *keys: str) -> bool:
    return all(isinstance(entry.get(key), str) for key in keys)


def _valid_cookie(cookie: object) -> bool:
    if not isinstance(cookie, dict) or not _strings(cookie, "name", "value", "domain"):
        return False
    expires = cookie.get("expires", -1)
    return (
        isinstance(cookie.get("path", "/"), str)
        and all(isinstance(cookie.get(key, False), bool) for key in ("secure", "httpOnly"))
        and isinstance(expires, int | float)
        and not isinstance(expires, bool)
        and cookie.get("sameSite", "Lax") in ("Strict", "Lax", "None")
        and isinstance(cookie.get("partitionKey", ""), str)
        and isinstance(cookie.get("_crHasCrossSiteAncestor", True), bool)
    )


def _valid_origin(origin: object) -> bool:
    if not isinstance(origin, dict) or not _strings(origin, "origin"):
        return False
    try:
        url = urlsplit(origin["origin"])
        _ = url.port  # raises on an invalid port
    except ValueError:
        return False
    items = origin.get("localStorage", [])
    return (
        url.scheme in ("http", "https")
        and bool(url.hostname)
        and url.username is None
        and url.path in ("", "/")
        and not url.query
        and not url.fragment
        and isinstance(items, list)
        and all(isinstance(item, dict) and _strings(item, "name", "value") for item in items)
    )


def _cookie_param(cookie: dict[str, Any]) -> dict[str, Any]:
    """Convert one Playwright-format cookie to a CDP ``CookieParam``."""
    param = {
        key: cookie[key]
        for key in ("name", "value", "domain", "path", "secure", "httpOnly")
        if key in cookie
    }
    expires = cookie.get("expires", -1)
    if isinstance(expires, int | float) and expires > 0:
        param["expires"] = expires
    if cookie.get("sameSite") in ("Strict", "Lax", "None"):
        param["sameSite"] = cookie["sameSite"]
    if cookie.get("partitionKey"):
        param["partitionKey"] = {
            "topLevelSite": cookie["partitionKey"],
            "hasCrossSiteAncestor": cookie.get("_crHasCrossSiteAncestor", True),
        }
    return param


async def apply_storage_state(browser: CDPBrowser, state: Path | dict[str, Any]) -> None:
    """Restore cookies and ``localStorage`` from a Playwright storage state.

    Cookies go in with ``Storage.setCookies``. For each origin with
    ``localStorage``, a throwaway page opens the origin with its document
    served from here, never fetched, writes the entries from an isolated
    world, and closes. Nothing stays injected into later pages.
    """
    data = load_storage_state(state)
    cookies = [_cookie_param(cookie) for cookie in data.get("cookies", [])]
    if cookies:
        await browser.connection.send("Storage.setCookies", {"cookies": cookies})
    for origin in data.get("origins", []):
        entries = [[item["name"], item["value"]] for item in origin.get("localStorage", [])]
        if entries:
            async with served_page(browser, str(origin["origin"]).rstrip("/") + "/") as page:
                await page.evaluate(
                    "(entries) => { for (const [k, v] of entries) localStorage.setItem(k, v); }",
                    entries,
                )


@asynccontextmanager
async def served_page(
    browser: CDPBrowser,
    url: str,
    *,
    context_id: str | None = None,
    check: HopJudge | None = None,
    credentials: tuple[str, str] | None = None,
    prepare: Callable[[CDPPage], Awaitable[None]] | None = None,
) -> AsyncIterator[CDPPage]:
    """Open a throwaway page at ``url`` with a blank document served from here.

    The page has ``url``'s origin: an https URL is a secure context. Without
    ``check``, every paused request is answered with the blank document, so
    nothing leaves the browser. With ``check``, only the page's own document is
    answered; every other paused request goes to ``check``, which fails a refused
    one. ``credentials`` answer the proxy's challenges only, as in
    :func:`intercept`. ``prepare`` runs before navigation. The page is opened in
    ``context_id`` when given, and closes on exit.
    """
    page = await browser.new_page(context_id=context_id)
    try:
        served = False

        def on_paused(params: dict[str, Any]) -> None:
            nonlocal served
            kind = params.get("resourceType")
            is_document = kind == "Document" and params.get("frameId") == page.target_id
            if check is None or (is_document and not served):
                served = True
                reply = {"requestId": params["requestId"], "responseCode": 200, "body": _BLANK_PAGE}
                _spawn(
                    _send_quietly(page.connection, page.session_id, "Fetch.fulfillRequest", reply)
                )
            elif kind in _SCRIPTED_REQUESTS:
                _spawn(_check_request(page.connection, page.session_id, check, params))
            else:
                refused = {"requestId": params["requestId"], "errorReason": "BlockedByClient"}
                _spawn(
                    _send_quietly(page.connection, page.session_id, "Fetch.failRequest", refused)
                )

        page.connection.on("Fetch.requestPaused", on_paused, session_id=page.session_id)
        enable: dict[str, Any] = {"patterns": [{"urlPattern": "*"}]}
        if credentials is not None:
            page.connection.on(
                "Fetch.authRequired",
                lambda params: _answer_auth(page.connection, page.session_id, credentials, params),
                session_id=page.session_id,
            )
            enable["handleAuthRequests"] = True
        await page.send("Fetch.enable", enable)
        if prepare is not None:
            await prepare(page)
        await page.goto(url, wait_until="load", timeout_s=30)
        yield page
    finally:
        if browser.popups is not None:
            browser.popups.forget(page.target_id)
        await browser.connection.send(
            "Target.closeTarget", {"targetId": page.target_id}, timeout_s=5
        )


async def _check_request(
    connection: CDPConnection, session_id: str | None, check: HopJudge, params: dict[str, Any]
) -> None:
    request = {"requestId": params["requestId"]}
    refusal = await _judged(check, params.get("request", {}).get("url", ""))
    if refusal is None:
        await _send_quietly(connection, session_id, "Fetch.continueRequest", request)
    else:
        await _send_quietly(
            connection,
            session_id,
            "Fetch.failRequest",
            {**request, "errorReason": "BlockedByClient"},
        )

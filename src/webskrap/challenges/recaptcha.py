"""reCAPTCHA v2 and hCaptcha checkbox: find it and click it the way a person would.

Opt-in through ``solve_recaptcha`` for a page that blocks the site, where
:func:`webskrap.challenges.settle` drives :class:`Tick`, and through
:func:`solve` for a checkbox inside a form (the ``browser_solve_captcha``
action).

Both widgets draw the checkbox in an iframe: reCAPTCHA's ``anchor`` frame from
``www.google.com`` or ``www.recaptcha.net``, and hCaptcha's frame from
``*.hcaptcha.com``. On a same-site page, such as Google's own block page,
Chromium keeps the frame in the page's process. Both mark it
``role=checkbox`` and report the result
in ``aria-checked``. CDP's DOM reads them without running anything in the
page, and the box is measured again right before every click.

The click is Turnstile's (:func:`webskrap.challenges.turnstile.click`). When the provider
trusts the browser, the box ticks and the page's own callback continues. When
it does not, it opens an image challenge in a second frame of the same
provider, parked off-screen until then. That challenge is never touched: the
solver stops and the call reports ``blocked`` or ``challenge``.

reCAPTCHA v3 and invisible widgets have no checkbox and are not handled. No
token is read, copied or injected, and no outside solving service is used.
"""

from __future__ import annotations

import asyncio
import re
import time
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from webskrap.challenges.turnstile import box, click, shift, wander
from webskrap.driver import cdp_dom
from webskrap.driver.cdp import CDPPage
from webskrap.driver.human import Box, uniform
from webskrap.errors import WebSkrapError

TIMEOUT_S = 60.0
CLICK_INTERVAL_S = 15.0
MAX_CLICKS = 2
CHECK_TIMEOUT_S = 15.0
DRAW_WAIT_S = 5.0
WANDER_S = (1.0, 2.5)
_OFF_SCREEN = -1000.0
_RECAPTCHA_HOSTS = ("www.google.com", "www.recaptcha.net")
_RECAPTCHA_PATH = re.compile(r"^/recaptcha/(api2|enterprise)/(anchor|bframe)$")


@dataclass
class Widget:
    """One checkbox widget: its provider, checkbox box and state."""

    provider: str
    box: Box | None
    checked: bool
    challenged: bool


@dataclass
class Tick:
    """Clicks on one checkbox that blocks the page.

    :meth:`step` is polled until the page clears. ``seen`` turns True once the
    widget has been drawn. An image challenge ends the attempt: the deadline
    moves to now, so the caller stops waiting.
    """

    page: CDPPage
    deadline: float = field(default_factory=lambda: time.monotonic() + TIMEOUT_S)
    clicks: int = 0
    next_click: float = 0.0
    seen: bool = False

    @property
    def attempts(self) -> int:
        """How many gestures have been made so far."""
        return self.clicks

    async def step(self) -> None:
        """Click the checkbox when it is unticked and a click is due; stop at an image challenge."""
        now = time.monotonic()
        if now >= self.deadline:
            return
        widget = await locate(self.page)
        if widget is None:
            return
        self.seen = True
        if widget.challenged:
            self.deadline = now
            return
        if self.clicks >= MAX_CLICKS or now < self.next_click:
            return
        if widget.checked or widget.box is None:
            return
        with suppress(WebSkrapError):
            if self.clicks == 0:
                await wander(self.page, uniform(*WANDER_S))
                widget = await locate(self.page)
                if widget is None or widget.box is None or widget.checked or widget.challenged:
                    return
            await click(self.page, widget.box)
        self.clicks += 1
        self.next_click = time.monotonic() + CLICK_INTERVAL_S


async def solve(page: CDPPage, timeout_s: float = CHECK_TIMEOUT_S) -> dict[str, Any]:
    """Click the checkbox on ``page`` once and report what happened.

    Returns ``{"provider", "state"}``. ``state`` is ``checked`` (ticked),
    ``challenge`` (an image challenge opened; it is left alone), ``gone`` (the
    widget left the page, usually because its callback navigated),
    ``timeout`` (neither within ``timeout_s``), or ``not_found`` (no drawn
    widget within :data:`DRAW_WAIT_S`, since its script renders it late).
    """
    drawn_by = time.monotonic() + DRAW_WAIT_S
    widget = await locate(page)
    while (widget is None or (widget.box is None and not widget.challenged)) and (
        time.monotonic() < drawn_by
    ):
        await asyncio.sleep(0.25)
        widget = await locate(page)
    if widget is None:
        return {"provider": None, "state": "not_found"}
    provider = widget.provider
    if widget.challenged:
        return {"provider": provider, "state": "challenge"}
    if widget.checked:
        return {"provider": provider, "state": "checked"}
    if widget.box is None:
        return {"provider": provider, "state": "not_found"}
    await click(page, widget.box)
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        await asyncio.sleep(0.25)
        widget = await locate(page)
        if widget is None:
            return {"provider": provider, "state": "gone"}
        if widget.challenged:
            return {"provider": provider, "state": "challenge"}
        if widget.checked:
            return {"provider": provider, "state": "checked"}
    return {"provider": provider, "state": "timeout"}


def provider_of(url: str) -> str | None:
    """Return the provider whose widget frame ``url`` is, or None."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if host in _RECAPTCHA_HOSTS and _RECAPTCHA_PATH.match(parts.path):
        return "reCAPTCHA"
    if (host == "hcaptcha.com" or host.endswith(".hcaptcha.com")) and parts.path.startswith(
        "/captcha/"
    ):
        return "hCaptcha"
    return None


async def locate(page: CDPPage) -> Widget | None:
    """Return the first checkbox widget on ``page``, or None when there is none.

    A provider's challenge frame counts as open once it is on screen.
    """
    widget: Widget | None = None
    challenged = False
    try:
        frames = await cdp_dom.frames(page)
    except WebSkrapError:
        return None
    for frame in frames:
        provider = provider_of(frame.url) if frame.owner is not None else None
        if provider is None:
            continue
        widget = widget or Widget(provider, None, False, False)
        if await _is_challenge(page, frame):
            challenged = challenged or (
                frame.offset_x > _OFF_SCREEN and frame.offset_y > _OFF_SCREEN
            )
            continue
        found = await _checkbox_in(frame)
        if found is not None and widget.box is None:
            widget = Widget(provider, found[0], found[1], False)
    if widget is not None:
        widget.challenged = challenged
    return widget


async def _is_challenge(page: CDPPage, frame: cdp_dom.Frame) -> bool:
    """Tell a provider's image challenge frame from its checkbox frame.

    reCAPTCHA names it in the path (``bframe``). hCaptcha serves both from one
    page and names them only in the ``<iframe>`` element's ``#frame=``
    fragment, which the frame's own URL leaves out.
    """
    if urlsplit(frame.url).path.endswith("/bframe"):
        return True
    if frame.owner is None or frame.owner[0] != page.session_id:
        return False
    try:
        node = await page.send("DOM.describeNode", {"backendNodeId": frame.owner[1]})
    except WebSkrapError:
        return False
    attributes = node["node"].get("attributes", [])
    src = dict(zip(attributes[::2], attributes[1::2], strict=False)).get("src", "")
    return "frame=challenge" in urlsplit(src).fragment


async def _checkbox_in(frame: cdp_dom.Frame) -> tuple[Box, bool] | None:
    """Return the drawn checkbox in the top viewport and whether it is ticked.

    An out-of-process frame has its own session and viewport, so its box is
    shifted. An in-process frame of the top page shares its session: its
    document is found under the ``<iframe>`` element, and its box is already in
    the top viewport. An in-process frame inside an out-of-process one is
    skipped, since the offset of its viewport is not known.
    """
    if frame.owner is None:
        return None
    session = frame.page
    owner_session, owner = frame.owner
    shared = owner_session == session.session_id
    if shared and owner_session != frame.top.session_id:
        return None
    try:
        if shared:
            document = await session.send("DOM.getDocument", {"depth": -1, "pierce": True})
            root = _content_document(document["root"], owner)
        else:
            root = (await session.send("DOM.getDocument", {"depth": 0}))["root"].get("nodeId")
        if not root:
            return None
        found = await session.send(
            "DOM.querySelector", {"nodeId": root, "selector": "[role=checkbox]"}
        )
        node_id = found.get("nodeId")
        if not node_id:
            return None
        model = await session.send("DOM.getBoxModel", {"nodeId": node_id})
        attributes = (await session.send("DOM.getAttributes", {"nodeId": node_id}))["attributes"]
    except WebSkrapError:
        return None
    drawn = box(model["model"]["content"])
    if drawn is None:
        return None
    names = dict(zip(attributes[::2], attributes[1::2], strict=False))
    return (drawn if shared else shift(drawn, frame)), names.get("aria-checked") == "true"


def _content_document(node: dict[str, Any], owner: int) -> int | None:
    """Return the node id of the document inside the ``<iframe>`` ``owner``."""
    stack = [node]
    while stack:
        current = stack.pop()
        if current.get("backendNodeId") == owner:
            return current.get("contentDocument", {}).get("nodeId")
        stack.extend(current.get("children", []))
        stack.extend(current.get("shadowRoots", []))
        if "contentDocument" in current:
            stack.append(current["contentDocument"])
    return None

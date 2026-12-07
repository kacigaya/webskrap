"""Page actions shared by the browser CLI and MCP."""

from __future__ import annotations

import json
from typing import Any

from webskrap.browser import navigation
from webskrap.config.models import ElementState, LoadState
from webskrap.driver import cdp_dom, cdp_session, keyboard, text_search
from webskrap.driver import snapshot as cdp_snapshot
from webskrap.driver.cdp import CDPPage
from webskrap.driver.text_search import text_window
from webskrap.driver.view_types import BrowserView as BrowserView
from webskrap.driver.view_types import Viewport as Viewport
from webskrap.errors import ErrorCode, WebSkrapError

evaluate = cdp_session.evaluate
insert_text = cdp_session.insert_text
page_state = cdp_session.page_state
read_text = cdp_session.read_text
view = cdp_session.view
viewport = cdp_session.viewport
goto = navigation.goto
HISTORY_METHODS = cdp_session.HISTORY_METHODS
history = cdp_session.history
mouse_action = cdp_session.mouse_action
screenshot = cdp_session.screenshot
validate_mouse = cdp_session.validate_mouse

DEFAULT_ACTION_TIMEOUT_MS = 10_000.0

#: Element action name -> value arity: "none", "one" or "many".
ELEMENT_ACTIONS: dict[str, str] = {
    "click": "none",
    "dblclick": "none",
    "hover": "none",
    "check": "none",
    "uncheck": "none",
    "fill": "one",
    "type": "one",
    "select": "many",
}


def element_arguments(action: str, values: list[str]) -> list[Any]:
    """Validate ``values`` against an :data:`ELEMENT_ACTIONS` entry's arity."""
    if action not in ELEMENT_ACTIONS:
        supported = ", ".join(ELEMENT_ACTIONS)
        msg = f"unknown action '{action}': use one of {supported}"
        raise WebSkrapError(msg, code=ErrorCode.USAGE)
    arity = ELEMENT_ACTIONS[action]
    if arity == "none":
        if values:
            msg = f"'{action}' takes no value argument"
            raise WebSkrapError(msg, code=ErrorCode.USAGE)
        return []
    if arity == "one":
        if len(values) != 1:
            msg = f"'{action}' takes exactly one value argument"
            raise WebSkrapError(msg, code=ErrorCode.USAGE)
        return [values[0]]
    if not values:
        msg = f"'{action}' takes at least one value argument"
        raise WebSkrapError(msg, code=ErrorCode.USAGE)
    return [values]


async def element_action(page: CDPPage, action: str, target: str, values: list[str]) -> None:
    """Run an :data:`ELEMENT_ACTIONS` interaction against ``target``.

    ``target`` is a snapshot ref (``e12``) or a CSS selector. Clicks go along a
    human cursor path with a human button hold, refusing a covered element;
    ``type`` clicks into the field and types with human keystroke timing;
    ``fill`` sets the value at once. See :func:`webskrap.driver.cdp_dom.element_action`.
    """
    arguments = element_arguments(action, values)
    await cdp_dom.element_action(page, action, target, arguments)


async def solve_captcha(page: CDPPage) -> dict[str, Any]:
    """Click the reCAPTCHA v2 or hCaptcha checkbox on ``page``; return the state.

    ``captcha`` is :func:`webskrap.challenges.recaptcha.solve`'s ``{"provider", "state"}``.
    """
    from webskrap.challenges import recaptcha

    result = await recaptcha.solve(page)
    return {**await page_state(page), "captcha": result}


async def press(page: CDPPage, key: str) -> dict[str, Any]:
    """Press ``key`` (e.g. ``Enter`` or ``Control+a``); return the page state."""
    await keyboard.press(page, key)
    return await page_state(page)


async def snapshot(
    page: CDPPage,
    *,
    depth: int | None = None,
    target: str | None = None,
    boxes: bool = False,
) -> dict[str, Any]:
    """Return the page state plus a snapshot whose elements carry ``eN`` refs."""
    tree = await cdp_snapshot.snapshot(page, depth=depth, target=target, boxes=boxes)
    return {**await page_state(page), "snapshot": tree}


#: Page text searched by :func:`search_text`; longer text is cut, not refused.
MAX_SEARCH_TEXT_CHARS = 2_000_000


async def search_text(
    page: CDPPage, pattern: str, *, context: int = 1, max_matches: int = 20
) -> dict[str, Any]:
    """Return the lines of the page's visible text that ``pattern`` matches.

    The text is extracted once and searched in Python, never in the page; see
    :mod:`webskrap.text_search` for the caps and the time limit. Only the
    first :data:`MAX_SEARCH_TEXT_CHARS` characters are searched, and
    ``text_searched_truncated`` says when the page had more.
    """
    text_search.validate_search(pattern, context=context, max_matches=max_matches)
    state = await cdp_session.body_text(page, max_chars=MAX_SEARCH_TEXT_CHARS)
    found = await text_search.search_lines(
        state["text"], pattern, context=context, max_matches=max_matches
    )
    return {
        "url": state["url"],
        "title": state["title"],
        "pattern": pattern,
        **found,
        "text_length": state["text_length"],
        "text_searched_truncated": state["text_length"] > MAX_SEARCH_TEXT_CHARS,
    }


def wait_condition(
    text: str | None,
    text_gone: str | None,
    selector: str | None,
    load_state: LoadState | None,
) -> str:
    """Return the name of the single condition :func:`wait_for` should wait on.

    Raises:
        WebSkrapError: If the caller asked for no condition or several. Waiting
            on two things at once has no obvious meaning -- neither "both" nor
            "either" is what a caller who passed two by accident wanted.
    """
    conditions = dict(text=text, text_gone=text_gone, selector=selector, load_state=load_state)
    requested = [name for name, value in conditions.items() if value is not None]
    if len(requested) != 1:
        msg = (
            "wait takes exactly one of text, text_gone, selector or load_state; "
            f"got {len(requested)}"
        )
        raise WebSkrapError(msg, code=ErrorCode.USAGE)
    return requested[0]


async def wait_for(
    page: CDPPage,
    *,
    text: str | None = None,
    text_gone: str | None = None,
    selector: str | None = None,
    selector_state: ElementState = "visible",
    load_state: LoadState | None = None,
    timeout_ms: float = DEFAULT_ACTION_TIMEOUT_MS,
) -> dict[str, Any]:
    """Wait for one page condition, then return the page state that followed.

    Without this, waiting after a click means polling with ``eval`` or hoping a
    fixed timeout is long enough. Exactly one condition is accepted; see
    :func:`wait_condition`.

    Args:
        page: Page to wait on.
        text: Wait until this text is visible.
        text_gone: Wait until this text is no longer visible. Text that was
            never there satisfies this immediately.
        selector: Wait until this snapshot ref or CSS selector reaches
            ``selector_state``.
        selector_state: Element state to wait for, with ``selector``.
        load_state: Wait until the page reaches this load state.
        timeout_ms: How long to wait before giving up.

    Returns:
        ``{"url", "title", "matched"}``, where ``matched`` names the condition.
    """
    condition = wait_condition(text, text_gone, selector, load_state)
    return await cdp_session.wait_for(
        page,
        condition=condition,
        text=text,
        text_gone=text_gone,
        selector=selector,
        selector_state=selector_state,
        load_state=load_state,
        timeout_ms=timeout_ms,
    )


def shape_snapshot(result: dict[str, Any], max_chars: int, offset: int = 0) -> dict[str, Any]:
    """Window a :func:`snapshot` payload's tree to ``max_chars`` from ``offset``.

    An aria snapshot of a real page runs well past what a caller wants in one
    piece, so the tree is paged the same way fetched text is: the reported
    ``next_snapshot_offset`` is what to pass back for the rest, and None means
    the whole tree has been read.
    """
    window = text_window(result["snapshot"], max_chars, offset)
    return {
        **result,
        "snapshot": window.text,
        "snapshot_length": window.length,
        "snapshot_offset": window.offset,
        "snapshot_truncated": window.truncated,
        "next_snapshot_offset": window.next_offset,
    }


def shape_eval_result(value: Any, max_chars: int) -> dict[str, Any]:
    """Bound an ``eval`` result so one careless expression cannot flood a caller.

    ``document.body.innerHTML`` is one keystroke away from ``document.title``,
    and the first can be megabytes. The value is returned as-is while its JSON
    encoding fits ``max_chars``; past that ``result`` is None and the clipped
    encoding is returned as ``result_json`` instead, so a truncated payload is
    never mistaken for valid JSON. ``result_truncated`` is what tells a None
    result apart from an expression that genuinely evaluated to null.
    """
    encoded = json.dumps(value, ensure_ascii=False, default=str)
    limit = max(0, max_chars)
    if len(encoded) <= limit:
        return {"result": value, "result_length": len(encoded), "result_truncated": False}
    return {
        "result": None,
        "result_json": encoded[:limit],
        "result_length": len(encoded),
        "result_truncated": True,
    }

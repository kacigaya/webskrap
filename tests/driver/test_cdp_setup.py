"""Failure handling for browser-level profile setup."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from webskrap.config.models import SessionConfig
from webskrap.config.profiles import get_profile
from webskrap.driver import cdp_setup
from webskrap.driver.cdp import CDPConnection, CDPError, CDPPage


async def test_desktop_window_sizing_allows_an_older_browser_without_the_command() -> None:
    connection = MagicMock(spec=CDPConnection)
    connection.send = AsyncMock(
        side_effect=[{"windowId": 7}, CDPError("CDP error -32601: method not found")]
    )
    page = CDPPage(connection, "session", "page")
    await cdp_setup._fit_window(page, get_profile(None))


@pytest.mark.parametrize(
    "error",
    [CDPError("CDP error -32000: browser window not found"), asyncio.CancelledError()],
)
async def test_desktop_window_sizing_preserves_real_failures_and_cancellation(error) -> None:
    connection = MagicMock(spec=CDPConnection)
    connection.send = AsyncMock(side_effect=[{"windowId": 7}, error])
    page = CDPPage(connection, "session", "page")
    with pytest.raises(type(error)):
        await cdp_setup._fit_window(page, get_profile(None))


async def test_storage_state_restores_partitioned_cookies() -> None:
    browser = MagicMock()
    browser.connection.send = AsyncMock()
    cookie = {"name": "n", "value": "v", "domain": "a.test", "partitionKey": "https://b.test"}
    state = {
        "cookies": [
            cookie,
            {**cookie, "_crHasCrossSiteAncestor": False},
            {**cookie, "partitionKey": ""},
        ]
    }
    await cdp_setup.apply_storage_state(browser, state)
    sent = browser.connection.send.call_args.args[1]["cookies"]
    assert [param.get("partitionKey") for param in sent] == [
        {"topLevelSite": "https://b.test", "hasCrossSiteAncestor": True},
        {"topLevelSite": "https://b.test", "hasCrossSiteAncestor": False},
        None,
    ]


class _FakeConnection:
    def __init__(self) -> None:
        self.handlers: dict[tuple[str, str | None], Any] = {}
        self.sent: list[tuple[str, dict[str, Any]]] = []

    def on(self, method: str, handler: Any, *, session_id: str | None = None) -> None:
        self.handlers[(method, session_id)] = handler

    async def send(self, method: str, params: Any = None, **_: Any) -> dict[str, Any]:
        self.sent.append((method, dict(params or {})))
        return {}


class _FakePage:
    def __init__(self, connection: _FakeConnection) -> None:
        self.connection = connection
        self.session_id = "SESSION"
        self.target_id = "PAGE"

    async def send(self, method: str, params: Any = None, **_: Any) -> dict[str, Any]:
        return await self.connection.send(method, params)

    async def goto(self, url: str, **_: Any) -> dict[str, Any]:
        self.connection.sent.append(("Page.navigate", {"url": url}))
        return {}


class _FakeBrowser:
    def __init__(self) -> None:
        self.connection = _FakeConnection()
        self.page = _FakePage(self.connection)
        self.popups = None

    async def new_page(self, *, context_id: str | None = None) -> _FakePage:
        return self.page


_DOCUMENT = {"requestId": "1", "resourceType": "Document", "frameId": "PAGE"}
_IMAGE = {"requestId": "2", "resourceType": "Image", "frameId": "PAGE"}
_IMAGE_URL = {**_IMAGE, "request": {"url": "http://site.test/a.png"}}


async def _serve_paused(
    check: Any, *events: dict[str, Any], credentials: tuple[str, str] | None = None
) -> _FakeBrowser:
    browser = _FakeBrowser()
    async with cdp_setup.served_page(
        browser, "http://site.test/", check=check, credentials=credentials
    ):
        handler = browser.connection.handlers[("Fetch.requestPaused", "SESSION")]
        for event in events:
            handler(event)
        for _ in range(4):
            await asyncio.sleep(0)
    return browser


def _answered(browser: _FakeBrowser) -> list[tuple[str, str]]:
    return [
        (method, params["requestId"])
        for method, params in browser.connection.sent
        if method.startswith("Fetch.") and method != "Fetch.enable"
    ]


async def test_served_page_without_check_answers_every_paused_request_with_the_blank_page() -> None:
    browser = await _serve_paused(
        None, _DOCUMENT, {**_IMAGE, "request": {"url": "http://site.test/a.png"}}
    )

    assert _answered(browser) == [("Fetch.fulfillRequest", "1"), ("Fetch.fulfillRequest", "2")]
    assert [
        params for method, params in browser.connection.sent if method == "Fetch.fulfillRequest"
    ][0]["body"]


async def test_served_page_with_check_serves_the_document_and_judges_only_scripted_requests() -> (
    None
):
    seen: list[str] = []

    async def check(url: str) -> str | None:
        seen.append(url)
        return "off_scope"

    xhr = {
        "requestId": "3",
        "resourceType": "XHR",
        "frameId": "PAGE",
        "request": {"url": "http://site.test/r.json"},
    }
    browser = await _serve_paused(check, _DOCUMENT, _IMAGE_URL, xhr)

    assert seen == ["http://site.test/r.json"]
    assert _answered(browser) == [
        ("Fetch.fulfillRequest", "1"),
        ("Fetch.failRequest", "2"),
        ("Fetch.failRequest", "3"),
    ]


async def test_served_page_with_check_fails_unscripted_requests_without_judging_them() -> None:
    seen: list[str] = []

    async def check(url: str) -> str | None:
        seen.append(url)
        return None

    favicon = {
        "requestId": "4",
        "resourceType": "Other",
        "frameId": "PAGE",
        "request": {"url": "http://site.test/favicon.ico"},
    }
    browser = await _serve_paused(check, _DOCUMENT, favicon)

    assert seen == []
    assert _answered(browser) == [("Fetch.fulfillRequest", "1"), ("Fetch.failRequest", "4")]


async def test_served_page_answers_only_proxy_challenges_with_the_credentials() -> None:
    browser = _FakeBrowser()

    async def allow(_url: str) -> None:
        return None

    async with cdp_setup.served_page(
        browser,
        "http://site.test/",
        check=allow,
        credentials=("user", "secret"),
    ):
        enable = next(
            params for method, params in browser.connection.sent if method == "Fetch.enable"
        )
        auth = browser.connection.handlers[("Fetch.authRequired", "SESSION")]
        auth({"requestId": "a", "authChallenge": {"source": "Proxy"}})
        auth({"requestId": "b", "authChallenge": {"source": "Server"}})
        for _ in range(3):
            await asyncio.sleep(0)

    assert enable["handleAuthRequests"] is True
    answers = {
        params["requestId"]: params["authChallengeResponse"]
        for method, params in browser.connection.sent
        if method == "Fetch.continueWithAuth"
    }
    assert answers == {
        "a": {"response": "ProvideCredentials", "username": "user", "password": "secret"},
        "b": {"response": "Default"},
    }


async def test_apply_identity_sends_the_session_emulation_to_a_helper_page() -> None:
    connection = _FakeConnection()
    profile = get_profile(None).model_copy(update={"user_agent": "WebSkrapTest/1.0"})

    await cdp_setup.apply_identity(
        _FakePage(connection),
        SessionConfig(profile_mode="full"),
        profile,
    )

    overrides = [
        params for method, params in connection.sent if method == "Emulation.setUserAgentOverride"
    ]
    assert [override["userAgent"] for override in overrides] == ["WebSkrapTest/1.0"]
    assert not any(method == "Fetch.enable" for method, _ in connection.sent)

"""Private-network guard: isolation choice, host verdicts and per-request decisions."""

from __future__ import annotations

import asyncio
import socket
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from webskrap.browser.channels import with_channel_fallback
from webskrap.config.models import SessionConfig
from webskrap.config.profiles import get_profile
from webskrap.driver import cdp_setup, private_net
from webskrap.driver.cdp import CDPConnection, CDPError, CDPPage
from webskrap.driver.popups import PopupGate
from webskrap.driver.private_net import Isolation, PrivateNetGuard, isolation_for
from webskrap.errors import ErrorCode, WebSkrapError

LNA = Isolation.LOCAL_NETWORK_ACCESS
PAUSE = Isolation.PAUSE_ALL


@pytest.mark.parametrize(
    ("channel", "headless", "virtual", "product", "expected"),
    [
        pytest.param("chrome", True, False, "Chrome/158.0.8127.88", LNA, id="chrome-158-headless"),
        pytest.param(
            "chromium", False, True, "Chrome/158.0.8127.36", LNA, id="chromium-158-virtual"
        ),
        pytest.param("chrome", True, False, "Chrome/157.0.1.2", PAUSE, id="chrome-157"),
        pytest.param("msedge", True, False, "Edg/158.0.1.2", PAUSE, id="msedge-158"),
        pytest.param("chromium", False, False, "Chrome/158.0.1.2", PAUSE, id="headed-real-display"),
        pytest.param("chromium", True, False, "", PAUSE, id="unreadable-version"),
        pytest.param("chromium", True, False, "Chrome/abc.1", PAUSE, id="non-numeric-major"),
        pytest.param("chrome", True, False, "Edg/158.0.1.2", PAUSE, id="unexpected-product"),
        pytest.param(
            "chromium", True, False, "HeadlessChrome/158.0.1.2", LNA, id="headless-product"
        ),
        pytest.param(None, True, False, "Chrome/158.0.1.2", PAUSE, id="default-channel"),
    ],
)
def test_isolation_follows_channel_mode_and_launched_version(
    channel: str | None, headless: bool, virtual: bool, product: str, expected: Isolation
) -> None:
    config = SessionConfig(channel=channel, headless=headless, virtual_display=virtual)

    assert isolation_for(config, product) is expected


@pytest.mark.parametrize(
    ("fallback_product", "expected"),
    [
        pytest.param("Chrome/158.0.8127.36", LNA, id="chromium-158"),
        pytest.param("Chrome/157.0.1.1", PAUSE, id="chromium-157"),
    ],
)
async def test_fallback_channel_takes_isolation_from_the_browser_it_launched(
    fallback_product: str, expected: Isolation
) -> None:
    async def run(config: SessionConfig) -> Isolation:
        if config.channel in ("chrome", "msedge"):
            msg = "browser exited during startup or closed the CDP pipe"
            raise WebSkrapError(msg, code=ErrorCode.BROWSER_LAUNCH)
        return isolation_for(config, fallback_product)

    result = await with_channel_fallback(run, SessionConfig(channel="chrome"))

    assert result is expected


@pytest.mark.parametrize(
    ("url", "verdict"),
    [
        pytest.param("http://127.0.0.1/", False, id="loopback-literal"),
        pytest.param("http://[::1]/", False, id="loopback-v6"),
        pytest.param("http://10.1.2.3/", False, id="rfc1918-literal"),
        pytest.param("http://localhost:8000/", False, id="localhost"),
        pytest.param("http://8.8.8.8/", True, id="public-literal"),
        pytest.param("data:text/html,<p>x</p>", True, id="data-url"),
        pytest.param("http:///no-host", None, id="no-host"),
    ],
)
async def test_literal_hosts_are_judged_without_dns(
    monkeypatch: pytest.MonkeyPatch, url: str, verdict: bool | None
) -> None:
    def no_lookup(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("literal hosts need no lookup")

    monkeypatch.setattr(socket, "getaddrinfo", no_lookup)

    assert await PrivateNetGuard(PAUSE)._verdict(url) is verdict


@pytest.mark.parametrize(
    ("answers", "verdict"),
    [
        pytest.param(["127.0.0.1"], False, id="loopback"),
        pytest.param(["8.8.8.8", "10.0.0.5"], False, id="one-private-answer"),
        pytest.param(["93.184.216.34"], True, id="public"),
    ],
)
async def test_names_are_judged_by_every_address_they_resolve_to(
    monkeypatch: pytest.MonkeyPatch, answers: list[str], verdict: bool
) -> None:
    def lookup(host: str, _port: object, *_args: object) -> list[tuple[object, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0)) for address in answers]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)

    assert await PrivateNetGuard(PAUSE)._verdict("https://rebind.example/") is verdict


@pytest.mark.parametrize(
    "error",
    [socket.gaierror(socket.EAI_NONAME, "not known"), ValueError("label too long")],
    ids=["unresolvable", "invalid-name"],
)
async def test_resolution_errors_are_unjudged_and_not_recorded(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def lookup(*_args: object) -> None:
        raise error

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    guard = PrivateNetGuard(PAUSE)

    assert await guard.allows("https://gone.example/", "PAGE") is False
    assert guard.blocked == {}


async def test_one_lookup_serves_concurrent_and_repeated_waiters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def lookup(host: str, *_args: object) -> list[tuple[object, ...]]:
        calls.append(host)
        time.sleep(0.05)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    guard = PrivateNetGuard(PAUSE)

    verdicts = await asyncio.gather(*(guard._verdict("https://shared.example/") for _ in range(3)))
    assert await guard._verdict("https://shared.example/") is True

    assert verdicts == [True, True, True]
    assert calls == ["shared.example"]


async def test_cached_answer_expires_after_its_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def lookup(host: str, *_args: object) -> list[tuple[object, ...]]:
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(private_net, "CACHE_TTL_S", 0.0)
    guard = PrivateNetGuard(PAUSE)

    await guard._verdict("https://expiring.example/")
    await guard._verdict("https://expiring.example/")

    assert calls == ["expiring.example", "expiring.example"]


async def test_slow_lookup_times_out_for_one_waiter_without_cancelling_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def lookup(host: str, *_args: object) -> list[tuple[object, ...]]:
        calls.append(host)
        time.sleep(0.3)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(private_net, "LOOKUP_TIMEOUT_S", 0.05)
    guard = PrivateNetGuard(PAUSE)

    assert await guard._verdict("https://slow.example/") is None
    monkeypatch.setattr(private_net, "LOOKUP_TIMEOUT_S", 5.0)
    assert await guard._verdict("https://slow.example/") is True
    assert calls == ["slow.example"]


def _fetch_handler(connection: MagicMock) -> object:
    return next(
        call.args[1]
        for call in connection.on.call_args_list
        if call.args[0] == "Fetch.requestPaused"
    )


async def _pause(
    guard: PrivateNetGuard,
    params: dict[str, object],
    *,
    top: str | None = "PAGE",
    blocked: tuple[str, ...] = (),
) -> MagicMock:
    connection = MagicMock(spec=CDPConnection)
    connection.send = AsyncMock(return_value={})
    await cdp_setup.intercept(connection, "SESSION", blocked=blocked, guard=guard, top=top)
    _fetch_handler(connection)(params)
    await asyncio.gather(*list(cdp_setup._background))
    return connection


def _decisions(connection: MagicMock) -> list[tuple[str, dict[str, object]]]:
    return [
        (call.args[0], call.args[1])
        for call in connection.send.call_args_list
        if call.args[0] in ("Fetch.continueRequest", "Fetch.failRequest")
    ]


@pytest.mark.parametrize(
    ("resource", "frame", "url", "expected", "recorded"),
    [
        pytest.param(
            "Document", "PAGE", "http://127.0.0.1/", "fail", True, id="main-frame-private"
        ),
        pytest.param("Document", "IFRAME", "http://127.0.0.1/", "fail", False, id="iframe-private"),
        pytest.param("Document", "PAGE", "https://93.184.216.34/", "continue", False, id="public"),
        pytest.param("Script", "PAGE", "http://10.0.0.1/a.js", "fail", False, id="script-private"),
        pytest.param(
            "Script", "PAGE", "https://93.184.216.34/a.js", "continue", False, id="script"
        ),
    ],
)
async def test_each_paused_request_gets_exactly_one_decision(
    resource: str, frame: str, url: str, expected: str, recorded: bool
) -> None:
    guard = PrivateNetGuard(PAUSE)
    params = {
        "requestId": "r1",
        "resourceType": resource,
        "frameId": frame,
        "request": {"url": url},
    }

    connection = await _pause(guard, params)

    decisions = _decisions(connection)
    assert len(decisions) == 1
    method, body = decisions[0]
    if expected == "fail":
        assert method == "Fetch.failRequest"
        assert body == {"requestId": "r1", "errorReason": "AddressUnreachable"}
    else:
        assert method == "Fetch.continueRequest"
        assert body == {"requestId": "r1"}
    assert ("PAGE" in guard.blocked) is recorded


async def test_a_judgement_that_raises_fails_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    guard = PrivateNetGuard(PAUSE)

    async def broken(*_args: object) -> bool:
        raise RuntimeError("resolver crashed")

    monkeypatch.setattr(guard, "allows", broken)
    params = {"requestId": "r9", "resourceType": "Document", "frameId": "PAGE", "request": {}}

    connection = await _pause(guard, params)

    assert _decisions(connection) == [
        ("Fetch.failRequest", {"requestId": "r9", "errorReason": "AddressUnreachable"})
    ]


async def test_lna_guard_leaves_other_requests_unpaused_and_continues_documents_it_judges() -> None:
    guard = PrivateNetGuard(LNA)
    script = {"requestId": "s1", "resourceType": "Script", "frameId": "PAGE", "request": {}}
    private = {
        "requestId": "d1",
        "resourceType": "Document",
        "frameId": "PAGE",
        "request": {"url": "http://192.168.0.9/"},
    }

    connection = await _pause(guard, script)
    assert _decisions(connection) == [("Fetch.continueRequest", {"requestId": "s1"})]

    connection = await _pause(guard, private)
    assert _decisions(connection) == [
        ("Fetch.failRequest", {"requestId": "d1", "errorReason": "AddressUnreachable"})
    ]


@pytest.mark.parametrize(
    ("guard", "blocked", "credentials", "patterns"),
    [
        pytest.param(
            PrivateNetGuard(LNA),
            ("Image",),
            None,
            [
                {"urlPattern": "*", "resourceType": "Image"},
                {"urlPattern": "*", "resourceType": "Document"},
            ],
            id="lna-blocked-and-documents",
        ),
        pytest.param(
            PrivateNetGuard(PAUSE), ("Image",), None, [{"urlPattern": "*"}], id="pause-all"
        ),
        pytest.param(
            PrivateNetGuard(LNA),
            (),
            ("user", "pw"),
            [{"urlPattern": "*"}],
            id="proxy-auth-pauses-every-request",
        ),
    ],
)
async def test_one_fetch_enable_carries_blocked_types_and_the_guard(
    guard: PrivateNetGuard,
    blocked: tuple[str, ...],
    credentials: tuple[str, str] | None,
    patterns: list[dict[str, str]],
) -> None:
    connection = MagicMock(spec=CDPConnection)
    connection.send = AsyncMock(return_value={})

    await cdp_setup.intercept(
        connection, "SESSION", blocked=blocked, credentials=credentials, guard=guard, top="PAGE"
    )

    enable = [call for call in connection.send.call_args_list if call.args[0] == "Fetch.enable"]
    assert len(enable) == 1
    assert enable[0].args[1]["patterns"] == patterns
    assert ("handleAuthRequests" in enable[0].args[1]) is (credentials is not None)


async def test_refused_fetch_enable_with_guard_is_an_internal_error() -> None:
    connection = MagicMock(spec=CDPConnection)
    connection.send = AsyncMock(side_effect=CDPError("CDP error -32000: refused"))

    with pytest.raises(WebSkrapError, match="private network guard could not start") as caught:
        await cdp_setup.intercept(connection, "SESSION", guard=PrivateNetGuard(PAUSE), top="P")

    assert caught.value.code is ErrorCode.INTERNAL


async def test_refused_fetch_enable_without_guard_keeps_its_error() -> None:
    connection = MagicMock(spec=CDPConnection)
    connection.send = AsyncMock(side_effect=CDPError("CDP error -32000: refused"))

    with pytest.raises(CDPError, match="refused"):
        await cdp_setup.intercept(connection, "SESSION", blocked=("Image",))


async def test_guarded_target_whose_routing_fails_is_closed_not_resumed() -> None:
    connection = MagicMock(spec=CDPConnection)

    async def send(method: str, *_args: object, **_kwargs: object) -> dict[str, object]:
        if method == "Fetch.enable":
            raise CDPError("CDP error -32000: refused")
        return {}

    connection.send = AsyncMock(side_effect=send)
    child = CDPPage(connection, "CHILD", "worker-1")
    guard = PrivateNetGuard(PAUSE)

    await cdp_setup._prepare_target(
        child, "shared_worker", SessionConfig(private_net_guard=True), [], guard
    )

    methods = [call.args[0] for call in connection.send.call_args_list]
    assert "Target.closeTarget" in methods
    assert "Runtime.runIfWaitingForDebugger" not in methods


async def test_expired_lookups_are_dropped_when_a_new_host_arrives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def lookup(*_args: object) -> list[tuple[object, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(private_net, "CACHE_TTL_S", 0.0)
    guard = PrivateNetGuard(PAUSE)

    for host in ("a.example", "b.example", "c.example"):
        await guard._verdict(f"https://{host}/")

    assert list(guard._lookups) == ["c.example"]


async def test_lookup_cache_evicts_the_oldest_host_at_its_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def lookup(host: str, *_args: object) -> list[tuple[object, ...]]:
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(private_net, "MAX_CACHED_HOSTS", 2)
    guard = PrivateNetGuard(PAUSE)

    for host in ("a.example", "b.example", "c.example"):
        await guard._verdict(f"https://{host}/")
    assert list(guard._lookups) == ["b.example", "c.example"]

    await guard._verdict("https://a.example/")

    assert calls == ["a.example", "b.example", "c.example", "a.example"]


async def test_refused_auto_attach_fails_page_setup_before_navigation() -> None:
    connection = MagicMock(spec=CDPConnection)

    async def send(method: str, *_args: object, **_kwargs: object) -> dict[str, object]:
        if method == "Target.setAutoAttach":
            raise CDPError("CDP error -32000: refused")
        return {}

    connection.send = AsyncMock(side_effect=send)
    page = CDPPage(connection, "PAGE", "page-1")

    with pytest.raises(CDPError, match="refused"):
        await cdp_setup.prepare_page(
            page,
            SessionConfig(private_net_guard=True),
            get_profile(None),
            PrivateNetGuard(PAUSE),
        )

    methods = [call.args[0] for call in connection.send.call_args_list]
    assert "Fetch.enable" in methods
    assert "Page.navigate" not in methods


async def test_cancelled_judgement_still_gets_one_failed_decision() -> None:
    guard = PrivateNetGuard(PAUSE)
    never = asyncio.Event()

    async def stalled(*_args: object) -> bool:
        await never.wait()
        return True

    guard.allows = stalled  # type: ignore[method-assign]
    connection = MagicMock(spec=CDPConnection)
    connection.send = AsyncMock(return_value={})
    params = {"requestId": "r7", "resourceType": "Script", "frameId": "PAGE", "request": {}}

    task = asyncio.create_task(cdp_setup._judge(connection, "SESSION", guard, None, params, "PAGE"))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _decisions(connection) == [
        ("Fetch.failRequest", {"requestId": "r7", "errorReason": "AddressUnreachable"})
    ]


async def test_popup_gate_resumes_own_pages_and_closes_others() -> None:
    connection = MagicMock(spec=CDPConnection)
    connection.send = AsyncMock(return_value={})
    gate = PopupGate(connection)

    def attached(target: str, session: str, opener: str | None = None) -> dict[str, object]:
        return {
            "sessionId": session,
            "targetInfo": {"targetId": target, "type": "page", "openerId": opener},
        }

    gate.creating()
    gate.attached(attached("early", "S-early"))
    gate.created("early")
    gate.attached(attached("late", "S-late"))
    gate.created("late")
    gate.finished()
    gate.attached(attached("popup", "S-popup", opener="early"))
    gate.attached(attached("stray", "S-stray"))
    await asyncio.gather(*list(gate._tasks))

    sent = [
        (call.args[0], call.kwargs.get("session_id"), call.args[1])
        for call in connection.send.call_args_list
    ]
    assert ("Runtime.runIfWaitingForDebugger", "S-early", {}) in sent
    assert ("Runtime.runIfWaitingForDebugger", "S-late", {}) in sent
    closed = [params["targetId"] for method, _, params in sent if method == "Target.closeTarget"]
    assert closed == ["popup", "stray"]

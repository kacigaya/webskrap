from __future__ import annotations

import asyncio
from itertools import count
from unittest.mock import AsyncMock, MagicMock

import pytest
from anyio import CancelScope, sleep, sleep_forever

from webskrap import SessionConfig, WebSkrapSession
from webskrap.config.profiles import get_profile
from webskrap.driver.launch import CDPBrowser
from webskrap.driver.private_net import Isolation, PrivateNetGuard
from webskrap.errors import ErrorCode, WebSkrapError
from webskrap.scraping import fetch_runtime as module
from webskrap.scraping.fetch_runtime import FetchRuntime


@pytest.fixture
def runtime(monkeypatch: pytest.MonkeyPatch) -> FetchRuntime:
    runtime = FetchRuntime()
    contexts = count()

    async def create(name, config, profile):
        browser = MagicMock(spec=CDPBrowser)
        browser.close = AsyncMock()
        browser.connection = MagicMock()
        browser.connection.closed = False
        browser.connection.send = AsyncMock(
            side_effect=lambda method, *_args, **_kwargs: (
                {"browserContextId": str(next(contexts))}
                if method == "Target.createBrowserContext"
                else {}
            )
        )
        return WebSkrapSession(name=name, config=config, profile=profile, browser=browser)

    monkeypatch.setattr(runtime.client, "_create_session", create)
    monkeypatch.setattr(module, "POOL_IDLE_S", 0)
    return runtime


async def test_named_session_reuses_browser_and_close_releases_it(runtime: FetchRuntime) -> None:
    async with runtime.use("crawl", SessionConfig(), get_profile(None)) as first:
        pass
    async with runtime.use("crawl", SessionConfig(), get_profile(None)) as second:
        assert first is second
    assert await runtime.close_session("crawl") is True
    assert first._closed
    assert await runtime.close_session("crawl") is False
    async with runtime.use("crawl", SessionConfig(), get_profile(None)) as third:
        assert third is not first
    await runtime.close()
    assert third._closed


async def test_named_session_can_reopen_after_close_error(runtime) -> None:
    config, profile = SessionConfig(), get_profile(None)
    async with runtime.use("crawl", config, profile) as first:
        first.browser.close.side_effect = RuntimeError("close failed")
    with pytest.raises(RuntimeError, match="close failed"):
        await runtime.close_session("crawl")
    async with runtime.use("crawl", config, profile) as second:
        assert second.browser is not first.browser
    await runtime.close()


async def test_overlapping_unnamed_fetches_share_browser_until_last_release(runtime) -> None:
    config = SessionConfig()
    profile = get_profile(None)
    async with runtime.use(None, config, profile) as first:
        async with runtime.use(
            None, SessionConfig(navigation_timeout_ms=120_000), profile
        ) as second:
            assert first.browser is second.browser
            assert first._context_id != second._context_id
            assert second.config.navigation_timeout_ms == 120_000
        first.browser.connection.send.assert_awaited_with(
            "Target.disposeBrowserContext", {"browserContextId": second._context_id}, timeout_s=5
        )
        first.browser.close.assert_not_awaited()
    first.browser.close.assert_awaited_once()
    assert runtime.client._sessions == {}
    await runtime.close()


async def test_last_unnamed_browser_stays_warm_then_expires(runtime, monkeypatch) -> None:
    monkeypatch.setattr(module, "POOL_IDLE_S", 0.05)
    config, profile = SessionConfig(), get_profile(None)
    async with runtime.use(None, config, profile) as first:
        pass
    first.browser.close.assert_not_awaited()
    async with runtime.use(None, config, profile) as second:
        assert second.browser is first.browser
        assert second._context_id != first._context_id
    async with runtime.use(None, SessionConfig(channel="chrome"), profile) as other:
        assert other.browser is not first.browser
    first.browser.close.assert_awaited_once()
    other.browser.close.assert_not_awaited()
    await sleep(0.2)
    other.browser.close.assert_awaited_once()
    assert runtime.client._sessions == {}
    assert runtime._pools == {}


async def test_warm_browser_forgets_host_verdicts_between_fetches(runtime, monkeypatch) -> None:
    monkeypatch.setattr(module, "POOL_IDLE_S", 60)
    config, profile = SessionConfig(), get_profile(None)
    async with runtime.use(None, config, profile) as first:
        guard = PrivateNetGuard(Isolation.PAUSE_ALL)
        runtime.client._sessions[first.name].guard = guard
        guard._lookups["rebind.example"] = (
            float("inf"),
            asyncio.get_running_loop().create_future(),
        )
        async with runtime.use(None, config, profile):
            pass
        assert "rebind.example" in guard._lookups
    assert guard._lookups == {}
    await runtime.close()


async def test_dead_warm_browser_is_replaced_and_shutdown_closes_the_warm_one(
    runtime, monkeypatch
) -> None:
    monkeypatch.setattr(module, "POOL_IDLE_S", 60)
    config, profile = SessionConfig(), get_profile(None)
    async with runtime.use(None, config, profile) as first:
        pass
    first.browser.connection.closed = True
    async with runtime.use(None, config, profile) as second:
        assert second.browser is not first.browser
    first.browser.close.assert_awaited_once()
    second.browser.close.assert_not_awaited()
    await runtime.close()
    second.browser.close.assert_awaited_once()


async def test_failed_launch_keeps_the_warm_browser_and_no_empty_pool(runtime, monkeypatch) -> None:
    monkeypatch.setattr(module, "POOL_IDLE_S", 60)
    profile = get_profile(None)
    async with runtime.use(None, SessionConfig(), profile) as warm:
        pass
    launch = runtime.client._create_session

    async def failing(name, config, profile):
        if config.channel == "chrome":
            raise WebSkrapError("launch failed")
        return await launch(name, config, profile)

    monkeypatch.setattr(runtime.client, "_create_session", failing)
    with pytest.raises(WebSkrapError, match="launch failed"):
        async with runtime.use(None, SessionConfig(channel="chrome"), profile):
            pass
    warm.browser.close.assert_not_awaited()
    assert len(runtime._pools) == 1
    await runtime.close()


async def test_idle_close_errors_are_logged_and_other_pools_never_fail_a_fetch(
    runtime, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(module, "POOL_IDLE_S", 60)
    profile = get_profile(None)
    async with runtime.use(None, SessionConfig(), profile) as warm:
        pass
    warm.browser.close.side_effect = RuntimeError("close failed")
    async with runtime.use(None, SessionConfig(channel="chrome"), profile) as other:
        pass
    warm.browser.close.assert_awaited_once()
    other.browser.close.assert_not_awaited()
    other.browser.close.side_effect = RuntimeError("close failed")
    (name,) = runtime._pools
    runtime._expire(name)
    await asyncio.gather(*runtime._cleanup)
    assert "could not close idle fetch browser" in caplog.text
    assert runtime._pools == {}
    await runtime.close()


async def test_cancelling_a_fetch_never_stops_retiring_an_idle_browser(
    runtime, monkeypatch
) -> None:
    monkeypatch.setattr(module, "POOL_IDLE_S", 60)
    profile = get_profile(None)
    async with runtime.use(None, SessionConfig(), profile) as warm:
        pass
    closing, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_close() -> None:
        closing.set()
        await release.wait()
        closed.set()

    warm.browser.close.side_effect = slow_close

    async def other_fetch() -> None:
        async with runtime.use(None, SessionConfig(channel="chrome"), profile):
            pass

    task = asyncio.ensure_future(other_fetch())
    await closing.wait()
    for _ in range(3):
        task.cancel()
        await asyncio.sleep(0)
    release.set()
    await asyncio.gather(task, return_exceptions=True)
    await runtime.close()
    assert closed.is_set()
    assert runtime.client._sessions == {}


async def test_named_pool_never_reuses_incompatible_sessions(runtime, tmp_path) -> None:
    config = SessionConfig()
    profile = get_profile(None)
    try:
        async with runtime.use("first", config, profile) as first:
            pass
        async with runtime.use("compatible", SessionConfig(decline_cookies=True), profile) as peer:
            assert peer.browser is first.browser
            assert peer._context_id != first._context_id
        async with runtime.use(None, config, profile) as unnamed:
            assert unnamed.browser is first.browser
            assert unnamed._context_id != first._context_id
        async with runtime.use("different", SessionConfig(channel="chrome"), profile) as different:
            assert different.browser is not first.browser
        async with runtime.use("profile", config, get_profile("mobile-chrome")) as mobile:
            assert mobile.browser is not first.browser
        for dedicated in (
            SessionConfig(headless=False),
            SessionConfig(virtual_display=True),
            SessionConfig(user_data_dir=tmp_path),
            SessionConfig(storage_state=tmp_path / "state.json"),
        ):
            async with (
                runtime.use("dedicated", dedicated, profile) as one,
                runtime.use("other", dedicated, profile) as two,
            ):
                assert one.browser is not two.browser
                assert one._context_id is two._context_id is None
            assert await runtime.close_session("dedicated")
            assert await runtime.close_session("other")
    finally:
        await runtime.close()
    assert first._closed and peer._closed
    first.browser.close.assert_awaited_once()


async def test_unnamed_fetch_shares_open_named_browser_without_closing_it(runtime) -> None:
    config, profile = SessionConfig(), get_profile(None)
    async with runtime.use("keep", config, profile) as named:
        pass
    async with runtime.use(None, config, profile) as unnamed:
        assert unnamed.browser is named.browser
    named.browser.close.assert_not_awaited()
    async with runtime.use("keep", config, profile) as again:
        assert again.browser is named.browser
        assert again._context_id == named._context_id


async def test_named_session_adopts_warm_browser_and_it_never_expires(runtime, monkeypatch) -> None:
    monkeypatch.setattr(module, "POOL_IDLE_S", 0.05)
    config, profile = SessionConfig(), get_profile(None)
    async with runtime.use(None, config, profile) as warm:
        pass
    async with runtime.use("keep", config, profile) as named:
        assert named.browser is warm.browser
    await sleep(0.2)
    named.browser.close.assert_not_awaited()
    assert await runtime.close_session("keep")
    named.browser.close.assert_awaited_once()
    assert runtime._pools == {}


async def test_browser_stays_warm_when_an_unnamed_fetch_outlives_the_name(
    runtime, monkeypatch
) -> None:
    monkeypatch.setattr(module, "POOL_IDLE_S", 60)
    config, profile = SessionConfig(), get_profile(None)
    async with runtime.use("keep", config, profile) as named:
        pass
    async with runtime.use(None, config, profile):
        assert await runtime.close_session("keep")
    named.browser.close.assert_not_awaited()
    async with runtime.use(None, config, profile) as again:
        assert again.browser is named.browser
    await runtime.close()
    named.browser.close.assert_awaited_once()


async def test_unnamed_fetch_leaves_no_host_verdicts_to_a_named_browser(runtime) -> None:
    config, profile = SessionConfig(), get_profile(None)
    async with runtime.use("keep", config, profile):
        pass
    (owner,) = runtime.client._sessions.values()
    owner.guard = PrivateNetGuard(Isolation.PAUSE_ALL)
    async with runtime.use(None, config, profile):
        owner.guard._lookups["example.com"] = (float("inf"), asyncio.Future())
    assert owner.guard._lookups == {}
    await runtime.close()


async def test_unnamed_pool_keeps_incompatible_settings_separate(runtime, tmp_path) -> None:
    profile = get_profile(None)
    persistent = SessionConfig(user_data_dir=tmp_path)
    async with runtime.use(None, SessionConfig(), profile) as first:
        async with runtime.use(None, SessionConfig(channel="chrome"), profile) as second:
            assert first.browser is not second.browser
        async with runtime.use(None, persistent, profile) as third:
            assert first.browser is not third.browser
            assert third._context_id is None
    await runtime.close()


async def test_unnamed_pool_retires_browser_when_context_creation_fails(runtime) -> None:
    config = SessionConfig()
    profile = get_profile(None)
    async with runtime.use(None, config, profile) as first:
        send = first.browser.connection.send
        create_context = send.side_effect
        send.side_effect = WebSkrapError("connection lost")
        with pytest.raises(WebSkrapError, match="connection lost"):
            async with runtime.use(None, config, profile):
                pytest.fail("failed context was used")
        async with runtime.use(None, config, profile) as second:
            assert first.browser is not second.browser
        send.side_effect = create_context
    first.browser.close.assert_awaited_once()
    await runtime.close()


@pytest.mark.parametrize("cancel_scope", [False, True])
@pytest.mark.parametrize("names", [(None, None), ("first", "second")])
async def test_cancelled_context_creation_disposes_context_while_browser_is_shared(
    runtime, cancel_scope, names
) -> None:
    config = SessionConfig()
    profile = get_profile(None)
    started, release = asyncio.Event(), asyncio.Event()
    scope = CancelScope()
    async with runtime.use(names[0], config, profile) as first:
        send = first.browser.connection.send
        create_context = send.side_effect

        async def delayed_context(method, *args, **kwargs):
            result = create_context(method, *args, **kwargs)
            if method == "Target.createBrowserContext":
                started.set()
                await release.wait()
            return result

        send.side_effect = delayed_context

        async def borrow():
            with scope:
                async with runtime.use(names[1], config, profile):
                    pytest.fail("cancelled fetch ran")

        task = asyncio.create_task(borrow())
        await started.wait()
        if cancel_scope:
            scope.cancel()
        else:
            task.cancel()
        await sleep(0)
        release.set()
        if cancel_scope:
            await task
        else:
            with pytest.raises(asyncio.CancelledError):
                await task
        send.assert_awaited_with(
            "Target.disposeBrowserContext", {"browserContextId": "1"}, timeout_s=5
        )
        first.browser.close.assert_not_awaited()
        async with runtime.use(names[1], config, profile) as second:
            assert first.browser is second.browser
    await runtime.close()


async def test_unnamed_calls_are_isolated_and_cleaned_on_failure(runtime: FetchRuntime) -> None:
    async with runtime.use(None, SessionConfig(), get_profile(None)) as first:
        pass
    assert first._closed
    with pytest.raises(RuntimeError, match="navigation failed"):
        async with runtime.use(None, SessionConfig(), get_profile(None)) as second:
            assert second is not first
            raise RuntimeError("navigation failed")
    assert second._closed
    assert runtime.client._sessions == {}
    await runtime.close()


async def test_changed_options_are_rejected_and_busy_close_refused(runtime: FetchRuntime) -> None:
    config = SessionConfig()
    profile = get_profile(None)
    async with runtime.use("crawl", config, profile):
        with pytest.raises(WebSkrapError, match="busy"):
            await runtime.close_session("crawl")
        with pytest.raises(WebSkrapError, match="options changed"):
            async with runtime.use("crawl", SessionConfig(headless=False), profile):
                pytest.fail("changed launch options accepted")
        with pytest.raises(WebSkrapError, match="options changed"):
            async with runtime.use("crawl", config, get_profile("mobile-chrome")):
                pytest.fail("changed profile accepted")
    await runtime.close()


@pytest.mark.parametrize("name", ["crawl", None])
async def test_concurrent_session_launch_is_shared(
    runtime: FetchRuntime, monkeypatch, name
) -> None:
    create = runtime.client._create_session
    started, release = asyncio.Event(), asyncio.Event()
    launches = 0

    async def blocked_create(*args):
        nonlocal launches
        launches += 1
        started.set()
        await release.wait()
        return await create(*args)

    monkeypatch.setattr(runtime.client, "_create_session", blocked_create)

    async def borrow():
        async with runtime.use(name, SessionConfig(), get_profile(None)) as session:
            return session

    first = asyncio.create_task(borrow())
    await started.wait()
    second = asyncio.create_task(borrow())
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    session = await second
    assert launches == 1
    await runtime.close()
    assert session._closed


async def test_cancelled_unnamed_launch_is_cleaned(runtime: FetchRuntime, monkeypatch) -> None:
    create = runtime.client._create_session
    started, release = asyncio.Event(), asyncio.Event()
    created = []

    async def blocked_create(*args):
        started.set()
        await release.wait()
        session = await create(*args)
        created.append(session)
        return session

    monkeypatch.setattr(runtime.client, "_create_session", blocked_create)

    async def borrow():
        async with runtime.use(None, SessionConfig(), get_profile(None)):
            pytest.fail("cancelled fetch ran")

    task = asyncio.create_task(borrow())
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert created[0]._closed
    assert runtime.client._sessions == {}
    await runtime.close()


async def test_concurrency_limit_and_cancelled_waiter_release_slots(runtime, monkeypatch) -> None:
    monkeypatch.setattr(module, "MAX_FETCH_CONCURRENCY", 2)
    runtime._slots = asyncio.Semaphore(module.MAX_FETCH_CONCURRENCY)
    entered = asyncio.Queue()
    release = asyncio.Event()

    async def fetch_one(index):
        async with runtime.use("crawl", SessionConfig(), get_profile(None)):
            entered.put_nowait(index)
            await release.wait()

    tasks = [asyncio.create_task(fetch_one(i)) for i in range(3)]
    await entered.get()
    await entered.get()
    await asyncio.sleep(0)
    assert entered.empty()
    tasks[-1].cancel()
    release.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert isinstance(results[-1], asyncio.CancelledError)
    assert runtime._slots._value == 2
    await runtime.close()


async def test_session_limit_recovers_after_close(runtime, monkeypatch) -> None:
    monkeypatch.setattr(module, "MAX_FETCH_SESSIONS", 1)
    async with runtime.use("one", SessionConfig(), get_profile(None)):
        pass
    with pytest.raises(WebSkrapError, match="limit reached"):
        async with runtime.use("two", SessionConfig(), get_profile(None)):
            pytest.fail("session limit exceeded")
    await runtime.close_session("one")
    async with runtime.use("two", SessionConfig(), get_profile(None)):
        pass
    await runtime.close()


async def test_failed_launch_can_retry_with_different_options(runtime, monkeypatch) -> None:
    create = runtime.client._create_session
    monkeypatch.setattr(
        runtime.client, "_create_session", AsyncMock(side_effect=RuntimeError("launch failed"))
    )
    with pytest.raises(RuntimeError, match="launch failed"):
        async with runtime.use("crawl", SessionConfig(), get_profile(None)):
            pytest.fail("failed launch ran")
    monkeypatch.setattr(runtime.client, "_create_session", create)
    async with runtime.use("crawl", SessionConfig(headless=False), get_profile(None)):
        pass
    await runtime.close()


async def test_closed_runtime_rejects_waiting_and_new_calls(runtime) -> None:
    runtime._slots = asyncio.Semaphore(1)
    entered = asyncio.Event()

    async def waiting_call():
        entered.set()
        async with runtime.use("queued", SessionConfig(), get_profile(None)):
            pytest.fail("closed runtime launched a browser")

    async with runtime.use("active", SessionConfig(), get_profile(None)):
        waiter = asyncio.create_task(waiting_call())
        await entered.wait()
        await runtime.close()
    with pytest.raises(WebSkrapError, match="runtime is closed"):
        await waiter
    with pytest.raises(WebSkrapError, match="runtime is closed"):
        async with runtime.use(None, SessionConfig(), get_profile(None)):
            pytest.fail("closed runtime reopened")


async def test_shutdown_releases_named_context_opening_during_shutdown(
    runtime, monkeypatch
) -> None:
    create = runtime.client._create_session
    started, release = asyncio.Event(), asyncio.Event()

    async def blocked_create(*args):
        started.set()
        await release.wait()
        return await create(*args)

    monkeypatch.setattr(runtime.client, "_create_session", blocked_create)

    async def borrow():
        async with runtime.use("opening", SessionConfig(), get_profile(None)):
            pytest.fail("closed runtime exposed the opening context")

    borrowing = asyncio.create_task(borrow())
    await started.wait()
    closing = asyncio.create_task(runtime.close())
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(WebSkrapError, match="runtime is closed"):
        await borrowing
    await closing
    assert runtime._entries == runtime._pools == runtime.client._sessions == {}


async def test_cancelled_named_launch_is_reaped_and_slot_reusable(runtime, monkeypatch) -> None:
    monkeypatch.setattr(module, "MAX_FETCH_SESSIONS", 1)
    create = runtime.client._create_session
    started, release = asyncio.Event(), asyncio.Event()
    created = []
    scopes = asyncio.Queue()

    async def blocked_create(*args):
        started.set()
        await release.wait()
        session = await create(*args)
        created.append(session)
        return session

    monkeypatch.setattr(runtime.client, "_create_session", blocked_create)

    async def borrow():
        with CancelScope() as scope:
            scopes.put_nowait(scope)
            async with runtime.use("cancelled", SessionConfig(), get_profile(None)):
                pytest.fail("cancelled fetch ran")

    task = asyncio.create_task(borrow())
    scope = await scopes.get()
    await started.wait()
    scope.cancel()
    await asyncio.sleep(0)
    release.set()
    await task
    assert created[0]._closed
    assert runtime.client._sessions == {}
    async with runtime.use("new", SessionConfig(), get_profile(None)):
        pass
    await runtime.close()


async def test_repeated_cancellation_releases_named_borrower_under_lock_contention(runtime) -> None:
    scopes = asyncio.Queue()
    entered = asyncio.Event()

    async def borrow():
        with CancelScope() as scope:
            scopes.put_nowait(scope)
            async with runtime.use("crawl", SessionConfig(), get_profile(None)):
                entered.set()
                await sleep_forever()

    task = asyncio.create_task(borrow())
    scope = await scopes.get()
    await entered.wait()
    async with runtime._lock:
        scope.cancel()
        await sleep(0)
        assert not task.done()
    await task
    assert await runtime.close_session("crawl") is True
    await runtime.close()


async def test_closing_browser_does_not_block_other_fetches(runtime, monkeypatch) -> None:
    async with runtime.use("closing", SessionConfig(), get_profile(None)):
        pass
    close = runtime.client.close_session
    started, release = asyncio.Event(), asyncio.Event()

    async def blocked_close(name):
        started.set()
        await release.wait()
        return await close(name)

    monkeypatch.setattr(runtime.client, "close_session", blocked_close)
    closing = asyncio.create_task(runtime.close_session("closing"))
    await started.wait()
    async with runtime.use("other", SessionConfig(), get_profile(None)):
        pass
    with pytest.raises(WebSkrapError, match="is closing"):
        async with runtime.use("closing", SessionConfig(), get_profile(None)):
            pytest.fail("closing name was reused")
    release.set()
    assert await closing
    await runtime.close()


async def test_navigation_timeout_can_vary_without_relaunch(runtime) -> None:
    async with runtime.use("crawl", SessionConfig(), get_profile(None)) as first:
        pass
    async with runtime.use(
        "crawl", SessionConfig(navigation_timeout_ms=120_000), get_profile(None)
    ) as second:
        assert second is first
    await runtime.close()


async def test_per_call_options_can_vary_without_relaunch(runtime) -> None:
    async with runtime.use("crawl", SessionConfig(), get_profile(None)) as first:
        pass
    async with runtime.use(
        "crawl",
        SessionConfig(
            decline_cookies=True,
            solve_cloudflare=True,
            solve_datadome=True,
            solve_perimeterx=True,
            solve_recaptcha=True,
        ),
        get_profile(None),
    ) as second:
        assert second is first
    await runtime.close()


@pytest.mark.parametrize("name", ["", "  ", "x" * 129])
async def test_invalid_session_name_is_rejected(runtime, name) -> None:
    with pytest.raises(WebSkrapError, match="1-128 characters"):
        async with runtime.use(name, SessionConfig(), get_profile(None)):
            pytest.fail("invalid name accepted")
    await runtime.close()


async def test_fetch_sessions_deny_downloads_in_their_own_context(runtime: FetchRuntime) -> None:
    async with runtime.use(None, SessionConfig(), get_profile(None)) as pooled:
        pooled.browser.connection.send.assert_any_await(
            "Browser.setDownloadBehavior",
            {"behavior": "deny", "browserContextId": pooled._context_id},
        )
    async with runtime.use("crawl", SessionConfig(headless=False), get_profile(None)) as default:
        assert default._context_id is None
        default.browser.connection.send.assert_any_await(
            "Browser.setDownloadBehavior", {"behavior": "deny"}
        )
    await runtime.close()


async def test_failed_download_denial_never_hands_out_the_session(monkeypatch) -> None:
    runtime = FetchRuntime()
    contexts = count()

    async def create(name, config, profile):
        browser = MagicMock(spec=CDPBrowser)
        browser.close = AsyncMock()

        async def send(method, *_args, **_kwargs):
            if method == "Browser.setDownloadBehavior":
                raise WebSkrapError("connection lost")
            return {"browserContextId": str(next(contexts))}

        browser.connection = MagicMock()
        browser.connection.send = AsyncMock(side_effect=send)
        return WebSkrapSession(name=name, config=config, profile=profile, browser=browser)

    monkeypatch.setattr(runtime.client, "_create_session", create)
    monkeypatch.setattr(module, "POOL_IDLE_S", 0)
    entered = False
    with pytest.raises(WebSkrapError, match="could not disable downloads") as error:
        async with runtime.use(None, SessionConfig(), get_profile(None)):
            entered = True
    assert error.value.code is ErrorCode.INTERNAL
    assert not entered
    assert runtime.client._sessions == {}
    await runtime.close()

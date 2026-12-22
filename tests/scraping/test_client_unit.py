from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from anyio import CancelScope, sleep

from webskrap.browser import gpu as gpu_module
from webskrap.browser import probe
from webskrap.browser.channels import with_channel_fallback
from webskrap.browser.consent import SETTLED_PAGE_TIMEOUT_MS
from webskrap.browser.gpu import effective_gpu, hardware_gpu_available, lavapipe_available
from webskrap.browser.probe import browser_doctor
from webskrap.challenges import _DETECT_SCRIPT
from webskrap.config.models import GpuBackend, SessionConfig
from webskrap.config.profile import ProxyConfig
from webskrap.config.profiles import get_profile
from webskrap.config.search import SearchEngine
from webskrap.display import VirtualDisplay
from webskrap.driver.cdp import CDPConnection, CDPPage
from webskrap.driver.human import bezier_path
from webskrap.driver.launch import CDPBrowser
from webskrap.errors import ErrorCode, WebSkrapError
from webskrap.scraping import client as client_module
from webskrap.scraping import session as session_module
from webskrap.scraping.client import WebSkrapClient
from webskrap.scraping.session import _EXTRACT_SCRIPT, WebSkrapSession

SEARCH_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "search"
EXECUTABLE = Path("/browsers/chrome")


def _fake_browser(user_agent: str = "") -> MagicMock:
    browser = MagicMock(spec=CDPBrowser)
    browser.connection = MagicMock(spec=CDPConnection)
    browser.connection.send = AsyncMock(
        return_value={"userAgent": user_agent, "product": "Chrome/150.0", "cookies": []}
    )
    browser.close = AsyncMock()
    return browser


async def test_ua_probe_is_shared_cached_and_reset_on_close(monkeypatch) -> None:
    client = WebSkrapClient()
    probe = AsyncMock(return_value="Chrome/140.0")
    monkeypatch.setattr(client_module, "_probe_headless_user_agent", probe)
    config = SessionConfig(mask_headless_user_agent=True)
    uas = await asyncio.gather(
        *(client._headless_clean_user_agent(EXECUTABLE, config) for _ in range(8))
    )
    assert uas == ["Chrome/140.0"] * 8
    assert probe.await_count == 1
    await client._headless_clean_user_agent(Path("/browsers/chromium"), config)
    assert probe.await_count == 2
    await client.close()
    await client._headless_clean_user_agent(EXECUTABLE, config)
    assert probe.await_count == 3


async def test_failed_ua_probe_is_not_cached(monkeypatch) -> None:
    client = WebSkrapClient()
    probe = AsyncMock(side_effect=[None, "Chrome/140.0"])
    monkeypatch.setattr(client_module, "_probe_headless_user_agent", probe)
    assert await client._headless_clean_user_agent(EXECUTABLE, SessionConfig()) is None
    assert await client._headless_clean_user_agent(EXECUTABLE, SessionConfig()) == "Chrome/140.0"
    assert probe.await_count == 2


async def test_ua_probe_rewrites_native_version_and_closes_without_sleep(monkeypatch) -> None:
    browser = _fake_browser("Mozilla/5.0 HeadlessChrome/140.0.1 Safari/537.36")
    monkeypatch.setattr(client_module, "launch", AsyncMock(return_value=browser))
    sleep_mock = AsyncMock(side_effect=AssertionError("UA probe must not sleep"))
    monkeypatch.setattr("webskrap.scraping.client.asyncio.sleep", sleep_mock)
    ua = await WebSkrapClient()._headless_clean_user_agent(EXECUTABLE, SessionConfig())
    assert ua == "Mozilla/5.0 Chrome/140.0.1 Safari/537.36"
    browser.close.assert_awaited_once()
    sleep_mock.assert_not_awaited()


async def test_ua_probe_keeps_the_session_proxy_and_network_flags(monkeypatch) -> None:
    browser = _fake_browser("HeadlessChrome/156.0")
    launch = AsyncMock(return_value=browser)
    monkeypatch.setattr(client_module, "launch", launch)
    config = SessionConfig(
        chromium_sandbox=False,
        proxy=ProxyConfig(server="http://127.0.0.1:18888", username="user", password="secret"),
        launch_args=["--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"],
    )
    assert await client_module._probe_headless_user_agent(EXECUTABLE, config) == "Chrome/156.0"
    args = launch.call_args.kwargs["args"]
    assert "--proxy-server=http://127.0.0.1:18888" in args
    assert "--webrtc-ip-handling-policy=disable_non_proxied_udp" in args
    assert "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1" in args
    assert "secret" not in repr(launch.call_args)
    browser.close.assert_awaited_once()


class _Launcher:
    """Stands in for ``cdp.launch`` and records how the browser was started."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, executable: Path, **options: Any) -> MagicMock:
        self.calls.append({"executable": executable, **options})
        if self.fail:
            raise WebSkrapError("browser failed to launch", code=ErrorCode.BROWSER_LAUNCH)
        return _fake_browser()

    @property
    def options(self) -> dict[str, Any]:
        return self.calls[-1] if self.calls else {}


class _FakeDisplay:
    def __init__(self) -> None:
        self.stopped = 0
        self.origin = (1792, 0)
        self.env = {"DISPLAY": ":99", "XAUTHORITY": "/tmp/webskrap-display-x/Xauthority"}

    async def stop(self) -> None:
        self.stopped += 1

    stop_after = VirtualDisplay.stop_after

    def window_args(self, args: list[str], _width: int, _height: int) -> list[str]:
        return args


def _launch_client(
    monkeypatch: pytest.MonkeyPatch, launcher: _Launcher, *, probe: bool = False
) -> tuple[WebSkrapClient, list[_FakeDisplay], list[tuple[int, int]]]:
    displays: list[_FakeDisplay] = []
    sizes: list[tuple[int, int]] = []

    async def fake_start(width: int, height: int, **_kwargs: object) -> _FakeDisplay:
        sizes.append((width, height))
        displays.append(_FakeDisplay())
        return displays[-1]

    async def no_probe(*_args: object) -> str:
        raise AssertionError("the UA probe must not run here")

    from webskrap.display import _macos

    monkeypatch.setattr("webskrap.scraping.client.VirtualDisplay.start", fake_start)
    monkeypatch.setattr(_macos, "place_browser", AsyncMock())
    monkeypatch.setattr(client_module, "launch", launcher)
    monkeypatch.setattr(client_module, "find_executable", lambda _channel: EXECUTABLE)
    client = WebSkrapClient()
    if not probe:
        monkeypatch.setattr(client, "_headless_clean_user_agent", no_probe)
    return client, displays, sizes


async def test_explicit_ua_skips_probe(monkeypatch) -> None:
    launcher = _Launcher()
    client, _displays, _sizes = _launch_client(monkeypatch, launcher)
    config = SessionConfig(mask_headless_user_agent=True, launch_args=["--user-agent=Caller UA"])
    session = await client._create_session("ua", config, get_profile(None))
    assert "--user-agent=Caller UA" in launcher.options["args"]
    await session.close()


async def test_masked_headless_ua_goes_in_as_a_launch_flag(monkeypatch) -> None:
    launcher = _Launcher()
    client, _displays, _sizes = _launch_client(monkeypatch, launcher, probe=True)
    monkeypatch.setattr(client, "_headless_clean_user_agent", AsyncMock(return_value="Clean UA"))
    session = await client._create_session(
        "ua", SessionConfig(mask_headless_user_agent=True), get_profile(None)
    )
    assert "--user-agent=Clean UA" in launcher.options["args"]
    assert launcher.options["headless"] is True
    await session.close()


async def test_session_close_survives_repeated_cancellation() -> None:
    async def checkpoint_close() -> None:
        await sleep(0)
        await sleep(0)

    browser = _fake_browser()
    browser.close = AsyncMock(side_effect=checkpoint_close)
    session = WebSkrapSession(
        name="cancelled", browser=browser, config=SessionConfig(), profile=get_profile(None)
    )
    with CancelScope() as scope:
        scope.cancel()
        await session.close()
    assert session._closed
    browser.close.assert_awaited_once()


class _ManagedSession:
    def __init__(self) -> None:
        self._closed = False

    async def close(self) -> None:
        self._closed = True


async def _new_managed_session() -> _ManagedSession:
    return _ManagedSession()


async def test_failed_close_keeps_client_ownership(monkeypatch) -> None:
    client = WebSkrapClient()
    monkeypatch.setattr(client, "_create_session", lambda *_args: _new_managed_session())
    session = await client.session("retained")
    close = session.close
    monkeypatch.setattr(session, "close", AsyncMock(side_effect=RuntimeError("close failed")))
    with pytest.raises(RuntimeError, match="close failed"):
        await client.close_session("retained")
    assert client._sessions["retained"] is session
    monkeypatch.setattr(session, "close", close)
    assert await client.close_session("retained") is True
    await client.close()


class _FakePage:
    """A CDP page stand-in that answers WebSkrap's own page scripts.

    ``challenges`` are the successive answers of the challenge probe; the
    last one repeats. ``states`` are what ``cdp_dom.element_state`` reports
    for a readiness target, in order.
    """

    def __init__(
        self,
        *,
        html: str = "<html><body>Page body</body></html>",
        text: str = "Visible body",
        challenges: list[object] | None = None,
    ) -> None:
        self.html = html
        self.text = text
        self.challenges = list(challenges or [None])
        self.requested: list[str] = []
        self.scripts: list[str] = []
        self.extraction_args: list[dict[str, object]] = []
        self.default_timeout_s = 30.0
        self.target_id = "F1"

    def record(self, *_methods: str) -> MagicMock:
        return MagicMock(events=[])

    async def goto(self, url: str, *, wait_until: str, timeout_s: float) -> dict[str, Any]:
        self.requested.append(url)
        return {"status": 200, "headers": {"Content-Type": "text/html"}}

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        self.scripts.append(script)
        if script == _DETECT_SCRIPT:
            answer = self.challenges.pop(0) if len(self.challenges) > 1 else self.challenges[0]
            if isinstance(answer, BaseException):
                raise answer
            return {"provider": answer, "kind": "challenge"} if answer else None
        if script == _EXTRACT_SCRIPT:
            self.extraction_args.append(arg)
            return {
                "url": self.requested[-1],
                "title": "Title",
                "text": self.text if arg["text_only"] else self.html,
                "links": [],
                "links_total": 0,
            }
        raise AssertionError(f"unexpected script: {script[:60]}")


def _session(page: _FakePage | None = None, **config: Any) -> WebSkrapSession:
    session = WebSkrapSession(
        name="test",
        browser=_fake_browser(),
        config=SessionConfig(**config),
        profile=get_profile(None),
    )
    session.closed_pages = []  # type: ignore[attr-defined]

    async def new_page(*, text_only: bool = False, _hops: Any = None) -> Any:
        if page is None:
            raise AssertionError("no page may open")
        return page

    async def close_page(closed: Any) -> None:
        session.closed_pages.append(closed)  # type: ignore[attr-defined]

    session.new_page = new_page  # type: ignore[method-assign]
    session.close_page = close_page  # type: ignore[method-assign]
    return session


def _element_states(monkeypatch: pytest.MonkeyPatch, *states: str) -> list[str]:
    """Make ``cdp_dom.element_state`` report ``states`` in turn; return the targets asked."""
    asked: list[str] = []
    remaining = list(states)

    async def element_state(_page: object, target: str) -> str:
        asked.append(target)
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    monkeypatch.setattr("webskrap.driver.cdp_dom.element_state", element_state)
    return asked


async def test_fetch_text_only_reads_visible_text_not_html() -> None:
    page = _FakePage()
    session = _session(page)

    result = await session.fetch("https://example.test", text_only=True)

    assert result.text == "Visible body"
    assert result.headers == {"content-type": "text/html"}
    assert page.scripts.count(_EXTRACT_SCRIPT) == 1
    assert page.extraction_args == [{"text_only": True, "max_links": None}]
    assert session.closed_pages == [page]  # type: ignore[attr-defined]
    assert result.cookie_notice_declined is None


@pytest.mark.parametrize("provider", ["DataDome", "Cloudflare"])
async def test_fetch_blocks_challenges_before_consent_or_extraction(provider, monkeypatch) -> None:
    page = _FakePage(challenges=[provider])
    decline = AsyncMock()
    monkeypatch.setattr("webskrap.scraping.session._decline_cookies", decline)
    asked = _element_states(monkeypatch, "visible")
    session = _session(page, decline_cookies=True)
    with pytest.raises(WebSkrapError) as error:
        await session.fetch("https://example.test", ready_selector="#quote")
    assert error.value.code is ErrorCode.BLOCKED
    assert provider in str(error.value)
    decline.assert_not_awaited()
    assert asked == []
    assert _EXTRACT_SCRIPT not in page.scripts
    assert session.closed_pages == [page]  # type: ignore[attr-defined]


async def test_fetch_waits_for_visible_selector_before_extracting(monkeypatch) -> None:
    page = _FakePage(text="Ready quote form")
    asked = _element_states(monkeypatch, "hidden", "hidden", "visible")
    session = _session(page)
    result = await session.fetch(
        "https://example.test", ready_selector="#quote", timeout_ms=4321, text_only=True
    )
    assert asked == ["#quote"] * 3
    assert result.text == "Ready quote form"
    assert session.closed_pages == [page]  # type: ignore[attr-defined]


@pytest.mark.parametrize("provider", [None, "DataDome"])
async def test_readiness_timeout_rechecks_challenge_and_closes_page(provider, monkeypatch) -> None:
    page = _FakePage(challenges=[None, provider])
    _element_states(monkeypatch, "hidden")
    session = _session(page)
    with pytest.raises(WebSkrapError) as error:
        await session.fetch("https://example.test", ready_selector="#quote", timeout_ms=150)
    assert error.value.code is (ErrorCode.BLOCKED if provider else ErrorCode.TIMEOUT)
    assert _EXTRACT_SCRIPT not in page.scripts
    assert session.closed_pages == [page]  # type: ignore[attr-defined]


async def test_fetch_rechecks_challenge_after_consent(monkeypatch) -> None:
    page = _FakePage(challenges=[None, "DataDome"])
    monkeypatch.setattr("webskrap.scraping.session._decline_cookies", AsyncMock(return_value="cmp"))
    session = _session(page, decline_cookies=True)
    with pytest.raises(WebSkrapError) as error:
        await session.fetch("https://example.test")
    assert error.value.code is ErrorCode.BLOCKED
    assert session.closed_pages == [page]  # type: ignore[attr-defined]


@pytest.mark.parametrize("selector", ["", "  "])
async def test_fetch_rejects_blank_readiness_without_opening_page(selector) -> None:
    with pytest.raises(WebSkrapError) as error:
        await _session().fetch("https://example.test", ready_selector=selector)
    assert error.value.code is ErrorCode.USAGE


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("file:///etc/passwd", id="file"),
        pytest.param("ftp://example.test/x", id="ftp"),
        pytest.param("https://user:pass@example.test/", id="userinfo"),
    ],
)
async def test_fetch_rejects_unfetchable_targets_without_a_page(url: str) -> None:
    with pytest.raises(WebSkrapError) as caught:
        await _session().fetch(url)
    assert caught.value.code is ErrorCode.USAGE


def _record_declines(monkeypatch: pytest.MonkeyPatch, answer: str | None) -> list[float]:
    timeouts: list[float] = []

    async def fake_decline(_page: object, *, timeout_ms: float) -> str | None:
        timeouts.append(timeout_ms)
        return answer

    monkeypatch.setattr("webskrap.scraping.session._decline_cookies", fake_decline)
    return timeouts


async def test_fetch_declines_cookie_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    timeouts = _record_declines(monkeypatch, "cmp")
    session = _session(_FakePage(), decline_cookies=True, decline_cookies_timeout_ms=1234)

    result = await session.fetch("https://example.test")

    assert result.cookie_notice_declined == "cmp"
    assert timeouts == [1234]


async def test_networkidle_shrinks_the_decline_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    timeouts = _record_declines(monkeypatch, None)
    session = _session(_FakePage(), decline_cookies=True, decline_cookies_timeout_ms=5_000)

    await session.fetch("https://example.test", wait_until="networkidle")
    await session.fetch("https://example.test", wait_until="domcontentloaded")

    # networkidle already waited out the CMP script; do not wait for it twice.
    assert timeouts == [SETTLED_PAGE_TIMEOUT_MS, 5_000]


async def test_fetch_skips_cookie_decline_when_disabled(monkeypatch) -> None:
    timeouts = _record_declines(monkeypatch, "cmp")

    result = await _session(_FakePage(), decline_cookies=False).fetch("https://example.test")

    assert result.cookie_notice_declined is None
    assert timeouts == []


async def test_fetch_consent_override_is_per_call_and_preserves_config(monkeypatch) -> None:
    timeouts = _record_declines(monkeypatch, "cmp")
    session = _session(_FakePage(), decline_cookies=True)
    skipped = await session.fetch("https://example.test", decline_cookies=False)
    clicked = await session.fetch("https://example.test", decline_cookies=True)
    assert skipped.cookie_notice_declined is None
    assert clicked.cookie_notice_declined == "cmp"
    assert len(timeouts) == 1
    assert session.config.decline_cookies is True


def _search_page(fixture: str) -> _FakePage:
    return _FakePage(html=(SEARCH_FIXTURES / fixture).read_text(encoding="utf-8"))


async def test_search_loads_the_results_page_and_caps_the_hits(monkeypatch) -> None:
    page = _search_page("bing.html")
    # Bing's head-only interstitial has no body children; the read waits them out.
    asked = _element_states(monkeypatch, "detached", "visible")
    session = _session(page)

    result = await session.search("example domain", max_results=2)

    assert page.requested == ["https://www.bing.com/search?q=example+domain"]
    assert asked == ["body > *", "body > *"]
    assert page.scripts.count(_EXTRACT_SCRIPT) == 1
    assert page.extraction_args == [{"text_only": False, "max_links": None}]
    assert result.final_url == page.requested[0]
    assert session.closed_pages == [page]  # type: ignore[attr-defined]
    assert result.query == "example domain"
    assert "elapsed_ms" in result.timings
    assert result.engine is SearchEngine.BING
    assert result.url == page.requested[0]
    assert result.status == 200
    assert result.ok is True
    assert [hit.url for hit in result.hits] == [
        "https://example.com/",
        "https://www.iana.org/help/example-domains",
    ]
    assert result.hits_total == 3


async def test_search_selects_the_engine(monkeypatch) -> None:
    page = _search_page("ddg.html")
    _element_states(monkeypatch, "visible")

    result = await _session(page).search("example domain", engine=SearchEngine.DDG)

    assert page.requested == ["https://html.duckduckgo.com/html/?q=example+domain"]
    assert result.engine is SearchEngine.DDG
    assert result.hits_total == 4


async def test_search_goes_through_the_consent_path(monkeypatch: pytest.MonkeyPatch) -> None:
    _record_declines(monkeypatch, "cmp")
    _element_states(monkeypatch, "visible")
    session = _session(_search_page("bing.html"), decline_cookies=True)

    result = await session.search("example domain", engine=SearchEngine.BING)

    assert result.cookie_notice_declined == "cmp"


async def test_search_reports_a_challenge_page_as_blocked(monkeypatch) -> None:
    _element_states(monkeypatch, "visible")
    with pytest.raises(WebSkrapError) as excinfo:
        await _session(_search_page("bing_challenge.html")).search("example domain")

    assert excinfo.value.code is ErrorCode.BLOCKED


async def test_search_reads_the_page_that_replaced_a_cleared_waf_challenge(monkeypatch) -> None:
    _element_states(monkeypatch, "visible")
    page = _search_page("bing.html")
    challenge = {"status": 202, "headers": {"x-amzn-waf-action": "challenge"}}
    real = {"status": 200, "headers": {"content-type": "text/html"}}
    loaded = page.goto

    async def goto(url: str, **kwargs: Any) -> dict[str, Any]:
        await loaded(url, **kwargs)
        return challenge

    page.goto = goto  # type: ignore[method-assign]
    page.record = lambda *_methods: MagicMock(  # type: ignore[method-assign]
        events=[
            ("Network.responseReceived", {"loaderId": "L2", "type": "Document", "response": real}),
            ("Page.frameNavigated", {"frame": {"id": "F1", "loaderId": "L2"}}),
        ]
    )

    result = await _session(page).search("example domain")

    assert result.status == 200
    assert result.hits_total == 3


async def test_search_rejects_a_blank_query_before_opening_a_page() -> None:
    with pytest.raises(WebSkrapError) as excinfo:
        await _session().search("   ")

    assert excinfo.value.code is ErrorCode.USAGE


async def test_search_on_a_closed_session_fails() -> None:
    session = _session()
    session._closed = True

    with pytest.raises(WebSkrapError, match="is closed"):
        await session.search("example domain")


async def test_client_search_uses_a_throwaway_session(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _search_page("bing.html")
    _element_states(monkeypatch, "visible")
    session = _session(page)
    closed: list[str] = []

    async def fake_close() -> None:
        closed.append(session.name)
        session._closed = True

    monkeypatch.setattr(session, "close", fake_close)
    client = WebSkrapClient()
    monkeypatch.setattr(client, "_create_session", lambda *_args: _resolved(session))

    result = await client.search("example domain", max_results=1)
    await client.close()

    assert [hit.url for hit in result.hits] == ["https://example.com/"]
    assert result.hits_total == 3
    assert page.requested == ["https://www.bing.com/search?q=example+domain"]
    assert closed == [session.name]
    assert client._sessions == {}


async def _resolved(session: WebSkrapSession) -> WebSkrapSession:
    return session


async def test_human_click_rejects_a_bad_click_count() -> None:
    with pytest.raises(WebSkrapError, match="click_count") as excinfo:
        await _session().human_click(MagicMock(spec=CDPPage), "#go", click_count=3)
    assert excinfo.value.code is ErrorCode.USAGE


@pytest.mark.asyncio
async def test_closed_named_session_is_recreated(monkeypatch: pytest.MonkeyPatch) -> None:
    client = WebSkrapClient()
    monkeypatch.setattr(client, "_create_session", lambda *_args: _new_managed_session())

    first = await client.session("reopen")
    await first.close()
    second = await client.session("reopen")
    await client.close()

    assert second is not first


@pytest.mark.asyncio
async def test_concurrent_named_session_is_created_once(monkeypatch: pytest.MonkeyPatch) -> None:
    client = WebSkrapClient()
    started = asyncio.Event()
    release = asyncio.Event()
    created = 0

    async def create(*_args: object) -> _ManagedSession:
        nonlocal created
        created += 1
        started.set()
        await release.wait()
        return _ManagedSession()

    monkeypatch.setattr(client, "_create_session", create)
    first_task = asyncio.create_task(client.session("shared"))
    await started.wait()
    second_task = asyncio.create_task(client.session("shared"))
    await asyncio.sleep(0)
    release.set()
    first, second = await asyncio.gather(first_task, second_task)
    await client.close()

    assert first is second
    assert created == 1


@pytest.mark.asyncio
async def test_close_cleans_session_that_is_still_starting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = WebSkrapClient()
    started = asyncio.Event()
    release = asyncio.Event()
    created = _ManagedSession()

    async def create(*_args: object) -> _ManagedSession:
        started.set()
        await release.wait()
        return created

    monkeypatch.setattr(client, "_create_session", create)
    session_task = asyncio.create_task(client.session("closing"))
    await started.wait()
    close_task = asyncio.create_task(client.close())
    await asyncio.sleep(0)
    release.set()

    with pytest.raises(WebSkrapError, match="closed while the session was starting"):
        await session_task
    await close_task

    assert created._closed is True


async def test_virtual_display_session_runs_headed_on_the_display(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launcher = _Launcher()
    client, displays, sizes = _launch_client(monkeypatch, launcher)
    config = SessionConfig(virtual_display=True, mask_headless_user_agent=True)

    session = await client._create_session("vd", config, get_profile("desktop-chrome"))

    env = launcher.options["env"]
    assert env["DISPLAY"] == ":99"
    assert env["XAUTHORITY"].endswith("Xauthority")
    assert "PATH" in env  # the rest of the environment survives
    assert launcher.options["headless"] is False
    assert not any(str(a).startswith("--user-agent") for a in launcher.options["args"])
    assert sizes == [(1920, 1080)]

    await session.close()
    assert displays[0].stopped == 1


async def test_virtual_display_is_stopped_when_launch_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, displays, _sizes = _launch_client(monkeypatch, _Launcher(fail=True))

    with pytest.raises(WebSkrapError, match="failed to launch"):
        await client._create_session(
            "vd", SessionConfig(virtual_display=True), get_profile("desktop-chrome")
        )

    assert displays[0].stopped == 1


async def test_virtual_display_keeps_the_native_profile_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("sys.platform", "linux")
    launcher = _Launcher()
    client, _displays, _sizes = _launch_client(monkeypatch, launcher)
    config = SessionConfig(virtual_display=True, profile_mode="locale")

    session = await client._create_session("vd", config, get_profile("desktop-chrome"))
    await session.close()

    env = launcher.options["env"]
    assert env["DISPLAY"] == ":99"
    assert env["TZ"] == "Europe/Paris"
    assert env["LANG"] == "en_US.UTF-8"


async def test_geoip_launches_with_the_exit_location(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(
        "webskrap.browser.geoip.fetch_location",
        lambda _proxy: {"timezone": "Asia/Tokyo", "country": "JP"},
    )
    launcher = _Launcher()
    client, _displays, _sizes = _launch_client(monkeypatch, launcher)

    session = await client._create_session("geo", SessionConfig(geoip=True), get_profile(None))
    await session.close()

    env = launcher.options["env"]
    assert env["TZ"] == "Asia/Tokyo"
    assert env["LANG"] == "ja_JP.UTF-8"
    assert session.profile.navigator_languages == ["ja-JP", "ja"]


async def test_unknown_profile_timezone_is_a_usage_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.platform", "linux")
    launcher = _Launcher()
    client, _displays, _sizes = _launch_client(monkeypatch, launcher)
    profile = get_profile("desktop-chrome").model_copy(update={"timezone_id": "Mars/Olympus"})

    with pytest.raises(WebSkrapError, match="unknown timezone") as excinfo:
        await client._create_session("tz", SessionConfig(profile_mode="locale"), profile)

    assert excinfo.value.code is ErrorCode.USAGE
    assert launcher.calls == []


async def test_mesa_gpu_without_lavapipe_fails_before_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launcher = _Launcher()
    client, displays, _sizes = _launch_client(monkeypatch, launcher)
    monkeypatch.setattr("webskrap.browser.gpu.lavapipe_available", lambda: False)
    config = SessionConfig(gpu="mesa", virtual_display=True)

    with pytest.raises(WebSkrapError, match="mesa-vulkan-drivers") as excinfo:
        await client._create_session("gpu", config, get_profile("desktop-chrome"))

    assert excinfo.value.code is ErrorCode.BROWSER_LAUNCH
    assert launcher.calls == []  # the browser was never launched
    assert displays == []  # nor the display


async def test_storage_state_is_restored_once_the_browser_runs(monkeypatch) -> None:
    launcher = _Launcher()
    client, _displays, _sizes = _launch_client(monkeypatch, launcher)
    restored: list[object] = []

    async def apply(browser: object, state: object) -> None:
        restored.append(state)

    monkeypatch.setattr("webskrap.scraping.client.cdp_setup.apply_storage_state", apply)
    state = {"cookies": [], "origins": []}
    session = await client._create_session(
        "state", SessionConfig(storage_state=state), get_profile(None)
    )
    await session.close()
    assert restored == [state]


async def test_doctor_hints_at_the_sandbox_when_that_is_what_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launches: list[dict[str, Any]] = []

    async def fake_launch(executable: Path, **options: Any) -> None:
        launches.append({"executable": executable, **options})
        raise WebSkrapError(
            "browser exited during startup\nChromium sandboxing failed!",
            code=ErrorCode.BROWSER_LAUNCH,
        )

    monkeypatch.setattr(probe, "find_executable", lambda channel: Path(f"/b/{channel}"))
    monkeypatch.setattr(probe, "launch", fake_launch)

    report = await browser_doctor(chromium_sandbox=True)

    assert report["ok"] is False
    assert report["browser_identity"] is None
    assert all("--no-sandbox" not in options["args"] for options in launches)
    assert [options["executable"] for options in launches] == [Path("/b/chrome")]
    assert "--no-sandbox" in str(report["hint"])


async def test_doctor_tries_edge_before_bundled_chromium(monkeypatch: pytest.MonkeyPatch) -> None:
    channels: list[str | None] = []

    def fake_find(channel: str | None) -> Path:
        channels.append(channel)
        if channel == "chrome":
            raise WebSkrapError(
                "Chromium distribution 'chrome' is not found at /opt",
                code=ErrorCode.BROWSER_LAUNCH,
            )
        return Path(f"/b/{channel}")

    browser = _fake_browser()
    browser.new_page = AsyncMock(side_effect=WebSkrapError("target closed"))
    monkeypatch.setattr(probe, "find_executable", fake_find)
    monkeypatch.setattr(probe, "launch", AsyncMock(return_value=browser))

    report = await browser_doctor()

    assert report["ok"] is True
    assert report["channel"] == "msedge"
    assert report["browser_identity"] == "Edge"
    assert report["browser_version"] == "Chrome/150.0"
    assert channels == ["chrome", "msedge"]
    # A probe that cannot open its page reports nothing and fails nothing.
    assert report["fingerprint"] is None


async def test_doctor_launches_with_one_shot_fetch_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    browser = _fake_browser()
    browser.new_page = AsyncMock(side_effect=WebSkrapError("target closed"))
    launch = AsyncMock(return_value=browser)
    monkeypatch.setattr(probe, "find_executable", lambda channel: Path(f"/b/{channel}"))
    monkeypatch.setattr(probe, "launch", launch)

    await browser_doctor(chromium_sandbox=False)

    args = launch.await_args.kwargs["args"]
    assert "--disable-blink-features=AutomationControlled" in args
    assert "--no-sandbox" in args


def test_lavapipe_is_found_by_its_vulkan_icd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.delenv("VK_DRIVER_FILES", raising=False)
    monkeypatch.delenv("VK_ICD_FILENAMES", raising=False)
    icd_dir = tmp_path / "icd.d"
    icd_dir.mkdir()
    monkeypatch.setattr("webskrap.browser.gpu.VULKAN_ICD_DIRS", (tmp_path / "missing", icd_dir))

    assert not lavapipe_available()
    (icd_dir / "lvp_icd.aarch64.json").write_text("{}")
    assert lavapipe_available()


def test_lavapipe_is_never_available_off_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.platform", "darwin")

    assert not lavapipe_available()


def _render_node(root: Path, name: str, driver: str | None) -> None:
    device = root / name / "device"
    device.mkdir(parents=True)
    (root / "dri").mkdir(exist_ok=True)
    (root / "dri" / name).touch()
    if driver is not None:
        (root / "drivers" / driver).mkdir(parents=True, exist_ok=True)
        (device / "driver").symlink_to(root / "drivers" / driver, target_is_directory=True)


@pytest.mark.skipif(sys.platform == "win32", reason="sysfs links need POSIX symlinks")
@pytest.mark.parametrize("driver", ["i915", "amdgpu", "panfrost", "asahi"])
def test_hardware_gpu_is_found_by_its_render_node_driver(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, driver: str
) -> None:
    monkeypatch.setattr(gpu_module, "DRM_CLASS_DIR", tmp_path)
    monkeypatch.setattr(gpu_module, "DRI_DEVICE_DIR", tmp_path / "dri")
    monkeypatch.setattr(gpu_module, "NVIDIA_DEVICE", tmp_path / "nvidia0")
    _render_node(tmp_path, "renderD128", "virtio-pci")
    _render_node(tmp_path, "renderD129", None)

    assert not hardware_gpu_available()
    _render_node(tmp_path, "renderD130", driver)
    assert hardware_gpu_available()
    (tmp_path / "dri" / "renderD130").unlink()
    assert not hardware_gpu_available()


def test_nvidia_device_node_counts_as_hardware_gpu(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(gpu_module, "DRM_CLASS_DIR", tmp_path)
    monkeypatch.setattr(gpu_module, "NVIDIA_DEVICE", tmp_path / "nvidia0")
    (tmp_path / "nvidia0").touch()

    assert hardware_gpu_available()


@pytest.mark.parametrize(
    ("gpu", "virtual_display", "platform", "hardware", "expected"),
    [
        (GpuBackend.AUTO, True, "linux", False, GpuBackend.OFF),
        (GpuBackend.AUTO, True, "linux", True, GpuBackend.AUTO),
        (GpuBackend.AUTO, True, "darwin", False, GpuBackend.AUTO),
        (GpuBackend.AUTO, True, "win32", False, GpuBackend.AUTO),
        (GpuBackend.AUTO, False, "linux", False, GpuBackend.AUTO),
        (GpuBackend.MESA, True, "linux", False, GpuBackend.MESA),
        (GpuBackend.OFF, False, "linux", True, GpuBackend.OFF),
    ],
)
def test_linux_virtual_display_turns_webgl_off_without_a_gpu(
    monkeypatch: pytest.MonkeyPatch,
    gpu: GpuBackend,
    virtual_display: bool,
    platform: str,
    hardware: bool,
    expected: GpuBackend,
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(gpu_module, "hardware_gpu_available", lambda: hardware)

    assert effective_gpu(gpu, virtual_display=virtual_display) is expected


async def test_auto_gpu_launches_without_webgl_under_a_gpuless_virtual_display(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launcher = _Launcher()
    client, _displays, _sizes = _launch_client(monkeypatch, launcher)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(gpu_module, "hardware_gpu_available", lambda: False)
    config = SessionConfig(virtual_display=True)

    session = await client._create_session("gpu", config, get_profile("desktop-chrome"))

    assert "--disable-gpu" in launcher.options["args"]
    assert session.config.gpu is GpuBackend.AUTO
    await session.close()


def test_bezier_path_curves_and_lands_on_target() -> None:
    start, end = (0.0, 0.0), (200.0, 100.0)
    path = bezier_path(start, end, 24)

    assert len(path) == 24
    assert path[-1] == end  # exact landing
    # at least one point bows off the straight start->end line (curved, not linear).
    dx, dy = end[0] - start[0], end[1] - start[1]

    def offline(p: tuple[float, float]) -> float:
        return abs(dx * (start[1] - p[1]) - (start[0] - p[0]) * dy)

    assert max(offline(p) for p in path) > 1.0


def _launcher(missing: set[str | None], attempts: list[str | None]):
    async def run(config: SessionConfig) -> str | None:
        attempts.append(config.channel)
        if config.channel in missing:
            raise RuntimeError(f"Chromium distribution '{config.channel}' is not found at /opt/x")
        return config.channel

    return run


async def test_channel_fallback_remembers_the_channel_that_launched() -> None:
    attempts: list[str | None] = []
    run = _launcher({"chrome", "msedge"}, attempts)
    retries: list[tuple[str | None, str | None]] = []

    first = await with_channel_fallback(
        run, SessionConfig(channel="chrome"), on_retry=lambda *pair: retries.append(pair)
    )
    second = await with_channel_fallback(run, SessionConfig(channel="chrome"))

    assert (first, second) == ("chromium", "chromium")
    assert attempts == ["chrome", "msedge", "chromium", "chromium"]
    assert retries == [("chrome", "msedge"), ("msedge", "chromium")]


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("BrowserType.launch: No usable sandbox!"),
        RuntimeError("net::ERR_NAME_NOT_RESOLVED"),
    ],
)
async def test_channel_fallback_does_not_retry_sandbox_or_page_failures(error) -> None:
    attempts: list[str | None] = []

    async def run(config: SessionConfig) -> None:
        attempts.append(config.channel)
        raise error

    with pytest.raises(RuntimeError) as raised:
        await with_channel_fallback(run, SessionConfig(channel="chrome"))
    assert raised.value is error
    assert attempts == ["chrome"]


async def test_channel_fallback_raises_the_last_launch_failure() -> None:
    attempts: list[str | None] = []
    with pytest.raises(RuntimeError, match="'chromium' is not found"):
        await with_channel_fallback(
            _launcher({"chrome", "msedge", "chromium"}, attempts), SessionConfig(channel="chrome")
        )
    assert attempts == ["chrome", "msedge", "chromium"]


@pytest.mark.parametrize("exclusive", [False, True])
async def test_channel_fallback_lets_calls_overlap_after_resolution(exclusive) -> None:
    gates = [asyncio.Event() for _ in range(3)]
    started: list[int] = []
    active: list[int] = []

    async def run(config: SessionConfig) -> None:
        if config.channel == "chrome":
            raise RuntimeError("Chromium distribution 'chrome' is not found at /opt/x")
        gate = gates[len(started)]
        started.append(1)
        active.append(1)
        await gate.wait()
        active.pop()

    async def settle() -> None:
        for _ in range(10):
            await sleep(0)

    calls = [
        asyncio.ensure_future(
            with_channel_fallback(run, SessionConfig(channel="chrome"), exclusive=exclusive)
        )
        for _ in range(3)
    ]
    await settle()
    # Exclusive cold-start callers wait for the first; others never wait.
    assert len(active) == (1 if exclusive else 3)
    if exclusive:
        gates[0].set()
        await settle()
        # Once the channel is known, queued callers run together.
        assert len(active) == 2
    for gate in gates:
        gate.set()
    await asyncio.gather(*calls)


async def test_channel_fallback_remembers_a_channel_whose_page_failed() -> None:
    attempts: list[str | None] = []

    async def run(config: SessionConfig) -> None:
        attempts.append(config.channel)
        if config.channel == "chrome":
            raise RuntimeError("Chromium distribution 'chrome' is not found at /opt/x")
        raise RuntimeError("net::ERR_NAME_NOT_RESOLVED")

    for _ in range(2):
        with pytest.raises(RuntimeError, match="ERR_NAME_NOT_RESOLVED"):
            await with_channel_fallback(run, SessionConfig(channel="chrome"), exclusive=True)
    assert attempts == ["chrome", "msedge", "msedge"]


@pytest.mark.parametrize(
    "state",
    [
        {"cookies": "bad"},
        {"origins": [{"localStorage": []}]},
        {"origins": [{"origin": "https://a.test", "localStorage": "x"}]},
        {"origins": [{"origin": "https://a.test", "localStorage": [1]}]},
        {"origins": [{"origin": "file:///etc", "localStorage": []}]},
        {"cookies": [{"name": ["not-a-string"], "value": "x", "domain": "a.test"}]},
        {"cookies": [{"name": "n", "value": "v"}]},
        {"cookies": [{"name": "n", "value": "v", "domain": "a.test", "secure": "false"}]},
        {"cookies": [{"name": "n", "value": "v", "domain": "a.test", "sameSite": "lax"}]},
        {"cookies": [{"name": "n", "value": "v", "domain": "a.test", "partitionKey": 1}]},
        {"origins": [{"origin": "https://", "localStorage": []}]},
        {"origins": [{"origin": "https:example.com", "localStorage": []}]},
        {"origins": [{"origin": "https://a.test:99999", "localStorage": []}]},
        ["not", "an", "object"],
    ],
)
async def test_malformed_storage_state_is_a_usage_error_before_launch(monkeypatch, state) -> None:
    launcher = _Launcher()
    client, _displays, _sizes = _launch_client(monkeypatch, launcher)
    config = SessionConfig.model_construct(**{**SessionConfig().__dict__, "storage_state": state})
    with pytest.raises(WebSkrapError) as excinfo:
        await client._create_session("state", config, get_profile(None))
    assert excinfo.value.code is ErrorCode.USAGE
    assert launcher.calls == []


@pytest.mark.parametrize(
    "message",
    [
        "browser exited during startup or closed the CDP pipe",
        "browser did not report a DevTools port within 30s",
        "browser did not answer over CDP within 30s",
    ],
)
async def test_channel_fallback_retries_cdp_startup_failures(message: str) -> None:
    attempts: list[str | None] = []

    async def run(config: SessionConfig) -> str | None:
        attempts.append(config.channel)
        if config.channel == "chrome":
            raise WebSkrapError(message, code=ErrorCode.BROWSER_LAUNCH)
        return config.channel

    assert await with_channel_fallback(run, SessionConfig(channel="chrome")) == "msedge"
    assert attempts == ["chrome", "msedge"]


def test_a_real_playwright_storage_state_is_accepted() -> None:
    from webskrap.driver.cdp_setup import load_storage_state

    state = {
        "cookies": [
            {
                "name": "sid",
                "value": "1",
                "domain": ".a.test",
                "path": "/",
                "expires": 1893456000.5,
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            }
        ],
        "origins": [
            {"origin": "https://a.test:8443", "localStorage": [{"name": "k", "value": "v"}]}
        ],
    }
    assert load_storage_state(state) is state


async def test_cookies_keep_the_partition_key() -> None:
    session = _session()
    cdp_cookie = {"name": "n", "value": "v", "domain": "a.test", "path": "/", "expires": 9.0}
    partition = {"topLevelSite": "https://b.test", "hasCrossSiteAncestor": False}
    session.browser.connection.send = AsyncMock(
        return_value={"cookies": [cdp_cookie, {**cdp_cookie, "partitionKey": partition}]}
    )
    plain, partitioned = await session.cookies()
    assert "partitionKey" not in plain
    assert partitioned["partitionKey"] == "https://b.test"
    assert partitioned["_crHasCrossSiteAncestor"] is False


async def test_fetch_many_reuses_one_session_and_forwards_options(monkeypatch) -> None:
    client = WebSkrapClient()
    session = _session(_FakePage())
    create = AsyncMock(return_value=session)
    monkeypatch.setattr(client, "_create_session", create)
    config = SessionConfig(decline_cookies=True)
    results = await client.fetch_many(
        (url for url in ["https://example.test/1", "https://example.test/2"]),
        config=config,
        profile="mobile-chrome",
        text_only=True,
        include_links=True,
        decline_cookies=False,
    )
    assert [result.url for result in results] == [
        "https://example.test/1",
        "https://example.test/2",
    ]
    assert all(result.text == "Visible body" for result in results)
    create.assert_awaited_once()
    assert create.call_args.args[1] is config
    assert create.call_args.args[2].name == "mobile-chrome"
    assert session._closed
    assert client._sessions == {}


@pytest.mark.parametrize("urls", [[], iter(())])
async def test_fetch_many_empty_does_not_launch(monkeypatch, urls) -> None:
    client = WebSkrapClient()
    create = AsyncMock()
    monkeypatch.setattr(client, "_create_session", create)
    assert await client.fetch_many(urls) == []
    create.assert_not_awaited()


@pytest.mark.parametrize("urls", ["https://example.test", ["https://example.test", "file:///x"]])
async def test_fetch_many_validates_before_launch(monkeypatch, urls) -> None:
    client = WebSkrapClient()
    create = AsyncMock()
    monkeypatch.setattr(client, "_create_session", create)
    with pytest.raises(WebSkrapError) as error:
        await client.fetch_many(urls)
    assert error.value.code == ErrorCode.USAGE
    create.assert_not_awaited()


@pytest.mark.parametrize("failure", [RuntimeError("page failed"), asyncio.CancelledError()])
async def test_fetch_many_stops_and_closes_on_page_failure(monkeypatch, failure) -> None:
    client = WebSkrapClient()
    session = _session()
    fetch = AsyncMock(side_effect=failure)
    monkeypatch.setattr(session, "fetch", fetch)
    monkeypatch.setattr(client, "_create_session", AsyncMock(return_value=session))
    with pytest.raises(type(failure)):
        await client.fetch_many(["https://example.test/1", "https://example.test/2"])
    fetch.assert_awaited_once()
    assert session._closed
    assert client._sessions == {}


@pytest.mark.parametrize(
    "call",
    [
        lambda client: client.fetch_many(["https://example.test"]),
        lambda client: client.fetch("https://example.test"),
        lambda client: client.search("webskrap"),
    ],
    ids=["fetch_many", "fetch", "search"],
)
async def test_one_shot_calls_clean_up_cancelled_launch(monkeypatch, call) -> None:
    client = WebSkrapClient()
    started, release = asyncio.Event(), asyncio.Event()
    session = _session()

    async def create(*_args):
        started.set()
        await release.wait()
        return session

    monkeypatch.setattr(client, "_create_session", create)
    task = asyncio.create_task(call(client))
    await started.wait()
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert session._closed
    assert client._sessions == {}


@pytest.mark.parametrize("text_only", [False, True])
@pytest.mark.parametrize(
    ("include_links", "java_script_enabled", "max_links", "expected_max"),
    [
        (False, True, 50, None),
        (True, False, 50, 50),
        (True, True, 0, 0),
        (True, True, -1, -1),
        (True, True, 2, 2),
    ],
)
async def test_fetch_collects_requested_content_in_one_evaluation(
    text_only, include_links, java_script_enabled, max_links, expected_max
) -> None:
    page = _FakePage()
    result = await _session(page, java_script_enabled=java_script_enabled).fetch(
        "https://example.test",
        text_only=text_only,
        include_links=include_links,
        max_links=max_links,
    )
    assert result.text == (page.text if text_only else page.html)
    assert result.title == "Title"
    assert result.final_url == "https://example.test"
    assert page.scripts.count(_EXTRACT_SCRIPT) == 1
    assert page.extraction_args == [{"text_only": text_only, "max_links": expected_max}]


@pytest.mark.parametrize("policy", ["auto", "all", "lite", "documents"])
@pytest.mark.parametrize("text_only", [False, True])
async def test_page_resource_policy_is_resolved_without_changing_session(
    monkeypatch, policy, text_only
) -> None:
    browser = _fake_browser()
    browser.new_page = AsyncMock(return_value=MagicMock(spec=CDPPage))
    prepare = AsyncMock()
    monkeypatch.setattr(client_module.cdp_setup, "prepare_page", prepare)
    session = WebSkrapSession(
        name="resources",
        browser=browser,
        config=SessionConfig(resource_policy=policy, decline_cookies=True),
        profile=get_profile(None),
    )
    await session.new_page(text_only=text_only)
    expected = ("lite" if text_only else "all") if policy == "auto" else policy
    assert prepare.call_args.args[1].resource_policy == expected
    assert session.config.resource_policy == policy
    assert session.config.decline_cookies is True


@pytest.mark.parametrize(
    "text_only,screenshot,expected",
    [
        (False, False, False),
        (True, False, True),
        (True, True, False),
    ],
)
async def test_fetch_selects_resources_for_output(monkeypatch, text_only, screenshot, expected):
    session = _session(_FakePage(), decline_cookies=False)
    session.new_page = AsyncMock(wraps=session.new_page)
    monkeypatch.setattr(session_module, "_maybe_screenshot", AsyncMock(return_value=None))
    await session.fetch("https://example.test", text_only=text_only, screenshot=screenshot)
    session.new_page.assert_awaited_once_with(text_only=expected, _hops=None)


async def test_macos_rejects_wrong_display_and_stops_helper(monkeypatch):
    from webskrap.display import _macos

    launcher = _Launcher()
    client, displays, _ = _launch_client(monkeypatch, launcher)
    monkeypatch.setattr(client_module.sys, "platform", "darwin")
    placement = AsyncMock(side_effect=WebSkrapError("wrong screen", code=ErrorCode.BROWSER_LAUNCH))
    monkeypatch.setattr(_macos, "place_browser", placement)
    with pytest.raises(WebSkrapError, match="wrong screen"):
        await client._create_session("mac", SessionConfig(virtual_display=True), get_profile(None))
    placement.assert_awaited_once()
    assert displays[0].stopped == 1


class _SharedLaunches:
    """Replaces ``_launch_session`` with fakes that hand out browser contexts."""

    def __init__(self, client: WebSkrapClient, monkeypatch: pytest.MonkeyPatch) -> None:
        self.browsers: list[MagicMock] = []
        self.error: Exception | None = None
        monkeypatch.setattr(client, "_launch_session", self._launch)

    async def _launch(self, name: str, config: SessionConfig, profile: Any) -> WebSkrapSession:
        await asyncio.sleep(0)
        if self.error is not None:
            raise self.error
        browser = _fake_browser()
        browser.connection.closed = False
        contexts = iter(range(100))
        browser.connection.send = AsyncMock(
            side_effect=lambda method, *_args, **_options: (
                {"browserContextId": f"{len(self.browsers)}-{next(contexts)}"}
                if method == "Target.createBrowserContext"
                else {}
            )
        )
        self.browsers.append(browser)
        return WebSkrapSession(name=name, browser=browser, config=config, profile=profile)


async def test_sessions_keep_their_own_browser_by_default(monkeypatch) -> None:
    async with WebSkrapClient() as client:
        launches = _SharedLaunches(client, monkeypatch)
        first, second = await asyncio.gather(client.session("a"), client.session("b"))
        assert first.browser is not second.browser
        assert first._context_id is None
        assert len(launches.browsers) == 2


async def test_shared_browser_closes_with_its_last_session(monkeypatch) -> None:
    async with WebSkrapClient(share_browser=True) as client:
        launches = _SharedLaunches(client, monkeypatch)
        first, second = await asyncio.gather(
            client.session("a"), client.session("b", config=SessionConfig(decline_cookies=True))
        )
        (browser,) = launches.browsers
        assert first.browser is second.browser is browser
        assert first._context_id != second._context_id
        assert second.config.decline_cookies
        await first.close()
        browser.connection.send.assert_awaited_with(
            "Target.disposeBrowserContext", {"browserContextId": first._context_id}, timeout_s=5
        )
        browser.close.assert_not_awaited()
        assert await client.close_session("b")
        browser.close.assert_awaited_once()
        assert (await client.session("a")).browser is not browser


async def test_shared_browser_is_never_lent_to_incompatible_sessions(monkeypatch, tmp_path) -> None:
    async with WebSkrapClient(share_browser=True) as client:
        launches = _SharedLaunches(client, monkeypatch)
        await client.session("base")
        for index, config in enumerate(
            (
                SessionConfig(channel="chrome"),
                SessionConfig(proxy=ProxyConfig(server="http://127.0.0.1:1")),
                SessionConfig(headless=False),
                SessionConfig(virtual_display=True),
                SessionConfig(user_data_dir=tmp_path),
                SessionConfig(storage_state={"cookies": []}),
            )
        ):
            await client.session(str(index), config=config)
        await client.session("profile", profile="mobile-chrome")
        assert len(launches.browsers) == 8


async def test_crashed_or_failed_shared_browser_is_replaced(monkeypatch) -> None:
    client = WebSkrapClient(share_browser=True)
    launches = _SharedLaunches(client, monkeypatch)
    launches.error = WebSkrapError("no browser", code=ErrorCode.BROWSER_LAUNCH)
    failed = await asyncio.gather(client.session("a"), client.session("b"), return_exceptions=True)
    assert [str(error) for error in failed] == ["no browser", "no browser"]
    assert client._shared == []
    launches.error = None
    first = await client.session("a")
    first.browser.connection.closed = True
    first.browser.connection.send.side_effect = WebSkrapError("closed")
    second = await client.session("b")
    assert second.browser is not first.browser
    await client.close()
    for browser in launches.browsers:
        browser.close.assert_awaited_once()
    assert client._shared == []


async def test_failed_context_releases_the_shared_browser(monkeypatch) -> None:
    async with WebSkrapClient(share_browser=True) as client:
        launches = _SharedLaunches(client, monkeypatch)
        first = await client.session("a")
        first.browser.connection.send.side_effect = WebSkrapError("refused")
        with pytest.raises(WebSkrapError, match="refused"):
            await client.session("b")
        launches.browsers[0].close.assert_not_awaited()
        with pytest.raises(WebSkrapError, match="refused"):
            await first.close()
        launches.browsers[0].close.assert_awaited_once()
        assert await client.close_session("a")

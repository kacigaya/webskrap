"""Browser tests for the CDP driver against a local server."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import anyio
import pytest
from http_fixtures import CDPHandler

from webskrap import ResourcePolicy, SessionConfig, WebSkrapClient
from webskrap.browser.executable import find_executable
from webskrap.config.profile import BrowserProfile
from webskrap.config.user_agent import user_agent_metadata
from webskrap.driver.launch import launch
from webskrap.errors import ErrorCode, WebSkrapError
from webskrap.scraping.results import FetchResult

pytestmark = pytest.mark.browser

EVALUATE_CASES = [
    ("(() => 41 + 1)()", None, 42),
    ("(max) => max + 1", 2, 3),
    ("x => x * 2", 4, 8),
    ("async () => document.title", None, "CSP"),
    ("function (a) { return a.k }", {"k": "v"}, "v"),
    ("document.title;", None, "CSP"),
    ("const a = 2; a * 3", None, 6),
    ("({ a: 1 })", None, {"a": 1}),
    ("1 // note", None, 1),
    ("(() => (window.__runs = (window.__runs || 0) + 1))()", None, 1),
]


@pytest.fixture()
def server() -> Iterator[str]:
    CDPHandler.image_requests = 0
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), CDPHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        thread.join(timeout=3)
        httpd.server_close()


@pytest.fixture()
def config(sandbox_supported: bool) -> SessionConfig:
    return SessionConfig(channel="chromium", chromium_sandbox=sandbox_supported)


async def fetch(url: str, *, config: SessionConfig, **kwargs: Any) -> FetchResult:
    async with WebSkrapClient(default_config=config) as client:
        return await client.fetch(url, **kwargs)


async def test_fetch_reads_status_text_html_links_and_cookies(
    server: str, config: SessionConfig, tmp_path: Path
) -> None:
    page = await fetch(server, config=config, text_only=True)
    assert (page.status, page.ok, page.title, page.text) == (200, True, "Hello", "WebSkrap")
    assert page.headers["content-type"] == "text/html"

    html = await fetch(server, config=config)
    assert html.text.startswith("<html><head><title>Hello</title>")

    links = await fetch(f"{server}/links", config=config, include_links=True, max_links=2)
    assert [link.href for link in links.links] == [f"{server}/one", f"{server}/two"]
    assert links.links[0].text == "One link"
    assert links.links_total == 3

    cookie = await fetch(f"{server}/set-cookie", config=config, screenshot=tmp_path / "s.png")
    assert [(c["name"], c["value"]) for c in cookie.cookies] == [("webskrap_test", "1")]
    assert cookie.screenshot_path is not None
    assert cookie.screenshot_path.read_bytes().startswith(b"\x89PNG")


async def test_fetch_waits_for_readiness_and_reports_challenges(
    server: str, config: SessionConfig
) -> None:
    ready = await fetch(f"{server}/ready", config=config, ready_selector="#quote", text_only=True)
    assert ready.text == "Quote form ready"

    for path in ("datadome-challenge", "cf-challenge"):
        with pytest.raises(WebSkrapError) as error:
            await fetch(f"{server}/{path}", config=config)
        assert error.value.code is ErrorCode.BLOCKED

    forbidden = await fetch(f"{server}/forbidden", config=config, text_only=True)
    assert (forbidden.status, forbidden.ok, forbidden.text) == (403, False, "Forbidden")

    with pytest.raises(WebSkrapError) as invalid:
        await fetch(server, config=config, ready_selector="##")
    assert invalid.value.code is ErrorCode.USAGE


async def test_fetch_does_not_enable_runtime_or_expose_webdriver(
    server: str, config: SessionConfig
) -> None:
    result = await fetch(
        f"{server}/console-probe", config=config, ready_selector="#out:not(:empty)", text_only=True
    )
    assert result.text == '{"touched":false,"webdriver":false}'


async def test_full_desktop_profile_fits_the_real_browser_window(
    server: str, config: SessionConfig
) -> None:
    config = config.model_copy(update={"profile_mode": "full", "headless_screen": None})
    async with WebSkrapClient(default_config=config) as client:
        session = await client.session("geometry")
        page = await session.new_page()
        await page.goto(server, wait_until="load", timeout_s=20)
        geometry = await page.evaluate("({innerWidth,innerHeight,outerWidth,outerHeight})")
        assert geometry["innerWidth"] == session.profile.viewport.width
        assert geometry["innerHeight"] == session.profile.viewport.height
        assert geometry["outerWidth"] >= geometry["innerWidth"]
        assert geometry["outerHeight"] >= geometry["innerHeight"]


async def test_lite_policy_blocks_images(server: str, config: SessionConfig) -> None:
    await fetch(f"{server}/image-page", config=config, wait_until="load")
    assert CDPHandler.image_requests == 1

    lite = config.model_copy(update={"resource_policy": ResourcePolicy.LITE})
    result = await fetch(f"{server}/image-page", config=lite, wait_until="load", text_only=True)
    assert result.text == "text"
    assert CDPHandler.image_requests == 1


async def test_navigation_errors_and_cleanup(
    config: SessionConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only WebSkrap's own temp directory moves; Chromium keeps its short TMPDIR,
    # since its singleton socket path must fit in a Unix socket address.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with pytest.raises(WebSkrapError) as error:
        await fetch("http://webskrap-test.invalid/", config=config)
    assert error.value.code is ErrorCode.NAVIGATION
    # The temporary profile and browser log are removed with the browser.
    assert list(tmp_path.iterdir()) == []


async def test_evaluate_accepts_playwright_forms_under_a_strict_csp(
    server: str, sandbox_supported: bool
) -> None:
    browser = await launch(
        find_executable("chromium"), args=[] if sandbox_supported else ["--no-sandbox"]
    )
    try:
        page = await browser.new_page()
        await page.send("Page.enable")
        events = page.record("Page.loadEventFired")
        await page.send("Page.navigate", {"url": f"{server}/csp"})
        await events.wait(lambda *_: True, timeout_s=10, what="load")
        for script, arg, expected in EVALUATE_CASES:
            assert await page.evaluate(script, arg) == expected, script
    finally:
        await browser.close()


async def test_evaluate_keeps_one_world_per_document(server: str, sandbox_supported: bool) -> None:
    browser = await launch(
        find_executable("chromium"), args=[] if sandbox_supported else ["--no-sandbox"]
    )
    try:
        page = await browser.new_page()
        await page.send("Page.enable")
        created = 0
        create_world = page.isolated_world

        async def counted_world(name: str = "isolated") -> int:
            nonlocal created
            created += 1
            return await create_world(name)

        page.isolated_world = counted_world  # type: ignore[method-assign]
        for path in ("/csp", "/image-page"):
            events = page.record("Page.loadEventFired")
            await page.send("Page.navigate", {"url": f"{server}{path}"})
            await events.wait(lambda *_: True, timeout_s=10, what="load")
            for _ in range(5):
                assert await page.evaluate("location.pathname") == path
        # The second document's first call finds the old world gone and
        # replaces it; every other call reuses the world.
        assert created == 2
    finally:
        await browser.close()


async def test_port_transport_attaches_over_websocket(server: str, sandbox_supported: bool) -> None:
    # Windows always launches this way; forcing it here tests that path on
    # every platform.
    browser = await launch(
        find_executable("chromium"),
        args=[] if sandbox_supported else ["--no-sandbox"],
        transport="port",
    )
    try:
        assert browser.process is not None
        page = await browser.new_page()
        response = await page.goto(server, wait_until="load", timeout_s=20)
        assert response["status"] == 200
        assert await page.evaluate("document.title") == "Hello"
    finally:
        await browser.close()
    assert browser.process.poll() is not None  # the browser process exited


@pytest.mark.skipif(sys.platform == "win32", reason="the debugging pipe is POSIX only")
@pytest.mark.parametrize("kept", [None, "user_data_dir", "launch_arg"])
async def test_close_kills_a_throwaway_browser_and_asks_a_persistent_one(
    sandbox_supported: bool, tmp_path: Path, kept: str | None
) -> None:
    profile = tmp_path / "profile" if kept else None
    args = [] if sandbox_supported else ["--no-sandbox"]
    if kept == "launch_arg":
        args.append(f"--user-data-dir={profile}")
    browser = await launch(
        find_executable("chromium"),
        args=args,
        user_data_dir=profile if kept == "user_data_dir" else None,
    )
    sent: list[str] = []
    send = browser.connection.send

    async def recording(method: str, *rest: Any, **options: Any) -> Any:
        sent.append(method)
        return await send(method, *rest, **options)

    browser.connection.send = recording  # type: ignore[method-assign]
    await browser.close()
    assert ("Browser.close" in sent) is (kept is not None)
    assert not browser.temp_dir.exists()
    if profile is not None:
        assert (profile / "Local State").is_file()
        return
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.killpg(browser.pid, 0)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.02)
    pytest.fail("the browser's process group is still alive")


async def test_relative_profile_is_used_by_the_browser(
    server: str, config: SessionConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    profile = Path("profile with spaces")
    config = config.model_copy(update={"user_data_dir": profile})
    async with WebSkrapClient(default_config=config) as client:
        session = await client.session("relative-profile")
        page = await session.new_page()
        await page.goto(server, wait_until="load", timeout_s=20)
        assert await page.evaluate("document.title") == "Hello"
    assert (profile / "Local State").is_file()


@pytest.mark.parametrize(("policy", "outcome"), [("allow", "registered"), ("block", "refused")])
async def test_blocked_service_workers_cannot_register(
    server: str, config: SessionConfig, policy: str, outcome: str
) -> None:
    async with WebSkrapClient(
        default_config=config.model_copy(update={"service_workers": policy})
    ) as client:
        session = await client.session("workers")
        page = await session.new_page()
        await page.goto(f"{server}/sw", wait_until="load", timeout_s=20)
        for _ in range(50):
            if state := await page.evaluate("document.body.dataset.sw"):
                break
            await asyncio.sleep(0.1)
        assert state == outcome


class _HintsHandler(BaseHTTPRequestHandler):
    """Asks for high-entropy client hints and records the hint headers."""

    seen: list[dict[str, str]] = []

    def do_GET(self) -> None:
        self.seen.append({k.lower(): v for k, v in self.headers.items()})
        body = b"<html><body>hints</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Accept-CH", "Sec-CH-UA-Full-Version-List, Sec-CH-UA-Model")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:
        pass


async def test_full_profile_user_agent_comes_with_matching_client_hints(
    config: SessionConfig,
) -> None:
    _HintsHandler.seen = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _HintsHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    user_agent = (
        "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/149.0.0.0 Mobile Safari/537.36"
    )
    profile = BrowserProfile(name="hints", user_agent=user_agent)
    try:
        async with WebSkrapClient(
            default_config=config.model_copy(update={"profile_mode": "full"})
        ) as client:
            session = await client.session("hints", profile=profile)
            page = await session.new_page()
            url = f"http://127.0.0.1:{httpd.server_port}/"
            await page.goto(url, wait_until="load", timeout_s=20)
            await page.goto(url + "again", wait_until="load", timeout_s=20)
            hints = await page.evaluate(
                """async () => ({
                    low: navigator.userAgentData.toJSON(),
                    high: await navigator.userAgentData.getHighEntropyValues(
                        ['model', 'platformVersion', 'uaFullVersion']),
                })"""
            )
    finally:
        httpd.shutdown()
        thread.join(timeout=3)
        httpd.server_close()

    expected = user_agent_metadata(user_agent, brand=None, full_version="")
    assert expected is not None
    assert hints["low"] == {
        "brands": expected["brands"],
        "mobile": True,
        "platform": "Android",
    }
    assert (hints["high"]["model"], hints["high"]["platformVersion"]) == ("Pixel 7", "13.0.0")
    assert hints["high"]["uaFullVersion"] == "149.0.0.0"
    headers = _HintsHandler.seen[-1]
    assert headers["user-agent"] == user_agent
    assert headers["sec-ch-ua-mobile"] == "?1"
    assert headers["sec-ch-ua-platform"] == '"Android"'
    assert headers["sec-ch-ua-model"] == '"Pixel 7"'
    assert '"Chromium";v="149"' in headers["sec-ch-ua"]


@pytest.mark.parametrize("stage", ["Target.createTarget", "Target.attachToTarget"])
@pytest.mark.parametrize("cancel", ["asyncio", "anyio"])
async def test_cancelled_new_page_leaves_no_tab_open(
    config: SessionConfig, monkeypatch: pytest.MonkeyPatch, stage: str, cancel: str
) -> None:
    async with WebSkrapClient(default_config=config) as client:
        session = await client.session("cancelled")
        connection = session.browser.connection
        send = connection.send
        reached = asyncio.Event()

        async def tracked(method: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
            if method == stage:
                reached.set()
            return await send(method, *args, **kwargs)

        async def pages() -> int:
            targets = (await send("Target.getTargets"))["targetInfos"]
            return sum(target["type"] == "page" for target in targets)

        before = await pages()
        monkeypatch.setattr(connection, "send", tracked)
        if cancel == "asyncio":
            opening = asyncio.create_task(session.new_page())
            await reached.wait()
            opening.cancel()
            with pytest.raises(asyncio.CancelledError):
                await opening
        else:
            async with anyio.create_task_group() as group:
                group.start_soon(session.new_page)
                await reached.wait()
                group.cancel_scope.cancel()
        for _ in range(50):
            if await pages() == before:
                break
            await asyncio.sleep(0.05)
        assert await pages() == before
        await session.close_page(await session.new_page())

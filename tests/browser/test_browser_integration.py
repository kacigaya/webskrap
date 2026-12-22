from __future__ import annotations

import asyncio
import contextlib
import re
import shutil
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from http_fixtures import BrowserHandler
from mcp import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

from webskrap import ResourcePolicy, SessionConfig, WebSkrapClient
from webskrap.browser import actions, browser_session
from webskrap.browser.gpu import lavapipe_available
from webskrap.config.profiles import get_profile
from webskrap.errors import ErrorCode, WebSkrapError
from webskrap.interfaces import mcp_server
from webskrap.scraping.fetch_runtime import FetchRuntime

pytestmark = pytest.mark.browser


async def test_client_sessions_sharing_a_browser_stay_isolated(
    test_server: str, sandbox_supported: bool
) -> None:
    config = SessionConfig(channel="chromium", chromium_sandbox=sandbox_supported)
    async with WebSkrapClient(default_config=config, share_browser=True) as client:
        first, second = await asyncio.gather(client.session("first"), client.session("second"))
        assert first.browser is second.browser
        await first.fetch(f"{test_server}/set-cookie")
        assert "webskrap_test" not in (await second.fetch(f"{test_server}/echo-cookie")).text
        assert await second.cookies() == []
        await second.close()
        assert "webskrap_test" in (await first.fetch(f"{test_server}/echo-cookie")).text
        with contextlib.suppress(WebSkrapError):
            await first.browser.connection.send("Browser.crash", timeout_s=5)
        third = await client.session("third")
        assert third.browser is not first.browser
        assert (await third.fetch(test_server)).ok


@pytest.mark.parametrize("names", [(None, None), ("first", "second"), ("first", None)])
async def test_pooled_fetch_contexts_isolate_cookies_and_storage(
    test_server: str, sandbox_supported: bool, names: tuple[str | None, str | None]
) -> None:
    runtime = FetchRuntime()
    config = SessionConfig(channel="chromium", chromium_sandbox=sandbox_supported)
    profile = get_profile(None)
    try:
        async with runtime.use(names[0], config, profile) as first:
            result = await first.fetch(f"{test_server}/set-cookie")
            assert [cookie["name"] for cookie in result.cookies] == ["webskrap_test"]
            first_page = await first.new_page()
            await first_page.goto(test_server, wait_until="load", timeout_s=30)
            await first_page.evaluate("localStorage.setItem('key', 'first')")
            async with runtime.use(names[1], config, profile) as second:
                assert first.browser is second.browser
                result = await second.fetch(f"{test_server}/echo-cookie")
                assert "webskrap_test" not in result.text
                assert result.cookies == []
                second_page = await second.new_page()
                await second_page.goto(test_server, wait_until="load", timeout_s=30)
                assert await second_page.evaluate("localStorage.getItem('key')") is None
            if names[1] is not None:
                assert await runtime.close_session(names[1])
            assert await first_page.evaluate("localStorage.getItem('key')") == "first"
            contexts = await first.browser.connection.send("Target.getBrowserContexts")
            assert contexts["browserContextIds"] == [first._context_id]
        if names[0] is not None:
            async with runtime.use(names[0], config, profile) as reopened:
                assert reopened is first
                assert [cookie["name"] for cookie in await reopened.cookies()] == ["webskrap_test"]
            assert await runtime.close_session(names[0])
        # The last unnamed browser stays warm for the next unnamed fetch.
        assert len(runtime.client._sessions) == (1 if names[0] is None else 0)
    finally:
        await runtime.close()
    assert runtime.client._sessions == {}


async def test_mcp_protocol_reuses_fetch_sessions_and_keeps_unnamed_calls_isolated(
    test_server: str, sandbox_supported: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WEBSKRAP_ALLOW_PRIVATE_NET", "1")
    monkeypatch.setenv("WEBSKRAP_CHROMIUM_SANDBOX", "1" if sandbox_supported else "0")
    runtimes: list[FetchRuntime] = []

    class CapturingFetchRuntime(FetchRuntime):
        def __init__(self):
            super().__init__()
            runtimes.append(self)

    monkeypatch.setattr(mcp_server, "FetchRuntime", CapturingFetchRuntime)
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        server = asyncio.create_task(
            mcp_server.mcp._lowlevel_server.run(
                *server_streams, mcp_server.mcp._lowlevel_server.create_initialization_options()
            )
        )
        try:
            async with ClientSession(*client_streams) as client:
                await client.initialize()
                common = {
                    "channel": "chromium",
                    "decline_cookies": False,
                    "wait_until": "load",
                    "timeout_ms": 60_000,
                    "ready_selector": "body",
                }
                result = await client.call_tool(
                    "fetch", {"url": f"{test_server}/set-cookie", "session": "crawl", **common}
                )
                assert not result.is_error
                result = await client.call_tool(
                    "stealth_fetch",
                    {"url": f"{test_server}/echo-cookie", "session": "crawl", **common},
                )
                assert not result.is_error
                assert "webskrap_test=1" in result.structured_content["text"]
                results = await asyncio.gather(
                    *(
                        client.call_tool(
                            "stealth_fetch",
                            {"url": test_server, "session": "crawl", **common},
                        )
                        for _ in range(3)
                    )
                )
                assert all(not result.is_error for result in results)
                assert all(result.structured_content["text"] == "WebSkrap" for result in results)
                result = await client.call_tool(
                    "fetch", {"url": f"{test_server}/echo-cookie", **common}
                )
                assert not result.is_error
                assert "webskrap_test" not in result.structured_content["text"]
                result = await client.call_tool(
                    "stealth_fetch", {"url": f"{test_server}/cf-challenge", **common}
                )
                assert result.is_error
                assert "[code: blocked]" in result.content[0].text
                result = await client.call_tool(
                    "fetch",
                    {
                        "url": test_server,
                        "channel": "chromium",
                        "decline_cookies": False,
                        "timeout_ms": 250,
                        "ready_selector": "#missing",
                    },
                )
                assert result.is_error
                assert "[code: timeout]" in result.content[0].text
                result = await client.call_tool("fetch_session_close", {"session": "crawl"})
                assert not result.is_error
                assert result.structured_content == {"closed": True}
        finally:
            server.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await server
    assert runtimes[0].client._sessions == {}


@pytest.fixture()
def test_server() -> str:
    server = ThreadingHTTPServer(("127.0.0.1", 0), BrowserHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


@pytest.mark.asyncio
async def test_fetch_local_page(test_server: str, sandbox_supported: bool) -> None:
    async with WebSkrapClient(
        default_config=SessionConfig(chromium_sandbox=sandbox_supported)
    ) as client:
        result = await client.fetch(test_server)

    assert result.status == 200
    assert result.title == "Hello"
    assert "WebSkrap" in result.text
    assert result.cookie_notice_declined is None


async def _page_targets(session, expected: set[str] | None = None) -> set[str]:
    # Target.closeTarget returns before the target is gone; give it a moment.
    for _ in range(20):
        targets = await session.browser.connection.send("Target.getTargets")
        found = {info["targetId"] for info in targets["targetInfos"] if info["type"] == "page"}
        if expected is None or found == expected:
            break
        await asyncio.sleep(0.1)
    return found


async def test_fetch_challenge_readiness_and_http_errors(test_server, sandbox_supported):
    config = SessionConfig(
        channel="chromium",
        chromium_sandbox=sandbox_supported,
        # The challenge pages load DataDome's script; no request may leave the test.
        launch_args=["--host-resolver-rules=MAP *.captcha-delivery.com ~NOTFOUND"],
    )
    async with WebSkrapClient(default_config=config) as client:
        session = await client.session("quote")
        original_pages = await _page_targets(session)
        result = await session.fetch(
            f"{test_server}/ready", ready_selector="#quote", text_only=True
        )
        assert result.text == "Quote form ready"
        for path in ("datadome-challenge", "cf-challenge"):
            with pytest.raises(WebSkrapError) as error:
                await session.fetch(f"{test_server}/{path}", ready_selector="#quote")
            assert error.value.code is ErrorCode.BLOCKED
            assert await _page_targets(session, original_pages) == original_pages
        result = await session.fetch(f"{test_server}/forbidden", text_only=True)
        assert result.status == 403
        assert not result.ok
        assert result.text == "Forbidden"


@pytest.mark.parametrize("tool", ["fetch", "stealth_fetch"])
@pytest.mark.parametrize("status", [404, 500])
async def test_mcp_empty_http_errors(test_server, sandbox_supported, monkeypatch, tool, status):
    monkeypatch.setenv("WEBSKRAP_ALLOW_PRIVATE_NET", "1")
    monkeypatch.setenv("WEBSKRAP_CHROMIUM_SANDBOX", "1" if sandbox_supported else "0")
    url = f"{test_server}/empty-{status}"
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        server = asyncio.create_task(
            mcp_server.mcp._lowlevel_server.run(
                *server_streams, mcp_server.mcp._lowlevel_server.create_initialization_options()
            )
        )
        try:
            async with ClientSession(*client_streams) as client:
                await client.initialize()
                result = await client.call_tool(
                    tool, {"url": url, "channel": "chromium", "timeout_ms": 5000}
                )
                assert not result.is_error
                data = result.structured_content
                assert data["status"] == status
                assert data["ok"] is False
                assert data["final_url"] == url
                assert data["headers"]["content-length"] == "0"
        finally:
            server.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await server


async def test_fetch_waits_out_self_clearing_interstitials(test_server, sandbox_supported):
    config = SessionConfig(channel="chromium", chromium_sandbox=sandbox_supported)
    async with WebSkrapClient(default_config=config) as client:
        for path in ("interstitial", "waf-challenge"):
            session = await client.session(path)
            result = await session.fetch(f"{test_server}/{path}", text_only=True)
            # The reloaded document's response, not the interstitial's 202.
            assert (result.status, result.title, result.text) == (200, "Passed", "Real page")


async def test_fetch_follows_a_reload_before_domcontentloaded(test_server, sandbox_supported):
    config = SessionConfig(channel="chromium", chromium_sandbox=sandbox_supported)
    async with WebSkrapClient(default_config=config) as client:
        session = await client.session("early")
        result = await session.fetch(f"{test_server}/early-reload", timeout_ms=10_000)
    assert (result.status, result.title) == (200, "Reloaded")


async def test_fetch_reports_a_provider_block_page(test_server, sandbox_supported):
    config = SessionConfig(channel="chromium", chromium_sandbox=sandbox_supported)
    async with WebSkrapClient(default_config=config) as client:
        session = await client.session("block")
        with pytest.raises(WebSkrapError) as error:
            await session.fetch(f"{test_server}/cf-block")
    assert error.value.code is ErrorCode.BLOCKED
    assert str(error.value) == (
        "Cloudflare blocked this client instead of serving the requested page"
    )


@pytest.mark.asyncio
async def test_declines_cmp_cookie_notice(test_server: str, sandbox_supported: bool) -> None:
    config = SessionConfig(chromium_sandbox=sandbox_supported, decline_cookies=True)
    async with WebSkrapClient(
        default_config=SessionConfig(chromium_sandbox=sandbox_supported)
    ) as client:
        result = await client.fetch(f"{test_server}/cmp-banner", config=config, text_only=True)

    assert result.cookie_notice_declined == "cmp"
    assert "Reject All Cookies" not in result.text
    assert "Article body" in result.text


@pytest.mark.asyncio
async def test_declines_late_text_cookie_notice(test_server: str, sandbox_supported: bool) -> None:
    config = SessionConfig(chromium_sandbox=sandbox_supported, decline_cookies=True)
    async with WebSkrapClient(
        default_config=SessionConfig(chromium_sandbox=sandbox_supported)
    ) as client:
        result = await client.fetch(
            f"{test_server}/late-text-banner",
            config=config,
            text_only=True,
        )

    assert result.cookie_notice_declined == "text"
    assert "Continue without accepting" not in result.text
    assert "Decline invitation" in result.text


@pytest.mark.asyncio
async def test_decline_cookies_can_be_disabled(test_server: str, sandbox_supported: bool) -> None:
    async with WebSkrapClient(
        default_config=SessionConfig(chromium_sandbox=sandbox_supported)
    ) as client:
        result = await client.fetch(
            f"{test_server}/cmp-banner",
            config=SessionConfig(chromium_sandbox=sandbox_supported, decline_cookies=False),
            text_only=True,
        )

    assert result.cookie_notice_declined is None
    assert "Reject All Cookies" in result.text


@pytest.mark.asyncio
async def test_persistent_session_reuses_cookies(
    test_server: str, tmp_path: Path, sandbox_supported: bool
) -> None:
    config = SessionConfig(
        chromium_sandbox=sandbox_supported,
        user_data_dir=tmp_path / "profile",
        resource_policy=ResourcePolicy.LITE,
    )

    async with WebSkrapClient(
        default_config=SessionConfig(chromium_sandbox=sandbox_supported)
    ) as client:
        session = await client.session("local", config=config)
        await session.fetch(f"{test_server}/set-cookie")
        result = await session.fetch(f"{test_server}/echo-cookie")

    assert "webskrap_test=1" in result.text


@pytest.mark.asyncio
async def test_links_are_off_by_default(test_server: str, sandbox_supported: bool) -> None:
    async with WebSkrapClient(
        default_config=SessionConfig(chromium_sandbox=sandbox_supported)
    ) as client:
        result = await client.fetch(f"{test_server}/links")

    assert result.links == []
    assert result.links_total == 0


@pytest.mark.asyncio
async def test_links_are_resolved_deduplicated_and_normalized(
    test_server: str, sandbox_supported: bool
) -> None:
    async with WebSkrapClient(
        default_config=SessionConfig(chromium_sandbox=sandbox_supported)
    ) as client:
        result = await client.fetch(f"{test_server}/links", include_links=True)

    assert result.links_total == 3
    assert [link.href for link in result.links] == [
        f"{test_server}/one",
        f"{test_server}/two",
        "https://example.test/three",
    ]
    # Whitespace inside the anchor collapses, so the label stays one short line.
    assert result.links[0].text == "One link"


@pytest.mark.asyncio
async def test_links_are_capped_but_still_counted(
    test_server: str, sandbox_supported: bool
) -> None:
    async with WebSkrapClient(
        default_config=SessionConfig(chromium_sandbox=sandbox_supported)
    ) as client:
        result = await client.fetch(f"{test_server}/links", include_links=True, max_links=2)

    assert len(result.links) == 2
    assert result.links_total == 3


@pytest.mark.asyncio
async def test_links_are_collected_when_javascript_is_disabled(
    test_server: str, sandbox_supported: bool
) -> None:
    config = SessionConfig(chromium_sandbox=sandbox_supported, java_script_enabled=False)

    async with WebSkrapClient(
        default_config=SessionConfig(chromium_sandbox=sandbox_supported)
    ) as client:
        result = await client.fetch(f"{test_server}/links", config=config, include_links=True)

    assert result.links_total == 3
    assert len(result.links) == 3


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("Xvfb") is None,
    reason="needs Linux with Xvfb",
)
async def test_virtual_display_presents_a_headed_browser(
    test_server: str, sandbox_supported: bool
) -> None:
    # Headed on Xvfb: no HeadlessChrome token anywhere and full client hints,
    # which a --user-agent rewrite of headless Chrome cannot give.
    config = SessionConfig(
        chromium_sandbox=sandbox_supported,
        channel="chromium",
        virtual_display=True,
    )
    async with WebSkrapClient(default_config=config) as client:
        session = await client.session("virtual-display", config=config)
        page = await session.new_page()
        # userAgentData needs a secure context; a data: URL is not one.
        await page.goto(f"{test_server}/links", wait_until="load", timeout_s=30)
        seen = await page.evaluate(
            """async () => ({
                ua: navigator.userAgent,
                brands: navigator.userAgentData.brands.map((b) => b.brand),
                hints: await navigator.userAgentData.getHighEntropyValues(
                    ['architecture', 'bitness', 'uaFullVersion']),
                screen: [screen.width, screen.height],
                area: [screen.availLeft, screen.availTop, screen.availWidth, screen.availHeight],
                window: [screenX, screenY, outerWidth, outerHeight],
            })"""
        )

    assert "HeadlessChrome" not in seen["ua"]
    assert "HeadlessChrome" not in seen["brands"]
    assert seen["hints"]["architecture"]
    assert seen["hints"]["bitness"]
    assert seen["hints"]["uaFullVersion"]
    assert seen["screen"] == [1920, 1080]
    left, top, width, height = seen["area"]
    assert (left, top, width, height) == config.virtual_work_area()
    assert (width, height) != (1920, 1080)
    x, y, outer_width, outer_height = seen["window"]
    assert left <= x and x + outer_width <= left + width
    assert top <= y and y + outer_height <= top + height


@pytest.mark.parametrize(
    ("options", "error"),
    [
        ({"gpu": "off"}, "GL_RENDERER = Disabled"),
        (
            {
                "reduce_fingerprint_surface": True,
                "launch_args": ["--enable-unsafe-swiftshader"],
            },
            "BindToCurrentSequence failed",
        ),
    ],
    ids=["gpu off", "reduced surface over SwiftShader"],
)
async def test_webgl_off_covers_every_canvas_and_names_no_renderer(
    test_server: str, sandbox_supported: bool, options: dict[str, Any], error: str
) -> None:
    config = SessionConfig(chromium_sandbox=sandbox_supported, channel="chromium", **options)
    async with WebSkrapClient(default_config=config) as client:
        session = await client.session("gpu-off", config=config)
        page = await session.new_page()
        await page.goto(f"{test_server}/links", wait_until="load", timeout_s=30)
        seen = await page.evaluate(
            """async () => {
                const probe = (canvas) => {
                    let message = null;
                    canvas.addEventListener('webglcontextcreationerror',
                        (event) => { message = event.statusMessage; });
                    return [canvas.getContext('webgl') === null, message];
                };
                const source =
                    "postMessage(new OffscreenCanvas(1, 1).getContext('webgl') === null)";
                const worker = new Worker(URL.createObjectURL(new Blob([source])));
                return {
                    canvas: probe(document.createElement('canvas')),
                    offscreen: probe(new OffscreenCanvas(1, 1)),
                    worker: await new Promise((resolve) => {
                        worker.onmessage = (event) => resolve(event.data);
                    }),
                };
            }"""
        )

    assert seen["worker"] is True
    assert seen["canvas"][0] is True
    assert seen["offscreen"] == seen["canvas"]
    assert error in seen["canvas"][1]
    assert not re.search("llvmpipe|SwiftShader", seen["canvas"][1])


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("Xvfb") is None,
    reason="needs Linux with Xvfb",
)
async def test_human_input_matches_a_real_keyboard_and_mouse(
    test_server: str, sandbox_supported: bool
) -> None:
    config = SessionConfig(
        chromium_sandbox=sandbox_supported, channel="chromium", virtual_display=True
    )
    async with WebSkrapClient(default_config=config) as client:
        session = await client.session("human-input", config=config)
        page = await session.new_page()
        await page.goto(f"{test_server}/links", wait_until="load", timeout_s=30)
        await page.evaluate(
            """() => {
                document.body.innerHTML = '<input id="name" style="display:block">'
                    + '<button id="far" style="display:block;margin-top:3000px">Go</button>';
                window.seen = {keys: [], points: [], wheels: []};
                for (const type of ['keydown', 'keyup'])
                    addEventListener(type, (e) => seen.keys.push([type, e.key, e.shiftKey]));
                addEventListener('pointermove', (e) => seen.points.push(e.clientX, e.clientY));
                addEventListener('wheel', (e) => seen.wheels.push([e.deltaY, e.wheelDeltaY]));
            }"""
        )
        await session.human_type(page, "#name", "aB@")
        await session.human_click(page, "#far")
        value = await page.evaluate("document.getElementById('name').value")
        seen = await page.evaluate("window.seen")

    assert value == "aB@"
    assert seen["keys"] == [
        ["keydown", "a", False],
        ["keyup", "a", False],
        ["keydown", "Shift", True],
        ["keydown", "B", True],
        ["keyup", "B", True],
        ["keydown", "@", True],
        ["keyup", "@", True],
        ["keyup", "Shift", False],
    ]
    assert seen["points"] and all(value == int(value) for value in seen["points"])
    assert seen["wheels"] and all(wheel in ([120, -120], [-120, 120]) for wheel in seen["wheels"])


@pytest.mark.skipif(not lavapipe_available(), reason="needs Mesa's lavapipe Vulkan driver")
async def test_mesa_gpu_replaces_swiftshader(test_server: str, sandbox_supported: bool) -> None:
    config = SessionConfig(chromium_sandbox=sandbox_supported, channel="chromium", gpu="mesa")
    async with WebSkrapClient(default_config=config) as client:
        session = await client.session("mesa-gpu", config=config)
        page = await session.new_page()
        await page.goto(f"{test_server}/links", wait_until="load", timeout_s=30)
        renderer = await page.evaluate(
            """() => {
                const gl = document.createElement('canvas').getContext('webgl');
                const info = gl && gl.getExtension('WEBGL_debug_renderer_info');
                return info ? gl.getParameter(info.UNMASKED_RENDERER_WEBGL) : null;
            }"""
        )

    assert renderer is not None
    assert "llvmpipe" in renderer
    assert "SwiftShader" not in renderer


_ICE_CANDIDATE_TYPES = """async () => {
    const pc = new RTCPeerConnection({iceServers: []});
    const types = [];
    let timeout;
    try {
        const complete = new Promise((resolve, reject) => {
            timeout = setTimeout(() => reject(new Error('ICE gathering timed out')), 10000);
            pc.onicecandidate = (e) => {
                if (e.candidate) types.push(e.candidate.type);
                else resolve();
            };
        });
        pc.createDataChannel('probe');
        await pc.setLocalDescription(await pc.createOffer());
        await complete;
        return types;
    } finally {
        clearTimeout(timeout);
        pc.close();
    }
}"""


@pytest.mark.parametrize(
    ("policy", "expect_candidates"),
    [(None, True), ("disable_non_proxied_udp", False)],
)
def test_persistent_session_applies_the_webrtc_policy(
    persistent_session_env: Path, policy: str | None, expect_candidates: bool
) -> None:
    # No ICE servers: host candidates are gathered locally, so this needs no
    # network. The policy has to reach the detached browser's command line.
    name = "webrtc-policy"

    async def exercise() -> list[str]:
        await browser_session.open_session(name, webrtc_ip_handling_policy=policy)
        return await browser_session.run_page_action(
            name, lambda page: actions.evaluate(page, _ICE_CANDIDATE_TYPES)
        )

    try:
        types = asyncio.run(exercise())
    finally:
        browser_session.close_session(name, delete_data=True)

    assert bool(types) is expect_candidates


# A button below the fold and a text field, with every input event the
# page's own scripts would see recorded on window.__events.
_BEHAVIOR_PAGE = (
    "data:text/html,<title>behavior</title>"
    "<input id=q style='position:absolute;top:2600px'>"
    "<button id=go style='position:absolute;top:2400px;left:400px'>Go</button>"
    "<div style='height:4000px'></div>"
    "<script>window.__events=[];"
    "for(const t of ['wheel','mousemove','mousedown','mouseup','click','keydown','keyup'])"
    "addEventListener(t,e=>__events.push({t,ts:e.timeStamp,trusted:e.isTrusted}),true);"
    "</script>"
)


def test_persistent_actions_produce_human_input_events(persistent_session_env: Path) -> None:
    name = "behavior"

    async def exercise() -> list[dict[str, Any]]:
        await browser_session.open_session(name)

        async def act(page: Any) -> list[dict[str, Any]]:
            await actions.goto(page, _BEHAVIOR_PAGE, "load")
            await actions.element_action(page, "click", "#go", [])
            await actions.element_action(page, "type", "#q", ["abc"])
            return await actions.evaluate(page, "window.__events")

        return await browser_session.run_page_action(name, act, timeout_ms=30_000)

    try:
        events = asyncio.run(exercise())
    finally:
        browser_session.close_session(name, delete_data=True)

    kinds = [event["t"] for event in events]
    assert all(event["trusted"] for event in events)
    assert kinds.count("wheel") >= 5  # scrolled to the button by wheel, not a jump
    first_down = kinds.index("mousedown")
    assert kinds[:first_down].count("mousemove") >= 10  # a path, not a teleport
    down, up = events[first_down], events[kinds.index("mouseup")]
    assert up["ts"] - down["ts"] >= 50  # a human button hold, not ~2 ms
    keydowns = [event["ts"] for event in events if event["t"] == "keydown"]
    assert len(keydowns) == 3
    assert all(
        later - earlier >= 50 for earlier, later in zip(keydowns, keydowns[1:], strict=False)
    )


async def test_python_batches_share_cookies_only_within_batch(
    test_server: str, sandbox_supported: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = SessionConfig(channel="chromium", chromium_sandbox=sandbox_supported)
    async with WebSkrapClient(default_config=config) as client:
        create = AsyncMock(wraps=client._create_session)
        monkeypatch.setattr(client, "_create_session", create)
        first = await client.fetch_many(
            [f"{test_server}/set-cookie", f"{test_server}/echo-cookie"],
            text_only=True,
            wait_until="load",
        )
        assert "webskrap_test=1" in first[1].text
        assert create.await_count == 1
        second = await client.fetch_many([f"{test_server}/echo-cookie"], text_only=True)
        single = await client.fetch(f"{test_server}/echo-cookie", text_only=True)
        assert "webskrap_test" not in second[0].text
        assert "webskrap_test" not in single.text
        assert create.await_count == 3
        assert client._sessions == {}


@pytest.mark.parametrize(
    "policy,text_only,screenshot,expected",
    [
        ("auto", True, False, "image blocked"),
        ("auto", False, False, "image loaded"),
        ("auto", True, True, "image loaded"),
        ("all", True, False, "image loaded"),
        ("lite", False, False, "image blocked"),
        ("lite", True, True, "image blocked"),
    ],
)
async def test_fetch_loads_resources_for_task(
    test_server, sandbox_supported, tmp_path, policy, text_only, screenshot, expected
):
    config = SessionConfig(chromium_sandbox=sandbox_supported, resource_policy=policy)
    async with WebSkrapClient(default_config=config) as client:
        session = await client.session("resources")
        result = await session.fetch(
            f"{test_server}/resource-probe",
            text_only=text_only,
            screenshot=tmp_path / "page.png" if screenshot else False,
            ready_selector="#asset-result[data-ready]",
        )
        content = (
            result.text
            if text_only
            else re.search(r'<div id="asset-result"[^>]*>([^<]+)</div>', result.text).group(1)
        )
        assert content == expected
        assert (tmp_path / "page.png").exists() is screenshot
        if policy == "auto":
            other = await session.fetch(
                f"{test_server}/resource-probe",
                text_only=not text_only,
                ready_selector="#asset-result[data-ready]",
            )
            content = (
                other.text
                if not text_only
                else re.search(r'<div id="asset-result"[^>]*>([^<]+)</div>', other.text).group(1)
            )
            assert content == ("image loaded" if text_only else "image blocked")


def _redirect_downloads(monkeypatch: pytest.MonkeyPatch, root: Path, name: str) -> Path:
    downloads = root / name
    downloads.mkdir()
    config_home = root / f"{name}-config"
    config_home.mkdir()
    (config_home / "user-dirs.dirs").write_text(f'XDG_DOWNLOAD_DIR="{downloads}"\n')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    return downloads


async def _wait_for_file(folder: Path) -> list[Path]:
    for _ in range(150):
        if files := list(folder.iterdir()):
            return files
        await asyncio.sleep(0.2)
    return []


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="redirects the download folder with XDG"
)
@pytest.mark.parametrize("name", [None, "crawl"])
async def test_mcp_fetch_writes_no_attachment_download(
    test_server: str,
    sandbox_supported: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str | None,
) -> None:
    control_dir = _redirect_downloads(monkeypatch, tmp_path, "control")
    control_config = SessionConfig(
        channel="chromium",
        chromium_sandbox=sandbox_supported,
        user_data_dir=tmp_path / "control-profile",
    )
    async with WebSkrapClient(default_config=control_config) as client:
        session = await client.session("control")
        requests = BrowserHandler.attachment_requests
        with pytest.raises(WebSkrapError, match="ERR_ABORTED"):
            await session.fetch(f"{test_server}/attachment")
        assert BrowserHandler.attachment_requests == requests + 1
        assert await _wait_for_file(control_dir)

    mcp_dir = _redirect_downloads(monkeypatch, tmp_path, "mcp")
    config = SessionConfig(
        channel="chromium",
        chromium_sandbox=sandbox_supported,
        user_data_dir=tmp_path / "mcp-profile",
    )
    runtime = FetchRuntime()
    try:
        async with runtime.use(name, config, get_profile(None)) as session:
            requests = BrowserHandler.attachment_requests
            with pytest.raises(WebSkrapError, match="ERR_ABORTED"):
                await session.fetch(f"{test_server}/attachment")
            assert BrowserHandler.attachment_requests == requests + 1
            await asyncio.sleep(3)
        assert list(mcp_dir.iterdir()) == []
    finally:
        await runtime.close()

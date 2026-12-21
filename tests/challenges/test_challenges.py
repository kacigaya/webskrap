from __future__ import annotations

import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from conftest import set_page_content

from webskrap import SessionConfig, WebSkrapClient, challenges
from webskrap.challenges import (
    Detection,
    blocked_hint,
    datadome,
    detect,
    guarded,
    perimeterx,
    raise_for_challenge,
    recaptcha,
    turnstile,
)
from webskrap.challenges.recaptcha import Widget
from webskrap.driver.cdp import CDPPage
from webskrap.errors import ErrorCode, WebSkrapError, error_payload, tool_message

BLOCKS = Path(__file__).resolve().parents[1] / "fixtures" / "blocks"
CLOUDFLARE = {"server": "cloudflare", "cf-ray": "0123456789abcdef-CDG"}
AKAMAI = {"server": "AkamaiGHost"}
# Redacted values the fixtures carry; no error may repeat them.
FIXTURE_SECRETS = ("192.0.2.1", "0123456789abcdef", "1a2b3c4d", "secret")


async def test_cloudflare_header_blocks_without_reading_page() -> None:
    page = MagicMock(spec=CDPPage)
    page.evaluate = AsyncMock()
    with pytest.raises(WebSkrapError) as error:
        await raise_for_challenge(page, {"CF-Mitigated": "Challenge"})
    assert error.value.code is ErrorCode.BLOCKED
    page.evaluate.assert_not_awaited()


@pytest.mark.parametrize(("action", "reloads"), [("challenge", True), ("captcha", False)])
async def test_aws_waf_action_header_is_a_challenge(action: str, reloads: bool) -> None:
    page = MagicMock(spec=CDPPage)
    page.evaluate = AsyncMock()
    found = await detect(page, {"x-amzn-waf-action": action, "server": "CloudFront"}, 202)
    assert found == Detection("AWS WAF", "challenge", reloads=reloads)
    page.evaluate.assert_not_awaited()


async def test_a_202_without_the_waf_header_is_left_to_the_page() -> None:
    page = MagicMock(spec=CDPPage)
    page.evaluate = AsyncMock(return_value=None)
    assert await detect(page, {"server": "CloudFront"}, 202) is None


async def test_datadome_frame_inspection_stops_at_the_navigation_deadline(monkeypatch) -> None:
    page = MagicMock(spec=CDPPage)
    page.default_timeout_s = 30
    page.evaluate = AsyncMock(
        return_value={"provider": "DataDome", "kind": "challenge", "reloads": True}
    )
    cancelled = asyncio.Event()

    async def stalled_frames(_page):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr("webskrap.driver.cdp_dom.frames", stalled_frames)
    result = await asyncio.wait_for(
        detect(page, {}, 403, deadline=time.monotonic() + 0.02), timeout=1
    )
    assert result == Detection("DataDome", "challenge", reloads=True)
    assert cancelled.is_set()


@pytest.mark.parametrize("ready", [True, False])
def test_hints_tell_blocks_from_challenges(monkeypatch: pytest.MonkeyPatch, ready: bool) -> None:
    monkeypatch.setattr(challenges.display, "available", lambda: ready)
    block, challenge = blocked_hint("block"), blocked_hint("challenge")
    assert "exit IP" in block and "virtual_display=True" in block
    assert "user_data_dir" in challenge and "headed" in challenge
    assert "user_data_dir" not in block
    assert block.startswith("Try virtual_display=True") is ready
    assert challenge.startswith("Try virtual_display=True") is ready


def test_blocked_error_carries_the_kind_specific_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(challenges.display, "available", lambda: True)
    error = Detection("Akamai", "block").error()
    assert error_payload(error)["hint"] == blocked_hint("block")
    assert error_payload(error)["code"] == "blocked"
    assert tool_message(error).endswith(blocked_hint("block"))


def test_browser_payload_names_the_session_fix() -> None:
    payload = Detection("Cloudflare", "block").payload()
    assert payload == {
        "code": "blocked",
        "provider": "Cloudflare",
        "kind": "block",
        "hint": "Reopen the session through another exit IP (webskrap browser open --proxy).",
    }


@pytest.mark.browser
@pytest.mark.parametrize(
    ("html", "provider"),
    [
        ('<script src="https://ct.captcha-delivery.com/c.js"></script>', "DataDome"),
        ('<script src="https://ct.captcha-delivery.com/i.js"></script>', "DataDome"),
        (
            '<iframe src="https://geo.captcha-delivery.com/captcha/?cid=secret"></iframe>',
            "DataDome",
        ),
        ('<iframe src="//geo.captcha-delivery.com/interstitial/"></iframe>', "DataDome"),
        (
            "<title>Just a moment...</title>"
            '<script src="/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1"></script>',
            "Cloudflare",
        ),
        ('<div id="px-captcha-wrapper"><div id="px-captcha"></div></div>', "PerimeterX"),
        (
            "<script>window._pxAppId = 'PXab12cd34';</script>"
            '<script src="/ab12cd34/captcha/captcha.js?a=c&m=0"></script>',
            "PerimeterX",
        ),
        ('<script src="https://captcha.px-cdn.net/PXab12cd34/captcha.js"></script>', "PerimeterX"),
        ('<script src="/ab12cd34/captcha/captcha.js"></script>', None),
        (
            "<script>window._pxAppId = 'PXab12cd34';</script>"
            '<script src="/ab12cd34/init.js"></script>',
            None,
        ),
        ('<script src="https://captcha.px-cdn.net.example.test/PXab/captcha.js"></script>', None),
        ('<script src="/_fs-ch-aB3dE5fG7hJ9kL1m/script.js?reload=true"></script>', "Fastly"),
        ('<script src="/_fs-ch-aB3dE5fG7hJ9kL1m/errors.js"></script>', None),
        ('<script src="/assets/_fs-ch-aB3dE5fG7hJ9kL1m/script.js"></script>', None),
        ("<p>DataDome, Cloudflare, CAPTCHA and access denied troubleshooting</p>", None),
        ('<script src="https://client.px-cloud.net/PXabc/main.min.js"></script>', None),
        ('<div class="px-captcha">Press &amp; Hold</div>', None),
        ('<script src="https://js.datadome.co/tags.js"></script>', None),
        ('<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>', None),
        ('<script src="/cdn-cgi/challenge-platform/h/g/jsd/oneshot"></script>', None),
        ('<script src="https://ct.captcha-delivery.com.example.test/c.js"></script>', None),
        ('<script src="https://ct.captcha-delivery.com.example.test/i.js"></script>', None),
        ('<body data-dd-response-page="hard-block">An unrelated page</body>', None),
        ('<iframe src="https://geo.captcha-delivery.com.example.test/captcha/"></iframe>', None),
        ('<p>&lt;script src="https://ct.captcha-delivery.com/c.js"&gt;&lt;/script&gt;</p>', None),
    ],
)
async def test_active_dom_markers_are_narrow(html, provider, sandbox_supported) -> None:
    config = SessionConfig(chromium_sandbox=sandbox_supported)
    async with WebSkrapClient(default_config=config) as client:
        session = await client.session("markers")
        page = await session.new_page()
        # No third-party request may leave the controlled test page.
        await set_page_content(page, '<base href="https://example.test/">' + html)
        if provider:
            with pytest.raises(WebSkrapError) as error:
                await raise_for_challenge(page, {})
            assert error.value.code is ErrorCode.BLOCKED
            assert provider in str(error.value)
            assert "secret" not in str(error.value)
        else:
            await raise_for_challenge(page, {})


@pytest.mark.browser
async def test_datadome_device_check_can_be_detected_before_its_iframe_exists(
    sandbox_supported: bool,
) -> None:
    async with WebSkrapClient(
        default_config=SessionConfig(chromium_sandbox=sandbox_supported)
    ) as client:
        page = await (await client.session("device-check-marker")).new_page()
        await set_page_content(page, '<script src="https://ct.captcha-delivery.com/i.js"></script>')
        assert await detect(page, {}, 403) == Detection("DataDome", "challenge", reloads=True)


@pytest.mark.browser
@pytest.mark.parametrize(
    ("fixture", "status", "headers", "expected"),
    [
        ("cloudflare-custom-block.html", 403, CLOUDFLARE, ("Cloudflare", "block")),
        ("cloudflare-1020.html", 403, CLOUDFLARE, ("Cloudflare", "block")),
        ("akamai-reference-403.html", 403, AKAMAI, ("Akamai", "block")),
        ("akamai-invalid-url-400.html", 400, AKAMAI, ("Akamai", "block")),
        ("akamai-sec-cpt.html", 200, {}, ("Akamai", "challenge")),
        # The same pages without their provider's own response markers.
        ("cloudflare-custom-block.html", 403, {"server": "cloudflare"}, None),
        ("cloudflare-custom-block.html", 403, {"server": "nginx", "cf-ray": "x"}, None),
        ("akamai-reference-403.html", 403, {"server": "Apache"}, None),
        ("api-403.html", 403, CLOUDFLARE, None),
        ("api-403.html", 403, AKAMAI, None),
        ("not-found-404.html", 404, AKAMAI, None),
        ("not-found-404.html", 404, CLOUDFLARE, None),
        ("accepted-202.html", 202, {"server": "CloudFront"}, None),
        ("article-access-denied.html", 200, CLOUDFLARE, None),
        ("article-access-denied.html", 200, AKAMAI, None),
    ],
)
async def test_block_pages_need_provider_markers(
    fixture, status, headers, expected, sandbox_supported
) -> None:
    config = SessionConfig(chromium_sandbox=sandbox_supported)
    async with WebSkrapClient(default_config=config) as client:
        session = await client.session("blocks")
        page = await session.new_page()
        await set_page_content(page, (BLOCKS / fixture).read_text(encoding="utf-8"))
        found = await detect(page, headers, status)
        assert (None if found is None else (found.provider, found.kind)) == expected
        if found is None:
            await raise_for_challenge(page, headers, status)
            return
        with pytest.raises(WebSkrapError) as error:
            await raise_for_challenge(page, headers, status)
        assert error.value.code is ErrorCode.BLOCKED
        envelope = str(error_payload(error.value))
        assert not any(secret in envelope for secret in FIXTURE_SECRETS)
        assert error.value.hint == blocked_hint(found.kind)


async def test_settle_reads_a_reload_that_already_happened() -> None:
    # goto answered for the AWS WAF interstitial, but by the time settle runs
    # the real page has replaced it; its headers must win over the 202's.
    page = MagicMock(spec=CDPPage)
    page.target_id = "F1"
    page.evaluate = AsyncMock(return_value=None)
    challenge = {"status": 202, "headers": {"x-amzn-waf-action": "challenge"}}
    real = {"status": 200, "headers": {"server": "Server"}}
    events = MagicMock()
    events.events = [
        ("Network.responseReceived", {"loaderId": "L1", "type": "Document", "response": challenge}),
        ("Page.frameNavigated", {"frame": {"id": "F1", "loaderId": "L1"}}),
        ("Network.responseReceived", {"loaderId": "L2", "type": "Document", "response": real}),
        ("Page.frameNavigated", {"frame": {"id": "F1", "loaderId": "L2"}}),
    ]
    settled = await challenges.settle(
        page, events, challenge, wait_until="load", deadline=time.monotonic() + 5
    )
    assert settled is real


BOX = {"x": 100.0, "y": 200.0, "width": 40.0, "height": 40.0}
FLAGS = ("solve_datadome", "solve_perimeterx", "solve_cloudflare", "solve_recaptcha")


@pytest.fixture
def lookups(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
    mocks = {flag: AsyncMock(return_value=None) for flag in FLAGS}
    monkeypatch.setattr(datadome, "locate", mocks["solve_datadome"])
    monkeypatch.setattr(perimeterx, "measure", mocks["solve_perimeterx"])
    monkeypatch.setattr(turnstile, "locate", mocks["solve_cloudflare"])
    monkeypatch.setattr(recaptcha, "locate", mocks["solve_recaptcha"])
    return mocks


@pytest.fixture
def sleep(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock()
    monkeypatch.setattr("webskrap.challenges.asyncio.sleep", mock)
    return mock


async def test_guard_solves_a_press_and_hold_covering_the_page(lookups, sleep, monkeypatch) -> None:
    held: list[object] = []
    lookups["solve_perimeterx"].side_effect = lambda _page: None if held else (BOX, 1)
    hold = AsyncMock(side_effect=lambda *_: held.append(True))
    monkeypatch.setattr(perimeterx, "_hold", hold)
    act = AsyncMock()
    with pytest.raises(WebSkrapError) as error:
        await guarded(MagicMock(spec=CDPPage), act, {"solve_perimeterx": True})
    assert error.value.code is ErrorCode.CHALLENGE_SOLVED
    hold.assert_awaited_once()
    act.assert_not_awaited()


async def test_guard_ticks_a_drawn_turnstile_checkbox_and_runs_the_action(
    lookups, sleep, monkeypatch
) -> None:
    clicks: list[object] = []
    lookups["solve_cloudflare"].side_effect = lambda _page: None if clicks else BOX
    monkeypatch.setattr(turnstile, "wander", AsyncMock())
    click = AsyncMock(side_effect=lambda *_: clicks.append(True))
    monkeypatch.setattr(turnstile, "click", click)
    act = AsyncMock()
    await guarded(MagicMock(spec=CDPPage), act, {"solve_cloudflare": True})
    click.assert_awaited_once()
    act.assert_awaited_once()


async def test_guard_ticks_an_unticked_recaptcha_and_runs_the_action(
    lookups, sleep, monkeypatch
) -> None:
    clicks: list[object] = []
    lookups["solve_recaptcha"].side_effect = lambda _page: Widget(
        "reCAPTCHA", BOX, bool(clicks), False
    )
    monkeypatch.setattr(recaptcha, "wander", AsyncMock())
    click = AsyncMock(side_effect=lambda *_: clicks.append(True))
    monkeypatch.setattr(recaptcha, "click", click)
    act = AsyncMock()
    await guarded(MagicMock(spec=CDPPage), act, {"solve_recaptcha": True})
    click.assert_awaited_once()
    act.assert_awaited_once()


async def test_guard_leaves_an_already_ticked_recaptcha_alone(lookups, sleep, monkeypatch) -> None:
    lookups["solve_recaptcha"].return_value = Widget("reCAPTCHA", BOX, True, False)
    wander = AsyncMock()
    click = AsyncMock()
    monkeypatch.setattr(recaptcha, "wander", wander)
    monkeypatch.setattr(recaptcha, "click", click)
    act = AsyncMock()
    await guarded(MagicMock(spec=CDPPage), act, {"solve_recaptcha": True})
    wander.assert_not_awaited()
    click.assert_not_awaited()
    sleep.assert_not_awaited()
    act.assert_awaited_once()


async def test_guard_reports_a_recaptcha_image_challenge_as_blocked(
    lookups, sleep, monkeypatch
) -> None:
    lookups["solve_recaptcha"].return_value = Widget("reCAPTCHA", BOX, False, True)
    click = AsyncMock()
    monkeypatch.setattr(recaptcha, "click", click)
    act = AsyncMock()
    with pytest.raises(WebSkrapError) as error:
        await guarded(MagicMock(spec=CDPPage), act, {"solve_recaptcha": True})
    assert error.value.code is ErrorCode.BLOCKED
    assert "reCAPTCHA" in str(error.value)
    click.assert_not_awaited()
    act.assert_not_awaited()


async def test_guard_without_flags_runs_the_action_with_no_lookup(lookups) -> None:
    act = AsyncMock()
    await guarded(MagicMock(spec=CDPPage), act, dict.fromkeys(FLAGS, False))
    act.assert_awaited_once()
    for mock in lookups.values():
        mock.assert_not_awaited()


async def test_guard_checks_only_the_enabled_flags(lookups) -> None:
    act = AsyncMock()
    await guarded(MagicMock(spec=CDPPage), act, {"solve_cloudflare": True})
    act.assert_awaited_once()
    lookups["solve_cloudflare"].assert_awaited_once()
    for flag in ("solve_datadome", "solve_perimeterx", "solve_recaptcha"):
        lookups[flag].assert_not_awaited()

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from click import unstyle
from typer import rich_utils
from typer.testing import CliRunner

from webskrap.browser import actions, browser_session
from webskrap.errors import EXIT_CODES, RECOVERY_HINTS, ErrorCode, WebSkrapError
from webskrap.interfaces import browser_cli, cli

runner = CliRunner()

INTERACTIVE_PAGE = (
    "data:text/html,<title>cli-test</title>"
    "<button onclick=\"this.textContent='clicked'\">Press me</button>"
    '<input aria-label="Name">'
    '<select aria-label="Pet"><option>cat</option><option>dog</option></select>'
)


def _env(tmp_path: Path) -> dict[str, str]:
    return {"WEBSKRAP_BROWSER_DIR": str(tmp_path)}


def test_browser_commands_are_registered() -> None:
    result = runner.invoke(cli.app, ["browser", "--help"])

    assert result.exit_code == 0, result.output
    for command in (
        "open",
        "close",
        "list",
        "goto",
        "wait",
        "back",
        "forward",
        "reload",
        "snapshot",
        "click",
        "dblclick",
        "hover",
        "fill",
        "type",
        "select",
        "check",
        "uncheck",
        "press",
        "screenshot",
        "eval",
    ):
        assert command in result.output


def test_goto_passes_solve_cloudflare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    async def run_page_action(_session: str, action: Any, **_: Any) -> Any:
        return await action(object())

    async def goto(_page: Any, url: str, _wait_until: str, **options: Any) -> dict[str, Any]:
        calls.append(options)
        return {"status": 200, "url": url, "title": "t", "blocked": None}

    monkeypatch.setattr(browser_session, "run_page_action", run_page_action)
    monkeypatch.setattr(actions, "goto", goto)
    result = runner.invoke(
        cli.app,
        [
            "browser",
            "goto",
            "https://example.test",
            "--solve-cloudflare",
            "--solve-datadome",
            "--solve-perimeterx",
            "--solve-recaptcha",
            "--format",
            "json",
        ],
        env=_env(tmp_path),
    )
    assert result.exit_code == 0, result.output
    assert calls == [
        {
            "decline_cookies": False,
            "solve_cloudflare": True,
            "solve_datadome": True,
            "solve_perimeterx": True,
            "solve_recaptcha": True,
        }
    ]


def test_element_command_passes_the_solve_flags_to_guarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, bool]] = []

    async def run_page_action(_session: str, action: Any, **_: Any) -> Any:
        return await action(object())

    async def guarded(_page: Any, _act: Any, solving: dict[str, bool]) -> None:
        calls.append(solving)

    async def page_state(_page: Any) -> dict[str, Any]:
        return {"url": "u", "title": "t"}

    monkeypatch.setattr(browser_session, "run_page_action", run_page_action)
    monkeypatch.setattr(browser_cli, "guarded", guarded)
    monkeypatch.setattr(actions, "page_state", page_state)
    result = runner.invoke(
        cli.app,
        ["browser", "click", "e1", "--solve-recaptcha", "--format", "json"],
        env=_env(tmp_path),
    )
    assert result.exit_code == 0, result.output
    assert calls == [
        {
            "solve_cloudflare": False,
            "solve_datadome": False,
            "solve_perimeterx": False,
            "solve_recaptcha": True,
        }
    ]


@pytest.mark.parametrize("output", ["json", "human"])
def test_solve_captcha_reports_the_checkbox_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str
) -> None:
    async def run_page_action(_session: str, action: Any, **_: Any) -> Any:
        return await action(object())

    async def solve_captcha(_page: Any) -> dict[str, Any]:
        return {"url": "u", "title": "t", "captcha": {"provider": "reCAPTCHA", "state": "checked"}}

    monkeypatch.setattr(browser_session, "run_page_action", run_page_action)
    monkeypatch.setattr(actions, "solve_captcha", solve_captcha)
    result = runner.invoke(
        cli.app, ["browser", "solve-captcha", "--format", output], env=_env(tmp_path)
    )
    assert result.exit_code == 0, result.output
    if output == "json":
        assert json.loads(result.output)["captcha"] == {"provider": "reCAPTCHA", "state": "checked"}
    else:
        assert "CAPTCHA: reCAPTCHA checked" in result.output


@pytest.mark.parametrize("session", [".", "..", "../evil"])
def test_invalid_session_name_is_rejected(tmp_path: Path, session: str) -> None:
    result = runner.invoke(
        cli.app,
        ["browser", "goto", "https://example.test", "-s", session],
        env=_env(tmp_path),
    )

    assert result.exit_code == EXIT_CODES[ErrorCode.USAGE]
    assert "invalid session name" in result.output


@pytest.mark.parametrize("session", [".", ".."])
def test_close_delete_data_rejects_traversal(tmp_path: Path, session: str) -> None:
    browser_root = tmp_path / "browser"
    browser_root.mkdir()
    marker = tmp_path / "keep.txt"
    marker.write_text("keep", encoding="utf-8")

    result = runner.invoke(
        cli.app,
        ["browser", "close", "--delete-data", "-s", session],
        env={"WEBSKRAP_BROWSER_DIR": str(browser_root)},
    )

    assert result.exit_code == EXIT_CODES[ErrorCode.USAGE]
    assert "invalid session name" in result.output
    assert marker.read_text(encoding="utf-8") == "keep"


def test_action_without_open_session_fails(tmp_path: Path) -> None:
    result = runner.invoke(cli.app, ["browser", "goto", "https://example.test"], env=_env(tmp_path))

    assert result.exit_code == EXIT_CODES[ErrorCode.NO_SESSION]
    assert "not open" in result.output


def test_corrupt_state_is_treated_as_missing(tmp_path: Path) -> None:
    session_dir = tmp_path / "default"
    session_dir.mkdir()
    (session_dir / "state.json").write_text("not json", encoding="utf-8")

    result = runner.invoke(cli.app, ["browser", "snapshot"], env=_env(tmp_path))

    assert result.exit_code == EXIT_CODES[ErrorCode.NO_SESSION]
    assert "not open" in result.output


def test_session_running_rejects_recycled_and_dead_pids(tmp_path: Path) -> None:
    session_dir = tmp_path / "default"
    # Alive PID whose command line does not reference this session's user-data
    # directory: must not count as (or ever be killed as) the session browser.
    assert not browser_session.session_running(session_dir, {"pid": os.getpid(), "port": 1})
    assert not browser_session.session_running(session_dir, {"pid": 2**22 - 1, "port": 1})
    assert not browser_session.session_running(session_dir, None)


def test_goto_rejects_invalid_wait_until(tmp_path: Path) -> None:
    result = runner.invoke(
        cli.app,
        ["browser", "goto", "https://example.test", "--wait-until", "sometime"],
        env=_env(tmp_path),
    )

    assert result.exit_code == 2
    assert "beoneof:commit,domcontentloaded,load,networkidle" in "".join(
        unstyle(result.output).replace("│", "").split()
    )


def test_wait_rejects_invalid_element_state(tmp_path: Path) -> None:
    result = runner.invoke(
        cli.app,
        ["browser", "wait", "--selector", "#status", "--state", "ready"],
        env=_env(tmp_path),
    )

    assert result.exit_code == 2
    assert "beoneof:attached,detached,visible,hidden" in "".join(
        unstyle(result.output).replace("│", "").split()
    )


def test_close_all_and_list_ignore_non_session_directories(tmp_path: Path) -> None:
    (tmp_path / "not a session").mkdir()
    (tmp_path / "backup").mkdir()

    listed = runner.invoke(cli.app, ["browser", "list", "--format", "json"], env=_env(tmp_path))
    assert listed.exit_code == 0, listed.output
    assert json.loads(listed.output) == {"sessions": []}

    result = runner.invoke(
        cli.app,
        ["browser", "close", "--all", "--delete-data", "--format", "json"],
        env=_env(tmp_path),
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"closed": []}
    assert (tmp_path / "not a session").is_dir()
    assert (tmp_path / "backup").is_dir()


def test_close_deletes_profiles_unless_kept(tmp_path: Path) -> None:
    for name in ("temp", "kept"):
        (tmp_path / name / "user-data").mkdir(parents=True)
    (tmp_path / "kept" / browser_session.KEEP_DATA_MARKER).touch()

    listed = runner.invoke(cli.app, ["browser", "list", "--format", "json"], env=_env(tmp_path))
    assert [entry["keep_data"] for entry in json.loads(listed.output)["sessions"]] == [True, False]

    kept = runner.invoke(cli.app, ["browser", "close", "--all", "--keep-data"], env=_env(tmp_path))
    assert kept.exit_code == 0, kept.output
    assert (tmp_path / "temp").is_dir()

    result = runner.invoke(
        cli.app, ["browser", "close", "--all", "--format", "json"], env=_env(tmp_path)
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "closed": [
            {"session": "kept", "deleted_data": False},
            {"session": "temp", "deleted_data": True},
        ]
    }
    assert not (tmp_path / "temp").exists()
    assert (tmp_path / "kept" / "user-data").is_dir()


def test_close_unknown_session_fails(tmp_path: Path) -> None:
    result = runner.invoke(cli.app, ["browser", "close", "-s", "ghost"], env=_env(tmp_path))

    assert result.exit_code == EXIT_CODES[ErrorCode.NO_SESSION]
    assert "not open" in result.output


def test_list_with_no_sessions(tmp_path: Path) -> None:
    result = runner.invoke(cli.app, ["browser", "list", "--format", "json"], env=_env(tmp_path))

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"sessions": []}


def test_list_human_output_renders_a_table(tmp_path: Path) -> None:
    result = runner.invoke(cli.app, ["browser", "list"], env=_env(tmp_path))

    assert result.exit_code == 0, result.output
    assert "WebSkrap Browser Sessions" in result.output


def test_close_human_output_names_each_session(tmp_path: Path) -> None:
    session_dir = tmp_path / "default"
    session_dir.mkdir()
    (session_dir / "user-data").mkdir()

    result = runner.invoke(cli.app, ["browser", "close", "--all"], env=_env(tmp_path))

    assert result.exit_code == 0, result.output
    assert "closed" in result.output
    assert "default" in result.output


def test_close_all_attempts_every_session_and_reports_each_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    closed: list[str] = []

    def fake_close(name: str, *, delete_data: bool | None = None) -> dict[str, Any]:
        if name == "first":
            raise WebSkrapError("display stuck", code=ErrorCode.BROWSER_LAUNCH)
        closed.append(name)
        return {"session": name, "deleted_data": False}

    monkeypatch.setattr(browser_session, "list_session_names", lambda: ["first", "second"])
    monkeypatch.setattr(browser_session, "close_session", fake_close)

    result = runner.invoke(
        cli.app, ["browser", "close", "--all", "--format", "json"], env=_env(tmp_path)
    )

    assert closed == ["second"]
    assert result.exit_code == EXIT_CODES[ErrorCode.BROWSER_LAUNCH], result.output
    payload = json.loads(result.output)
    assert (
        payload["error"] == "could not close 1 of 2 sessions: first: display stuck (closed: second)"
    )


@pytest.mark.parametrize(
    ("command", "message"),
    [
        pytest.param(["browser", "click", "e1", "extra"], "no value argument", id="click-extra"),
        pytest.param(["browser", "fill", "e1"], "exactly one value", id="fill-missing"),
        pytest.param(["browser", "select", "e1"], "at least one value", id="select-missing"),
    ],
)
def test_element_commands_validate_arity_before_connecting(
    tmp_path: Path, command: list[str], message: str
) -> None:
    result = runner.invoke(cli.app, command, env=_env(tmp_path))

    assert result.exit_code == EXIT_CODES[ErrorCode.USAGE]
    assert message in result.output


@pytest.mark.browser
def test_browser_session_lifecycle(persistent_session_env: Path) -> None:
    tmp_path = persistent_session_env
    env = _env(tmp_path)
    opened = runner.invoke(cli.app, ["browser", "open", "--format", "json"], env=env)
    assert opened.exit_code == 0, opened.output
    assert json.loads(opened.output)["reused"] is False

    try:
        reopened = runner.invoke(cli.app, ["browser", "open", "--format", "json"], env=env)
        assert reopened.exit_code == 0, reopened.output
        assert json.loads(reopened.output)["reused"] is True

        goto = runner.invoke(
            cli.app, ["browser", "goto", INTERACTIVE_PAGE, "--format", "json"], env=env
        )
        assert goto.exit_code == 0, goto.output
        assert json.loads(goto.output)["title"] == "cli-test"

        snapshot = runner.invoke(cli.app, ["browser", "snapshot", "--format", "json"], env=env)
        assert snapshot.exit_code == 0, snapshot.output
        tree = json.loads(snapshot.output)["snapshot"]
        assert "[ref=" in tree
        ref = tree.split('button "Press me" [ref=')[1].split("]")[0]

        clicked = runner.invoke(cli.app, ["browser", "click", ref], env=env)
        assert clicked.exit_code == 0, clicked.output

        evaluated = runner.invoke(
            cli.app,
            ["browser", "eval", "document.querySelector('button').textContent", "--format", "json"],
            env=env,
        )
        assert evaluated.exit_code == 0, evaluated.output
        assert json.loads(evaluated.output)["result"] == "clicked"

        filled = runner.invoke(cli.app, ["browser", "fill", "input", "Gaya"], env=env)
        assert filled.exit_code == 0, filled.output
        value = runner.invoke(
            cli.app,
            ["browser", "eval", "document.querySelector('input').value", "--format", "json"],
            env=env,
        )
        assert json.loads(value.output)["result"] == "Gaya"

        selected = runner.invoke(cli.app, ["browser", "select", "select", "dog"], env=env)
        assert selected.exit_code == 0, selected.output
        pet = runner.invoke(
            cli.app,
            ["browser", "eval", "document.querySelector('select').value", "--format", "json"],
            env=env,
        )
        assert json.loads(pet.output)["result"] == "dog"

        # Regression: bfcache restores re-fire no load events; the browser is
        # launched with bfcache disabled so history navigation cannot hang.
        second = runner.invoke(
            cli.app,
            ["browser", "goto", "data:text/html,<title>second</title>", "--format", "json"],
            env=env,
        )
        assert second.exit_code == 0, second.output
        back = runner.invoke(cli.app, ["browser", "back", "--format", "json"], env=env)
        assert back.exit_code == 0, back.output
        assert json.loads(back.output)["title"] == "cli-test"
        forward = runner.invoke(cli.app, ["browser", "forward", "--format", "json"], env=env)
        assert forward.exit_code == 0, forward.output
        assert json.loads(forward.output)["title"] == "second"

        shot_path = tmp_path / "shot.png"
        shot = runner.invoke(cli.app, ["browser", "screenshot", str(shot_path)], env=env)
        assert shot.exit_code == 0, shot.output
        assert shot_path.stat().st_size > 0

        listed = runner.invoke(cli.app, ["browser", "list", "--format", "json"], env=env)
        sessions = json.loads(listed.output)["sessions"]
        assert sessions == [
            {
                "session": "default",
                "running": True,
                "keep_data": False,
                "pid": sessions[0]["pid"],
                "port": sessions[0]["port"],
                "chromium_sandbox": sessions[0]["chromium_sandbox"],
                "proxy_server": None,
                "proxy_auth": False,
            }
        ]
    finally:
        closed = runner.invoke(cli.app, ["browser", "close", "--format", "json"], env=env)

    assert closed.exit_code == 0, closed.output

    after = runner.invoke(cli.app, ["browser", "snapshot"], env=env)
    assert after.exit_code == EXIT_CODES[ErrorCode.NO_SESSION]
    assert "not open" in after.output


# A page whose content arrives after load, so a wait is the only correct way
# to reach it: polling once is too early and a fixed sleep is a guess.
DEFERRED_PAGE = (
    "data:text/html,<title>deferred</title>"
    "<p id=status>Loading</p>"
    "<script>setTimeout(() => {"
    "document.getElementById('status').textContent = 'Ready';"
    "}, 400)</script>"
)


def test_wait_requires_exactly_one_condition(tmp_path: Path) -> None:
    result = runner.invoke(cli.app, ["browser", "wait"], env=_env(tmp_path))

    assert result.exit_code == EXIT_CODES[ErrorCode.USAGE]
    assert "exactly one of" in result.output


def test_wait_rejects_a_load_state_that_cannot_be_awaited(tmp_path: Path) -> None:
    result = runner.invoke(
        cli.app, ["browser", "wait", "--load-state", "commit"], env=_env(tmp_path)
    )

    assert result.exit_code == 2
    assert "beoneof:domcontentloaded,load,networkidle" in "".join(
        unstyle(result.output).replace("│", "").split()
    )


@pytest.mark.browser
def test_wait_for_deferred_text(persistent_session_env: Path) -> None:
    env = _env(persistent_session_env)
    assert runner.invoke(cli.app, ["browser", "open", DEFERRED_PAGE], env=env).exit_code == 0
    try:
        waited = runner.invoke(
            cli.app,
            ["browser", "wait", "--text", "Ready", "--format", "json"],
            env=env,
        )
        assert waited.exit_code == 0, waited.output
        assert json.loads(waited.output)["matched"] == "text"

        gone = runner.invoke(
            cli.app,
            ["browser", "wait", "--text-gone", "Loading", "--format", "json"],
            env=env,
        )
        assert gone.exit_code == 0, gone.output
        assert json.loads(gone.output)["matched"] == "text_gone"

        by_selector = runner.invoke(
            cli.app,
            ["browser", "wait", "--selector", "#status", "--format", "json"],
            env=env,
        )
        assert by_selector.exit_code == 0, by_selector.output
        assert json.loads(by_selector.output)["matched"] == "selector"

        loaded = runner.invoke(
            cli.app,
            ["browser", "wait", "--load-state", "networkidle", "--format", "json"],
            env=env,
        )
        assert loaded.exit_code == 0, loaded.output
        assert json.loads(loaded.output)["matched"] == "load_state"
    finally:
        runner.invoke(cli.app, ["browser", "close"], env=env)


@pytest.mark.browser
def test_wait_fails_when_the_condition_never_holds(persistent_session_env: Path) -> None:
    env = _env(persistent_session_env)
    assert runner.invoke(cli.app, ["browser", "open", DEFERRED_PAGE], env=env).exit_code == 0
    try:
        result = runner.invoke(
            cli.app,
            ["browser", "wait", "--text", "Never arrives", "--timeout-ms", "500"],
            env=env,
        )

        assert result.exit_code == EXIT_CODES[ErrorCode.TIMEOUT], result.output
        assert "timed out after 500ms" in result.output
    finally:
        runner.invoke(cli.app, ["browser", "close"], env=env)


@pytest.mark.browser
def test_snapshot_and_eval_are_bounded(persistent_session_env: Path) -> None:
    env = _env(persistent_session_env)
    assert runner.invoke(cli.app, ["browser", "open", INTERACTIVE_PAGE], env=env).exit_code == 0
    try:
        clipped = runner.invoke(
            cli.app,
            ["browser", "snapshot", "--max-chars", "12", "--format", "json"],
            env=env,
        )
        assert clipped.exit_code == 0, clipped.output
        head = json.loads(clipped.output)
        assert len(head["snapshot"]) == 12
        assert head["snapshot_truncated"] is True

        rest = runner.invoke(
            cli.app,
            [
                "browser",
                "snapshot",
                "--offset",
                str(head["next_snapshot_offset"]),
                "--format",
                "json",
            ],
            env=env,
        )
        assert rest.exit_code == 0, rest.output
        assert json.loads(rest.output)["next_snapshot_offset"] is None

        bounded = runner.invoke(
            cli.app,
            ["browser", "eval", "'x'.repeat(500)", "--max-chars", "20", "--format", "json"],
            env=env,
        )
        assert bounded.exit_code == 0, bounded.output
        payload = json.loads(bounded.output)
        assert payload["result"] is None
        assert payload["result_truncated"] is True
        assert payload["result_length"] == 502
    finally:
        runner.invoke(cli.app, ["browser", "close"], env=env)


def test_browser_json_failure_is_a_parseable_envelope(tmp_path: Path) -> None:
    result = runner.invoke(
        cli.app,
        ["browser", "snapshot", "--format", "json"],
        env=_env(tmp_path),
    )

    assert result.exit_code == EXIT_CODES[ErrorCode.NO_SESSION]
    payload = json.loads(result.output)
    assert payload == {
        "ok": False,
        "error": "session 'default' is not open. Run: webskrap browser open",
        "code": "no_session",
        "hint": RECOVERY_HINTS[ErrorCode.NO_SESSION],
    }


def test_browser_json_failure_before_connecting_is_also_an_envelope(tmp_path: Path) -> None:
    # Argument validation happens before the browser is touched; it must use
    # the same envelope as a failure that reached the page.
    result = runner.invoke(
        cli.app,
        ["browser", "fill", "e1", "--format", "json"],
        env=_env(tmp_path),
    )

    assert result.exit_code == EXIT_CODES[ErrorCode.USAGE]
    assert json.loads(result.output)["code"] == "usage"


def _capture_open(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def fake_open(name: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {
            "session": name,
            "pid": 1,
            "port": 2,
            "reused": False,
            "chromium_sandbox": True,
            "proxy_server": kwargs.get("proxy_server"),
            "proxy_auth": kwargs.get("proxy_password") is not None,
            "webrtc_ip_handling_policy": kwargs.get("webrtc_ip_handling_policy")
            or ("disable_non_proxied_udp" if kwargs.get("proxy_server") else None),
        }

    monkeypatch.setattr(browser_session, "open_session", fake_open)
    return calls


def test_open_passes_the_proxy_and_webrtc_policy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _capture_open(monkeypatch)

    result = runner.invoke(
        cli.app,
        [
            "browser",
            "open",
            "--proxy",
            "socks5://proxy.test:1080",
            "--webrtc-ip-handling-policy",
            "default_public_interface_only",
            "--format",
            "json",
        ],
        env=_env(tmp_path),
    )

    assert result.exit_code == 0, result.output
    assert calls[0]["proxy_server"] == "socks5://proxy.test:1080"
    assert calls[0]["webrtc_ip_handling_policy"] == "default_public_interface_only"
    assert json.loads(result.output)["proxy_server"] == "socks5://proxy.test:1080"


def test_open_passes_the_stealth_launch_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _capture_open(monkeypatch)

    result = runner.invoke(
        cli.app,
        [
            "browser",
            "open",
            "--virtual-display",
            "--gpu",
            "mesa",
            "--profile-mode",
            "locale",
            "--profile",
            "desktop-edge",
            "--format",
            "json",
        ],
        env=_env(tmp_path),
    )

    assert result.exit_code == 0, result.output
    assert calls[0]["virtual_display"] is True
    assert calls[0]["gpu"] == "mesa"
    assert calls[0]["profile_mode"] == "locale"
    assert calls[0]["profile"] == "desktop-edge"


def test_open_refuses_full_profile_mode(tmp_path: Path) -> None:
    result = runner.invoke(
        cli.app, ["browser", "open", "--profile-mode", "full"], env=_env(tmp_path)
    )

    assert result.exit_code == 2
    assert "native, locale" in result.output


def test_open_reads_proxy_credentials_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _capture_open(monkeypatch)
    env = {
        **_env(tmp_path),
        "WEBSKRAP_PROXY_USERNAME": "user",
        "WEBSKRAP_PROXY_PASSWORD": "secret",
    }

    proxied = runner.invoke(
        cli.app, ["browser", "open", "--proxy", "http://proxy.test:8080"], env=env
    )
    direct = runner.invoke(cli.app, ["browser", "open"], env=env)

    assert proxied.exit_code == 0, proxied.output
    assert (calls[0]["proxy_username"], calls[0]["proxy_password"]) == ("user", "secret")
    assert "Proxy: http://proxy.test:8080 (authenticated)" in proxied.output
    assert "secret" not in proxied.output
    # Without --proxy the variables are ignored, not refused.
    assert direct.exit_code == 0, direct.output
    assert calls[1]["proxy_username"] is None and calls[1]["proxy_password"] is None


def test_open_names_the_proxy_in_human_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _capture_open(monkeypatch)

    result = runner.invoke(
        cli.app, ["browser", "open", "--proxy", "http://proxy.test:8080"], env=_env(tmp_path)
    )

    assert result.exit_code == 0, result.output
    assert "Proxy: http://proxy.test:8080" in result.output


@pytest.mark.parametrize("colored", [False, True])
def test_open_rejects_an_unknown_webrtc_policy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, colored: bool
) -> None:
    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", True)
    monkeypatch.setattr(rich_utils, "COLOR_SYSTEM", "standard" if colored else None)
    calls = _capture_open(monkeypatch)

    result = runner.invoke(
        cli.app,
        ["browser", "open", "--webrtc-ip-handling-policy", "leaky"],
        env=_env(tmp_path),
    )

    assert result.exit_code == 2
    assert ("\x1b[" in result.output) is colored
    plain = "".join(unstyle(result.output).replace("│", "").split())
    assert "Invalidvaluefor--webrtc-ip-handling-policy" in plain
    assert "beoneof:default,default_public_and_private_interfaces," in plain
    assert "default_public_interface_only,disable_non_proxied_udp" in plain
    assert calls == []


def test_open_reports_a_credentialed_proxy_as_usage(tmp_path: Path) -> None:
    result = runner.invoke(
        cli.app,
        ["browser", "open", "--proxy", "http://user:pw@proxy.test:8080", "--format", "json"],
        env=_env(tmp_path),
    )

    assert result.exit_code == EXIT_CODES[ErrorCode.USAGE]
    assert "must not embed" in result.output
    assert "pw@" not in result.output


@pytest.mark.skipif(sys.platform == "win32", reason="Windows matches PIDs by start time")
def test_session_running_matches_the_session_command_line(tmp_path: Path) -> None:
    # Linux reads /proc and macOS asks ps; both must find the user-data path.
    session_dir = tmp_path / "default"
    child = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            f"--user-data-dir={session_dir / 'user-data'}",
        ]
    )
    state = {"pid": child.pid, "port": 1}
    try:
        # The child can be read before its own arguments are visible, so wait.
        deadline = time.monotonic() + 5
        while not browser_session.session_running(session_dir, state):
            assert time.monotonic() < deadline, "child command line never matched"
            time.sleep(0.05)
    finally:
        child.kill()
        child.wait()
    assert not browser_session.session_running(session_dir, state)


def test_ps_command_reports_missing_pid() -> None:
    if not Path("/bin/ps").exists():
        pytest.skip("needs /bin/ps")
    assert browser_session._ps_command(2**22 - 1) is None
    command = browser_session._ps_command(os.getpid())
    assert command is not None
    assert b"python" in command.lower()


def test_tab_commands_map_to_tab_actions(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_tabs(name: str, action: str, **kwargs: Any) -> dict[str, Any]:
        calls.append((action, kwargs))
        tabs = [
            {"index": 0, "url": "https://a.test/", "title": "A", "current": False},
            {"index": 1, "url": "about:blank", "title": "", "current": True},
        ]
        return {"tabs": tabs}

    monkeypatch.setattr(browser_session, "tabs", fake_tabs)

    listed = runner.invoke(cli.app, ["browser", "tab-list"], env=_env(tmp_path))
    for argv in (["tab-new", "https://b.test/"], ["tab-select", "1"], ["tab-close"]):
        result = runner.invoke(cli.app, ["browser", *argv, "--format", "json"], env=_env(tmp_path))
        assert result.exit_code == 0, result.output

    assert listed.exit_code == 0, listed.output
    assert "  0  A  https://a.test/" in listed.output
    assert "* 1  (no title)  about:blank" in listed.output
    assert calls == [
        ("list", {"index": None, "url": None}),
        ("new", {"index": None, "url": "https://b.test/"}),
        ("select", {"index": 1, "url": None}),
        ("close", {"index": None, "url": None}),
    ]

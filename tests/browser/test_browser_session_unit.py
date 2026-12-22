from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import anyio
import pytest

from webskrap import display
from webskrap.browser import actions, browser_session
from webskrap.browser import process as browser_process
from webskrap.config.models import GpuBackend, SessionConfig
from webskrap.errors import ErrorCode, WebSkrapError

posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")


class _FakeProcess:
    """Stand-in for a launched browser that never reports a DevTools port."""

    pid = 4_242_424

    def __init__(self, exited: bool) -> None:
        self._exited = exited

    def poll(self) -> int | None:
        return 1 if self._exited else None


def _capture_launch(
    monkeypatch: pytest.MonkeyPatch,
    *,
    exited: bool = True,
    log_output: str = "",
) -> list[list[str]]:
    """Record the argv of each launch attempt instead of starting a browser.

    ``log_output`` is written where the real browser writes its own startup
    log, which ``launch_browser`` opens (and truncates) before spawning.
    """
    commands: list[list[str]] = []

    def fake_popen(command: list[str], **kwargs: Any) -> _FakeProcess:
        commands.append(command)
        if log_output:
            kwargs["stdout"].write(log_output.encode())
            kwargs["stdout"].flush()
        return _FakeProcess(exited)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(browser_session, "kill_browser", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(browser_session, "LAUNCH_TIMEOUT_S", 0.05)
    return commands


def _launch(tmp_path: Path, **kwargs: Any) -> None:
    with pytest.raises(WebSkrapError):
        browser_session.launch_browser(tmp_path, executable="/bin/chromium", **kwargs)


def test_launch_uses_mock_keychain_on_macos_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands = _capture_launch(monkeypatch)

    monkeypatch.setattr(sys, "platform", "darwin")
    _launch(tmp_path, headless=True)
    monkeypatch.setattr(sys, "platform", "linux")
    _launch(tmp_path, headless=True)

    assert "--use-mock-keychain" in commands[0]
    assert "--use-mock-keychain" not in commands[1]


def test_launch_sandboxes_by_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    commands = _capture_launch(monkeypatch)

    _launch(tmp_path, headless=True)

    assert "--no-sandbox" not in commands[0]


def test_launch_opt_out_passes_no_sandbox(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    commands = _capture_launch(monkeypatch)

    _launch(tmp_path, headless=True, chromium_sandbox=False)

    assert "--no-sandbox" in commands[0]


def test_launch_failure_does_not_retry_without_the_sandbox(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands = _capture_launch(monkeypatch)

    _launch(tmp_path, headless=True)

    assert len(commands) == 1


def test_launch_failure_suggests_the_sandbox_switch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _capture_launch(
        monkeypatch,
        log_output="Failed to move to new namespace: ... clone_newuser\n",
    )

    with pytest.raises(WebSkrapError, match="--no-sandbox"):
        browser_session.launch_browser(tmp_path, executable="/bin/chromium", headless=True)


def test_launch_failure_without_sandbox_evidence_stays_quiet(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _capture_launch(monkeypatch, log_output="Segmentation fault\n")

    with pytest.raises(WebSkrapError) as excinfo:
        browser_session.launch_browser(tmp_path, executable="/bin/chromium", headless=True)

    assert "sandbox" not in str(excinfo.value)


def test_launch_timeout_reports_the_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _capture_launch(monkeypatch, exited=False)

    with pytest.raises(WebSkrapError, match="did not report a DevTools port"):
        browser_session.launch_browser(tmp_path, executable="/bin/chromium", headless=True)


def _launch_with_port(monkeypatch: pytest.MonkeyPatch, page_checks: list[bool]) -> list[int]:
    """Start a fake browser that reports port 9222; ``page_checks`` answers each poll."""
    _capture_launch(monkeypatch, exited=False)
    port_file_name = browser_session.DEVTOOLS_PORT_FILE
    real_popen = subprocess.Popen

    def fake_popen(command: list[str], **kwargs: Any) -> Any:
        user_data = next(a for a in command if a.startswith("--user-data-dir="))
        (Path(user_data.split("=", 1)[1]) / port_file_name).write_text("9222\n")
        return real_popen(command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    polled: list[int] = []

    def has_page(port: int) -> bool:
        polled.append(port)
        return page_checks.pop(0) if page_checks else False

    monkeypatch.setattr(browser_session, "_has_page_target", has_page)
    return polled


def test_launch_waits_for_the_startup_page(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    polled = _launch_with_port(monkeypatch, [False, True])
    monkeypatch.setattr(browser_session, "LAUNCH_TIMEOUT_S", 5.0)

    _pid, port = browser_session.launch_browser(tmp_path, executable="/bin/chromium", headless=True)

    assert port == 9222
    assert polled == [9222, 9222]


def test_launch_fails_without_a_startup_page(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _launch_with_port(monkeypatch, [])

    with pytest.raises(WebSkrapError, match="startup page"):
        browser_session.launch_browser(tmp_path, executable="/bin/chromium", headless=True)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param("0", False, id="zero"),
        pytest.param("false", False, id="false"),
        pytest.param("No", False, id="no-mixed-case"),
        pytest.param(" off ", False, id="off-padded"),
        pytest.param("1", True, id="one"),
        pytest.param("true", True, id="true"),
        pytest.param("", True, id="empty-is-not-an-opt-out"),
        # Anything unrecognized keeps the sandbox: a typo must not silently
        # disable renderer isolation.
        pytest.param("maybe", True, id="unrecognized"),
        pytest.param("disabled", True, id="near-miss-word"),
        pytest.param("0 ", False, id="zero-trailing-space"),
    ],
)
def test_sandbox_env_opt_out(monkeypatch: pytest.MonkeyPatch, value: str, expected: bool) -> None:
    monkeypatch.setenv(browser_session.SANDBOX_ENV, value)

    assert browser_session.sandbox_enabled() is expected


def test_sandbox_defaults_on_without_the_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(browser_session.SANDBOX_ENV, raising=False)

    assert browser_session.sandbox_enabled() is True


@pytest.mark.parametrize("explicit", [True, False])
def test_explicit_argument_beats_the_env(monkeypatch: pytest.MonkeyPatch, explicit: bool) -> None:
    monkeypatch.setenv(browser_session.SANDBOX_ENV, "0" if explicit else "1")

    assert browser_session.sandbox_enabled(explicit) is explicit


@posix_only
def test_session_directories_are_owner_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "browser"
    monkeypatch.setenv("WEBSKRAP_BROWSER_DIR", str(root))

    directory = browser_session.create_session_dir("default")

    assert directory == root / "default"
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


@posix_only
def test_profile_directory_is_owner_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _capture_launch(monkeypatch)

    _launch(tmp_path, headless=True)

    assert stat.S_IMODE((tmp_path / "user-data").stat().st_mode) == 0o700


@posix_only
def test_existing_sessions_root_keeps_its_permissions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "browser"
    root.mkdir(mode=0o755)
    monkeypatch.setenv("WEBSKRAP_BROWSER_DIR", str(root))

    directory = browser_session.create_session_dir("default")

    assert stat.S_IMODE(root.stat().st_mode) == 0o755
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


@posix_only
def test_existing_session_dir_is_tightened(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "browser"
    (root / "default").mkdir(parents=True, mode=0o755)
    monkeypatch.setenv("WEBSKRAP_BROWSER_DIR", str(root))

    directory = browser_session.create_session_dir("default")

    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_list_sessions_reports_sandbox_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("WEBSKRAP_BROWSER_DIR", str(tmp_path))
    directory = tmp_path / "default"
    directory.mkdir()
    browser_session.write_state(directory, {"pid": 2**22 - 1, "port": 1, "chromium_sandbox": True})

    # The PID is dead, so the session reports as stopped and its launch
    # details, sandbox included, are unknown rather than stale.
    assert browser_session.list_sessions() == [
        {
            "session": "default",
            "running": False,
            "keep_data": False,
            "pid": None,
            "port": None,
            "chromium_sandbox": None,
            "proxy_server": None,
            "proxy_auth": None,
        }
    ]


def test_list_sessions_reports_the_running_proxy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("WEBSKRAP_BROWSER_DIR", str(tmp_path))
    directory = tmp_path / "proxied"
    directory.mkdir()
    browser_session.write_state(
        directory,
        {"pid": 7, "port": 1, "chromium_sandbox": True, "proxy_server": "http://proxy.test:8080"},
    )
    monkeypatch.setattr(browser_session, "session_running", lambda _d, state: state is not None)

    [entry] = browser_session.list_sessions()

    assert entry["proxy_server"] == "http://proxy.test:8080"


@pytest.mark.parametrize("name", [".", "..", "../evil"])
def test_create_session_dir_rejects_traversal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    monkeypatch.setenv("WEBSKRAP_BROWSER_DIR", str(tmp_path / "browser"))

    with pytest.raises(WebSkrapError, match="invalid session name"):
        browser_session.create_session_dir(name)

    assert not (tmp_path / "browser").exists()
    assert not (tmp_path / "evil").exists()


def test_session_dir_rejects_symlink_without_touching_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "browser"
    target = tmp_path / "target"
    root.mkdir()
    target.mkdir()
    marker = target / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    (root / "default").symlink_to(target, target_is_directory=True)
    monkeypatch.setenv("WEBSKRAP_BROWSER_DIR", str(root))

    with pytest.raises(WebSkrapError, match="session directory must not be a symlink"):
        browser_session.create_session_dir("default")
    with pytest.raises(WebSkrapError, match="session directory must not be a symlink"):
        browser_session.close_session("default", delete_data=True)

    assert marker.read_text(encoding="utf-8") == "keep"


def test_session_operation_lock_serializes_same_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("WEBSKRAP_BROWSER_DIR", str(tmp_path / "browser"))
    first = browser_session._SessionOperationLock.acquire("default")
    waiting = threading.Event()
    acquired = threading.Event()

    def acquire_second() -> None:
        waiting.set()
        second = browser_session._SessionOperationLock.acquire("default")
        acquired.set()
        second.release()

    thread = threading.Thread(target=acquire_second)
    thread.start()
    assert waiting.wait(timeout=1)
    assert not acquired.wait(timeout=0.05)

    first.release()
    assert acquired.wait(timeout=1)
    thread.join(timeout=1)
    assert not thread.is_alive()


def test_concurrent_open_reuses_single_launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("WEBSKRAP_BROWSER_DIR", str(tmp_path / "browser"))
    launches: list[Path] = []

    async def exercise() -> tuple[dict[str, Any], dict[str, Any]]:
        executable_requested = asyncio.Event()
        continue_launch = asyncio.Event()

        async def fake_executable() -> str:
            executable_requested.set()
            await continue_launch.wait()
            return "/bin/chromium"

        def fake_launch(directory: Path, **_kwargs: Any) -> tuple[int, int]:
            launches.append(directory)
            return (1234, 5678)

        monkeypatch.setattr(browser_session, "chromium_executable", fake_executable)
        monkeypatch.setattr(browser_session, "launch_browser", fake_launch)
        monkeypatch.setattr(
            browser_session,
            "session_running",
            lambda _directory, state: state is not None,
        )

        first = asyncio.create_task(browser_session.open_session("default"))
        await executable_requested.wait()
        second = asyncio.create_task(browser_session.open_session("default"))
        await asyncio.sleep(0)
        continue_launch.set()
        return await first, await second

    first, second = asyncio.run(exercise())

    assert launches == [tmp_path / "browser" / "default"]
    assert first["reused"] is False
    assert second["reused"] is True


def test_cancelled_lock_wait_releases_after_acquiring(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("WEBSKRAP_BROWSER_DIR", str(tmp_path / "browser"))
    first = browser_session._SessionOperationLock.acquire("default")
    original_acquire = browser_session._SessionOperationLock.acquire
    waiting = threading.Event()

    def observed_acquire(name: str) -> browser_session._SessionOperationLock:
        waiting.set()
        return original_acquire(name)

    monkeypatch.setattr(browser_session._SessionOperationLock, "acquire", observed_acquire)

    async def exercise() -> None:
        task = asyncio.create_task(browser_session._acquire_session_operation_lock("default"))
        assert await asyncio.to_thread(waiting.wait, 1)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        first.release()
        with pytest.raises(asyncio.CancelledError):
            await task

        reacquired = await asyncio.to_thread(original_acquire, "default")
        reacquired.release()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({}, id="none"),
        pytest.param({"text": "a", "selector": "b"}, id="two"),
        pytest.param({"text": "a", "text_gone": "b", "load_state": "load"}, id="three"),
    ],
)
def test_wait_condition_requires_exactly_one(kwargs: dict[str, str]) -> None:
    with pytest.raises(WebSkrapError, match="exactly one of") as caught:
        actions.wait_condition(
            kwargs.get("text"),
            kwargs.get("text_gone"),
            kwargs.get("selector"),
            kwargs.get("load_state"),
        )

    assert caught.value.code is ErrorCode.USAGE


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        pytest.param({"text": "Done"}, "text", id="text"),
        pytest.param({"text_gone": "Loading"}, "text_gone", id="text-gone"),
        pytest.param({"selector": "e12"}, "selector", id="selector"),
        pytest.param({"load_state": "networkidle"}, "load_state", id="load-state"),
    ],
)
def test_wait_condition_names_the_single_condition(kwargs: dict[str, str], expected: str) -> None:
    assert (
        actions.wait_condition(
            kwargs.get("text"),
            kwargs.get("text_gone"),
            kwargs.get("selector"),
            kwargs.get("load_state"),
        )
        == expected
    )


def test_shape_snapshot_pages_through_the_tree() -> None:
    payload = {"url": "https://example.test", "title": "t", "snapshot": "0123456789"}

    first = actions.shape_snapshot(payload, 4)
    assert first["snapshot"] == "0123"
    assert first["snapshot_length"] == 10
    assert first["snapshot_truncated"] is True
    assert first["next_snapshot_offset"] == 4
    # The page state travels with every window, not just the first.
    assert first["title"] == "t"

    last = actions.shape_snapshot(payload, 100, 4)
    assert last["snapshot"] == "456789"
    assert last["snapshot_truncated"] is False
    assert last["next_snapshot_offset"] is None


def test_shape_eval_result_returns_small_values_untouched() -> None:
    assert actions.shape_eval_result({"a": 1}, 100) == {
        "result": {"a": 1},
        "result_length": 8,
        "result_truncated": False,
    }


def test_shape_eval_result_clips_a_large_value_to_encoded_json() -> None:
    payload = actions.shape_eval_result("x" * 500, 20)

    assert payload["result"] is None
    assert payload["result_truncated"] is True
    assert payload["result_length"] == 502
    assert payload["result_json"] == '"' + "x" * 19


def test_shape_eval_result_distinguishes_null_from_truncation() -> None:
    # A null result and a clipped one both carry result=None, so only
    # result_truncated tells them apart.
    assert actions.shape_eval_result(None, 100)["result_truncated"] is False


def test_shape_eval_result_encodes_values_json_cannot_represent() -> None:
    payload = actions.shape_eval_result({"n": float("inf")}, 100)

    assert payload["result_truncated"] is False


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("file:///etc/passwd", id="file"),
        pytest.param("ftp://example.test/x", id="ftp"),
        pytest.param("https://user:pass@example.test/", id="userinfo"),
    ],
)
def test_goto_rejects_unfetchable_targets(url: str) -> None:
    with pytest.raises(WebSkrapError) as caught:
        asyncio.run(actions.goto(None, url, "load"))  # type: ignore[arg-type]

    assert caught.value.code is ErrorCode.USAGE


def test_is_session_dir_rejects_a_symlink(tmp_path: Path) -> None:
    session = tmp_path / "shop"
    (session / "user-data").mkdir(parents=True)
    link = tmp_path / "shoplink"
    link.symlink_to(session, target_is_directory=True)

    assert browser_session.is_session_dir(session) is True
    assert browser_session.is_session_dir(link) is False


def test_sessions_root_expands_a_tilde_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEBSKRAP_BROWSER_DIR", "~/sessions")

    assert str(browser_session.sessions_root()).endswith("sessions")
    assert "~" not in str(browser_session.sessions_root())


def test_launch_hides_automation_and_sets_a_virtual_screen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A remote-debugging port alone sets navigator.webdriver, and headless
    # Chrome otherwise reports an 800x600 screen with the window at 10,10.
    commands = _capture_launch(monkeypatch)

    _launch(tmp_path, headless=True)

    command = commands[0]
    assert "--disable-blink-features=AutomationControlled" in command
    assert any(arg.startswith("--screen-info={1920x1080 workArea") for arg in command)
    assert any(arg.startswith("--window-size=") for arg in command)
    assert any(arg.startswith("--window-position=") for arg in command)
    assert command.count("--no-sandbox") == 0


def test_headed_launch_keeps_the_real_display(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands = _capture_launch(monkeypatch)

    _launch(tmp_path, headless=False)

    command = commands[0]
    assert "--disable-blink-features=AutomationControlled" in command
    assert not any(arg.startswith(("--screen-info", "--window-size")) for arg in command)
    assert "--headless=new" not in command


def test_launch_opt_out_adds_no_sandbox_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands = _capture_launch(monkeypatch)

    _launch(tmp_path, headless=True, chromium_sandbox=False)

    assert commands[0].count("--no-sandbox") == 1


def test_launch_fake_media_devices_is_opt_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands = _capture_launch(monkeypatch)

    _launch(tmp_path, headless=True, fake_media_devices=True)

    assert "--use-fake-device-for-media-stream" in commands[0]


def test_launch_device_scale_factor_is_opt_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands = _capture_launch(monkeypatch)

    _launch(tmp_path, headless=True)
    _launch(tmp_path, headless=True, device_scale_factor=2)

    assert not any(arg.startswith("--force-device-scale-factor") for arg in commands[0])
    assert "--force-device-scale-factor=2" in commands[1]


def test_open_scales_the_virtual_display_and_records_the_factor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    launches = _stub_session_launch(monkeypatch, tmp_path)
    _stub_virtual_display(monkeypatch)
    sizes: list[tuple[int, int]] = []

    async def fake_start(width: int, height: int, **_kwargs: object) -> _FakeDisplay:
        sizes.append((width, height))
        return _FakeDisplay()

    monkeypatch.setattr(display.VirtualDisplay, "start", fake_start)

    opened = asyncio.run(
        browser_session.open_session("hidpi", virtual_display=True, device_scale_factor=2)
    )
    reused = asyncio.run(browser_session.open_session("hidpi"))

    assert sizes == [(3840, 2160)]
    assert launches[0]["device_scale_factor"] == 2
    assert opened["device_scale_factor"] == reused["device_scale_factor"] == 2


@pytest.mark.parametrize("factor", [0.5, 4.5, float("nan")])
def test_open_rejects_an_out_of_range_device_scale_factor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, factor: float
) -> None:
    launches = _stub_session_launch(monkeypatch, tmp_path)

    with pytest.raises(WebSkrapError, match="from 1 to 4") as caught:
        asyncio.run(browser_session.open_session("hidpi", device_scale_factor=factor))

    assert caught.value.code is ErrorCode.USAGE
    assert not launches


def test_launch_routes_through_the_proxy_and_blocks_webrtc_leaks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands = _capture_launch(monkeypatch)

    _launch(tmp_path, headless=True, proxy_server="socks5://proxy.test:1080")

    command = commands[0]
    assert "--proxy-server=socks5://proxy.test:1080" in command
    assert "--webrtc-ip-handling-policy=disable_non_proxied_udp" in command
    assert "--force-webrtc-ip-handling-policy" in command


def test_launch_without_proxy_leaves_webrtc_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands = _capture_launch(monkeypatch)

    _launch(tmp_path, headless=True)

    assert not any(a.startswith(("--proxy-server", "--webrtc")) for a in commands[0])


def test_launch_explicit_webrtc_policy_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands = _capture_launch(monkeypatch)

    _launch(
        tmp_path,
        headless=True,
        proxy_server="http://proxy.test:8080",
        webrtc_ip_handling_policy="default_public_interface_only",
    )

    assert "--webrtc-ip-handling-policy=default_public_interface_only" in commands[0]


@pytest.mark.parametrize(
    ("server", "message"),
    [
        pytest.param("proxy.test:8080", "must start with", id="no-scheme"),
        pytest.param("ftp://proxy.test", "must start with", id="bad-scheme"),
        pytest.param(
            "http://user:secret@proxy.test:8080", "WEBSKRAP_PROXY_PASSWORD", id="credentials"
        ),
        pytest.param("socks5://user@proxy.test:1080", "must not embed", id="username-only"),
    ],
)
def test_persistent_proxy_is_validated(server: str, message: str) -> None:
    with pytest.raises(WebSkrapError, match=message) as excinfo:
        browser_session.persistent_proxy_server(server)

    assert excinfo.value.code is ErrorCode.USAGE
    # A refused credential never reaches the error text.
    assert "secret" not in str(excinfo.value)


def test_persistent_proxy_accepts_paths_with_at_signs_outside_the_authority() -> None:
    server = "http://proxy.test:8080/p@th"

    assert browser_session.persistent_proxy_server(server) == server


def _stub_session_launch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[dict[str, Any]]:
    """Make open_session "launch" instantly, recording each launch's options."""
    monkeypatch.setenv("WEBSKRAP_BROWSER_DIR", str(tmp_path / "browser"))
    launches: list[dict[str, Any]] = []

    async def fake_executable() -> str:
        return "/bin/chromium"

    def fake_launch(_directory: Path, **kwargs: Any) -> tuple[int, int]:
        launches.append(kwargs)
        return (1234, 5678)

    monkeypatch.setattr(browser_session, "chromium_executable", fake_executable)
    monkeypatch.setattr(browser_session, "launch_browser", fake_launch)
    monkeypatch.setattr(
        browser_session, "session_running", lambda _directory, state: state is not None
    )

    @contextlib.asynccontextmanager
    async def connect(*_args: object, **_kwargs: object):
        yield object()

    monkeypatch.setattr(browser_session.targets, "connect", connect)
    monkeypatch.setattr(browser_session.targets, "replace_startup_tab", AsyncMock())
    return launches


@pytest.mark.parametrize(
    ("options", "replaced"),
    [({}, 0), ({"headless": False}, 1), ({"virtual_display": True}, 1)],
    ids=["headless", "headed", "virtual display"],
)
def test_only_a_browser_with_a_window_gets_its_startup_tab_replaced(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, options: dict[str, bool], replaced: int
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    _stub_session_launch(monkeypatch, tmp_path)
    _stub_virtual_display(monkeypatch)

    asyncio.run(browser_session.open_session("tab", **options))
    asyncio.run(browser_session.open_session("tab"))

    assert browser_session.targets.replace_startup_tab.await_count == replaced


def test_failed_startup_tab_swap_kills_a_browser_without_a_display(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_session_launch(monkeypatch, tmp_path)
    kill = Mock()
    monkeypatch.setattr(browser_session, "kill_browser", kill)
    browser_session.targets.replace_startup_tab.side_effect = WebSkrapError("no tab")

    with pytest.raises(WebSkrapError, match="no tab"):
        asyncio.run(browser_session.open_session("headed", headless=False))

    kill.assert_called_once_with(1234, force=True)
    assert browser_session.read_state(browser_session.session_dir("headed")) is None


def test_session_display_and_window_share_one_desktop_panel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    _stub_session_launch(monkeypatch, tmp_path)
    areas: list[object] = []

    async def fake_start(_width: int, _height: int, **kwargs: object) -> _FakeDisplay:
        areas.append(kwargs["work_area"])
        return _FakeDisplay()

    monkeypatch.setattr(display.VirtualDisplay, "start", fake_start)
    names = [f"panel{index}" for index in range(12)]
    for name in names:
        asyncio.run(browser_session.open_session(name, virtual_display=True))

    expected = [
        SessionConfig(
            virtual_display=True, user_data_dir=browser_session.session_dir(name) / "user-data"
        ).virtual_work_area()
        for name in names
    ]
    assert areas == expected
    assert len(set(areas)) > 1


def test_close_deletes_the_profile_unless_the_session_keeps_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_session_launch(monkeypatch, tmp_path)
    forced: list[bool] = []
    monkeypatch.setattr(
        browser_session, "_terminate", lambda _directory, _state, force: forced.append(force)
    )
    root = tmp_path / "browser"

    assert asyncio.run(browser_session.open_session("temp"))["keep_data"] is False
    assert browser_session.close_session("temp") == {"session": "temp", "deleted_data": True}
    assert not (root / "temp").exists()

    asyncio.run(browser_session.open_session("once"))
    assert browser_session.close_session("once", delete_data=False)["deleted_data"] is False
    assert (root / "once").is_dir()

    assert asyncio.run(browser_session.open_session("kept", keep_data=True))["keep_data"] is True
    assert browser_session.close_session("kept")["deleted_data"] is False
    assert asyncio.run(browser_session.open_session("kept"))["keep_data"] is True
    assert browser_session.close_session("kept", delete_data=True)["deleted_data"] is True
    assert not (root / "kept").exists()
    assert forced == [True, False, False, True]


def test_close_retries_while_the_profile_is_still_locked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_session_launch(monkeypatch, tmp_path)
    monkeypatch.setattr(browser_session, "_terminate", lambda *_args: None)
    monkeypatch.setattr(browser_session.time, "sleep", lambda _s: None)
    real_rmtree = browser_session.shutil.rmtree
    calls: list[Path] = []

    def locked_once(path: Path) -> None:
        calls.append(path)
        if len(calls) == 1:
            raise PermissionError("in use")
        real_rmtree(path)

    monkeypatch.setattr(browser_session.shutil, "rmtree", locked_once)
    asyncio.run(browser_session.open_session("temp"))
    assert browser_session.close_session("temp")["deleted_data"] is True
    assert len(calls) == 2
    assert not (tmp_path / "browser" / "temp").exists()


def test_open_keeps_the_event_loop_running_during_launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_session_launch(monkeypatch, tmp_path)

    def slow_launch(_directory: Path, **_kwargs: Any) -> tuple[int, int]:
        time.sleep(0.5)
        return (1234, 5678)

    monkeypatch.setattr(browser_session, "launch_browser", slow_launch)

    async def exercise() -> int:
        ticks = 0
        opening = asyncio.create_task(browser_session.open_session("slow"))
        while not opening.done():
            await asyncio.sleep(0.01)
            ticks += 1
        assert (await opening)["pid"] == 1234
        return ticks

    # A launch on the event loop thread would leave no time for the ticker.
    assert asyncio.run(exercise()) >= 10


@pytest.mark.parametrize("virtual_display", [False, True])
def test_cancelled_open_kills_the_browser_its_launch_started(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, virtual_display: bool
) -> None:
    _stub_session_launch(monkeypatch, tmp_path)
    displays: list[_FakeDisplay] = []

    class _YieldingDisplay(_FakeDisplay):
        async def stop(self) -> None:
            await asyncio.sleep(0)
            self.stopped = True

    async def fake_start(_width: int, _height: int, **_kwargs: object) -> _FakeDisplay:
        displays.append(_YieldingDisplay())
        return displays[-1]

    monkeypatch.setattr(display.VirtualDisplay, "start", fake_start)
    started, finish = threading.Event(), threading.Event()
    killed: list[tuple[int, bool]] = []

    def blocked_launch(_directory: Path, **_kwargs: Any) -> tuple[int, int]:
        started.set()
        finish.wait(5)
        return (4321, 5678)

    monkeypatch.setattr(browser_session, "launch_browser", blocked_launch)
    monkeypatch.setattr(
        browser_session, "kill_browser", lambda pid, *, force: killed.append((pid, force))
    )

    async def exercise() -> bool:
        # MCP cancels through anyio scopes, which cancel every later await too.
        with anyio.CancelScope() as scope:

            async def cancel_once_launching() -> None:
                await asyncio.to_thread(started.wait, 5)
                scope.cancel()
                await asyncio.sleep(0.05)
                finish.set()

            canceller = asyncio.ensure_future(cancel_once_launching())
            await browser_session.open_session("cancelled", virtual_display=virtual_display)
        await canceller
        return scope.cancelled_caught

    assert asyncio.run(exercise()) is True

    assert killed == [(4321, True)]
    assert browser_session.read_state(tmp_path / "browser" / "cancelled") is None
    assert [shown.stopped for shown in displays] == ([True] if virtual_display else [])


def test_open_records_the_proxy_and_its_webrtc_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launches = _stub_session_launch(monkeypatch, tmp_path)

    opened = asyncio.run(
        browser_session.open_session("proxied", proxy_server="socks5://proxy.test:1080")
    )

    assert launches[0]["proxy_server"] == "socks5://proxy.test:1080"
    assert opened["proxy_server"] == "socks5://proxy.test:1080"
    assert opened["webrtc_ip_handling_policy"] == "disable_non_proxied_udp"


def test_open_without_proxy_records_none(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _stub_session_launch(monkeypatch, tmp_path)

    opened = asyncio.run(browser_session.open_session("direct"))

    assert opened["proxy_server"] is None
    assert opened["webrtc_ip_handling_policy"] is None


def test_open_records_fake_media_and_requires_relaunch_to_enable_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launches = _stub_session_launch(monkeypatch, tmp_path)
    asyncio.run(browser_session.open_session("media"))

    with pytest.raises(WebSkrapError, match="without fake media devices"):
        asyncio.run(browser_session.open_session("media", fake_media_devices=True))

    assert len(launches) == 1


def test_open_reuses_fake_media_session_without_repeating_option(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launches = _stub_session_launch(monkeypatch, tmp_path)
    opened = asyncio.run(browser_session.open_session("media", fake_media_devices=True))
    reused = asyncio.run(browser_session.open_session("media"))

    assert launches[0]["fake_media_devices"] is True
    assert opened["fake_media_devices"] is True
    assert reused["fake_media_devices"] is True


@pytest.mark.parametrize(
    ("first", "second", "label"),
    [
        pytest.param({}, {"proxy_server": "http://proxy.test:8080"}, "proxy", id="adds-proxy"),
        pytest.param(
            {"proxy_server": "http://a.test:8080"},
            {"proxy_server": "http://b.test:8080"},
            "proxy",
            id="changes-proxy",
        ),
        pytest.param(
            {"proxy_server": "http://a.test:8080"},
            {"webrtc_ip_handling_policy": "default"},
            "WebRTC policy",
            id="changes-webrtc",
        ),
    ],
)
def test_reopen_refuses_a_different_network_setup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    first: dict[str, Any],
    second: dict[str, Any],
    label: str,
) -> None:
    # Reusing the running browser would send traffic outside the requested proxy.
    launches = _stub_session_launch(monkeypatch, tmp_path)
    asyncio.run(browser_session.open_session("net", **first))

    with pytest.raises(WebSkrapError, match=f"different {label}") as excinfo:
        asyncio.run(browser_session.open_session("net", **second))

    assert excinfo.value.code is ErrorCode.USAGE
    assert len(launches) == 1


def test_reopen_without_naming_the_proxy_reuses_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_session_launch(monkeypatch, tmp_path)
    asyncio.run(browser_session.open_session("net", proxy_server="http://proxy.test:8080"))

    reopened = asyncio.run(browser_session.open_session("net"))

    assert reopened["reused"] is True
    assert reopened["proxy_server"] == "http://proxy.test:8080"


def test_open_rejects_a_credentialed_proxy_before_launching(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launches = _stub_session_launch(monkeypatch, tmp_path)

    with pytest.raises(WebSkrapError, match="must not embed"):
        asyncio.run(browser_session.open_session("net", proxy_server="http://u:p@proxy.test:8080"))

    assert launches == []


def test_windows_session_running_rejects_recycled_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    # Windows has no /proc command line, so a reused PID is told apart by its
    # start time relative to the recorded launch.
    created_at = "2026-01-01T12:00:00+00:00"
    recorded = datetime.fromisoformat(created_at)
    start: list[datetime | None] = [recorded - timedelta(seconds=3)]
    monkeypatch.setattr(browser_process, "_windows_process_start", lambda _pid: start[0])

    assert browser_session._windows_session_running(1, created_at)
    assert not browser_session._windows_session_running(1, None)
    assert not browser_session._windows_session_running(1, "not a date")
    start[0] = recorded + timedelta(minutes=5)
    assert not browser_session._windows_session_running(1, created_at)
    start[0] = recorded - timedelta(hours=1)
    assert not browser_session._windows_session_running(1, created_at)
    start[0] = None
    assert not browser_session._windows_session_running(1, None)


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
def test_kill_browser_signals_the_process_group(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "killpg", lambda pid, sig: sent.append((pid, sig)))

    browser_session.kill_browser(7, force=False)
    browser_session.kill_browser(7, force=True)

    assert sent == [(7, signal.SIGTERM), (7, signal.SIGKILL)]


def test_child_processes_do_not_inherit_proxy_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEBSKRAP_PROXY_USERNAME", "user")
    monkeypatch.setenv("WEBSKRAP_PROXY_PASSWORD", "secret")
    monkeypatch.setenv("WEBSKRAP_KEPT", "1")

    env = browser_session._child_env()

    assert "WEBSKRAP_PROXY_USERNAME" not in env and "WEBSKRAP_PROXY_PASSWORD" not in env
    assert env["WEBSKRAP_KEPT"] == "1"


@pytest.mark.parametrize(
    ("installed", "expected"),
    [
        ({"chrome", "msedge", "chromium"}, "/bin/chrome"),
        ({"msedge", "chromium"}, "/bin/msedge"),
        ({"chromium"}, "/bin/chromium"),
    ],
)
def test_sessions_prefer_installed_chrome_then_edge_then_chromium(
    monkeypatch: pytest.MonkeyPatch, installed: set[str], expected: str
) -> None:
    def fake_find(channel: str | None) -> Path:
        if channel not in installed:
            raise WebSkrapError("not found", code=ErrorCode.BROWSER_LAUNCH)
        return Path(f"/bin/{channel}")

    monkeypatch.setattr(browser_session, "find_executable", fake_find)

    assert asyncio.run(browser_session.chromium_executable()) == str(Path(expected))


def test_sessions_report_a_missing_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_find(channel: str | None) -> Path:
        raise WebSkrapError(f"{channel} not found", code=ErrorCode.BROWSER_LAUNCH)

    monkeypatch.setattr(browser_session, "find_executable", fake_find)

    with pytest.raises(WebSkrapError, match="chromium not found"):
        asyncio.run(browser_session.chromium_executable())


def test_launch_on_a_virtual_display_runs_headed_there(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launched: list[tuple[list[str], dict[str, str]]] = []

    def fake_popen(command: list[str], **kwargs: Any) -> _FakeProcess:
        launched.append((command, kwargs["env"]))
        return _FakeProcess(exited=True)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(browser_session, "kill_browser", lambda *_args, **_kwargs: None)
    display_env = {"DISPLAY": ":42", "XAUTHORITY": "/private/Xauthority"}

    _launch(tmp_path, headless=True, virtual_display=True, display_env=display_env)

    command, env = launched[0]
    assert "--headless=new" not in command
    assert any(arg.startswith("--window-size=") for arg in command)
    assert not any(arg.startswith("--screen-info") for arg in command)
    assert env["DISPLAY"] == ":42"
    assert env["XAUTHORITY"] == "/private/Xauthority"


def test_launch_on_a_helper_display_places_the_window_there(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launched: list[list[str]] = []

    def fake_popen(command: list[str], **_kwargs: Any) -> _FakeProcess:
        launched.append(command)
        return _FakeProcess(exited=True)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(browser_session, "kill_browser", lambda *_args, **_kwargs: None)

    _launch(tmp_path, headless=True, virtual_display=True, window_origin=(1920, 0))

    command = launched[0]
    assert "--headless=new" not in command
    position = next(arg for arg in command if arg.startswith("--window-position="))
    x, y = map(int, position.split("=", 1)[1].split(","))
    assert 1920 <= x < 3840
    assert 0 <= y < 1080
    size = next(arg for arg in command if arg.startswith("--window-size="))
    width, height = map(int, size.split("=", 1)[1].split(","))
    assert 0 < width <= 1920
    assert 0 < height <= 1080
    assert not any(arg.startswith("--screen-info") for arg in command)


def test_launch_applies_mesa_and_the_locale_natively(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    launched: list[tuple[list[str], dict[str, str]]] = []

    def fake_popen(command: list[str], **kwargs: Any) -> _FakeProcess:
        launched.append((command, kwargs["env"]))
        return _FakeProcess(exited=True)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(browser_session, "kill_browser", lambda *_args, **_kwargs: None)

    _launch(
        tmp_path,
        headless=True,
        gpu=GpuBackend.MESA,
        profile_mode="locale",
        profile="desktop-edge",
    )

    command, env = launched[0]
    assert "--use-angle=vulkan" in command
    assert "--accept-lang=en-US,en" in command
    assert env["TZ"] == "Europe/Paris"
    assert env["LC_ALL"] == "en_US.UTF-8"


def test_locale_session_needs_linux(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")

    with pytest.raises(WebSkrapError, match="needs Linux") as caught:
        browser_session.launch_browser(
            tmp_path, executable="/bin/chromium", headless=True, profile_mode="locale"
        )

    assert caught.value.code is ErrorCode.USAGE


def test_session_rejects_an_unknown_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")

    with pytest.raises(WebSkrapError, match="unknown profile") as caught:
        browser_session.launch_browser(
            tmp_path,
            executable="/bin/chromium",
            headless=True,
            profile_mode="locale",
            profile="nope",
        )

    assert caught.value.code is ErrorCode.USAGE


class _FakeDisplay:
    pid = 4321
    env = {"DISPLAY": ":7", "XAUTHORITY": "/tmp/webskrap-display-x/Xauthority"}  # noqa: S108
    directory = Path("/tmp/webskrap-display-x")  # noqa: S108
    origin = (0, 0)

    def __init__(self) -> None:
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True

    stop_after = display.VirtualDisplay.stop_after

    def window_args(self, args, width, height):
        return args


def _stub_macos_placement(monkeypatch: pytest.MonkeyPatch) -> None:
    from webskrap.display import _macos

    @contextlib.asynccontextmanager
    async def connect(*_args: object, **_kwargs: object):
        yield object()

    monkeypatch.setattr(browser_session.targets, "connect", connect)
    monkeypatch.setattr(_macos, "place_browser", AsyncMock())


def _stub_virtual_display(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, Path]]:
    stops: list[tuple[int, Path]] = []
    _stub_macos_placement(monkeypatch)

    async def fake_start(_width: int, _height: int, **_kwargs: object) -> _FakeDisplay:
        return _FakeDisplay()

    monkeypatch.setattr(display.VirtualDisplay, "start", fake_start)
    monkeypatch.setattr(display, "stop_detached", lambda pid, path: stops.append((pid, path)))
    return stops


@pytest.mark.parametrize("fails_during", ["proxy authentication", "state write"])
def test_open_failure_cleans_up_unrecorded_browser_and_display(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fails_during: str
) -> None:
    _stub_session_launch(monkeypatch, tmp_path)
    stops = _stub_virtual_display(monkeypatch)
    kill = Mock()
    error = OSError(fails_during)
    start_proxy = AsyncMock(
        return_value=9876, side_effect=error if fails_during == "proxy authentication" else None
    )
    write_state = Mock(side_effect=error if fails_during == "state write" else None)
    monkeypatch.setattr(browser_session, "effective_gpu", lambda *_args, **_kwargs: GpuBackend.AUTO)
    monkeypatch.setattr(browser_session, "kill_browser", kill)
    monkeypatch.setattr(browser_session, "start_proxy_auth", start_proxy)
    monkeypatch.setattr(browser_session, "write_state", write_state)

    with pytest.raises(OSError, match=fails_during):
        asyncio.run(
            browser_session.open_session(
                "failed",
                virtual_display=True,
                proxy_server="http://proxy.test:8080",
                proxy_username="user",
            )
        )

    kill.assert_called_once_with(1234, force=True)
    assert stops == [(_FakeDisplay.pid, _FakeDisplay.directory)]
    assert browser_session.read_state(browser_session.session_dir("failed")) is None
    assert write_state.call_count == int(fails_during == "state write")


def test_cancelled_open_waits_for_its_display_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_session_launch(monkeypatch, tmp_path)
    _stub_virtual_display(monkeypatch)
    monkeypatch.setattr(browser_session, "effective_gpu", lambda *_args, **_kwargs: GpuBackend.AUTO)
    monkeypatch.setattr(browser_session, "kill_browser", Mock())
    monkeypatch.setattr(browser_session, "write_state", Mock(side_effect=OSError("state write")))
    entered = threading.Event()
    release = threading.Event()
    stopped: list[tuple[int, Path]] = []

    def stop(pid: int, path: Path) -> None:
        entered.set()
        release.wait(5)
        stopped.append((pid, path))

    monkeypatch.setattr(display, "stop_detached", stop)

    async def scenario() -> None:
        opening = asyncio.create_task(
            browser_session.open_session("cancelled", virtual_display=True)
        )
        while not entered.is_set():
            await asyncio.sleep(0.01)
        opening.cancel()
        await asyncio.sleep(0)
        opening.cancel()
        await asyncio.sleep(0)
        assert not opening.done()
        release.set()
        with pytest.raises(OSError, match="state write"):
            await opening

    asyncio.run(asyncio.wait_for(scenario(), 10))
    assert stopped == [(_FakeDisplay.pid, _FakeDisplay.directory)]


def test_open_keeps_a_virtual_display_for_the_session_and_close_stops_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launches = _stub_session_launch(monkeypatch, tmp_path)
    stops = _stub_virtual_display(monkeypatch)
    monkeypatch.setattr(browser_session, "_terminate", lambda *_args: None)

    opened = asyncio.run(browser_session.open_session("vd", virtual_display=True))
    browser_session.close_session("vd")

    assert launches[0]["display_env"] == _FakeDisplay.env
    assert opened["virtual_display"] is True
    assert stops == [(4321, _FakeDisplay.directory)]


def test_close_keeps_the_session_until_its_display_stops(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_session_launch(monkeypatch, tmp_path)
    _stub_virtual_display(monkeypatch)
    monkeypatch.setattr(browser_session, "_terminate", lambda *_args: None)
    failure = WebSkrapError("virtual display cleanup failed", code=ErrorCode.BROWSER_LAUNCH)
    stop = Mock(side_effect=[failure, None])
    monkeypatch.setattr(display, "stop_detached", stop)
    directory = tmp_path / "browser" / "vd"

    asyncio.run(browser_session.open_session("vd", virtual_display=True))
    with pytest.raises(WebSkrapError, match="cleanup failed"):
        browser_session.close_session("vd")
    assert browser_session.read_state(directory)["display_pid"] == _FakeDisplay.pid
    assert directory.is_dir()

    assert browser_session.close_session("vd")["deleted_data"] is True
    assert stop.call_count == 2
    assert not directory.exists()


def test_open_over_a_dead_browser_retries_its_display_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launches = _stub_session_launch(monkeypatch, tmp_path)
    monkeypatch.setattr(browser_session, "session_running", lambda *_args: False)
    failure = WebSkrapError("virtual display cleanup failed", code=ErrorCode.BROWSER_LAUNCH)
    stop = Mock(side_effect=[failure, None])
    monkeypatch.setattr(display, "stop_detached", stop)
    directory = browser_session.create_session_dir("crashed")
    browser_session.write_state(
        directory,
        {"pid": 99, "port": 1, "display_pid": 4321, "display_dir": "/tmp/webskrap-display-x"},  # noqa: S108
    )

    with pytest.raises(WebSkrapError, match="cleanup failed"):
        asyncio.run(browser_session.open_session("crashed"))
    assert launches == []
    assert browser_session.read_state(directory)["display_pid"] == 4321

    opened = asyncio.run(browser_session.open_session("crashed"))
    assert opened["reused"] is False
    assert len(launches) == 1
    assert stop.call_count == 2


def test_open_places_the_window_on_a_helper_display_and_detaches_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launches = _stub_session_launch(monkeypatch, tmp_path)
    started: list[object] = []

    class _HelperDisplay(_FakeDisplay):
        env: dict[str, str] = {}
        origin = (1440, 0)

    async def fake_start(_width: int, _height: int, **kwargs: object) -> _HelperDisplay:
        started.append(kwargs["detached"])
        return _HelperDisplay()

    monkeypatch.setattr(display.VirtualDisplay, "start", fake_start)
    _stub_macos_placement(monkeypatch)

    asyncio.run(browser_session.open_session("vd", virtual_display=True))

    assert started == [True]
    assert launches[0]["window_origin"] == (1440, 0)


def test_open_stops_the_display_when_the_browser_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_session_launch(monkeypatch, tmp_path)
    created: list[_FakeDisplay] = []

    async def fake_start(_width: int, _height: int, **_kwargs: object) -> _FakeDisplay:
        created.append(_FakeDisplay())
        return created[-1]

    def failing_launch(_directory: Path, **_kwargs: Any) -> tuple[int, int]:
        raise WebSkrapError("browser exited during startup")

    monkeypatch.setattr(display.VirtualDisplay, "start", fake_start)
    monkeypatch.setattr(browser_session, "launch_browser", failing_launch)

    with pytest.raises(WebSkrapError, match="startup"):
        asyncio.run(browser_session.open_session("vd", virtual_display=True))

    assert created[0].stopped is True


def test_headed_session_starts_no_virtual_display(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launches = _stub_session_launch(monkeypatch, tmp_path)
    _stub_virtual_display(monkeypatch)

    opened = asyncio.run(browser_session.open_session("vd", headless=False, virtual_display=True))

    assert launches[0]["display_env"] is None
    assert opened["virtual_display"] is False


@pytest.mark.parametrize(
    ("second", "label"),
    [
        pytest.param({"virtual_display": True}, "virtual_display", id="virtual-display"),
        pytest.param({"gpu": GpuBackend.MESA}, "gpu", id="gpu"),
        pytest.param({"profile_mode": "locale"}, "profile_mode", id="locale"),
        pytest.param({"device_scale_factor": 2}, "device_scale_factor", id="device-scale"),
    ],
)
def test_reopen_refuses_a_missing_stealth_setting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, second: dict[str, Any], label: str
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    launches = _stub_session_launch(monkeypatch, tmp_path)
    _stub_virtual_display(monkeypatch)
    asyncio.run(browser_session.open_session("stealth"))

    with pytest.raises(WebSkrapError, match=f"different {label}") as caught:
        asyncio.run(browser_session.open_session("stealth", **second))

    assert caught.value.code is ErrorCode.USAGE
    assert len(launches) == 1


def test_reopen_without_stealth_settings_reuses_the_running_ones(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(browser_session, "require_lavapipe", lambda: None)
    _stub_session_launch(monkeypatch, tmp_path)
    _stub_virtual_display(monkeypatch)
    asyncio.run(
        browser_session.open_session(
            "stealth",
            virtual_display=True,
            gpu=GpuBackend.MESA,
            profile_mode="locale",
            profile="desktop-edge",
        )
    )

    reused = asyncio.run(browser_session.open_session("stealth"))
    with pytest.raises(WebSkrapError, match="different profile"):
        asyncio.run(
            browser_session.open_session("stealth", profile_mode="locale", profile="desktop-chrome")
        )

    assert reused["reused"] is True
    assert reused["virtual_display"] is True
    assert reused["gpu"] == "mesa"
    assert reused["profile"] == "desktop-edge"


def test_virtual_display_session_records_webgl_off_chosen_for_auto(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("webskrap.browser.gpu.hardware_gpu_available", lambda: False)
    launches = _stub_session_launch(monkeypatch, tmp_path)
    _stub_virtual_display(monkeypatch)

    opened = asyncio.run(browser_session.open_session("stealth", virtual_display=True))
    reused = asyncio.run(
        browser_session.open_session("stealth", virtual_display=True, gpu=GpuBackend.OFF)
    )

    assert launches[0]["gpu"] is GpuBackend.OFF
    assert opened["gpu"] == "off"
    assert reused["reused"] is True
    assert len(launches) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="virtual displays need POSIX")
def test_stop_detached_kills_only_its_own_display(tmp_path: Path) -> None:
    owned = tmp_path / f"{display.DIRECTORY_PREFIX}abc"
    owned.mkdir()
    foreign = tmp_path / "not-a-display"
    foreign.mkdir()

    # This test process is no Xvfb, so it must survive both calls.
    display.stop_detached(os.getpid(), owned)
    display.stop_detached(os.getpid(), foreign)

    assert not owned.exists()
    assert foreign.exists()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_stop_detached_does_not_wait_on_its_own_zombie(tmp_path: Path) -> None:
    # The MCP server starts a session's display and may also close it, so the
    # stopped display is this process's child and lingers as a zombie.
    owned = tmp_path / f"{display.DIRECTORY_PREFIX}child"
    owned.mkdir()
    # Python started through a symlink does not keep that argv[0] on every build; bash sets it.
    child = subprocess.Popen(  # noqa: S603
        [  # noqa: S607
            "bash",
            "-c",
            'exec -a "$0" bash -c "$1" -auth "$2"',
            str(tmp_path / "Xvfb"),
            "echo ok; while :; do read -r -t 1 _ || :; done",
            str(owned / "Xauthority"),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline() == b"ok\n"
        assert display._xvfb._is_display(child.pid, owned)
        started = time.monotonic()
        display.stop_detached(child.pid, owned)
        elapsed = time.monotonic() - started
    finally:
        child.kill()
        with contextlib.suppress(ChildProcessError):
            child.wait(timeout=5)

    assert elapsed < display.STOP_TIMEOUT_S / 2
    assert not owned.exists()


def test_locale_launch_keeps_proxy_credentials_out_of_the_browser(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The locale environment starts from os.environ, which holds the credentials.
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("WEBSKRAP_PROXY_USERNAME", "user")
    monkeypatch.setenv("WEBSKRAP_PROXY_PASSWORD", "secret")
    launched: list[dict[str, str]] = []

    def fake_popen(_command: list[str], **kwargs: Any) -> _FakeProcess:
        launched.append(kwargs["env"])
        return _FakeProcess(exited=True)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(browser_session, "kill_browser", lambda *_args, **_kwargs: None)

    _launch(tmp_path, headless=True, profile_mode="locale")

    assert launched[0]["TZ"] == "Europe/Paris"
    assert "WEBSKRAP_PROXY_USERNAME" not in launched[0]
    assert "WEBSKRAP_PROXY_PASSWORD" not in launched[0]


def test_macos_persistent_placement_failure_kills_browser_and_stops_display(monkeypatch, tmp_path):
    from webskrap.display import _macos

    _stub_session_launch(monkeypatch, tmp_path)
    virtual = _FakeDisplay()

    async def start(*args, **kwargs):
        return virtual

    @contextlib.asynccontextmanager
    async def connect(*args, **kwargs):
        yield object()

    killed = []
    monkeypatch.setattr(display.VirtualDisplay, "start", start)
    monkeypatch.setattr(browser_session.targets, "connect", connect)
    monkeypatch.setattr(browser_session, "kill_browser", lambda pid, **kw: killed.append(pid))
    monkeypatch.setattr(
        _macos, "place_browser", AsyncMock(side_effect=WebSkrapError("wrong screen"))
    )
    monkeypatch.setattr(browser_session.sys, "platform", "darwin")
    with pytest.raises(WebSkrapError, match="wrong screen"):
        asyncio.run(browser_session.open_session("mac", virtual_display=True))
    assert killed == [1234]
    assert virtual.stopped
    assert browser_session.read_state(browser_session.session_dir("mac")) is None

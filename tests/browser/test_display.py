from __future__ import annotations

import asyncio
import os
import shutil
import stat
import struct
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from webskrap import display
from webskrap.errors import ErrorCode, WebSkrapError

needs_xvfb = pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("Xvfb") is None,
    reason="needs Linux with Xvfb",
)


def _read_entry(path: Path) -> tuple[int, bytes, bytes, bytes, bytes]:
    data = path.read_bytes()
    (family,) = struct.unpack(">H", data[:2])
    fields, offset = [], 2
    for _ in range(4):
        (length,) = struct.unpack(">H", data[offset : offset + 2])
        fields.append(data[offset + 2 : offset + 2 + length])
        offset += 2 + length
    assert offset == len(data)
    return family, fields[0], fields[1], fields[2], fields[3]


def test_cookie_file_matches_any_display_and_is_owner_only(tmp_path: Path) -> None:
    path = tmp_path / "Xauthority"

    display.write_cookie_file(path, b"\x01" * 16)

    family, address, number, name, cookie = _read_entry(path)
    # FamilyWild and an empty display number match whatever display Xvfb picks.
    assert (family, address, number) == (0xFFFF, b"", b"")
    assert name == b"MIT-MAGIC-COOKIE-1"
    assert cookie == b"\x01" * 16
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_cookie_file_refuses_to_overwrite(tmp_path: Path) -> None:
    path = tmp_path / "Xauthority"
    path.write_bytes(b"existing")

    with pytest.raises(FileExistsError):
        display.write_cookie_file(path, b"\x01" * 16)


async def test_missing_xvfb_is_a_launch_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(display.sys, "platform", "linux")
    monkeypatch.setattr(display.shutil, "which", lambda _name: None)

    with pytest.raises(WebSkrapError, match="apt install xvfb") as excinfo:
        await display.VirtualDisplay.start(800, 600)

    assert excinfo.value.code is ErrorCode.BROWSER_LAUNCH


async def test_unsupported_platform_is_a_launch_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(display.sys, "platform", "freebsd14")

    with pytest.raises(WebSkrapError, match="Linux, macOS or Windows") as excinfo:
        await display.VirtualDisplay.start(800, 600)

    assert excinfo.value.code is ErrorCode.BROWSER_LAUNCH
    assert display.available() is False


@pytest.mark.parametrize("platform", ["darwin", "win32"])
async def test_macos_and_windows_start_a_detachable_helper(
    monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    calls: list[tuple[int, int, bool]] = []

    def fake_start(
        width: int, height: int, *, detached: bool
    ) -> tuple[object, Path, tuple[int, int]]:
        calls.append((width, height, detached))
        return object(), Path("/tmp/webskrap-display-x"), (1920, -40)

    monkeypatch.setattr(display.sys, "platform", platform)
    monkeypatch.setattr(display._helper, "start", fake_start)

    virtual = await display.VirtualDisplay.start(1280, 720, detached=True)

    assert calls == [(1280, 720, True)]
    assert virtual.origin == (1920, -40)
    assert virtual.env == {}
    assert virtual.window_args(["--x"], 1280, 720) == [
        "--x",
        "--window-position=1920,-40",
        "--window-size=1280,720",
    ]


def test_place_window_offsets_a_position_and_keeps_a_size() -> None:
    args = ["--window-position=10,20", "--window-size=800,600"]

    assert display.place_window(args, (1440, 0), 1280, 720) == [
        "--window-position=1450,20",
        "--window-size=800,600",
    ]


def test_place_window_rejects_a_malformed_position() -> None:
    with pytest.raises(WebSkrapError) as excinfo:
        display.place_window(["--window-position=left"], (0, 0), 800, 600)

    assert excinfo.value.code is ErrorCode.USAGE


def test_xvfb_display_needs_no_window_placement() -> None:
    virtual = display.VirtualDisplay(None, ":5", Path("/tmp/webskrap-display-x"))  # type: ignore[arg-type]

    assert virtual.window_args(["--a"], 800, 600) == ["--a"]
    assert virtual.env["DISPLAY"] == ":5"


async def test_cancelled_start_stops_the_display_and_keeps_the_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    stopped: list[bool] = []

    def start_blocking(_width: int, _height: int, _detached: bool) -> display.VirtualDisplay:
        started.set()
        release.wait()

        class _Display(display.VirtualDisplay):
            def __init__(self) -> None:
                pass

            async def stop(self) -> None:
                stopped.append(True)
                raise WebSkrapError("restore failed", code=ErrorCode.BROWSER_LAUNCH)

        return _Display()

    monkeypatch.setattr(display.VirtualDisplay, "_start", staticmethod(start_blocking))
    task = asyncio.create_task(display.VirtualDisplay.start(800, 600))
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    release.set()

    with pytest.raises(asyncio.CancelledError) as excinfo:
        await task

    assert stopped == [True]
    assert excinfo.value.__notes__ == ["restore failed"]


async def test_repeated_cancel_during_cleanup_still_stops_the_display(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    stopped: list[bool] = []

    def start_blocking(_width: int, _height: int, _detached: bool) -> display.VirtualDisplay:
        started.set()
        release.wait()

        class _Display(display.VirtualDisplay):
            def __init__(self) -> None:
                pass

            async def stop(self) -> None:
                stopped.append(True)

        return _Display()

    monkeypatch.setattr(display.VirtualDisplay, "_start", staticmethod(start_blocking))
    task = asyncio.create_task(display.VirtualDisplay.start(800, 600))
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.sleep(0.01)
    task.cancel()
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert stopped == [True]


async def test_cancel_during_stop_still_finishes_the_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    stop_entered = asyncio.Event()
    stop_gate = asyncio.Event()
    finished: list[bool] = []

    def start_blocking(_width: int, _height: int, _detached: bool) -> display.VirtualDisplay:
        release.wait()

        class _Display(display.VirtualDisplay):
            def __init__(self) -> None:
                pass

            async def stop(self) -> None:
                stop_entered.set()
                await stop_gate.wait()
                finished.append(True)

        return _Display()

    monkeypatch.setattr(display.VirtualDisplay, "_start", staticmethod(start_blocking))
    task = asyncio.create_task(display.VirtualDisplay.start(800, 600))
    await asyncio.sleep(0.01)
    task.cancel()
    release.set()
    await asyncio.wait_for(stop_entered.wait(), 5)
    task.cancel()
    stop_gate.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert finished == [True]


def test_asyncio_run_shutdown_still_stops_a_display_that_starts_late(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    stopped: list[bool] = []

    class _Display(display.VirtualDisplay):
        def __init__(self) -> None:
            pass

        async def stop(self) -> None:
            stopped.append(True)

    def start_blocking(_width: int, _height: int, _detached: bool) -> display.VirtualDisplay:
        started.set()
        release.wait(5)
        return _Display()

    async def main() -> None:
        asyncio.create_task(display.VirtualDisplay.start(800, 600))
        assert await asyncio.to_thread(started.wait, 5)
        threading.Timer(0.05, release.set).start()

    monkeypatch.setattr(display.VirtualDisplay, "_start", staticmethod(start_blocking))
    asyncio.run(main())

    assert stopped == [True]


def _xdpyinfo(executable: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    # Fixed argv resolved from PATH by the caller; nothing comes from input.
    return subprocess.run(  # noqa: S603
        [executable], env={**os.environ, **env}, capture_output=True, text=True, check=False
    )


@needs_xvfb
async def test_display_requires_the_cookie_and_cleans_up() -> None:
    virtual = await display.VirtualDisplay.start(1366, 768)
    auth = Path(virtual.env["XAUTHORITY"])
    try:
        assert virtual.display.startswith(":")
        assert auth.is_file()
        if xdpyinfo := shutil.which("xdpyinfo"):
            # Refused by the live server, not merely unreachable: the cookie
            # holder connects afterwards, proving the server was up.
            no_cookie = {"DISPLAY": virtual.display, "XAUTHORITY": "/nonexistent"}
            refused = _xdpyinfo(xdpyinfo, no_cookie)
            assert refused.returncode != 0
            assert "authorization required" in refused.stderr.lower()
            assert "1366x768 pixels" in _xdpyinfo(xdpyinfo, virtual.env).stdout
    finally:
        await virtual.stop()

    assert not auth.parent.exists()
    await virtual.stop()  # idempotent


async def test_macos_reuses_a_stopped_display_until_it_idles(monkeypatch, tmp_path) -> None:
    # Each macOS display change blanks the desktop, so sessions share one.
    started, stopped = [], []

    class Helper:
        def poll(self) -> None:
            return None

    def start(width: int, height: int, *, detached: bool):
        started.append((width, height, detached))
        return Helper(), tmp_path / str(len(started)), (-width, 0)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(display._helper, "start", start)
    monkeypatch.setattr(display._helper, "stop", lambda _p, directory: stopped.append(directory))
    monkeypatch.setattr(display, "IDLE_TIMEOUT_S", 0.05)

    first = await display.VirtualDisplay.start(1280, 720)
    await first.stop()
    assert await display.VirtualDisplay.start(1280, 720) is first
    other = await display.VirtualDisplay.start(1366, 768)
    persistent = await display.VirtualDisplay.start(1280, 720, detached=True)
    await persistent.stop()
    assert stopped == [persistent.directory]

    await first.stop()
    await other.stop()
    await asyncio.sleep(0.3)
    assert sorted(stopped) == sorted([persistent.directory, first.directory, other.directory])

    again = await display.VirtualDisplay.start(1280, 720)
    await again.stop()
    display.release_idle()
    assert again.directory in stopped
    assert len(started) == 4


async def test_release_idle_releases_every_display_before_raising(monkeypatch, tmp_path) -> None:
    stopped: list[Path] = []

    class Helper:
        def poll(self) -> None:
            return None

    def start(width: int, _height: int, *, detached: bool):
        return Helper(), tmp_path / str(width), (0, 0)

    def stop(_process: object, directory: Path) -> None:
        stopped.append(directory)
        if len(stopped) == 1:
            raise WebSkrapError("restore failed", code=ErrorCode.BROWSER_LAUNCH)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(display._helper, "start", start)
    monkeypatch.setattr(display._helper, "stop", stop)
    for width in (800, 1024):
        await (await display.VirtualDisplay.start(width, 600)).stop()

    with pytest.raises(WebSkrapError, match="restore failed"):
        display.release_idle()

    assert sorted(stopped) == [tmp_path / "1024", tmp_path / "800"]

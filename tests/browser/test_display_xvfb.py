from __future__ import annotations

import contextlib
import fcntl
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from webskrap import display
from webskrap.display import _xvfb, _xvfb_server
from webskrap.display._xvfb_server import DIRECTORY_PREFIX, LOCK_FILE
from webskrap.errors import ErrorCode, WebSkrapError

needs_xvfb = pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("Xvfb") is None,
    reason="needs Linux with Xvfb",
)
linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs Linux")

_OWNER = """
import asyncio, os, signal, sys
from webskrap.display import VirtualDisplay

async def main() -> None:
    mode = sys.argv[1]
    virtual = await VirtualDisplay.start(640, 480)
    print(virtual.directory, flush=True)
    if mode == "sigkill":
        os.kill(os.getpid(), signal.SIGKILL)
    if mode == "sigterm":
        os.kill(os.getpid(), signal.SIGTERM)
    if mode == "os_exit":
        os._exit(1)
    raise RuntimeError("owner failed without stopping the display")

asyncio.run(main())
"""

_HOLDER = (
    "import fcntl, os, sys, time\n"
    "fd = os.open(sys.argv[1], os.O_RDWR)\n"
    "fcntl.flock(fd, fcntl.LOCK_EX)\n"
    "print('ok', flush=True)\n"
    "time.sleep(60)\n"
)


def _cmdline(pid: int) -> bytes:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return b""


def _pids_using(directory: Path) -> list[int]:
    needle = str(directory).encode()
    return [
        int(entry.name)
        for entry in Path("/proc").iterdir()
        if entry.name.isdigit() and needle in _cmdline(int(entry.name))
    ]


def _kill_leftovers(directory: Path) -> None:
    for pid in _pids_using(directory):
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def _wait_until(condition: Callable[[], bool], timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


def _status_mask(pid: int, field: str) -> int:
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith(f"{field}:"):
            return int(line.split()[1], 16)
    raise AssertionError(f"{field} missing from /proc/{pid}/status")


def _xvfb_pid(directory: Path) -> int | None:
    executable = os.fsencode(shutil.which("Xvfb") or "Xvfb")
    for pid in _pids_using(directory):
        if _cmdline(pid).startswith(executable):
            return pid
    return None


def test_lock_held_is_false_for_a_missing_file(tmp_path: Path) -> None:
    assert _xvfb_server.lock_held(tmp_path / LOCK_FILE) is False


@linux_only
def test_lock_held_tracks_an_flock_on_another_descriptor(tmp_path: Path) -> None:
    path = tmp_path / LOCK_FILE
    path.touch()
    holder = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        assert _xvfb_server.lock_held(path) is True
    finally:
        os.close(holder)

    assert _xvfb_server.lock_held(path) is False


@linux_only
def test_sweep_removes_only_stale_owned_display_directories(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(_xvfb_server, "SWEEP_MIN_AGE_S", 0)
    stale = tmp_path / f"{DIRECTORY_PREFIX}stale"
    stale.mkdir()
    (stale / LOCK_FILE).touch()
    no_lock = tmp_path / f"{DIRECTORY_PREFIX}no-lock"
    no_lock.mkdir()
    held = tmp_path / f"{DIRECTORY_PREFIX}held"
    held.mkdir()
    (held / LOCK_FILE).touch()
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    (unrelated / LOCK_FILE).touch()
    target = tmp_path / "target-outside"
    target.mkdir()
    (target / LOCK_FILE).touch()
    link = tmp_path / f"{DIRECTORY_PREFIX}link"
    link.symlink_to(target, target_is_directory=True)

    holder = os.open(held / LOCK_FILE, os.O_RDWR)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        _xvfb_server.sweep(tmp_path)
    finally:
        os.close(holder)

    assert not stale.exists()
    assert no_lock.is_dir()
    assert held.is_dir()
    assert unrelated.is_dir()
    assert link.is_symlink()
    assert target.is_dir()


@linux_only
def test_sweep_keeps_a_fresh_display_directory(tmp_path: Path) -> None:
    fresh = tmp_path / f"{DIRECTORY_PREFIX}fresh"
    fresh.mkdir()
    (fresh / LOCK_FILE).touch()

    _xvfb_server.sweep(tmp_path)

    assert fresh.is_dir()


@needs_xvfb
@pytest.mark.parametrize("mode", ["sigkill", "sigterm", "os_exit", "unclosed_exception"])
def test_owner_exit_stops_its_temporary_display(tmp_path: Path, mode: str) -> None:
    owner = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", _OWNER, mode],
        env={**os.environ, "TMPDIR": str(tmp_path)},
        stdout=subprocess.PIPE,
    )
    directory: Path | None = None
    try:
        assert owner.stdout is not None
        directory = Path(owner.stdout.readline().decode().strip())
        owner.wait(timeout=10)

        assert _wait_until(lambda: not _pids_using(directory) and not directory.exists())
    finally:
        owner.kill()
        if directory is not None:
            _kill_leftovers(directory)


@needs_xvfb
async def test_killed_helper_lets_xvfb_die_and_stop_removes_the_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    virtual = await display.VirtualDisplay.start(640, 480)
    directory = virtual.directory
    try:
        xvfb = _xvfb_pid(directory)
        assert xvfb is not None

        os.kill(virtual.pid, signal.SIGKILL)

        assert _wait_until(lambda: _xvfb_pid(directory) is None, timeout=5)
        assert directory.exists()
        assert _xvfb_server.lock_held(directory / LOCK_FILE) is False

        await virtual.stop()

        assert not directory.exists()
    finally:
        _kill_leftovers(directory)


@needs_xvfb
def test_xvfb_is_not_launched_with_a_blocked_sigterm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    launched: list[tuple[subprocess.Popen[bytes], int, Path]] = []

    def launch_with_blocked_sigterm() -> None:
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        launched.append(_xvfb_server.launch(shutil.which("Xvfb") or "Xvfb", 640, 480))

    worker = threading.Thread(target=launch_with_blocked_sigterm)
    worker.start()
    worker.join(30)
    assert launched, "Xvfb did not launch"
    process, _number, directory = launched[0]
    try:
        assert not _status_mask(process.pid, "SigBlk") & (1 << (signal.SIGTERM - 1))

        assert _xvfb_server.terminate(process)
        shutil.rmtree(directory)

        assert not directory.exists()
    finally:
        _kill_leftovers(directory)


@needs_xvfb
async def test_detached_display_outlives_its_opener_until_stop_detached(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    virtual = await display.VirtualDisplay.start(640, 480, detached=True)
    directory = virtual.directory
    try:
        assert _xvfb_server.lock_held(directory / LOCK_FILE) is True

        display.stop_detached(virtual.pid, directory)
        virtual._process.wait(timeout=5)

        assert _pids_using(directory) == []
        assert not directory.exists()
    finally:
        _kill_leftovers(directory)


@linux_only
def test_stop_detached_keeps_files_while_an_unrelated_process_holds_the_lock(
    tmp_path: Path,
) -> None:
    directory = tmp_path / f"{DIRECTORY_PREFIX}held"
    directory.mkdir()
    lock = directory / LOCK_FILE
    lock.touch()
    holder = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", _HOLDER, str(lock)], stdout=subprocess.PIPE
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == b"ok"

        with pytest.raises(WebSkrapError) as excinfo:
            display.stop_detached(holder.pid, directory)

        assert excinfo.value.code is ErrorCode.BROWSER_LAUNCH
        assert holder.poll() is None
        assert directory.is_dir()
    finally:
        holder.kill()
        holder.wait(5)


@linux_only
async def test_missing_helper_startup_reports_xvfb_and_leaves_no_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    false = shutil.which("false")
    if false is None:
        pytest.skip("needs a false executable")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(_xvfb.shutil, "which", lambda _name: false)

    with pytest.raises(WebSkrapError, match="Xvfb") as excinfo:
        await display.VirtualDisplay.start(640, 480)

    assert excinfo.value.code is ErrorCode.BROWSER_LAUNCH
    assert not any(tmp_path.glob(f"{DIRECTORY_PREFIX}*"))

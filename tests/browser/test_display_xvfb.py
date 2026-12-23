from __future__ import annotations

import contextlib
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from webskrap import display
from webskrap.display import _xvfb, _xvfb_server
from webskrap.display._xvfb_server import DIRECTORY_PREFIX, LOCK_FILE, write_cookie_file
from webskrap.errors import ErrorCode, WebSkrapError

needs_xvfb = pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("Xvfb") is None,
    reason="needs Linux with Xvfb",
)

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs Linux")


@needs_xvfb
@pytest.mark.skipif(shutil.which("xprop") is None, reason="needs xprop to read the root window")
@pytest.mark.parametrize("detached", [False, True])
async def test_work_area_outlives_the_connection_that_set_it(detached: bool) -> None:
    virtual = await display.VirtualDisplay.start(
        640, 480, detached=detached, work_area=(0, 32, 640, 448)
    )
    try:
        for _ in range(2):
            seen = subprocess.run(  # noqa: S603
                [shutil.which("xprop") or "xprop", "-root", "_NET_WORKAREA"],
                env={**os.environ, **virtual.env},
                capture_output=True,
                text=True,
                check=True,
            )
            assert seen.stdout.strip() == "_NET_WORKAREA(CARDINAL) = 0, 32, 640, 448"
    finally:
        await virtual.stop()


@needs_xvfb
def test_refused_work_area_stops_the_display(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[subprocess.Popen[bytes]] = []
    spawn = _xvfb_server._spawn

    def recorded(*args: Any) -> subprocess.Popen[bytes]:
        started.append(spawn(*args))
        return started[-1]

    monkeypatch.setattr(_xvfb_server, "_spawn", recorded)
    monkeypatch.setattr(_xvfb_server, "write_cookie_file", _write_another_cookie)

    with pytest.raises(_xvfb_server.LaunchError, match="work area: connection refused"):
        _xvfb_server.launch(shutil.which("Xvfb") or "Xvfb", 640, 480, work_area=(0, 32, 640, 448))

    assert started[0].poll() is not None


@linux_only
def test_work_area_cookie_is_kept_from_another_process() -> None:
    number = 900_000 + os.getpid() % 90_000
    received: list[bytes] = []
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(f"\0/tmp/.X11-unix/X{number}")
        listener.listen()
        with pytest.raises(_xvfb_server.LaunchError, match="another process"):
            _xvfb_server._set_work_area(os.getpid() + 1, number, bytes(16), (0, 0, 1, 1))
        connection, _ = listener.accept()
        with connection:
            received.append(connection.recv(64))

    assert received == [b""]


def _write_another_cookie(path: Path, _cookie: bytes) -> None:
    write_cookie_file(path, bytes(16))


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

_DETACHED_OPENER = """
import asyncio
from webskrap.display import VirtualDisplay

async def main() -> None:
    virtual = await VirtualDisplay.start(640, 480, detached=True)
    print(virtual.pid, virtual.directory, flush=True)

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
    auth = os.fsencode(directory / "Xauthority")
    return [
        int(entry.name)
        for entry in Path("/proc").iterdir()
        if entry.name.isdigit() and auth in _cmdline(int(entry.name)).split(b"\0")
    ]


def _is_display_directory(directory: Path, root: Path) -> bool:
    return (
        directory.is_absolute()
        and directory.name.startswith(DIRECTORY_PREFIX)
        and directory.parent == root
    )


def _kill_leftovers(directory: Path, root: Path) -> None:
    if not _is_display_directory(directory, root):
        return
    for pid in _pids_using(directory):
        if not _xvfb._is_display(pid, directory):
            continue
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def _wait_until(condition: Callable[[], bool], timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


def _fake_xvfb(name: Path, script: str, auth: Path) -> subprocess.Popen[bytes]:
    # Python started through a symlink does not keep that argv[0] on every build; bash sets it.
    return subprocess.Popen(  # noqa: S603
        ["bash", "-c", 'exec -a "$0" bash -c "$1" -auth "$2"', str(name), script, str(auth)],  # noqa: S607
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )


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


def _xvfb_alive(pid: int) -> bool:
    argv0 = _cmdline(pid).split(b"\0", 1)[0]
    return os.path.basename(argv0) == b"Xvfb"


def test_lock_held_is_false_for_a_missing_file(tmp_path: Path) -> None:
    assert _xvfb_server.lock_held(tmp_path / LOCK_FILE) is False


@linux_only
def test_lock_held_tracks_an_flock_on_another_descriptor(tmp_path: Path) -> None:
    import fcntl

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
    import fcntl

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
        line = owner.stdout.readline().decode().strip()
        candidate = Path(line)
        if not _is_display_directory(candidate, tmp_path):
            owner.wait(timeout=10)
            msg = f"owner printed no display directory (line={line!r}, exit={owner.returncode})"
            raise AssertionError(msg)
        directory = candidate
        owner.wait(timeout=10)

        assert _wait_until(lambda: not _pids_using(directory) and not directory.exists())
    finally:
        owner.kill()
        if directory is not None:
            _kill_leftovers(directory, tmp_path)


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
        assert _wait_until(lambda: not _xvfb_server.lock_held(directory / LOCK_FILE), timeout=5)

        await virtual.stop()

        assert not directory.exists()
    finally:
        _kill_leftovers(directory, tmp_path)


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
        _kill_leftovers(directory, tmp_path)


@needs_xvfb
def test_detached_display_outlives_its_opener_until_stop_detached(tmp_path: Path) -> None:
    opener = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", _DETACHED_OPENER],
        env={**os.environ, "TMPDIR": str(tmp_path)},
        stdout=subprocess.PIPE,
    )
    pid: int | None = None
    directory: Path | None = None
    try:
        assert opener.stdout is not None
        line = opener.stdout.readline().decode().strip()
        pid_text, _, raw_directory = line.partition(" ")
        candidate = Path(raw_directory)
        if not pid_text.isdigit() or not _is_display_directory(candidate, tmp_path):
            msg = f"opener printed no detached display (line={line!r}, exit={opener.poll()})"
            raise AssertionError(msg)
        pid, directory = int(pid_text), candidate
        assert opener.wait(timeout=10) == 0

        assert _xvfb_alive(pid), "detached Xvfb died with its opener"
        assert _xvfb_server.lock_held(directory / LOCK_FILE) is True
        assert (directory / "Xauthority").exists()

        display.stop_detached(pid, directory)

        assert _wait_until(lambda: not _xvfb_alive(pid), timeout=5)
        assert not directory.exists()
    finally:
        opener.kill()
        opener.wait(timeout=5)
        if directory is not None:
            _kill_leftovers(directory, tmp_path)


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


@linux_only
def test_unopenable_lock_file_counts_as_held_so_sweep_keeps_the_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root opens files regardless of their mode")
    monkeypatch.setattr(_xvfb_server, "SWEEP_MIN_AGE_S", 0)
    directory = tmp_path / f"{DIRECTORY_PREFIX}unreadable"
    directory.mkdir()
    lock = directory / LOCK_FILE
    lock.touch()
    lock.chmod(0o000)
    try:
        assert _xvfb_server.lock_held(lock) is True
        _xvfb_server.sweep(tmp_path)
        assert directory.is_dir()
    finally:
        lock.chmod(0o600)


@needs_xvfb
async def test_display_starts_when_descriptors_exceed_select_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard < 1200:
        pytest.skip("needs a hard RLIMIT_NOFILE of at least 1200")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, 1200), hard))
    held: list[int] = []
    try:
        while not held or held[-1] < 1100:
            held.append(os.open(os.devnull, os.O_RDONLY))
        virtual = await display.VirtualDisplay.start(640, 480)
        await virtual.stop()
    finally:
        for fd in held:
            os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))

    assert not any(tmp_path.glob(f"{DIRECTORY_PREFIX}*"))


@linux_only
def test_stop_detached_ignores_a_process_whose_auth_path_only_extends_the_directory(
    tmp_path: Path,
) -> None:
    directory = tmp_path / f"{DIRECTORY_PREFIX}abc"
    directory.mkdir()
    longer_dir = tmp_path / f"{DIRECTORY_PREFIX}abcd"
    decoy = _fake_xvfb(
        tmp_path / "Xvfb",
        "echo ok; while :; do read -r -t 1 _ || :; done",
        longer_dir / "Xauthority",
    )
    try:
        assert decoy.stdout is not None
        assert decoy.stdout.readline() == b"ok\n"
        display.stop_detached(decoy.pid, directory)
        assert decoy.poll() is None
    finally:
        decoy.kill()
        decoy.wait(timeout=5)

    assert not directory.exists()


@linux_only
def test_stop_detached_waits_for_a_killed_display_to_release_its_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(_xvfb, "_signal_pidfd", lambda pid, directory: False)
    monkeypatch.setattr(_xvfb, "STOP_TIMEOUT_S", 0.5)
    directory = tmp_path / f"{DIRECTORY_PREFIX}fallback"
    directory.mkdir()
    lock = directory / LOCK_FILE
    lock.touch()
    script = (
        f'trap "" TERM; exec 9<>"${{1%/*}}/{LOCK_FILE}"; flock 9; echo ok; '
        "while :; do read -r -t 1 _ || :; done"
    )
    holder = _fake_xvfb(tmp_path / "Xvfb", script, directory / "Xauthority")
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline() == b"ok\n"
        _xvfb.stop_detached(holder.pid, directory)
        holder.wait(timeout=5)
    finally:
        holder.kill()
        holder.wait(timeout=5)

    assert not directory.exists()


@linux_only
@pytest.mark.parametrize("missing", ["os.pidfd_open", "signal.pidfd_send_signal"])
def test_stop_detached_stops_the_display_on_a_python_without_pidfds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, missing: str
) -> None:
    directory = tmp_path / f"{DIRECTORY_PREFIX}nopidfd"
    directory.mkdir()
    server = _fake_xvfb(
        tmp_path / "Xvfb",
        "echo ok; while :; do read -r -t 1 _ || :; done",
        directory / "Xauthority",
    )
    try:
        assert server.stdout is not None
        assert server.stdout.readline() == b"ok\n"
        with monkeypatch.context() as patch:
            patch.delattr(missing, raising=False)
            display.stop_detached(server.pid, directory)
        assert not _xvfb_alive(server.pid)
    finally:
        server.kill()
        server.wait(timeout=5)

    assert not directory.exists()

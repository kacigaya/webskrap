"""The helper process that owns one temporary Linux Xvfb.

Imported by ``webskrap.display`` for its launch and sweep functions, and run as
a script, ``python -I -S _xvfb_server.py EXECUTABLE WIDTH HEIGHT OWNER_PID
[X Y WIDTH HEIGHT]`` (the last four are the work area), to keep a temporary
display alive only while its owner lives. Standard library only: the script runs
without the package on ``sys.path``.
"""

from __future__ import annotations

import ctypes
import json
import os
import secrets
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess  # nosec B404  # noqa: S404 - fixed argv for Xvfb, never a shell
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

START_TIMEOUT_S = 10.0
STOP_TIMEOUT_S = 5.0
DIRECTORY_PREFIX = "webskrap-display-"
LOCK_FILE = "xvfb.lock"
SWEEP_MIN_AGE_S = 60.0
# Xauthority family that matches any host; with an empty display number the
# entry matches whichever display Xvfb picks, so the file can be written
# before the server starts.
_FAMILY_WILD = 0xFFFF
_PR_SET_PDEATHSIG = 1
_UNSUPPORTED = "virtual display needs Linux with Xvfb"


class LaunchError(Exception):
    """Xvfb could not start; the message is user-facing."""


def write_cookie_file(path: Path, cookie: bytes) -> None:
    """Write a one-entry Xauthority file readable only by its owner."""
    fields = (b"", b"", b"MIT-MAGIC-COOKIE-1", cookie)
    entry = struct.pack(">H", _FAMILY_WILD) + b"".join(
        struct.pack(">H", len(field)) + field for field in fields
    )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(entry)


def launch(
    executable: str,
    width: int,
    height: int,
    *,
    work_area: tuple[int, ...] | None = None,
    die_with_parent: bool = False,
    owner_gone: Callable[[], bool] | None = None,
) -> tuple[subprocess.Popen[bytes], int, Path]:
    """Start a private Xvfb; return (process, display number, cookie directory).

    ``work_area`` is the x, y, width and height a desktop panel leaves free.
    """
    if sys.platform == "win32":
        raise LaunchError(_UNSUPPORTED)
    if owner_gone is not None and owner_gone():
        raise LaunchError("owner exited")
    import fcntl  # noqa: PLC0415 - Unix only, checked above

    directory = Path(tempfile.mkdtemp(prefix=DIRECTORY_PREFIX))
    read_fd = write_fd = lock_fd = -1
    process: subprocess.Popen[bytes] | None = None
    try:
        lock_fd = os.open(
            directory / LOCK_FILE,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        cookie = secrets.token_bytes(16)
        write_cookie_file(directory / "Xauthority", cookie)
        read_fd, write_fd = os.pipe()
        process = _spawn(executable, width, height, directory, (write_fd, lock_fd), die_with_parent)
        os.close(write_fd)
        write_fd = -1
        os.close(lock_fd)
        lock_fd = -1
        number = _read_display_number(read_fd, process, owner_gone)
        if work_area:
            _set_work_area(process.pid, number, cookie, work_area)
    except BaseException:
        if process is None or terminate(process):
            shutil.rmtree(directory, ignore_errors=True)
        raise
    finally:
        for fd in (read_fd, write_fd, lock_fd):
            if fd >= 0:
                os.close(fd)
    return process, number, directory


def _spawn(
    executable: str,
    width: int,
    height: int,
    directory: Path,
    pass_fds: tuple[int, int],
    die_with_parent: bool,
) -> subprocess.Popen[bytes]:
    """Start Xvfb with ``pass_fds`` inherited, optionally tied to this thread."""
    if sys.platform == "win32":
        raise LaunchError(_UNSUPPORTED)
    preexec = _die_with_parent(os.getpid()) if die_with_parent else None
    # Xvfb inherits the signal mask; a blocked SIGTERM would make it unstoppable.
    old_mask = signal.pthread_sigmask(signal.SIG_SETMASK, [])
    try:
        with (directory / "xvfb.log").open("wb") as log:
            # Fixed argv, no shell: the executable comes from PATH and every
            # other argument is a constant, an integer, or this directory.
            return subprocess.Popen(  # nosec B603  # noqa: S603
                [
                    executable,
                    "-displayfd",
                    str(pass_fds[0]),
                    "-screen",
                    "0",
                    f"{int(width)}x{int(height)}x24",
                    "-auth",
                    str(directory / "Xauthority"),
                    "-nolisten",
                    "tcp",
                    "-noreset",
                    # No -terminate: it would let any local user stop the
                    # server with one refused connection attempt.
                ],
                pass_fds=pass_fds,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
                preexec_fn=preexec,
            )
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)


def _die_with_parent(parent_pid: int) -> Callable[[], None]:
    """Build the child hook that SIGKILLs Xvfb when the forking thread exits."""
    if sys.platform == "win32":
        raise LaunchError(_UNSUPPORTED)
    # Loaded before fork: the child must not run import machinery.
    libc = ctypes.CDLL(None, use_errno=True)

    def hook() -> None:
        if libc.prctl(_PR_SET_PDEATHSIG, int(signal.SIGKILL)) != 0 or os.getppid() != parent_pid:
            os._exit(1)

    return hook


def terminate(process: subprocess.Popen[bytes]) -> bool:
    """SIGTERM, then SIGKILL after STOP_TIMEOUT_S. True once the process is reaped."""
    if process.poll() is not None:
        return True
    process.terminate()
    try:
        process.wait(timeout=STOP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        process.kill()
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=STOP_TIMEOUT_S)
    return process.poll() is not None


def lock_held(path: Path) -> bool:
    """True while some process holds an flock on path, or the file cannot be opened.

    False only if the file is missing. An unreadable lock may belong to a live
    display, so the caller must keep its directory.
    """
    if sys.platform == "win32":
        return False
    import fcntl  # noqa: PLC0415 - Unix only, checked above

    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        return False
    finally:
        os.close(fd)


def sweep(root: Path | None = None) -> None:
    """Delete stale display directories under root (default tempfile.gettempdir())."""
    if sys.platform != "linux":
        return
    uid = os.getuid()
    with suppress(OSError):
        for entry in (Path(tempfile.gettempdir()) if root is None else root).iterdir():
            if entry.name.startswith(DIRECTORY_PREFIX):
                with suppress(OSError):
                    if _is_stale(entry, uid):
                        shutil.rmtree(entry, ignore_errors=True)


def _is_stale(entry: Path, uid: int) -> bool:
    """True for an owned directory whose lock file is old enough and not held."""
    info = os.lstat(entry)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid:
        return False
    lock = entry / LOCK_FILE
    try:
        lock_info = os.lstat(lock)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(lock_info.st_mode) or time.time() - lock_info.st_mtime < SWEEP_MIN_AGE_S:
        return False
    return not lock_held(lock)


def _read_display_number(
    fd: int,
    process: subprocess.Popen[bytes],
    owner_gone: Callable[[], bool] | None,
) -> int:
    """Wait for Xvfb to write its display number to ``fd`` (it does when ready)."""
    if sys.platform == "win32":
        raise LaunchError(_UNSUPPORTED)
    os.set_blocking(fd, False)
    deadline = time.monotonic() + START_TIMEOUT_S
    received = b""
    while time.monotonic() < deadline:
        if owner_gone is not None and owner_gone():
            raise LaunchError("owner exited")
        try:
            chunk = os.read(fd, 32)
        except BlockingIOError:
            chunk = None
        if chunk:
            received += chunk
            if received.endswith(b"\n") and received.strip().isdigit():
                return int(received.strip())
        elif process.poll() is not None:
            msg = f"Xvfb exited during startup (status {process.returncode})"
            raise LaunchError(msg)
        time.sleep(0.02)
    msg = f"Xvfb did not report a display within {START_TIMEOUT_S:.0f}s"
    raise LaunchError(msg)


def _set_work_area(pid: int, number: int, cookie: bytes, work_area: tuple[int, ...]) -> None:
    """Set ``_NET_WORKAREA`` on the root window, as a desktop with a panel does.

    Chromium reads ``screen.availHeight`` and its siblings from it. Spoken over
    the X11 protocol, since xprop may be missing and Xlib exits the calling
    process on a lost connection. Xvfb needs ``-noreset`` to remember the
    property once this connection closes. Another user can own
    ``/tmp/.X11-unix``, so the cookie goes only to a socket held by ``pid``.
    """
    if sys.platform != "linux":
        raise LaunchError(_UNSUPPORTED)

    def read(size: int) -> bytes:
        data = b""
        while len(data) < size:
            chunk = connection.recv(size - len(data))
            if not chunk:
                raise ConnectionError("connection closed")
            data += chunk
        return data

    def reply() -> bytes:
        answer = read(32)
        if answer[0] != 1:
            raise ConnectionError(f"X error {answer[1]}")
        return answer

    protocol, name = b"MIT-MAGIC-COOKIE-1", b"_NET_WORKAREA"
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(START_TIMEOUT_S)
            path = f"/tmp/.X11-unix/X{number}"  # nosec B108  # noqa: S108 - X11's fixed path
            try:
                connection.connect(f"\0{path}")
            except OSError:
                connection.connect(path)
            peer = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if struct.unpack("3i", peer)[0] != pid:
                raise ConnectionError("another process holds the display socket")
            connection.sendall(
                struct.pack("<2sHHHH2x", b"l", 11, 0, len(protocol), len(cookie))
                + protocol.ljust(20, b"\0")
                + cookie
            )
            status, words = struct.unpack("<B5xH", read(8))
            setup = read(4 * words)
            if status != 1:
                raise ConnectionError("connection refused")
            vendor_length, formats = struct.unpack_from("<16xH3xB", setup)
            root = setup[32 + (vendor_length + 3) // 4 * 4 + 8 * formats :][:4]
            connection.sendall(struct.pack("<2H H2x16s", 16, 6, len(name), name))
            atom = reply()[8:12]
            connection.sendall(
                struct.pack("<2H4s4sIB3xI4I", 18, 10, root, atom, 6, 32, 4, *work_area)
                + struct.pack("<2H", 43, 1)
            )
            reply()
    except (OSError, struct.error) as exc:
        msg = f"Xvfb did not take the work area: {exc}"
        raise LaunchError(msg) from exc


def _report(message: dict[str, object]) -> None:
    """Write one JSON line to stdout; a closed pipe means the owner is gone."""
    with suppress(OSError):
        os.write(1, json.dumps(message).encode() + b"\n")


def _wait_for_stop(process: subprocess.Popen[bytes], owner_gone: Callable[[], bool]) -> None:
    """Return when stdin is readable (data or EOF), the owner exits, or Xvfb dies."""
    while process.poll() is None and not owner_gone():
        if select.select([0], [], [], 0.2)[0]:
            return


def main(argv: list[str]) -> int:
    """Run as the helper: start Xvfb, report it, and stop it when the owner goes."""
    if sys.platform == "win32":
        return 1
    executable, width, height, owner_pid = argv[0], int(argv[1]), int(argv[2]), int(argv[3])
    signal.pthread_sigmask(signal.SIG_SETMASK, [])
    # SIG_IGN on SIGCHLD auto-reaps children, so Popen.wait would fail.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, lambda _signum, _frame: sys.exit(0))

    def owner_gone() -> bool:
        return os.getppid() != owner_pid

    try:
        process, number, directory = launch(
            executable,
            width,
            height,
            work_area=tuple(int(value) for value in argv[4:]),
            die_with_parent=True,
            owner_gone=owner_gone,
        )
    except Exception as exc:
        _report({"error": str(exc)})
        return 1
    try:
        _report({"display": number, "directory": str(directory), "pid": process.pid})
        _wait_for_stop(process, owner_gone)
    finally:
        if terminate(process):
            shutil.rmtree(directory, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

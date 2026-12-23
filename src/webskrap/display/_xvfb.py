"""The Linux virtual display backend: a private Xvfb server.

The server is private to the session: it listens on no TCP port and requires
an MIT-MAGIC-COOKIE held in an owner-only file, so another local user cannot
connect to screenshot the page or inject input.

A temporary server is owned by a helper process (:mod:`webskrap.display._xvfb_server`)
that stops it when the owner exits. A detached server outlives its opener.
"""

from __future__ import annotations

import errno
import json
import os
import select
import shutil
import signal
import subprocess  # nosec B404  # noqa: S404 - fixed argv for the Xvfb helper, never a shell
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import NoReturn

from webskrap.display import _xvfb_server
from webskrap.display._xvfb_server import (
    DIRECTORY_PREFIX,
    LOCK_FILE,
    START_TIMEOUT_S,
    STOP_TIMEOUT_S,
    write_cookie_file,
)
from webskrap.errors import ErrorCode, WebSkrapError

__all__ = [
    "DIRECTORY_PREFIX",
    "START_TIMEOUT_S",
    "STOP_TIMEOUT_S",
    "start",
    "stop",
    "stop_detached",
    "write_cookie_file",
]

_MAX_REPORT_BYTES = 4096


def start(
    width: int,
    height: int,
    *,
    detached: bool = False,
    work_area: tuple[int, int, int, int] | None = None,
) -> tuple[subprocess.Popen[bytes], str, Path]:
    """Start a private Xvfb with one ``width`` x ``height`` 24-bit screen.

    ``work_area`` is the x, y, width and height a desktop panel leaves free.

    Returns the process that holds the display (the helper, or Xvfb itself when
    ``detached``), its ``DISPLAY`` value and its owner-only cookie directory.

    Raises:
        WebSkrapError: If Xvfb is not installed, or the server exits or does
            not become ready in time.
    """
    executable = shutil.which("Xvfb")
    if executable is None:
        msg = "virtual_display needs Xvfb. Install it (Debian/Ubuntu: apt install xvfb)"
        raise WebSkrapError(msg, code=ErrorCode.BROWSER_LAUNCH)
    _xvfb_server.sweep()
    if detached:
        try:
            process, number, directory = _xvfb_server.launch(
                executable, width, height, work_area=work_area
            )
        except _xvfb_server.LaunchError as exc:
            raise WebSkrapError(str(exc), code=ErrorCode.BROWSER_LAUNCH) from exc
        return process, f":{number}", directory
    helper = subprocess.Popen(  # nosec B603  # noqa: S603
        [
            sys.executable,
            "-I",
            "-S",
            str(Path(_xvfb_server.__file__).resolve()),
            executable,
            str(int(width)),
            str(int(height)),
            str(os.getpid()),
            *(str(int(value)) for value in work_area or ()),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        report = _read_report(helper)
        if report is None:
            _helper_failed("sent no valid report")
        if "error" in report:
            _helper_failed(str(report["error"]))
        display, directory, pid = report.get("display"), report.get("directory"), report.get("pid")
        if (
            type(display) is not int
            or display < 0
            or type(pid) is not int
            or type(directory) is not str
            or not Path(directory).is_absolute()
            or not Path(directory).name.startswith(DIRECTORY_PREFIX)
        ):
            _helper_failed("sent an invalid report")
    except BaseException:
        with suppress(WebSkrapError):
            stop(helper, None)
        raise
    return helper, f":{display}", Path(directory)


def stop(process: subprocess.Popen[bytes], directory: Path | None) -> None:
    """Stop a display and delete its cookie directory once its server is gone.

    Closing a helper's input makes it stop Xvfb and delete the directory itself.

    Raises:
        WebSkrapError: If the server does not stop; its files are kept.
    """
    if process.stdin is None:
        if _xvfb_server.terminate(process):
            if directory is not None:
                shutil.rmtree(directory, ignore_errors=True)
            return
        msg = f"Xvfb did not stop; display files kept at {directory}"
        raise WebSkrapError(msg, code=ErrorCode.BROWSER_LAUNCH)
    with suppress(OSError, ValueError):
        process.stdin.write(b"x")
    with suppress(OSError):
        process.stdin.close()
    if process.stdout is not None:
        process.stdout.close()
    try:
        process.wait(timeout=2 * STOP_TIMEOUT_S + 5)
    except subprocess.TimeoutExpired:
        msg = f"Xvfb helper did not stop; display files kept at {directory}"
        raise WebSkrapError(msg, code=ErrorCode.BROWSER_LAUNCH) from None
    if directory is not None and not _xvfb_server.lock_held(directory / LOCK_FILE):
        shutil.rmtree(directory, ignore_errors=True)


def stop_detached(pid: int, directory: Path) -> None:
    """Stop a display that outlived the process that started it.

    A persistent browser session keeps its display after the opening command
    exits. The directory is deleted only when its Xvfb no longer holds the lock.
    The lock gets up to STOP_TIMEOUT_S to clear: an exiting process loses its
    command line before its files close.

    Raises:
        WebSkrapError: If the display does not stop; its files are kept.
    """
    if sys.platform == "win32" or not directory.name.startswith(DIRECTORY_PREFIX):
        return
    if not _signal_pidfd(pid, directory):
        _signal_pid(pid, directory)
    lock = directory / LOCK_FILE
    deadline = time.monotonic() + STOP_TIMEOUT_S
    while _xvfb_server.lock_held(lock) and time.monotonic() < deadline:
        time.sleep(0.05)
    if _xvfb_server.lock_held(lock) or (not lock.exists() and _is_display(pid, directory)):
        msg = f"Xvfb did not stop; display files kept at {directory}"
        raise WebSkrapError(msg, code=ErrorCode.BROWSER_LAUNCH)
    shutil.rmtree(directory, ignore_errors=True)


def _signal_pidfd(pid: int, directory: Path) -> bool:
    """Signal ``pid`` through a pidfd opened before its identity is checked.

    Returns False when this kernel or Python build offers no pidfds, so the
    caller uses the PID.
    """
    if (
        sys.platform != "linux"
        or not hasattr(os, "pidfd_open")
        or not hasattr(signal, "pidfd_send_signal")
    ):
        return False
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return True
    except OSError as exc:
        if exc.errno in (errno.ENOSYS, errno.EPERM):
            return False
        raise
    try:
        if _is_display(pid, directory):
            for sig in (signal.SIGTERM, signal.SIGKILL):
                with suppress(ProcessLookupError):
                    signal.pidfd_send_signal(fd, sig)
                if _readable(fd, STOP_TIMEOUT_S):
                    break
        with suppress(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
    finally:
        os.close(fd)
    return True


def _signal_pid(pid: int, directory: Path) -> None:
    """Signal ``pid`` by number. Racy, so used only where pidfds are missing."""
    if sys.platform == "win32" or not _is_display(pid, directory):
        return
    with suppress(ProcessLookupError):
        os.kill(pid, signal.SIGTERM)
        if not _wait_stopped(pid, directory):
            os.kill(pid, signal.SIGKILL)
            _wait_stopped(pid, directory)


def _wait_stopped(pid: int, directory: Path) -> bool:
    """Poll until ``pid`` stops being the display; False if it outlives STOP_TIMEOUT_S."""
    deadline = time.monotonic() + STOP_TIMEOUT_S
    while _is_display(pid, directory):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def _is_display(pid: int, directory: Path) -> bool:
    """True while ``pid`` is the running Xvfb of ``directory``.

    The process that started the display, such as a long-lived MCP server,
    is its parent, so a stopped display stays a zombie until reaped. It is
    reaped here when this process is the parent, and a zombie's empty
    command line counts as stopped either way.
    """
    if sys.platform == "win32":
        return False
    with suppress(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)
    try:
        command = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    argv = command.split(b"\0")
    if os.path.basename(argv[0]) != b"Xvfb":
        return False
    auth = os.fsencode(directory / "Xauthority")
    return any(argv[i] == b"-auth" and argv[i + 1] == auth for i in range(len(argv) - 1))


def _readable(fd: int, timeout_s: float) -> bool:
    """True when ``fd`` becomes readable within ``timeout_s``; poll has no FD_SETSIZE limit."""
    if sys.platform == "win32":
        return False
    poller = select.poll()
    poller.register(fd, select.POLLIN)
    return bool(poller.poll(timeout_s * 1000))


def _read_report(helper: subprocess.Popen[bytes]) -> dict[str, object] | None:
    """Return the helper's one-line JSON report, or None on EOF, timeout or bad JSON."""
    if helper.stdout is None:
        return None
    fd = helper.stdout.fileno()
    deadline = time.monotonic() + START_TIMEOUT_S + STOP_TIMEOUT_S
    line = b""
    while not line.endswith(b"\n") and len(line) < _MAX_REPORT_BYTES:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not _readable(fd, remaining):
            return None
        chunk = os.read(fd, _MAX_REPORT_BYTES - len(line))
        if not chunk:
            return None
        line += chunk
    try:
        report = json.loads(line)
    except ValueError:
        return None
    return report if isinstance(report, dict) else None


def _helper_failed(reason: str) -> NoReturn:
    msg = f"Xvfb helper: {reason}"
    raise WebSkrapError(msg, code=ErrorCode.BROWSER_LAUNCH)

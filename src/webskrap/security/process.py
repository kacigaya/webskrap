"""Process identity, so a recorded PID is never signalled as another process.

A PID recorded in a state file can belong to an unrelated process by the time
it is stopped or reaped. Reading another process's command line needs
undocumented NT calls, so on Windows the process start time identifies it
instead.
"""

from __future__ import annotations

import subprocess  # nosec B404  # noqa: S404 - fixed argv, never a shell
import sys
from datetime import UTC, datetime, timedelta

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


def windows_process_start(pid: int) -> datetime | None:
    """Return when a live Windows process started, or None if it is gone."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return None
        if exit_code.value != _STILL_ACTIVE:
            return None
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not kernel32.GetProcessTimes(
            handle, *map(ctypes.byref, (created, exited, kernel, user))
        ):
            return None
    finally:
        kernel32.CloseHandle(handle)
    ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
    # FILETIME counts 100 ns intervals since 1601-01-01 UTC.
    return datetime(1601, 1, 1, tzinfo=UTC) + timedelta(microseconds=ticks // 10)


def ps_command(pid: int) -> bytes | None:
    """Return a process's full command line from ``ps``, or None if it is gone."""
    # Fixed argv, no shell; the PID is an int the caller recorded.
    result = subprocess.run(  # nosec B603  # noqa: S603
        ["/bin/ps", "-ww", "-o", "command=", "-p", str(pid)],
        capture_output=True,
        check=False,
    )
    return result.stdout if result.returncode == 0 else None

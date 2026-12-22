"""A private virtual display, so a "headless" run can be a real headed browser.

Headless Chrome announces itself: ``HeadlessChrome`` in the user agent, plus
the flags headless automation adds (hidden scrollbars, forced
hover/pointer types). Rewriting the user agent with ``--user-agent`` makes
Chromium drop every high-entropy client hint, which no real browser does.
Running headed on an invisible screen avoids the whole class instead of
patching one token of it. No backend falls back to headless mode or to
``--screen-info``.

Each platform has its own backend behind :class:`VirtualDisplay`:

- Linux: a private Xvfb server (:mod:`webskrap.display._xvfb`). The browser
  reaches it through ``DISPLAY`` and ``XAUTHORITY``. A temporary server is
  owned by a helper (:mod:`webskrap.display._xvfb_server`) that stops it when
  its owner exits.
- macOS: a CoreGraphics ``CGVirtualDisplay`` (:mod:`webskrap.display._macos`).
- Windows: one monitor of the open-source Virtual Display Driver, an IddCx
  driver an administrator installs (:mod:`webskrap.display._windows`).

On macOS and Windows a helper process (:mod:`webskrap.display._helper`) holds
the display, so it outlives the command that opened a persistent session,
and the browser window is placed on it with ``--window-position``. A
temporary Linux display has a helper too, which stops Xvfb when its owner
exits.

Adding or removing a macOS display makes the whole desktop blank for a
moment, so a stopped temporary macOS display waits :data:`IDLE_TIMEOUT_S`
for the next session of the same size before it is released.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import shutil
import subprocess  # nosec B404  # noqa: S404 - only types and a terminate call
import sys
import threading
from pathlib import Path

from anyio import CancelScope

from webskrap.display import _helper, _xvfb
from webskrap.display._xvfb import (
    DIRECTORY_PREFIX,
    START_TIMEOUT_S,
    STOP_TIMEOUT_S,
    write_cookie_file,
)
from webskrap.errors import ErrorCode, WebSkrapError

logger = logging.getLogger("webskrap.display")

#: Seconds a stopped temporary macOS display waits for reuse.
IDLE_TIMEOUT_S = 15.0
_idle: dict[tuple[int, int], list[tuple[VirtualDisplay, threading.Timer]]] = {}
_idle_lock = threading.Lock()

__all__ = [
    "DIRECTORY_PREFIX",
    "IDLE_TIMEOUT_S",
    "START_TIMEOUT_S",
    "STOP_TIMEOUT_S",
    "VirtualDisplay",
    "available",
    "place_window",
    "release_idle",
    "stop_detached",
    "write_cookie_file",
]


async def _stop_started(startup: asyncio.Future[VirtualDisplay], cancelled: BaseException) -> None:
    try:
        virtual_display = await startup
    except Exception:
        return
    await virtual_display.stop_after(cancelled)


async def _stop_once_started(
    startup: asyncio.Future[VirtualDisplay], cancelled: BaseException
) -> None:
    # Shielded and re-awaited: repeated cancels must not abandon the stop.
    with CancelScope(shield=True):
        cleanup = asyncio.ensure_future(_stop_started(startup, cancelled))
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue


class VirtualDisplay:
    """One running virtual display and what a browser needs to use it.

    Create with :meth:`start`; :meth:`stop` releases the display and removes
    its owner-only directory. Both are safe to call from async code. A
    process killed without running :meth:`stop` (SIGKILL) releases its
    display too. A temporary Linux Xvfb is stopped by its helper, and on macOS
    and Windows the helper notices that its owner is gone, unless the display
    was started ``detached``.
    """

    def __init__(
        self,
        process: subprocess.Popen[bytes],
        display: str,
        directory: Path,
        origin: tuple[int, int] = (0, 0),
    ) -> None:
        """Adopt a started display; use :meth:`start` rather than calling this."""
        self._process = process
        self.display = display
        self._directory = directory
        self.origin = origin
        self._reuse_size: tuple[int, int] | None = None

    @property
    def pid(self) -> int:
        """Return the process that holds the display: Xvfb if detached, else its helper."""
        return self._process.pid

    @property
    def directory(self) -> Path:
        """Return the owner-only directory of this display."""
        return self._directory

    @property
    def env(self) -> dict[str, str]:
        """Return the variables a browser needs: ``DISPLAY`` and ``XAUTHORITY`` on Linux."""
        if self.display.startswith(":"):
            return {"DISPLAY": self.display, "XAUTHORITY": str(self._directory / "Xauthority")}
        return {}

    @classmethod
    async def start(
        cls,
        width: int,
        height: int,
        *,
        detached: bool = False,
        work_area: tuple[int, int, int, int] | None = None,
    ) -> VirtualDisplay:
        """Start a private ``width`` x ``height`` display on this host.

        Args:
            width: Screen width in pixels.
            height: Screen height in pixels.
            detached: Keep the display after this process exits, for a
                persistent browser session. A detached Linux Xvfb outlives it;
                a temporary one does not.
            work_area: The x, y, width and height a desktop panel leaves
                free, in pixels. Linux only: macOS and Windows have their own.

        Raises:
            WebSkrapError: ``browser_launch`` if this host cannot provide a
                display, or it does not become ready in time.
        """
        # A Future, not a Task: asyncio.run cancels all Tasks at shutdown.
        startup = asyncio.get_running_loop().run_in_executor(
            None, functools.partial(cls._start, width, height, detached, work_area)
        )
        try:
            return await asyncio.shield(startup)
        except asyncio.CancelledError as cancelled:
            await _stop_once_started(startup, cancelled)
            raise

    @classmethod
    def _start(
        cls,
        width: int,
        height: int,
        detached: bool = False,
        work_area: tuple[int, int, int, int] | None = None,
    ) -> VirtualDisplay:
        if sys.platform.startswith("linux"):
            process, display, directory = _xvfb.start(
                width, height, detached=detached, work_area=work_area
            )
            return cls(process, display, directory)
        reusable = sys.platform == "darwin" and not detached
        if reusable and (idle := _take_idle(width, height)) is not None:
            return idle
        if sys.platform in ("darwin", "win32"):
            process, directory, origin = _helper.start(width, height, detached=detached)
            started = cls(process, f"{sys.platform}:{origin[0]},{origin[1]}", directory, origin)
            if reusable:
                started._reuse_size = (width, height)
            return started
        msg = "virtual_display needs Linux, macOS or Windows; use headless or headed mode here"
        raise WebSkrapError(msg, code=ErrorCode.BROWSER_LAUNCH)

    def window_args(self, args: list[str], width: int, height: int) -> list[str]:
        """Return ``args`` with the browser window placed on this display."""
        if self.display.startswith(":"):
            return args
        return place_window(args, self.origin, width, height)

    async def stop(self) -> None:
        """Release the display and delete its directory. Idempotent."""
        await asyncio.to_thread(self._stop)

    async def stop_after(self, error: BaseException) -> None:
        """Stop while ``error`` propagates; a cleanup failure becomes a note on ``error``."""
        try:
            await self.stop()
        except Exception as cleanup:
            error.add_note(str(cleanup))

    def _stop(self) -> None:
        if self._reuse_size is not None and self._process.poll() is None:
            with _idle_lock:
                idle = _idle.setdefault(self._reuse_size, [])
                if all(display is not self for display, _ in idle):
                    timer = threading.Timer(IDLE_TIMEOUT_S, self._release_if_idle)
                    timer.daemon = True
                    idle.append((self, timer))
                    timer.start()
            return
        self._release()

    def _release_if_idle(self) -> None:
        with _idle_lock:
            idle = _idle.get(self._reuse_size or (0, 0), [])
            entry = next((e for e in idle if e[0] is self), None)
            if entry is None:
                return
            idle.remove(entry)
        try:
            self._release()
        except Exception:
            logger.warning("idle virtual display cleanup failed", exc_info=True)

    def _release(self) -> None:
        if self.display.startswith(":"):
            _xvfb.stop(self._process, self._directory)
        else:
            _helper.stop(self._process, self._directory)


def _take_idle(width: int, height: int) -> VirtualDisplay | None:
    with _idle_lock:
        idle = _idle.get((width, height), [])
        while idle:
            display, timer = idle.pop()
            timer.cancel()
            if display._process.poll() is None:  # noqa: SLF001 - same module
                return display
    return None


def release_idle() -> None:
    """Release every display waiting for reuse now, instead of after the timeout."""
    with _idle_lock:
        entries = [entry for idle in _idle.values() for entry in idle]
        _idle.clear()
    failure: Exception | None = None
    for display, timer in entries:
        timer.cancel()
        try:
            display._release()  # noqa: SLF001 - same module
        except Exception as exc:
            failure = failure or exc
    if failure is not None:
        raise failure


def place_window(args: list[str], origin: tuple[int, int], width: int, height: int) -> list[str]:
    """Move the window flags in ``args`` onto a screen whose top-left is ``origin``.

    A ``--window-position`` counts from the virtual screen's corner, as it
    does on an Xvfb screen. Without one the window fills the screen.

    Raises:
        WebSkrapError: ``usage`` if a ``--window-position`` is not two integers.
    """
    left, top = origin
    placed: list[str] = []
    positioned = sized = False
    for arg in args:
        if arg.startswith("--window-position="):
            try:
                x, y = (int(value) for value in arg.split("=", 1)[1].split(","))
            except ValueError:
                msg = f"{arg} needs two integers, as in --window-position=0,0"
                raise WebSkrapError(msg, code=ErrorCode.USAGE) from None
            arg = f"--window-position={left + x},{top + y}"
            positioned = True
        sized = sized or arg.startswith("--window-size=")
        placed.append(arg)
    if not positioned:
        placed.append(f"--window-position={left},{top}")
    if not sized:
        placed.append(f"--window-size={width},{height}")
    return placed


def available() -> bool:
    """True when this host can start a virtual display. Never raises."""
    if sys.platform.startswith("linux"):
        return shutil.which("Xvfb") is not None
    if sys.platform == "darwin":
        from webskrap.display import _macos

        return _macos.available()
    if sys.platform == "win32":
        from webskrap.display import _windows

        return _windows.available()
    return False


def stop_detached(pid: int, directory: Path) -> None:
    """Stop a display that outlived the process that started it.

    A persistent browser session keeps its display after the opening command
    exits. Only a directory this package created is touched, and a recycled
    PID is never killed.
    """
    if not directory.name.startswith(DIRECTORY_PREFIX):
        return
    if sys.platform.startswith("linux") and not _helper.is_helper_directory(directory):
        _xvfb.stop_detached(pid, directory)
    else:
        _helper.stop_detached(pid, directory)

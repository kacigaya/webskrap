"""Bounded, server-owned fetch sessions with explicit state sharing."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any, TypeVar
from uuid import uuid4

from anyio import CancelScope
from anyio.lowlevel import checkpoint_if_cancelled

from webskrap.config.models import SessionConfig
from webskrap.config.profile import BrowserProfile
from webskrap.errors import ErrorCode, WebSkrapError
from webskrap.scraping.client import WebSkrapClient
from webskrap.scraping.session import WebSkrapSession

logger = logging.getLogger("webskrap.fetch")
T = TypeVar("T")

MAX_FETCH_CONCURRENCY = 8
MAX_FETCH_SESSIONS = 8
POOL_IDLE_S = 30.0
_PER_CALL = {
    "navigation_timeout_ms",
    "decline_cookies",
    "solve_cloudflare",
    "solve_datadome",
    "solve_perimeterx",
    "solve_recaptcha",
}


@dataclass
class _Pool:
    config: SessionConfig
    profile: BrowserProfile
    active: int = 0
    unnamed: int = 0
    closing: bool = False
    expiry: asyncio.TimerHandle | None = None


@dataclass
class _NamedEntry:
    config: SessionConfig
    profile: BrowserProfile
    opening: asyncio.Task[tuple[WebSkrapSession, AsyncExitStack | None]]
    active: int = 0
    used: bool = False
    closing: asyncio.Task[None] | None = None


def _can_pool(config: SessionConfig) -> bool:
    return config.launch_headless and config.user_data_dir is None and config.storage_state is None


def _same_options(
    entry: _Pool | _NamedEntry, config: SessionConfig, profile: BrowserProfile
) -> bool:
    """True when ``entry`` was opened with ``profile`` and ``config`` minus per-call options."""
    options = config.model_dump(exclude=_PER_CALL)
    return entry.profile == profile and entry.config.model_dump(exclude=_PER_CALL) == options


async def _deny_downloads(session: WebSkrapSession) -> None:
    params: dict[str, str] = {"behavior": "deny"}
    if session._context_id is not None:
        params["browserContextId"] = session._context_id
    try:
        await session.browser.connection.send("Browser.setDownloadBehavior", params)
    except Exception as exc:
        raise WebSkrapError("could not disable downloads", code=ErrorCode.INTERNAL) from exc


class FetchRuntime:
    """Share Chromium across compatible fetches, with a separate context per name.

    Only named sessions share a browser context and persist after their last
    fetch. At most eight fetches run and eight named sessions stay open. A
    browser last used by an unnamed fetch stays open for :data:`POOL_IDLE_S`, so
    the next compatible fetch skips the launch; it still gets a fresh context.
    Only one idle browser is kept.
    """

    def __init__(self) -> None:
        """Set limits without launching a driver or browser."""
        self.client = WebSkrapClient()
        self._slots = asyncio.Semaphore(MAX_FETCH_CONCURRENCY)
        self._lock = asyncio.Lock()
        self._entries: dict[str, _NamedEntry] = {}
        self._pools: dict[str, _Pool] = {}
        self._cleanup: set[asyncio.Future[Any]] = set()
        self._closed = False

    def _ensure_open(self) -> None:
        """Raise a usage error once the runtime is closed."""
        if self._closed:
            raise WebSkrapError("fetch runtime is closed", code=ErrorCode.USAGE)

    @asynccontextmanager
    async def use(
        self, name: str | None, config: SessionConfig, profile: BrowserProfile
    ) -> AsyncIterator[WebSkrapSession]:
        """Borrow a context; reject changed options on a live named session."""
        if name is not None and (not name.strip() or len(name) > 128):
            raise WebSkrapError("session must contain 1-128 characters", code=ErrorCode.USAGE)
        async with self._slots:
            self._ensure_open()
            if name is None:
                async with self._use_unnamed(config, profile) as session:
                    await _deny_downloads(session)
                    yield session
                return
            async with self._lock:
                self._ensure_open()
                entry = self._entries.get(name)
                if entry is None:
                    if len(self._entries) >= MAX_FETCH_SESSIONS:
                        raise WebSkrapError(
                            "fetch session limit reached; use fetch_session_close first",
                            code=ErrorCode.USAGE,
                        )
                    saved_config = config.model_copy(deep=True)
                    saved_profile = profile.model_copy(deep=True)
                    entry = _NamedEntry(
                        saved_config,
                        saved_profile,
                        asyncio.create_task(self._open_named(name, saved_config, saved_profile)),
                    )
                    self._entries[name] = entry
                elif entry.closing:
                    raise WebSkrapError("fetch session is closing", code=ErrorCode.USAGE)
                elif not _same_options(entry, config, profile):
                    raise WebSkrapError(
                        "fetch session options changed; use fetch_session_close first",
                        code=ErrorCode.USAGE,
                    )
                entry.active += 1
            try:
                session, _ = await asyncio.shield(entry.opening)
                self._ensure_open()
                await _deny_downloads(session)
                entry.used = True
                yield session
            finally:
                with CancelScope(shield=True):
                    async with self._lock:
                        entry.active -= 1
                        closing = None
                        if not entry.used and entry.active == 0 and not self._closed:
                            closing = self._start_close(name, entry)
                    if closing is not None:
                        await asyncio.shield(closing)

    async def _open_named(
        self, name: str, config: SessionConfig, profile: BrowserProfile
    ) -> tuple[WebSkrapSession, AsyncExitStack | None]:
        if not _can_pool(config):
            return await self.client.session(f"_mcp_{name}", config=config, profile=profile), None
        async with AsyncExitStack() as stack:
            session = await stack.enter_async_context(self._use_pooled(config, profile, named=True))
            return session, stack.pop_all()

    @asynccontextmanager
    async def _use_unnamed(
        self, config: SessionConfig, profile: BrowserProfile
    ) -> AsyncIterator[WebSkrapSession]:
        if not _can_pool(config):
            async with self.client._temporary_session(
                "fetch", config=config, profile=profile
            ) as session:
                yield session
            return

        async with self._use_pooled(config, profile) as session:
            yield session

    @asynccontextmanager
    async def _use_pooled(
        self, config: SessionConfig, profile: BrowserProfile, *, named: bool = False
    ) -> AsyncIterator[WebSkrapSession]:
        async with self._lock:
            self._ensure_open()
            for candidate, entry in self._pools.items():
                if (
                    not entry.closing
                    and _same_options(entry, config, profile)
                    and self._alive(candidate)
                ):
                    name = candidate
                    break
            else:
                name = f"_fetch_{uuid4().hex}"
                entry = _Pool(config.model_copy(deep=True), profile.model_copy(deep=True))
                self._pools[name] = entry
            entry.active += 1
            entry.unnamed += not named
            if entry.expiry is not None:
                entry.expiry.cancel()
                entry.expiry = None

        try:
            owner = await self.client.session(name, config=entry.config, profile=entry.profile)
            cancelled = None
            creation = asyncio.create_task(
                owner.browser.connection.send(
                    "Target.createBrowserContext", {"disposeOnDetach": True}
                )
            )
            try:
                with CancelScope(shield=True):
                    while not creation.done():
                        try:
                            await asyncio.wait((creation,))
                        except asyncio.CancelledError as exc:
                            cancelled = exc
                context_id = creation.result()["browserContextId"]
            except BaseException:
                entry.closing = True
                if cancelled is not None:
                    raise cancelled from None
                raise
            session = WebSkrapSession(
                name=name,
                browser=owner.browser,
                config=config,
                profile=owner.profile,
                context_id=context_id,
                guard=owner.guard,
            )
            try:
                if cancelled is not None:
                    raise cancelled
                await checkpoint_if_cancelled()
                yield session
            finally:
                try:
                    await session.close()
                except BaseException as exc:
                    entry.closing = True
                    if not isinstance(exc, WebSkrapError):
                        raise
        finally:
            with CancelScope(shield=True):
                retired: list[str] = []
                async with self._lock:
                    entry.active -= 1
                    entry.unnamed -= not named
                    # Not at active == 0: a named session can hold the browser for hours.
                    owner = self.client._sessions.get(name)
                    if not named and not entry.unnamed and owner is not None and owner.guard:
                        owner.guard.forget()
                    if entry.active == 0:
                        keep = (
                            not named
                            and POOL_IDLE_S > 0
                            and not (entry.closing or self._closed)
                            and name in self.client._sessions
                        )
                        # Kept: it replaces the other idle browsers. Else only it goes.
                        for other, pool in list(self._pools.items()):
                            if pool.active == 0 and (pool is not entry if keep else pool is entry):
                                if pool.expiry is not None:
                                    pool.expiry.cancel()
                                del self._pools[other]
                                retired.append(other)
                        if keep:
                            entry.expiry = asyncio.get_running_loop().call_later(
                                POOL_IDLE_S, self._expire, name
                            )
                # A task of its own: a caller's cancellation must not stop a browser's close.
                closing = self._track(
                    asyncio.gather(
                        *(self.client.close_session(other) for other in retired),
                        return_exceptions=True,
                    )
                )
                closed = await asyncio.shield(closing)
                # Another idle pool's close error is not this fetch's failure.
                for other, result in zip(retired, closed, strict=True):
                    if other == name and isinstance(result, BaseException):
                        raise result

    def _alive(self, name: str) -> bool:
        """False when the pool's browser is known to have gone away."""
        session = self.client._sessions.get(name)
        return session is None or not session.browser.connection.closed

    def _track(self, work: Awaitable[T]) -> asyncio.Future[T]:
        """Run ``work`` as a task that :meth:`close` waits for."""
        task = asyncio.ensure_future(work)
        self._cleanup.add(task)
        task.add_done_callback(self._cleanup.discard)
        return task

    def _expire(self, name: str) -> None:
        self._track(self._close_idle(name))

    async def _close_idle(self, name: str) -> None:
        async with self._lock:
            pool = self._pools.get(name)
            if pool is None or pool.active:
                return
            del self._pools[name]
        with CancelScope(shield=True):
            try:
                await self.client.close_session(name)
            except Exception:
                # Nobody awaits this timer task, so its error is only logged.
                logger.exception("could not close idle fetch browser %s", name)

    async def close_session(self, name: str) -> bool:
        """Close an idle fetch session; refuse to interrupt active callers."""
        async with self._lock:
            entry = self._entries.get(name)
            if entry is None:
                return False
            if entry.active:
                raise WebSkrapError("fetch session is busy", code=ErrorCode.USAGE)
            if entry.closing:
                raise WebSkrapError("fetch session is closing", code=ErrorCode.USAGE)
            closing = self._start_close(name, entry)
        with CancelScope(shield=True):
            await asyncio.shield(closing)
        return True

    def _start_close(self, name: str, entry: _NamedEntry) -> asyncio.Task[None]:
        if entry.closing is None:
            entry.closing = asyncio.create_task(self._close_entry(name, entry))
        return entry.closing

    async def _close_entry(self, name: str, entry: _NamedEntry) -> None:
        # Keep the name reserved, without blocking unrelated session operations.
        with CancelScope(shield=True):
            try:
                results = await asyncio.gather(entry.opening, return_exceptions=True)
                opened = results[0]
                if not _can_pool(entry.config):
                    await self.client.close_session(f"_mcp_{name}")
                elif not isinstance(opened, BaseException) and opened[1] is not None:
                    await opened[1].aclose()
            finally:
                async with self._lock:
                    self._entries.pop(name, None)

    async def close(self) -> None:
        """Release all browsers and the driver when the server stops."""
        self._closed = True
        with CancelScope(shield=True):
            try:
                async with self._lock:
                    for pool in self._pools.values():
                        if pool.expiry is not None:
                            pool.expiry.cancel()
                    closing = [
                        self._start_close(name, entry) for name, entry in self._entries.items()
                    ]
                await asyncio.gather(*self._cleanup, return_exceptions=True)
                results = await asyncio.gather(*closing, return_exceptions=True)
                if error := next(
                    (result for result in results if isinstance(result, BaseException)), None
                ):
                    raise error
            finally:
                try:
                    await self.client.close()
                finally:
                    self._entries.clear()

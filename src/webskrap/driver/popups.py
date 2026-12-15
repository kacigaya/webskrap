"""Stop every page a guarded browser opens that WebSkrap did not create.

With the private-network guard on, the browser pauses each new page target
before it runs. A page WebSkrap created is resumed each time the browser
reports it. Any other page target is denied, then closed: its requests fail
under ``Fetch`` before it is resumed, so it never reaches a private host.
Closing a paused popup instead leaves the opening page's ``window.open`` call
waiting on it, so the input that opened it hangs.

A page target with no opener that arrives while WebSkrap is creating a page is
held until that creation finishes, since the reply may simply not have arrived.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any

from webskrap.driver.cdp import CDPConnection
from webskrap.errors import WebSkrapError


class PopupGate:
    """Decide the fate of each page target a guarded browser auto-attaches."""

    def __init__(self, connection: CDPConnection) -> None:
        """Start with no page created by WebSkrap and nothing held."""
        self._connection = connection
        self._own: set[str] = set()
        self._creating = 0
        self._held: dict[str, str] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    def attached(self, params: dict[str, Any]) -> None:
        """Resume a page WebSkrap created; hold or deny any other page."""
        info = params.get("targetInfo", {})
        target_id = str(info.get("targetId", ""))
        session_id = str(params["sessionId"])
        if target_id in self._own:
            self._spawn(self._send("Runtime.runIfWaitingForDebugger", session_id, None))
        elif info.get("openerId") is None and self._creating:
            self._held[target_id] = session_id
        else:
            self._spawn(self._deny(session_id, target_id))

    def creating(self) -> None:
        """Note that WebSkrap is about to create a page."""
        self._creating += 1

    def created(self, target_id: str) -> None:
        """Record a page WebSkrap created, and resume it if it already arrived."""
        self._own.add(target_id)
        session_id = self._held.pop(target_id, None)
        if session_id is not None:
            self._spawn(self._send("Runtime.runIfWaitingForDebugger", session_id, None))

    def finished(self) -> None:
        """Note that a creation ended; deny held pages once none is pending."""
        self._creating -= 1
        if self._creating == 0:
            for target_id, session_id in self._held.items():
                self._spawn(self._deny(session_id, target_id))
            self._held.clear()

    def forget(self, target_id: str) -> None:
        """Drop a page WebSkrap closed; the browser will not report it again."""
        self._own.discard(target_id)

    def adopt(self, target_id: str) -> None:
        """Treat a page the browser already had at launch as WebSkrap's own."""
        self._own.add(target_id)

    async def _deny(self, session_id: str, target_id: str) -> None:
        def fail(params: dict[str, Any]) -> None:
            failure = {"requestId": params["requestId"], "errorReason": "BlockedByClient"}
            self._spawn(self._send("Fetch.failRequest", session_id, failure))

        self._connection.on("Fetch.requestPaused", fail, session_id=session_id)
        await self._send("Fetch.enable", session_id, {"patterns": [{"urlPattern": "*"}]})
        await self._send("Runtime.runIfWaitingForDebugger", session_id, None)
        await self._send("Target.closeTarget", None, {"targetId": target_id})

    def _spawn(self, work: Any) -> None:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _send(
        self, method: str, session_id: str | None, params: dict[str, Any] | None
    ) -> None:
        with suppress(WebSkrapError):
            await self._connection.send(method, params or {}, session_id=session_id, timeout_s=5)

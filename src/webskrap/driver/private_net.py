"""Private-network guard: judge request hosts, and pick the isolation a browser needs.

Chromium 158 and later on ``chrome`` or ``chromium``, headless or on a virtual
display, blocks a public page's requests to private addresses by itself (Local
Network Access). Those browsers need only the page's ``Document`` requests
judged. Every other browser pauses each request and judges it.

A host is judged public only when every address it resolves to is public. A
name that does not resolve, times out or raises is not public either, but it
is not recorded as a private hop: the browser reports it as a navigation error.
"""

from __future__ import annotations

import asyncio
import ipaddress
import time
from enum import StrEnum
from urllib.parse import unquote, urlsplit

from webskrap.config.models import SessionConfig
from webskrap.security.urls import RESOLVE_TIMEOUT_S, host_is_blocked_literal, is_public_address

LOOKUP_TIMEOUT_S = RESOLVE_TIMEOUT_S
CACHE_TTL_S = 60.0
MAX_CACHED_HOSTS = 1024
LOCAL_NETWORK_ACCESS_MIN_MAJOR = 158


class Isolation(StrEnum):
    """How a browser keeps public pages away from private addresses."""

    LOCAL_NETWORK_ACCESS = "local_network_access"
    PAUSE_ALL = "pause_all"


def isolation_for(config: SessionConfig, product: str) -> Isolation:
    """Return the isolation for ``config`` on the browser that reported ``product``.

    ``product`` is the ``Browser.getVersion`` product string. An unreadable
    version, another channel or a headed run on a real display all pause every
    request.
    """
    name, _, version = product.partition("/")
    major = version.partition(".")[0]
    headless = config.headless or config.virtual_display
    if (
        config.channel in ("chrome", "chromium")
        and name in ("Chrome", "HeadlessChrome")
        and headless
        and major.isdigit()
        and int(major) >= LOCAL_NETWORK_ACCESS_MIN_MAJOR
    ):
        return Isolation.LOCAL_NETWORK_ACCESS
    return Isolation.PAUSE_ALL


async def _resolve(host: str) -> bool | None:
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None)
    except (OSError, ValueError):
        return None
    if not infos:
        return None
    return all(is_public_address(str(info[4][0])) for info in infos)


class PrivateNetGuard:
    """Judge request hosts for one browser, and record the main-frame hops it fails.

    ``blocked`` maps a page's target id to the first non-public URL its main
    frame reached. Sessions read and clear it; see ``WebSkrapSession.fetch``.
    """

    def __init__(self, isolation: Isolation) -> None:
        """Start with no hop recorded and no host looked up."""
        self.isolation = isolation
        self.blocked: dict[str, str] = {}
        self._lookups: dict[str, tuple[float, asyncio.Future[bool | None]]] = {}

    @property
    def pauses_all(self) -> bool:
        """True when every request is paused and judged, not only documents."""
        return self.isolation is Isolation.PAUSE_ALL

    async def allows(self, url: str, record: str | None) -> bool:
        """Return True when ``url`` may load; record ``url`` under ``record`` when non-public."""
        verdict = await self._verdict(url)
        if verdict is False and record is not None:
            self.blocked[record] = url
        return verdict is True

    def forget(self) -> None:
        """Drop every cached host verdict, so the next request looks its host up again."""
        self._lookups.clear()

    async def _verdict(self, url: str) -> bool | None:
        """Return True when public, False when non-public, None when unjudged."""
        try:
            parts = urlsplit(url)
            host = unquote(parts.hostname or "")
        except ValueError:
            return None
        if parts.scheme not in ("http", "https"):
            return True
        if not host:
            return None
        if host_is_blocked_literal(host):
            return False
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return await self._lookup(host.rstrip("."))
        return True

    def _remember(
        self, host: str, entry: tuple[float, asyncio.Future[bool | None]], now: float
    ) -> None:
        self._lookups.pop(host, None)
        for stale in [key for key, (expiry, _) in self._lookups.items() if expiry <= now]:
            del self._lookups[stale]
        while len(self._lookups) >= MAX_CACHED_HOSTS:
            del self._lookups[next(iter(self._lookups))]
        self._lookups[host] = entry

    async def _lookup(self, host: str) -> bool | None:
        now = time.monotonic()
        entry = self._lookups.get(host)
        if entry is None or entry[0] <= now:
            entry = (now + CACHE_TTL_S, asyncio.ensure_future(_resolve(host)))
            self._remember(host, entry, now)
        try:
            return await asyncio.wait_for(asyncio.shield(entry[1]), LOOKUP_TIMEOUT_S)
        except TimeoutError:
            return None

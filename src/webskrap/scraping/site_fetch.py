"""Read a URL's bytes through a helper page, for map discovery.

The helper is a blank document WebSkrap serves for the target origin, so no
page script runs and nothing navigates. A ``fetch()`` in an isolated world with
universal access reads the URL, and every request and redirect hop it makes
passes the caller's check, as well as the private-network guard when the
session has one.
"""

from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlsplit

from webskrap.config.models import SessionConfig
from webskrap.config.profile import BrowserProfile
from webskrap.driver import cdp_setup
from webskrap.driver.cdp import CDPPage
from webskrap.driver.cdp_setup import HopJudge
from webskrap.driver.launch import CDPBrowser
from webskrap.driver.private_net import PrivateNetGuard


class Session(Protocol):
    """The parts of a :class:`WebSkrapSession` that map discovery reads.

    Declared here rather than imported, so the session module can import the
    discovery code without a cycle.
    """

    config: SessionConfig
    profile: BrowserProfile
    browser: CDPBrowser
    guard: PrivateNetGuard | None
    _context_id: str | None


_READ_SCRIPT = """async ({ url, maxBytes }) => {
  try {
    const controller = new AbortController();
    const init = { credentials: 'include', cache: 'no-store', signal: controller.signal };
    const response = await fetch(url, init);
    const parts = [];
    let size = 0;
    let truncated = false;
    const reader = response.body ? response.body.getReader() : null;
    while (reader) {
      const { done, value } = await reader.read();
      if (done) break;
      const room = maxBytes - size;
      if (value.byteLength > room) {
        parts.push(value.subarray(0, room));
        size = maxBytes;
        truncated = true;
        controller.abort();
        break;
      }
      parts.push(value);
      size += value.byteLength;
    }
    const bytes = new Uint8Array(size);
    let offset = 0;
    for (const part of parts) {
      bytes.set(part, offset);
      offset += part.byteLength;
    }
    let binary = '';
    for (let i = 0; i < bytes.length; i += 0x8000) {
      binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
    }
    return {
      status: response.status,
      url: response.url,
      contentType: response.headers.get('content-type') || '',
      headers: Object.fromEntries(response.headers),
      base64: btoa(binary),
      truncated,
    };
  } catch (error) {
    return { error: 'network' };
  }
}"""


@dataclass(frozen=True)
class Resource:
    """What one read returned, or why it failed.

    ``error`` is None for a response. Otherwise it is a refusal code from the
    check, the private-network guard (``private_network``), or ``network``.
    """

    status: int | None = None
    url: str = ""
    content_type: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    truncated: bool = False
    error: str | None = None


async def read_resource(
    session: Session,
    url: str,
    *,
    max_bytes: int,
    check: HopJudge,
    timeout_s: float,
) -> Resource:
    """Read ``url`` into memory, up to ``max_bytes``, without navigating a page.

    Args:
        session: Session whose browser context and private-network guard apply.
        url: Absolute http or https URL on the origin the helper page opens.
        max_bytes: Bytes kept; a longer body is cut and marked ``truncated``.
        check: Judges every request and redirect hop; a refusal code fails it.
        timeout_s: Budget for the whole read.

    Raises:
        TimeoutError: If the read does not finish within ``timeout_s``.
    """
    refusals: list[str] = []

    async def judge(request_url: str) -> str | None:
        if session.guard is not None and not await session.guard.allows(request_url, None):
            refusal: str | None = "private_network"
        else:
            refusal = await check(request_url)
        if refusal is not None:
            refusals.append(refusal)
        return refusal

    parts = urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}/"
    expression = f"({_READ_SCRIPT})({json.dumps({'url': url, 'maxBytes': max_bytes})})"

    async def prepare(page: CDPPage) -> None:
        await page.send("Network.setBypassServiceWorker", {"bypass": True})
        await cdp_setup.apply_identity(page, session.config, session.profile)

    async with asyncio.timeout(timeout_s):
        async with cdp_setup.served_page(
            session.browser,
            origin,
            context_id=session._context_id,
            check=judge,
            credentials=cdp_setup.proxy_credentials(session.config),
            prepare=prepare,
        ) as page:
            world = await page.send(
                "Page.createIsolatedWorld",
                {
                    "frameId": page.target_id,
                    "worldName": "webskrap-read",
                    "grantUniveralAccess": True,
                },
            )
            reply = await page.send(
                "Runtime.evaluate",
                {
                    "expression": expression,
                    "contextId": world["executionContextId"],
                    "awaitPromise": True,
                    "returnByValue": True,
                },
            )
    if refusals:
        return Resource(error=refusals[0])
    value = reply.get("result", {}).get("value") or {}
    if "base64" not in value:
        return Resource(error="network")
    return Resource(
        status=value["status"],
        url=value["url"],
        content_type=value["contentType"],
        headers=value["headers"],
        body=base64.b64decode(value["base64"]),
        truncated=value["truncated"],
    )

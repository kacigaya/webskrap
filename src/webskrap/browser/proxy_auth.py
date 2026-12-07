"""Answer proxy authentication for a persistent session's browser.

Session actions attach over CDP and disconnect, so nobody would be there
when the proxy asks for credentials. :func:`webskrap.browser.browser_session.open_session`
starts this module as a detached process instead::

    python -m webskrap.browser.proxy_auth <port> <user-data-dir>

It reads ``{"username", "password"}`` from stdin, so the credentials never
reach a command line, an environment or a file. It enables ``Fetch`` on the
browser target, which covers every page, frame and worker, prints ``ready``,
and exits when the browser closes its DevTools socket.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from webskrap.driver import cdp_setup
from webskrap.driver.cdp import CDPConnection
from webskrap.driver.targets import devtools_path
from webskrap.driver.transport import WebSocketTransport


async def serve(port: int, user_data_dir: Path, credentials: tuple[str, str]) -> None:
    """Answer proxy challenges until the browser closes the connection."""
    path = devtools_path(user_data_dir, port)
    connection = CDPConnection(await WebSocketTransport.connect("127.0.0.1", port, path))
    connection.start()
    await cdp_setup.intercept(connection, None, credentials=credentials)
    print("ready", flush=True)
    sys.stdout.close()
    await connection.wait_closed()


if __name__ == "__main__":
    port, user_data_dir = int(sys.argv[1]), Path(sys.argv[2])
    login = json.loads(sys.stdin.readline())
    sys.stdin.close()
    asyncio.run(serve(port, user_data_dir, (login["username"], login["password"])))

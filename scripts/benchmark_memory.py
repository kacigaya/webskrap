"""Chrome memory suite: PSS of whole process trees under fixed loopback workloads.

Each scenario runs the same public calls on any tree, so one script records both sides:
    python scripts/benchmark_memory.py run --out after.json
    PYTHONPATH=/path/to/baseline/src python scripts/benchmark_memory.py run --out before.json

A sample adds ``Pss`` and ``SwapPss`` of every process of the browsers this run started:
its descendants, and the crashpad handlers, which are reparented to init. Runs take a
host-wide lock, because two benchmarks at once would share Chrome's file pages and lower
each other's PSS. Linux only.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import json
import os
import statistics
import struct
import sys
import tempfile
import threading
import time
import zlib
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import benchmark_perf as perf

SETTLE_S = 3.0
SAMPLE_S = 0.1
SESSIONS = 8
ROUNDS = 3
CANCELLED = 20
MARKER = "WEBSKRAP_BENCHMARK_MEMORY"
LOCK = Path(tempfile.gettempdir()) / "webskrap-benchmark-memory.lock"


def _png(shade: int, width: int = 1280, height: int = 720) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    row = b"\0" + bytes((shade, x * 255 // width)[i % 2] for x in range(width) for i in range(3))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    pixels = zlib.compress(row * height, 1)
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    )


IMAGES = [_png(shade * 20) for shade in range(8)]
RICH = (
    "<!doctype html><html><head><title>Rich</title></head><body><main>"
    + "".join(f'<img src="/rich/{i}.png" width="640">' for i in range(len(IMAGES)))
    + perf._ITEMS
    + "</main><script>window.rows = Array.from({length: 50000}, (_, i) => "
    "({id: i, name: 'row ' + i, tags: [i, i + 1]}));</script></body></html>"
)


class Handler(perf._Handler):
    """The latency suite's site plus a page with decoded images and a JS heap."""

    def do_GET(self) -> None:  # noqa: N802 (stdlib naming)
        path = self.path.partition("?")[0]
        if not path.startswith("/rich"):
            super().do_GET()
            return
        image = path != "/rich"
        body = IMAGES[int(path[6:-4])] if image else RICH.encode()
        self.send_response(200)
        self.send_header("Content-Type", "image/png" if image else "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(body)


def processes() -> dict[int, tuple[int, str]]:
    """Map each PID to its parent and command line."""
    table = {}
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            with contextlib.suppress(OSError, IndexError, ValueError):
                stat = Path("/proc", entry, "stat").read_text().rpartition(")")[2].split()
                line = Path("/proc", entry, "cmdline").read_bytes().replace(b"\0", b" ")
                table[int(entry)] = int(stat[1]), line.decode(errors="replace")
    return table


def _is_browser(line: str) -> bool:
    program = line.partition(" ")[0]
    return "chrom" in program.lower() or "Xvfb" in program


def _has_marker(pid: int) -> bool:
    with contextlib.suppress(OSError):
        return f"{MARKER}={os.getpid()}".encode() in Path("/proc", str(pid), "environ").read_bytes()
    return False


def browser_processes() -> dict[int, str]:
    """Return every browser process this run started, including reparented ones."""
    table = processes()
    children: dict[int, list[int]] = {}
    for pid, (parent, _) in table.items():
        children.setdefault(parent, []).append(pid)
    found, queue = {}, [os.getpid()]
    while queue:
        pid = queue.pop()
        queue.extend(children.get(pid, []))
        if pid in table and _is_browser(table[pid][1]):
            found[pid] = table[pid][1]
    # Crashpad handlers are reparented to init, but keep this run's environment.
    for pid, (_, line) in table.items():
        if pid not in found and "crashpad" in line.partition(" ")[0] and _has_marker(pid):
            found[pid] = line
    return found


def memory_mb(pid: int) -> dict[str, float]:
    """Return one process's PSS with swap, and its anonymous, file and private parts."""
    fields = dict.fromkeys(("Pss", "SwapPss", "Pss_Anon", "Pss_File", "Pss_Shmem"), 0.0)
    private = 0
    with contextlib.suppress(OSError, ValueError):
        for line in Path("/proc", str(pid), "smaps_rollup").read_text().splitlines():
            name, _, rest = line.partition(":")
            if name in fields:
                fields[name] = int(rest.split()[0]) / 1024
            elif name in {"Private_Clean", "Private_Dirty"}:
                private += int(rest.split()[0])
    return {**fields, "total": fields["Pss"] + fields["SwapPss"], "private": private / 1024}


def role(line: str) -> str:
    """Name a Chromium process by its type and utility service."""
    if "Xvfb" in line:
        return "xvfb"
    if "crashpad" in line.partition(" ")[0]:
        return "crashpad"
    words = dict(part.partition("=")[::2] for part in line.split() if part.startswith("--"))
    kind = words.get("--type", "browser")
    if kind == "renderer" and "--top-chrome-webui" in words:
        return "renderer:webui"
    service = words.get("--utility-sub-type", "").partition(".")[0]
    return f"{kind}:{service}" if service else kind


class Sampler:
    """Samples the total every :data:`SAMPLE_S` in a thread, for peak and average."""

    def __init__(self) -> None:
        self.samples: list[float] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            self.samples.append(sum(memory_mb(pid)["total"] for pid in browser_processes()))
            self._stop.wait(SAMPLE_S)

    def __enter__(self) -> Sampler:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join()


class Recorder:
    def __init__(self, launch_args: list[str], share_browser: bool) -> None:
        self.client_options = {"share_browser": True} if share_browser else {}
        self.launch_args = launch_args
        self.metrics: dict[str, list[float]] = {}
        self.breakdown: dict[str, dict[str, dict[str, float]]] = {}

    def config(self, **options: Any):
        return perf._config(launch_args=self.launch_args, **options)

    def add(self, name: str, value: float) -> None:
        self.metrics.setdefault(name, []).append(round(value, 2))

    @contextlib.contextmanager
    def load(self, name: str):
        """Record peak and average memory, and the wall time, of the block."""
        started = time.perf_counter()
        with Sampler() as sampler:
            yield
        self.add(f"{name}_ms", (time.perf_counter() - started) * 1000)
        self.add(f"{name}_peak_mb", max(sampler.samples))
        self.add(f"{name}_average_mb", statistics.fmean(sampler.samples))

    async def idle(self, name: str, settle_s: float = SETTLE_S) -> None:
        """Record memory after ``settle_s`` without work, with a per-process split."""
        await asyncio.sleep(settle_s)
        members = browser_processes()
        split: dict[str, dict[str, float]] = {}
        for pid, line in members.items():
            entry = split.setdefault(role(line), {"count": 0})
            entry["count"] += 1
            for field, value in memory_mb(pid).items():
                entry[field] = round(entry.get(field, 0) + value, 1)
        self.add(f"{name}_idle_mb", sum(entry["total"] for entry in split.values()))
        self.add(f"{name}_processes", len(members))
        self.breakdown[name] = split


async def blank(base: str, rec: Recorder) -> None:
    """A session that has opened no page."""
    from webskrap import WebSkrapClient

    async with WebSkrapClient() as client:
        await client.session("blank", config=rec.config())
        await rec.idle("blank")


async def single(base: str, rec: Recorder) -> None:
    """One session: sequential fetches, a burst of eight, then idle."""
    from webskrap import WebSkrapClient

    async with WebSkrapClient() as client:
        session = await client.session("one", config=rec.config())
        with rec.load("single_sequential"):
            for path in ("/assets", "/rich", "/plain") * 4:
                await session.fetch(base + path, wait_until="load")
        await rec.idle("single")
        with rec.load("single_burst8"):
            for _ in range(ROUNDS):
                await asyncio.gather(
                    *(session.fetch(base + "/rich", wait_until="load") for _ in range(8))
                )


async def sessions(base: str, rec: Recorder) -> None:
    """Eight named client sessions, each with its own cookies, at once."""
    from webskrap import WebSkrapClient

    async with WebSkrapClient(**rec.client_options) as client:
        with rec.load("sessions8"):
            opened = await asyncio.gather(
                *(client.session(f"s{i}", config=rec.config()) for i in range(SESSIONS))
            )
            for _ in range(ROUNDS):
                await asyncio.gather(*(s.fetch(base + "/rich", wait_until="load") for s in opened))
        await rec.idle("sessions8")


async def one_shot(base: str, rec: Recorder) -> None:
    """Eight overlapping one-shot client fetches."""
    from webskrap import WebSkrapClient

    async with WebSkrapClient() as client:
        with rec.load("fetch8"):
            await asyncio.gather(
                *(
                    client.fetch(base + "/rich", config=rec.config(), wait_until="load")
                    for _ in range(SESSIONS)
                )
            )


async def mcp(base: str, rec: Recorder) -> None:
    """The MCP server's fetch runtime: unnamed fetches, then eight named sessions."""
    from webskrap.config.profiles import get_profile
    from webskrap.scraping.fetch_runtime import FetchRuntime

    runtime = FetchRuntime()

    async def one(name: str | None) -> None:
        async with runtime.use(name, rec.config(), get_profile(None)) as session:
            await session.fetch(base + "/rich", wait_until="load")

    try:
        with rec.load("mcp_unnamed8"):
            for _ in range(ROUNDS):
                await asyncio.gather(*(one(None) for _ in range(SESSIONS)))
        await rec.idle("mcp_unnamed8")
        with rec.load("mcp_mixed8"):
            await one(None)
            for _ in range(ROUNDS):
                await asyncio.gather(*(one(f"n{i}") for i in range(SESSIONS)))
        await rec.idle("mcp_mixed8")
    finally:
        await runtime.close()


async def detached(base: str, rec: Recorder) -> None:
    """One, then four, detached ``webskrap browser`` sessions with a page open."""
    from webskrap.browser import browser_session, navigation

    names = [f"mem-{os.getpid()}-{i}" for i in range(4)]
    with tempfile.TemporaryDirectory(prefix="webskrap-mem-") as root:
        os.environ["WEBSKRAP_BROWSER_DIR"] = root

        async def start(name: str) -> None:
            await browser_session.open_session(name)
            await browser_session.run_page_action(
                name, lambda page: navigation.goto(page, base + "/rich", "load")
            )

        try:
            await start(names[0])
            await rec.idle("browser1")
            with rec.load("browser4"):
                await asyncio.gather(*(start(name) for name in names[1:]))
            await rec.idle("browser4")
        finally:
            for name in browser_session.list_session_names():
                await asyncio.to_thread(browser_session.close_session, name)


async def cancelled(base: str, rec: Recorder) -> None:
    """One session after 20 fetches cancelled while Chromium creates their tab."""
    from webskrap import WebSkrapClient

    async with WebSkrapClient() as client:
        session = await client.session("cancelled", config=rec.config())
        await session.fetch(base + "/plain")
        send = session.browser.connection.send
        creating = asyncio.Event()

        async def tracked(method: str, *args: Any, **options: Any) -> dict[str, Any]:
            if method == "Target.createTarget":
                creating.set()
            return await send(method, *args, **options)

        session.browser.connection.send = tracked
        for _ in range(CANCELLED):
            creating.clear()
            fetching = asyncio.create_task(session.fetch(base + "/plain"))
            await creating.wait()
            fetching.cancel()
            await asyncio.gather(fetching, return_exceptions=True)
        await rec.idle("cancelled20")


SCENARIOS = {
    "blank": blank,
    "single": single,
    "sessions": sessions,
    "one_shot": one_shot,
    "mcp": mcp,
    "detached": detached,
    "cancelled": cancelled,
}


async def run(args: argparse.Namespace) -> None:
    import webskrap

    rec = Recorder(args.launch_arg, args.share_browser)
    with perf._serve(ThreadingHTTPServer(("127.0.0.1", 0), Handler)) as base:
        for _ in range(args.iterations):
            for name in args.only or SCENARIOS:
                print(f"-> {name}", file=sys.stderr, flush=True)
                await SCENARIOS[name](base, rec)
                for _ in range(100):
                    if not browser_processes():
                        break
                    await asyncio.sleep(0.1)
                else:
                    raise SystemExit(f"{name} left processes: {browser_processes()}")
    payload = {
        "source": str(Path(webskrap.__file__).resolve().parent),
        "launch_args": args.launch_arg,
        "share_browser": args.share_browser,
        "load_average": os.getloadavg(),
        "metrics": rec.metrics,
        "breakdown": rec.breakdown,
    }
    Path(args.out).write_text(json.dumps(payload, indent=1))
    for name, samples in rec.metrics.items():
        print(f"{name:32} {statistics.median(samples):10.1f}  {samples}")
    if args.verbose:
        print(json.dumps(rec.breakdown, indent=1))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    runner = commands.add_parser("run", help="Record one tree's memory as JSON.")
    runner.add_argument("--out", required=True)
    runner.add_argument("--iterations", type=int, default=3)
    runner.add_argument("--only", nargs="+", choices=SCENARIOS)
    runner.add_argument("--launch-arg", action="append", default=[], help="Extra Chromium flag.")
    runner.add_argument(
        "--share-browser", action="store_true", help="Run `sessions` with share_browser=True."
    )
    runner.add_argument("--verbose", action="store_true", help="Print the per-process split.")
    args = parser.parse_args()
    os.environ[MARKER] = str(os.getpid())
    with LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        asyncio.run(run(args))


if __name__ == "__main__":
    main()

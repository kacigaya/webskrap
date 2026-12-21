"""Before/after performance suite for WebSkrap.

Every benchmark runs against a loopback HTTP server, in native headless
Chromium with the default stealth setup. No external site is contacted. Each
metric gets one sample per iteration (30 by default).

Record one tree:
    python scripts/benchmark_perf.py run --out after.json

Record another tree with the same script (for example a worktree of ``main``):
    PYTHONPATH=/path/to/baseline/src python scripts/benchmark_perf.py run --out before.json

Compare, with a Markdown table and one PNG per metric:
    uv run --with matplotlib python scripts/benchmark_perf.py report \
        --before before.json --after after.json --out-dir docs/benchmarks/perf

``--before`` and ``--after`` each take several files; their samples are pooled.
On a busy host, record short alternating runs (``--iterations 10``, three times
per tree) so both trees see the same background load.

Linux only for the process metrics (``/proc``). Timings vary with the host.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import gc
import json
import os
import resource
import socketserver
import statistics
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ASSET_DELAY_S = 0.015
SITE_PAGES = 12
IDLE_WINDOW_S = 2.0
BACKGROUND_WINDOW_S = 3.0
LEVELS = (1, 4, 8, 16)
HEAP_COMMANDS = 20
_TICK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
_PIXEL_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000d49444154789c6360000002000154a24f900000000049454e44ae42"
    "6082"
)
_ITEMS = "".join(
    f'<div class="item"><h3>Item {i}</h3><p>Paragraph {i} with <a href="/site/{i % SITE_PAGES}">'
    f"a link</a> and <b>bold</b> text.</p></div>"
    for i in range(200)
)
_PLAIN = (
    "<!doctype html><html><head><title>Plain</title></head>"
    f"<body><main>{_ITEMS}</main></body></html>"
)
_ASSETS = (
    "<!doctype html><html><head><title>Assets</title>"
    + "".join(f'<link rel="stylesheet" href="/asset/css/{i}.css">' for i in range(8))
    + f"</head><body><main>{_ITEMS}</main>"
    + "".join(f'<img src="/asset/img/{i}.png">' for i in range(40))
    + "".join(f'<video src="/asset/media/{i}.mp4" preload="auto"></video>' for i in range(6))
    + "</body></html>"
)


_BLOB = bytes(8 * 1024 * 1024)
_XHR = (
    "<!doctype html><title>loading</title><script>"
    "Promise.all([1, 2, 3].map((i) => fetch('/blob?' + i).then((r) => r.arrayBuffer())))"
    ".then((buffers) => { window.kept = buffers; document.title = 'done'; });"
    "</script>"
)


class _Counters:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests = 0
        self.bytes = 0

    def add(self, size: int) -> None:
        with self.lock:
            self.requests += 1
            self.bytes += size

    def take(self) -> tuple[int, int]:
        with self.lock:
            taken = self.requests, self.bytes
            self.requests = self.bytes = 0
            return taken


HTTP = _Counters()
PROXY = _Counters()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: object) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802 (stdlib naming)
        path = self.path.partition("?")[0]
        if path in {"/plain", "/"} or path.startswith("/site/"):
            body, ctype = _PLAIN.encode(), "text/html"
        elif path == "/assets":
            body, ctype = _ASSETS.encode(), "text/html"
        elif path == "/xhr":
            body, ctype = _XHR.encode(), "text/html"
        elif path == "/blob":
            body, ctype = _BLOB, "application/octet-stream"
        elif path == "/robots.txt":
            body, ctype = b"User-agent: *\nAllow: /\n", "text/plain"
        elif path.startswith("/asset/"):
            time.sleep(ASSET_DELAY_S)
            if path.startswith("/asset/css/"):
                body, ctype = b".item{color:#111}", "text/css"
            elif path.startswith("/asset/media/"):
                body, ctype = b"\x00\x00\x00\x18ftypmp42", "video/mp4"
            else:
                body, ctype = _PIXEL_PNG, "image/png"
        else:
            body, ctype = b"", "text/plain"
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            HTTP.add(0)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        HTTP.add(len(body))
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(body)


class _RefusingProxy(socketserver.StreamRequestHandler):
    """Counts every request Chromium sends to its proxy and refuses it."""

    def handle(self) -> None:
        with contextlib.suppress(OSError):
            if self.rfile.readline():
                PROXY.add(0)
                self.wfile.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")


@contextlib.contextmanager
def _serve(server: socketserver.BaseServer):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def _tree(pid: int) -> list[int]:
    children: dict[int, list[int]] = {}
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            with contextlib.suppress(OSError, IndexError, ValueError):
                stat = Path("/proc", entry, "stat").read_text().rpartition(")")[2].split()
                children.setdefault(int(stat[1]), []).append(int(entry))
    found, queue = [], [pid]
    while queue:
        found.append(queue.pop())
        queue.extend(children.get(found[-1], []))
    return found


def _tree_cpu_ms(pid: int) -> float:
    """CPU of ``pid`` and its descendants, including ones already reaped."""
    ticks = 0
    for member in _tree(pid):
        with contextlib.suppress(OSError, IndexError, ValueError):
            stat = Path("/proc", str(member), "stat").read_text().rpartition(")")[2].split()
            ticks += sum(int(value) for value in stat[11:15])
    return ticks * 1000 / _TICK


def _tree_pss_mb(pid: int) -> tuple[float, int]:
    total, members = 0, _tree(pid)
    for member in members:
        with contextlib.suppress(OSError, ValueError):
            for line in Path("/proc", str(member), "smaps_rollup").read_text().splitlines():
                if line.startswith("Pss:"):
                    total += int(line.split()[1])
    return total / 1024, len(members)


def _rss_mb() -> float:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) / 1024
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def _dir_kb(path: Path) -> float:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(root, name)).st_size
    return total / 1024


class Wire:
    """Counts the CDP messages and bytes of one connection."""

    def __init__(self, connection: Any) -> None:
        self.commands = self.events = self.bytes = 0
        transport = connection._transport
        write, read = transport.write_message, transport.read_message

        def write_message(data: bytes) -> None:
            self.commands += 1
            self.bytes += len(data)
            write(data)

        async def read_message() -> bytes:
            data = await read()
            self.events += 1
            self.bytes += len(data)
            return data

        transport.write_message, transport.read_message = write_message, read_message

    def take(self) -> tuple[int, int, int]:
        taken = self.commands, self.events, self.bytes
        self.commands = self.events = self.bytes = 0
        return taken


class Results:
    def __init__(self) -> None:
        self.metrics: dict[str, dict[str, Any]] = {}

    def add(self, name: str, value: float, unit: str, group: str, better: str = "lower") -> None:
        metric = self.metrics.setdefault(
            name, {"unit": unit, "group": group, "better": better, "samples": []}
        )
        metric["samples"].append(round(value, 4))


def _config(**overrides: Any):
    from webskrap import SessionConfig

    return SessionConfig(headless=True, decline_cookies=False, **overrides)


async def _timed(awaitable) -> float:
    started = time.perf_counter()
    await awaitable
    return (time.perf_counter() - started) * 1000


async def bench_lifecycle(client, base: str, n: int, out: Results) -> None:
    """Session open, close, cold fetch, and the size of a throwaway profile."""
    for index in range(n):
        started = time.perf_counter()
        session = await client.session(f"life{index}", config=_config())
        out.add("session_open_ms", (time.perf_counter() - started) * 1000, "ms", "startup")
        await session.fetch(base + "/assets", wait_until="load")
        temp_dir = session.browser.temp_dir
        out.add("temp_profile_kb", _dir_kb(temp_dir), "kB", "disk")
        out.add("session_close_ms", await _timed(session.close()), "ms", "startup")
        out.add("temp_profile_left_kb", _dir_kb(temp_dir), "kB", "disk")
        out.add(
            "cold_fetch_ms",
            await _timed(client.fetch(base + "/plain", config=_config())),
            "ms",
            "latency",
        )


async def bench_warm(client, base: str, n: int, out: Results) -> None:
    """One fetch on a warm session: latency, CPU, CDP traffic and HTTP traffic."""
    from webskrap import ResourcePolicy

    cases = (
        ("plain", "/plain", ResourcePolicy.AUTO, "domcontentloaded"),
        ("assets_all", "/assets", ResourcePolicy.ALL, "load"),
        ("assets_lite", "/assets", ResourcePolicy.LITE, "load"),
    )
    for label, path, policy, wait_until in cases:
        async with await client.session(label, config=_config(resource_policy=policy)) as session:
            wire = Wire(session.browser.connection)
            for _ in range(3):
                await session.fetch(base + path, wait_until=wait_until)
            await asyncio.sleep(0.3)
            for _ in range(n):
                wire.take()
                HTTP.take()
                browser_cpu, cpu = _tree_cpu_ms(session.browser.pid), time.thread_time()
                elapsed = await _timed(session.fetch(base + path, wait_until=wait_until))
                python_ms = (time.thread_time() - cpu) * 1000
                commands, events, size = wire.take()
                out.add(f"fetch_{label}_ms", elapsed, "ms", "latency")
                out.add(f"python_cpu_{label}_ms", python_ms, "ms CPU/fetch", "cpu")
                out.add(f"cdp_commands_{label}", commands, "commands/fetch", "cdp")
                out.add(f"cdp_messages_{label}", events, "messages/fetch", "cdp")
                out.add(f"cdp_bytes_{label}_kb", size / 1024, "kB/fetch", "cdp")
                await asyncio.sleep(0.05)
                requests, sent = HTTP.take()
                out.add(f"http_requests_{label}", requests, "requests/fetch", "network")
                out.add(f"http_bytes_{label}_kb", sent / 1024, "kB/fetch", "network")
                out.add(
                    f"browser_cpu_{label}_ms",
                    _tree_cpu_ms(session.browser.pid) - browser_cpu,
                    "ms CPU/fetch",
                    "cpu",
                )


async def bench_throughput(client, base: str, n: int, out: Results) -> None:
    """Pages per second at several concurrency levels on one session."""
    async with await client.session("conc", config=_config()) as session:
        await asyncio.gather(*(session.fetch(base + "/plain") for _ in range(4)))
        for level in LEVELS:
            for _ in range(n):
                started = time.perf_counter()
                await asyncio.gather(*(session.fetch(base + "/plain") for _ in range(level)))
                rate = level / (time.perf_counter() - started)
                out.add(f"throughput_c{level}", rate, "pages/s", "throughput", "higher")


async def bench_runtime(base: str, n: int, out: Results) -> None:
    """The MCP fetch path: eight overlapping unnamed fetches share one browser."""
    from webskrap.config.profiles import get_profile
    from webskrap.scraping.fetch_runtime import FetchRuntime

    runtime = FetchRuntime()

    async def one() -> None:
        async with runtime.use(None, _config(), get_profile(None)) as session:
            await session.fetch(base + "/plain")

    try:
        for _ in range(n):
            started = time.perf_counter()
            await asyncio.gather(*(one() for _ in range(8)))
            out.add("mcp_batch_of_8_ms", (time.perf_counter() - started) * 1000, "ms", "throughput")
            out.add("mcp_single_fetch_ms", await _timed(one()), "ms", "latency")
    finally:
        await runtime.close()


async def bench_memory(client, base: str, n: int, out: Results) -> None:
    """Memory after each of ``n`` rounds of ten fetches; growth shows a leak."""
    async with await client.session("mem", config=_config()) as session:
        for _ in range(10):
            await session.fetch(base + "/assets", wait_until="load")
        gc.collect()
        blocks = sys.getallocatedblocks()
        for _ in range(n):
            for _ in range(10):
                await session.fetch(base + "/assets", wait_until="load")
            await asyncio.sleep(0.2)
            pss, processes = _tree_pss_mb(session.browser.pid)
            out.add("python_rss_mb", _rss_mb(), "MB", "memory")
            out.add("browser_pss_mb", pss, "MB", "memory")
            out.add("browser_processes", processes, "processes", "memory")
            gc.collect()
            grown = sys.getallocatedblocks() - blocks
            blocks += grown
            out.add("python_blocks_per_fetch", grown / 10, "blocks/fetch", "memory")
            handlers = sum(len(v) for v in session.browser.connection._handlers.values())
            out.add("cdp_handlers_retained", handlers, "handlers", "memory")
            page = await session.new_page()
            try:
                await page.goto(base + "/xhr", wait_until="load", timeout_s=30)
                while await page.evaluate("document.title") != "done":
                    await asyncio.sleep(0.02)
                await asyncio.sleep(0.2)
                loaded = _tree_pss_mb(session.browser.pid)[0]
                out.add("fetched_24mb_page_pss_mb", loaded, "MB", "memory")
            finally:
                await session.close_page(page)


async def bench_idle(client, base: str, n: int, out: Results) -> None:
    """What a warm session costs while nothing is asked of it."""
    async with await client.session("idle", config=_config()) as session:
        wire = Wire(session.browser.connection)
        for _ in range(3):
            await session.fetch(base + "/assets", wait_until="load")
        await asyncio.sleep(2)
        for _ in range(n):
            wire.take()
            browser_cpu, cpu = _tree_cpu_ms(session.browser.pid), time.thread_time()
            await asyncio.sleep(IDLE_WINDOW_S)
            out.add("idle_python_cpu_ms", (time.thread_time() - cpu) * 1000, "ms CPU/2 s", "idle")
            out.add(
                "idle_browser_cpu_ms",
                _tree_cpu_ms(session.browser.pid) - browser_cpu,
                "ms CPU/2 s",
                "idle",
            )
            out.add("idle_cdp_messages", wire.take()[1], "messages/2 s", "idle")


async def bench_background(client, base: str, n: int, out: Results) -> None:
    """Requests Chromium makes on its own in a fresh session's first seconds.

    The session's proxy is a local listener that refuses everything, so no
    request leaves this host. Loopback pages bypass the proxy.
    """
    from webskrap.config.profile import ProxyConfig

    with _serve(socketserver.ThreadingTCPServer(("127.0.0.1", 0), _RefusingProxy)) as proxy:
        for index in range(n):
            PROXY.take()
            config = _config(proxy=ProxyConfig(server=proxy))
            async with await client.session(f"bg{index}", config=config) as session:
                await session.fetch(base + "/plain")
                await asyncio.sleep(BACKGROUND_WINDOW_S)
            out.add("background_requests", PROXY.take()[0], "requests/session", "network")


async def bench_crawl(client, base: str, n: int, out: Results) -> None:
    """Crawl a small loopback site on a warm session."""
    async with await client.session("crawl", config=_config()) as session:
        for index in range(n):
            started, pages = time.perf_counter(), 0
            async with session.crawl(f"{base}/site/0?run={index}", max_pages=SITE_PAGES) as crawl:
                async for _page in crawl:
                    pages += 1
            rate = pages / (time.perf_counter() - started)
            out.add("crawl_pages_per_s", rate, "pages/s", "throughput", "higher")


async def _page_heap_kb(page: Any) -> float:
    await page.send("HeapProfiler.collectGarbage")
    return (await page.send("Runtime.getHeapUsage"))["usedSize"] / 1024


async def bench_browser_session(base: str, n: int, out: Results) -> None:
    """A detached browser session: open, one command, one snapshot, close."""
    from webskrap.browser import actions, browser_session, navigation
    from webskrap.driver import cdp_session

    name = f"perf-{os.getpid()}"
    for index in range(n):
        started = time.perf_counter()
        await browser_session.open_session(name)
        out.add("browser_open_ms", (time.perf_counter() - started) * 1000, "ms", "startup")
        try:
            await browser_session.run_page_action(
                name, lambda page: navigation.goto(page, base + "/plain", "load")
            )
            out.add(
                "browser_command_ms",
                await _timed(browser_session.run_page_action(name, cdp_session.page_state)),
                "ms",
                "latency",
            )
            out.add(
                "browser_snapshot_ms",
                await _timed(browser_session.run_page_action(name, actions.snapshot)),
                "ms",
                "latency",
            )
            before = await browser_session.run_page_action(name, _page_heap_kb)
            for _ in range(HEAP_COMMANDS):
                await browser_session.run_page_action(name, cdp_session.page_state)
            grown = await browser_session.run_page_action(name, _page_heap_kb) - before
            out.add("page_heap_per_command_kb", grown / HEAP_COMMANDS, "kB/command", "memory")
            if index == 0:
                directory = browser_session.sessions_root() / name
                out.add("session_profile_kb", _dir_kb(directory), "kB", "disk")
        finally:
            started = time.perf_counter()
            await asyncio.to_thread(browser_session.close_session, name)
            out.add("browser_close_ms", (time.perf_counter() - started) * 1000, "ms", "startup")


def bench_python(n: int, out: Results) -> None:
    """WebSkrap's own Python work on a large document, with no browser."""
    from webskrap.scraping.markdown import html_to_markdown
    from webskrap.scraping.markup import parse_html
    from webskrap.scraping.results import FetchResult

    document = _PLAIN.replace(_ITEMS, _ITEMS * 12)
    for _ in range(n):
        started = time.process_time()
        parse_html(document)
        out.add("parse_html_ms", (time.process_time() - started) * 1000, "ms CPU", "cpu")
        started = time.process_time()
        html_to_markdown(document, base_url="http://127.0.0.1/")
        out.add("markdown_ms", (time.process_time() - started) * 1000, "ms CPU", "cpu")
        result = FetchResult(
            url="http://127.0.0.1/",
            final_url="http://127.0.0.1/",
            status=200,
            ok=True,
            headers={},
            text=document,
            title="",
            cookies=[],
            timings={},
        )
        started = time.process_time()
        result.css("div.item a[href]")
        result.markdown()
        out.add("css_then_markdown_ms", (time.process_time() - started) * 1000, "ms CPU", "cpu")


BENCHES = (
    "python",
    "lifecycle",
    "warm",
    "throughput",
    "runtime",
    "memory",
    "idle",
    "background",
    "crawl",
    "browser",
)


async def run(args: argparse.Namespace) -> None:
    import webskrap
    from webskrap import WebSkrapClient

    out, n = Results(), args.iterations
    chosen = args.only or BENCHES
    with _serve(ThreadingHTTPServer(("127.0.0.1", 0), _Handler)) as base:
        if "python" in chosen:
            bench_python(n, out)
        async with WebSkrapClient() as client:
            for name, bench in (
                ("lifecycle", bench_lifecycle),
                ("warm", bench_warm),
                ("throughput", bench_throughput),
                ("memory", bench_memory),
                ("idle", bench_idle),
                ("background", bench_background),
                ("crawl", bench_crawl),
            ):
                if name in chosen:
                    print(f"-> {name}", flush=True)
                    await bench(client, base, n, out)
        if "runtime" in chosen:
            print("-> runtime", flush=True)
            await bench_runtime(base, n, out)
        if "browser" in chosen:
            print("-> browser", flush=True)
            with tempfile.TemporaryDirectory(prefix="webskrap-perf-") as root:
                os.environ["WEBSKRAP_BROWSER_DIR"] = root
                await bench_browser_session(base, n, out)
    payload = {
        "source": str(Path(webskrap.__file__).resolve().parent),
        "iterations": n,
        "python": sys.version.split()[0],
        "load_average": os.getloadavg(),
        "metrics": out.metrics,
    }
    Path(args.out).write_text(json.dumps(payload, indent=1))
    print(f"wrote {args.out} ({len(out.metrics)} metrics from {payload['source']})")


def _percentile(samples: list[float], q: float) -> float:
    ordered = sorted(samples)
    position = (len(ordered) - 1) * q
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def _pool(paths: list[str]) -> dict[str, dict[str, Any]]:
    pooled: dict[str, dict[str, Any]] = {}
    for path in paths:
        for name, metric in json.loads(Path(path).read_text())["metrics"].items():
            pooled.setdefault(name, {**metric, "samples": []})["samples"].extend(metric["samples"])
    return pooled


def _change(before: float, after: float, better: str) -> str:
    if before == 0:
        return "n/a" if after == 0 else "new"
    percent = (after - before) / before * 100
    improved = percent < 0 if better == "lower" else percent > 0
    return (
        f"{percent:+.1f}% ({'better' if improved else 'worse' if abs(percent) >= 0.05 else 'same'})"
    )


def report(args: argparse.Namespace) -> None:
    before, after = _pool(args.before), _pool(args.after)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = [
        "| Group | Metric | Unit | n | Before P50 | After P50 | Change "
        "| Before P95 | After P95 | Before P99 | After P99 |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    names = sorted(before.keys() & after.keys(), key=lambda name: (before[name]["group"], name))
    for name in names:
        metric = before[name]
        old, new = metric["samples"], after[name]["samples"]
        cells = [f"{_percentile(s, q):.2f}" for q in (0.5, 0.95, 0.99) for s in (old, new)]
        change = _change(_percentile(old, 0.5), _percentile(new, 0.5), metric["better"])
        rows.append(
            f"| {metric['group']} | `{name}` | {metric['unit']} | {len(old)}/{len(new)} "
            f"| {cells[0]} | {cells[1]} | {change} "
            f"| {cells[2]} | {cells[3]} | {cells[4]} | {cells[5]} |"
        )
    table = "\n".join(rows) + "\n"
    (out_dir / "comparison.md").write_text(table)
    print(table)
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("matplotlib is not installed; skipped graphs (uv run --with matplotlib ...)")
        return
    groups = sorted({before[name]["group"] for name in names})
    for group in groups:
        members = [name for name in names if before[name]["group"] == group]
        columns = min(4, len(members))
        lines = -(-len(members) // columns)
        figure, axes = plt.subplots(
            lines, columns, figsize=(4 * columns, 3.2 * lines), squeeze=False
        )
        for axis in axes.flat[len(members) :]:
            axis.axis("off")
        for axis, name in zip(axes.flat, members, strict=False):
            old, new = before[name]["samples"], after[name]["samples"]
            axis.boxplot([old, new], showfliers=True, widths=0.6)
            axis.set_xticks([1, 2], ["before", "after"])
            medians = statistics.median(old), statistics.median(new)
            axis.set_title(
                f"{name}\n{medians[0]:.1f} -> {medians[1]:.1f} {before[name]['unit']}", fontsize=9
            )
            axis.set_ylim(bottom=0)
            axis.grid(axis="y", alpha=0.3)
        figure.suptitle(
            f"{group}: before vs after (n = {len(before[members[0]]['samples'])} per side)"
        )
        figure.tight_layout()
        figure.savefig(out_dir / f"{group}.png", dpi=110)
        plt.close(figure)
    print(f"wrote {len(groups)} graphs and comparison.md to {out_dir}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    runner = commands.add_parser("run", help="Record one tree's metrics as JSON.")
    runner.add_argument("--out", required=True)
    runner.add_argument("--iterations", type=int, default=30)
    runner.add_argument("--only", nargs="+", choices=BENCHES)
    reporter = commands.add_parser("report", help="Compare recorded runs.")
    reporter.add_argument("--before", nargs="+", required=True)
    reporter.add_argument("--after", nargs="+", required=True)
    reporter.add_argument("--out-dir", required=True)
    args = parser.parse_args()
    if args.command == "run":
        asyncio.run(run(args))
    else:
        report(args)


if __name__ == "__main__":
    main()

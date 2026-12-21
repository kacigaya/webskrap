# Performance pass, 2026-12-21

Before is `main` at `809fc59`; after is branch `perf/measured-optimizations`.
Host: Linux ARM64, 4 cores, Python 3.14.7, headless Chrome 158 with the
sandbox on. Every page is served from loopback. Other jobs ran on the host
(load average 6.7 to 16.3), so the trees were recorded in alternating rounds:
three runs of 10 iterations each, 30 samples per metric per tree.

- Full table with P50, P95 and P99: [comparison.md](comparison.md)
- Box plots per metric group: [latency](latency.png), [startup](startup.png),
  [throughput](throughput.png), [cpu](cpu.png), [memory](memory.png),
  [cdp](cdp.png), [network](network.png), [disk](disk.png), [idle](idle.png)
- Raw samples: [raw/](raw/)

## Reproduce

```bash
git worktree add /tmp/webskrap-main main
for round in 1 2 3; do
  PYTHONPATH=/tmp/webskrap-main/src uv run --locked python scripts/benchmark_perf.py \
    run --iterations 10 --out before-$round.json
  uv run --locked python scripts/benchmark_perf.py run --iterations 10 --out after-$round.json
done
uv run --with matplotlib python scripts/benchmark_perf.py report \
  --before before-*.json --after after-*.json --out-dir docs/benchmarks/perf
```

## Results checked for significance

Two-sided Mann-Whitney U on the pooled samples, checked independently from
the raw JSON. "Rounds" says whether each of the three rounds moved the same way.

| Metric | Before P50 | After P50 | Change | p | Rounds |
|---|---|---|---|---|---|
| Browser-session snapshot | 201.7 ms | 92.7 ms | −54.0% | 7e-6 | all |
| MCP unnamed fetch, browser warm | 1,099 ms | 345 ms | −68.6% | 2e-10 | all |
| Fetch-session close | 188.6 ms | 51.1 ms | −72.9% | 4e-11 | all |
| Browser-session close | 115.3 ms | 51.9 ms | −55.0% | 2e-9 | all |
| Page heap growth per browser command | 182.5 kB | 0 kB | −100% | 2e-14 | all |
| `css()` then `markdown()`, 280 kB page | 459 ms CPU | 243 ms CPU | −47.1% | 3e-11 | all |
| `html_to_markdown`, 280 kB page | 281 ms CPU | 200 ms CPU | −28.9% | 2e-9 | all |
| Warm fetch, `lite` policy, 54 assets | 357 ms | 276 ms | −22.8% | 8e-9 | all |
| Throughput, one page at a time | 5.57 pages/s | 7.09 pages/s | +27.3% | 9e-5 | all |
| Memory after fetching 24 MB of bodies | 487 MB PSS | 445 MB PSS | −8.7% | — | — |
| CDP commands per warm fetch | 13 | 12 | −7.7% | exact | all |
| MCP batch of 8 | 3,320 ms | 2,542 ms | −23.5% | 0.044 | no |
| Cold fetch | 1,025 ms | 899 ms | −12.4% | 0.004 | no |
| Session open | 410 ms | 338 ms | −17.8% | 0.044 | no |

The last three are not proven: the first round went the other way. No
regression held up. The worse P95 and P99 values for `browser_open_ms` and
`mcp_batch_of_8_ms` all come from the first "after" run, which ran at load 10
to 16; `browser_open_ms` uses no changed code.

## What changed

| Commit | Change | Effect |
|---|---|---|
| `522c275` | Kill a throwaway-profile browser on close instead of waiting for its shutdown | Session close −73% |
| `9c55018` | Same for a browser session whose profile is deleted | Browser close −55% |
| `78b8c94`, `d022bc8` | Drop two fixed 50 ms waits after `Target.setAutoAttach` | Routed fetch and every frame lookup |
| `206db90` | Snapshot refs from one deep-serialized reply instead of one `DOM.describeNode` per element | 605 → 2 commands for 600 refs |
| `c3c345b` | One fixed isolated-world name; Chromium kept every uniquely named world until navigation | Heap leak fixed |
| `26e5602` | `Network.enable` with zero body buffers; nothing reads bodies back | −32 MB on a page that fetched 24 MB |
| `059276d` | Skip the second challenge check when nothing ran between the two | One round trip per fetch |
| `3da6fce` | Find Markdown content roots in one walk; reuse the tree `css()` parsed; selector fast path | Markdown CPU −29% |
| `63b5bf2` | Keep the last unnamed MCP fetch browser warm for 30 s | MCP fetch −69% when warm |

Review fixes: `8378778`, `f1eb13d`, `c2211b8`.

## Rejected after measurement

- Closing the headless start-up tab: −60 MB PSS, but each page then opens its
  own window; warm fetch 98 → 165 ms and browser CPU +73%.
- Skipping JSON decoding of events no handler reads: 0.2 to 4 ms of Python CPU
  per fetch, not worth byte-level parsing of Chromium's message order.
- `--disable-background-networking`, `--disable-component-update`: no change
  in start-up, CPU, memory or background requests.
- `newWindow`, `hidden` and `enableBeginFrameControl` targets, a separate
  browser context per fetch, an earlier isolated world: slower or page-visible.
- Faster launch polling: Chrome's own start-up dominates.

## Limits of these numbers

- The 80% target was not met for most metrics. About 90% of a warm fetch's
  CPU is Chrome's: the browser process (about 150 ms per page, mostly its own
  window and compositor), the renderer, and the GPU process. WebSkrap's Python
  is about 2%. Session open is Chrome's own start-up (about 300 ms).
- The MCP metrics measure a warm browser. A first fetch, or one after 30 s
  idle, still launches Chrome. The warm browser holds its memory (about
  400 MB PSS) for those 30 s; that cost is not in the table.
- Samples within one run share its load, so pooled p-values overstate
  significance for load-sensitive metrics. `python_rss_mb` and
  `page_heap_per_command_kb` are nearly constant per run.
- Browser CPU uses 10 ms `/proc` ticks and misses processes reparented to init.

## Remaining bottlenecks

- Chrome's browser-process work per new page and per browser context (about
  300 ms CPU for a new context).
- Background requests to Google hosts in each new profile (about 13 per
  session); the switches that stop them are visible to pages.
- Concurrency on one host is CPU-bound by Chrome, not by WebSkrap.
- Possible next steps, not done: create fetch tabs in the background with focus
  emulation (−21% browser main-thread CPU in one headless experiment, not yet
  checked for headed mode), and a lazy `webskrap` import for CLI start-up.

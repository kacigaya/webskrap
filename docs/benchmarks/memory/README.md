# Chrome memory, 2026-12-22

The goal was 80% less Chrome RAM with no loss of features, security or stealth.
It was not met. Mixed MCP use idles 28% lower, a tab leak is fixed, and the
opt-in `WebSkrapClient(share_browser=True)` cuts eight idle sessions by 66%.
One browser with one session uses the same memory as before.

![Idle Chrome RAM before and after](memory.png)

Before is `main` at `dc8e9e6`. Host: Linux ARM64, 4 cores, Chrome for Testing 159,
headless, sandbox on, loopback pages. Values are medians of six paired rounds
(three for cancelled fetches), in MB of PSS plus swap for the whole process tree.

| Scenario | Idle | Average | Peak |
|---|---|---|---|
| One session, sequential fetches | 398 → 399 | 404 → 408 | 426 → 440 |
| One session, burst of 8 | | 471 → 480 | 569 → 564 |
| 8 sessions, default | 1,532 → 1,544 | 957 → 959 | 1,586 → 1,603 |
| 8 sessions, `share_browser=True` | 1,532 → 517 (−66%) | 957 → 697 (−27%) | 1,586 → 1,307 (−18%) |
| 8 one-shot fetches at once | | 406 → 469 | 1,070 → 1,170 |
| MCP, 8 unnamed fetches | 429 → 431 | 599 → 619 | 1,247 → 1,263 |
| MCP, 8 named sessions after an unnamed fetch | 712 → 509 (−28%) | 834 → 707 (−15%) | 1,403 → 1,282 (−9%) |
| 20 cancelled fetches | 550 → 406 (−26%) | | |
| 4 detached browser sessions | 1,131 → 1,170 | 666 → 681 | 1,012 → 1,103 |

Rows without a percentage changed no launch path. Their ranges overlap: one-shot
peaks ran from 665 to 1,431 before and from 990 to 1,321 after.

## Speed

Four paired rounds with swapped order, 20 samples per side. The MCP and
`share_browser` rows come from the memory suite.

| Metric | Before | After |
|---|---|---|
| Session open | 268 ms | 277 ms |
| Cold fetch | 574 ms | 570 ms |
| Warm fetch, plain page | 94.6 ms | 92.6 ms |
| Warm MCP fetch | 265 ms | 258 ms |
| Throughput, 8 at once | 15.8 pages/s | 16.1 pages/s |
| Browser CPU per plain fetch | 270 ms | 260 ms |
| MCP mixed workload, 5 further rounds | 7.7 s | 7.9 s |
| 8 sessions, separate vs `share_browser`, 5 further rounds | 6.5 s | 6.3 s |

Other jobs loaded the host. In the first three memory rounds `share_browser`
took 20.7 s against 10.9 s; the five closer pairs above did not repeat that.

## Why 80% is out of reach

A blank session needs about 387 MB, so the target is 77 MB. The browser process
alone takes 118 MB. The rest is the renderers (77), the GPU process (63), the
browser-UI renderer (47), the network service (35), the zygotes (28) and small
helpers (15).

Even switches that give up security stay far away: `--in-process-gpu` leaves
338 MB and `--single-process`, with no renderer sandbox, 296 MB. Eight sessions
would have to fit in 306 MB, less than one browser.

## Rejected

- `--disable-component-extensions-with-background-pages`: −19 MB, but
  `'runtime' in chrome` turns false on Google sites, so a page can see it.
- `--enable-low-end-device-mode`: −5 MB, and `navigator.deviceMemory` drops to 2.
- No spare renderer: −6 MB for about 45% slower cross-site navigation.
- One tab reused for every fetch: 588 MB against 403 MB, and `window.name` and
  history carry over to the next page.
- Garbage collection, memory-pressure signals and cache clearing when idle: no
  more memory released than waiting.
- `lite` resources by default: 91 → 50 MB for a page with eight large images,
  but pages can see the missing images.
- Sharing one browser between Python sessions by default: a crash or
  `session.browser.close()` would end all of them.
- Sharing one browser between detached sessions: Chrome locks each profile
  directory to one process.

These figures are single experiments and less precise than the tables above.

## Reproduce

```bash
git worktree add /tmp/webskrap-main dc8e9e6
PYTHONPATH=/tmp/webskrap-main/src uv run --locked python scripts/benchmark_memory.py \
  run --iterations 1 --out before-1.json
uv run --locked python scripts/benchmark_memory.py run --iterations 1 --out after-1.json
uv run --locked python scripts/benchmark_memory.py run --iterations 1 \
  --only sessions --share-browser --out share-1.json
```

Alternate the runs. Close other Chrome instances of the same build first: they
share file pages and lower the PSS. Samples are in [raw/](raw/).

"""Compare HTML parsing with an earlier copy of markup.py."""

import argparse
import gc
import json
import platform
import runpy
import statistics
import time
import tracemalloc
from pathlib import Path

from webskrap import parse_html


def measure(parse, html, expected, repeats):
    wall = []
    cpu = []
    for _ in range(repeats):
        gc.collect()
        start = time.perf_counter()
        cpu_start = time.process_time()
        document = parse(html)
        cpu.append(time.process_time() - cpu_start)
        wall.append(time.perf_counter() - start)
        assert document.text == expected
        del document
    gc.collect()
    tracemalloc.start()
    try:
        document = parse(html)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert document.text == expected
    return {
        "wall_seconds": wall,
        "wall_median_seconds": statistics.median(wall),
        "cpu_seconds": cpu,
        "cpu_median_seconds": statistics.median(cpu),
        "peak_traced_bytes": peak,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be at least one")
    baseline = runpy.run_path(str(args.baseline))["parse_html"]
    cases = {"ordinary": ("<p>Text &amp; text.</p>" * 1000, "Text & text." * 1000)}
    for fragments in (1000, 10000, 20000):
        chunk = "x" * 512
        cases[f"fragmented_{fragments}"] = (
            "<p>" + (chunk + "<!-- gap -->") * fragments + "</p>",
            chunk * fragments,
        )
    results = {}
    for name, (html, expected) in cases.items():
        results[name] = {
            "html_chars": len(html),
            "before": measure(baseline, html, expected, args.repeats),
            "after": measure(parse_html, html, expected, args.repeats),
        }
    print(
        json.dumps(
            {
                "runtime": platform.python_version(),
                "platform": platform.platform(),
                "cases": results,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()

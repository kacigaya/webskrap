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


def measure(parsers, html, expected, repeats):
    wall = {name: [] for name in parsers}
    cpu = {name: [] for name in parsers}
    order = list(parsers)
    for trial in range(repeats):
        if trial:
            order.reverse()
        for name in order:
            gc.collect()
            start = time.perf_counter()
            cpu_start = time.process_time()
            document = parsers[name](html)
            cpu[name].append(time.process_time() - cpu_start)
            wall[name].append(time.perf_counter() - start)
            assert document.text == expected
            del document
    return {
        name: {
            "wall_seconds": wall[name],
            "wall_median_seconds": statistics.median(wall[name]),
            "cpu_seconds": cpu[name],
            "cpu_median_seconds": statistics.median(cpu[name]),
            "peak_traced_bytes": measure_peak(parse, html, expected),
        }
        for name, parse in parsers.items()
    }


def measure_peak(parse, html, expected):
    gc.collect()
    tracemalloc.start()
    try:
        document = parse(html)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert document.text == expected
    return peak


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be at least one")
    baseline = runpy.run_path(str(args.baseline))["parse_html"]
    cases = {
        "ordinary": ("<p>Text &amp; text.</p>" * 10000, "Text & text." * 10000),
        "short_fragments": ("<p>" + "x<!-- gap -->" * 10000 + "</p>", "x" * 10000),
    }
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
            **measure({"before": baseline, "after": parse_html}, html, expected, args.repeats),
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

# HTML text parsing performance

`parse_html()` combines adjacent text into one string. A profile of 50,000
comment-separated fragments on Python 3.14.7 attributed 18.6 of 19.5 seconds
to the old `handle_data()`. It copied the growing string for each fragment.
The parser now joins each run once.

## Reproduce

Run these commands from the repository root.

```bash
baseline="$(mktemp)"
git show dce760c0b47c094f5ee7ab5ac816738badcfc212:src/webskrap/scraping/markup.py > "$baseline"
uv run --locked --extra dev python scripts/benchmark_markup.py --baseline "$baseline"
rm "$baseline"
```

Each timing case parses identical input with the two versions. The script
records three wall and process CPU timings per version by default. It checks
the expected output after each timing and takes one separate
`tracemalloc` peak measurement. The timing excludes input construction,
output verification and memory tracing. The memory measurement covers Python
allocations during the parse.

To reproduce the separate profile, load the same baseline with
`runpy.run_path` and call its `parse_html` through `cProfile.Profile.runcall`.
Use `"<p>" + ("x" * 128 + "<!-- gap -->") * 50_000 + "</p>"` as input.
Sort the profile by internal time. The baseline benchmark can take a few
minutes on a shared host.

## Measured results

Python 3.14.7 on Linux ARM64. Times are medians of three trials.

| Input | Wall before → after | CPU before → after | Peak Python memory before → after |
| --- | ---: | ---: | ---: |
| 1,000 ordinary paragraphs | 10.24 → 33.86 ms | 8.26 → 8.85 ms | 323,098 → 323,114 B |
| 1,000 fragments | 13.51 → 2.60 ms | 13.39 → 2.55 ms | 1,026,377 → 1,076,289 B |
| 10,000 fragments | 3,545.88 → 26.83 ms | 2,068.55 → 25.26 ms | 10,242,273 → 10,737,505 B |
| 20,000 fragments | 19,823.58 → 100.37 ms | 9,083.05 → 54.07 ms | 20,482,193 → 21,475,297 B |

The largest case used 168× less CPU time. It used 4.8% more peak Python
memory because the fragments stay live until the join. The ordinary case
used 0.59 ms more CPU time. Its wall time varied with other work on the host.
The benchmark covers offline parsing and performs no network or disk I/O
inside the timed region.

## Text and tree invariants

Before each parser callback, appending the joined pending fragments to the
current parent's children would give the same tree and open stack as the old
parser. At startup both trees contain only an empty document root.

- A text callback adds a fragment to the pending run. Joining the run gives
  the old concatenation, including its original whitespace and character
  references as decoded by `HTMLParser`.
- A comment, declaration or unmatched end tag leaves the run and stack in
  place. The regression test for `bf3bad5` also checks that stray end tags
  leave the current parent in place across generated depths and text gaps.
- A start tag flushes any run before it adds an element or pops implied
  end tags. A matched end tag flushes the run before it pops elements.
  When either operation returns to an ancestor, that ancestor's last child
  is the element through which the parser descended.
- At end of input the parser finishes all callbacks and flushes the last
  run. The two trees then have the same elements, parent links, attributes,
  and text children in the same order.

For a run with `k` fragments and total length `L`, appending references
and joining once takes `O(k + L)` work to assemble the text. Repeated
concatenation copies the sum of all prefix lengths, which grows quadratically
with the number of equal-sized fragments.

The tree traversal is iterative. Selector evaluation can still recurse on
long combinator chains. On Python 3.14.7 with the default recursion limit,
this separate case raises `RecursionError` on both revisions:

```python
from webskrap import parse_html

root = parse_html("<div>" * 1_200)
root.css(" > ".join(["div"] * 1_200))
```

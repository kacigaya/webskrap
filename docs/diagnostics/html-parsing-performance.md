# HTML text parsing performance

`parse_html()` combines adjacent text into one string. A profile of 50,000
comment-separated fragments on Python 3.14.7 attributed 18.6 of 19.5 seconds
to the old `handle_data()`. It copied the growing string for each fragment.
The parser stores the first chunk directly. For a fragmented run, it joins
chunks in groups of 256 and combines the groups at the end.

## Reproduce

Run these commands from the repository root.

```bash
baseline="$(mktemp)"
git show dce760c0b47c094f5ee7ab5ac816738badcfc212:src/webskrap/scraping/markup.py > "$baseline"
uv run --locked --extra dev python scripts/benchmark_markup.py --baseline "$baseline"
rm "$baseline"
```

Each timing case parses identical input with the two versions. The script
alternates their order and records three wall and process CPU timings per
version by default. It checks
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

Python 3.14.7 on Linux ARM64. The original and revised parser ran five
times per case. The first PR revision and revised parser ran seven times per
case in a second comparison. CPU figures are medians. Wall samples and
medians are in the benchmark JSON. Other work on the host made wall times
variable.

| Input | CPU original → revised | CPU first patch → revised | Peak Python bytes original → first patch → revised |
| --- | ---: | ---: | ---: |
| 10,000 ordinary paragraphs | 83.61 → 84.85 ms | 85.41 → 81.92 ms | 3,198,338 → 3,198,330 → 3,198,378 |
| 10,000 one-character fragments | 22.95 → 21.70 ms | 18.50 → 20.38 ms | 22,199 → 97,457 → 24,361 |
| 1,000 512-character fragments | 14.26 → 2.88 ms | 2.65 → 2.85 ms | 1,026,177 → 1,076,137 → 1,027,150 |
| 10,000 512-character fragments | 1,977.89 → 27.22 ms | 24.70 → 26.65 ms | 10,242,177 → 10,737,457 → 10,244,914 |
| 20,000 512-character fragments | 8,697.94 → 61.23 ms | 51.44 → 53.46 ms | 20,482,177 → 21,475,297 → 20,486,929 |

The revised parser used 142× less CPU time than the original in the largest
case. The extra grouping uses some of the first patch's CPU gain and reduces
its peak memory. Across the 512-character cases, the revised parser's peak
was within 0.1% of the original. For the one-character case, peak fell by
75% from the first patch and stayed about 2.2 kB above the original. The
ordinary case took 4.1% less CPU time than the first patch and 1.5% more than
the original in the two runs.

The benchmark covers offline parsing and performs no network or disk I/O
inside the timed region. To compare with the first patch, use
`1ed63199fb22ba8535a919d58866a00bda168e05` in the `git show` command.

## Text and tree invariants

Before each callback, the tree and stack agree with the old parser except
when a text run has pending fragments. In that case, replacing the current
parent's last child with the joined blocks and fragments restores the same
tree. At startup both trees contain only an empty document root.

- A text callback saves the first fragment as the last child. A second
  callback adds that fragment and the new one to the buffer. Joining a
  full group preserves its position and content. Joining the groups and
  the last fragments preserves the exact text that `HTMLParser` decoded.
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

For a run with `k` fragments and total length `L`, assembling the groups
and then joining them takes `O(k + L)` work. Groups let the parser release
the individual fragments as it reads them. Repeated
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

from __future__ import annotations

import sys
import traceback

import pytest

from webskrap import html_to_markdown
from webskrap.scraping import results
from webskrap.scraping.markup import Element, parse_html
from webskrap.scraping.results import FetchResult


def _result(
    text: str, *, final_url: str = "https://example.test/", text_only: bool = False
) -> FetchResult:
    return FetchResult(
        url="https://example.test/",
        final_url=final_url,
        status=200,
        ok=True,
        headers={},
        text=text,
        text_only=text_only,
        title="",
        cookies=[],
        timings={},
    )


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        pytest.param("<h1>One</h1><h3>Three</h3>", "# One\n\n### Three", id="headings"),
        pytest.param(
            "<p>Hello <b>bold</b> and <em>soft</em></p>",
            "Hello **bold** and *soft*",
            id="emphasis",
        ),
        pytest.param(
            "<ul><li>one<ul><li>nested</li></ul></li><li>two</li></ul>",
            "- one\n\n  - nested\n- two",
            id="nested-unordered",
        ),
        pytest.param("<ol start=3><li>x</li><li>y</li></ol>", "3. x\n4. y", id="ordered-start"),
        pytest.param(
            "<pre class='language-py'>def f():\n    return '```'\n</pre>",
            "````py\ndef f():\n    return '```'\n````",
            id="fence-longer-than-inner-backticks",
        ),
        pytest.param(
            "<p><code>a`b</code></p>",
            "``a`b``",
            id="code-span-longer-backtick-run",
        ),
        pytest.param(
            "<table><tr><th>a</th><th>b|c</th></tr><tr><td>1</td><td>2</td></tr></table>",
            "| a | b\\|c |\n| --- | --- |\n| 1 | 2 |",
            id="simple-table-escapes-pipes",
        ),
        pytest.param(
            "<table><tr><th>a</th><th>b</th></tr><tr><td>1</td></tr></table>",
            "a | b\n1",
            id="ragged-table-falls-back-to-rows",
        ),
        pytest.param(
            "<table><tr><td colspan=2>x</td></tr><tr><td>1</td><td>2</td></tr></table>",
            "x\n1 | 2",
            id="colspan-table-falls-back-to-rows",
        ),
        pytest.param(
            "<p><a href='/a b'>spaced</a></p>",
            "[spaced](<https://example.test/a b>)",
            id="target-with-space-uses-angle-brackets",
        ),
        pytest.param(
            "<p><a href='x(1).html'>paren</a></p>",
            "[paren](<https://example.test/x(1).html>)",
            id="target-with-parenthesis-uses-angle-brackets",
        ),
        pytest.param(
            "<p><a href='javascript:alert(1)'>js</a> <a href='mailto:me@x.org'>mail</a></p>",
            "js [mail](mailto:me@x.org)",
            id="link-scheme-allowlist",
        ),
        pytest.param(
            "<p><img src='data:image/png;base64,AA' alt='pic'> <img src='/i.png' alt='i'></p>",
            "pic ![i](https://example.test/i.png)",
            id="data-image-dropped-to-alt",
        ),
        pytest.param(
            "<p>Keep \\ * _ [x] `c` end</p>",
            "Keep \\\\ \\* \\_ \\[x\\] \\`c\\` end",
            id="escape-text",
        ),
        pytest.param(
            "<p>1984. A year</p><p>- not a list</p><p># not a heading</p>",
            "1984\\. A year\n\n\\- not a list\n\n\\# not a heading",
            id="escape-line-starts",
        ),
        pytest.param(
            "<div>one</div><div>two</div>",
            "one\n\ntwo",
            id="divs-are-blocks",
        ),
        pytest.param(
            "<p>a<br>b</p><blockquote><p>quoted</p></blockquote><hr>",
            "a\nb\n\n> quoted\n\n---",
            id="line-break-quote-rule",
        ),
        pytest.param(
            "<dl><dt>Term</dt><dd>Definition</dd></dl>",
            "Term\n\n: Definition",
            id="definition-list",
        ),
        pytest.param(
            "<p><strong><b>x</b></strong> <em><i>y</i></em></p>",
            "**x** *y*",
            id="same-emphasis-not-nested",
        ),
        pytest.param(
            "<p><strong><b>x</b></strong></p>",
            "**x**",
            id="strong-in-strong",
        ),
        pytest.param(
            "<p><em><i>y</i></em></p>",
            "*y*",
            id="em-in-em",
        ),
        pytest.param(
            "<p><em>a <strong>b</strong> c</em></p>",
            "*a **b** c*",
            id="strong-inside-em",
        ),
        pytest.param(
            "<p>x</p><div hidden>no</div><div aria-hidden='true'>no</div><script>var a</script>",
            "x",
            id="hidden-and-scripts-dropped",
        ),
        pytest.param(
            "<p>a</p><p>b<script>\n",
            "a\n\nb",
            id="broken-markup-keeps-text",
        ),
    ],
)
def test_html_to_markdown_renders_each_rule(html: str, expected: str) -> None:
    assert html_to_markdown(html, base_url="https://example.test/") == expected


@pytest.mark.parametrize(
    ("html", "base_url", "expected"),
    [
        pytest.param(
            "<base href='https://cdn.test/dir/'><p><a href='x'>x</a></p>",
            "https://example.test/page",
            "[x](https://cdn.test/dir/x)",
            id="base-href-wins",
        ),
        pytest.param(
            "<base href='/root/'><base href='/other/'><p><img src='a.png' alt='a'></p>",
            "https://example.test/page",
            "![a](https://example.test/root/a.png)",
            id="first-base-href-counts",
        ),
        pytest.param(
            "<p><a href='rel'>rel</a></p>",
            None,
            "rel",
            id="no-base-drops-relative-link",
        ),
    ],
)
def test_html_to_markdown_resolves_urls(html: str, base_url: str | None, expected: str) -> None:
    assert html_to_markdown(html, base_url=base_url) == expected


@pytest.mark.parametrize(
    ("html", "main_content", "expected"),
    [
        pytest.param(
            "<body><nav>menu</nav><article><p>Story</p><header>head</header></article>"
            "<footer>foot</footer></body>",
            True,
            "Story",
            id="article-keeps-header-drops-outside-chrome",
        ),
        pytest.param(
            "<body><nav>menu</nav><p>Body</p><footer>foot</footer></body>",
            False,
            "menu\n\nBody\n\nfoot",
            id="chrome-kept-without-main-content",
        ),
        pytest.param(
            "<body><main><p>Main</p></main><aside role='navigation'>side</aside></body>",
            True,
            "Main",
            id="role-navigation-outside-main-dropped",
        ),
        pytest.param(
            "<body><p>Lead</p><main><p>" + "word " * 41 + "</p></main><nav>menu</nav></body>",
            True,
            "word " * 40 + "word",
            id="main-chosen-over-body",
        ),
        pytest.param(
            "<body><div role=main><header><h1>Title</h1></header><p>"
            + "long words here " * 20
            + "</p></div><footer>foot</footer></body>",
            True,
            "# Title\n\n" + "long words here " * 19 + "long words here",
            id="role-main-protects-header",
        ),
        pytest.param(
            "<body><article><p>short</p></article><p>" + "long words here " * 20 + "</p></body>",
            True,
            "short\n\n" + "long words here " * 19 + "long words here",
            id="near-empty-root-falls-back-to-body",
        ),
        pytest.param(
            "<body><article><p>one</p></article><article><p>two</p></article></body>",
            True,
            "one\n\ntwo",
            id="two-articles-use-body",
        ),
    ],
)
def test_html_to_markdown_chooses_the_content_root(
    html: str, main_content: bool, expected: str
) -> None:
    assert html_to_markdown(html, main_content=main_content).strip() == expected.strip()


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        pytest.param("<div>" * 5000 + "x" + "</div>" * 5000, "x", id="div"),
        pytest.param("<span>" * 5000 + "x" + "</span>" * 5000, "x", id="span"),
        pytest.param("<b>" * 5000 + "x" + "</b>" * 5000, "**x**", id="inline-strong"),
        pytest.param("<ul><li>" + "<div>" * 5000 + "x" + "</li></ul>", "- x", id="li"),
        pytest.param(
            "<blockquote>" + "<div>" * 5000 + "x" + "</blockquote>", "> x", id="blockquote"
        ),
        pytest.param("<pre>" + "<span>" * 5000 + "x" + "</pre>", "```\nx\n```", id="pre"),
    ],
)
def test_html_to_markdown_survives_deep_nesting(html: str, expected: str) -> None:
    assert html_to_markdown(html) == expected


def _convert_under_stack(frames: int) -> str:
    if frames:
        return _convert_under_stack(frames - 1)
    return html_to_markdown("<b><i>" * 5000 + "x")


def test_html_to_markdown_falls_back_to_text_on_a_deep_stack() -> None:
    frames = sys.getrecursionlimit() - 150 - len(traceback.extract_stack())

    assert _convert_under_stack(frames) == "x"


def test_main_header_keeps_only_headings_and_nav_is_dropped() -> None:
    html = (
        "<main><header><h1>T</h1><div><ul><li><a href='/x'>lang</a></li></ul></div></header>"
        "<nav><a href='/t'>Talk</a></nav><p>" + "long body " * 30 + "</p></main>"
    )

    markdown = html_to_markdown(html)

    assert markdown.startswith("# T\n\n")
    assert "long body" in markdown
    assert "lang" not in markdown
    assert "Talk" not in markdown


def test_article_header_keeps_heading_and_drops_byline() -> None:
    markdown = html_to_markdown(
        "<article><header><h1>A</h1><p>byline</p></header><p>body</p></article>"
    )

    assert markdown == "# A\n\nbody"


def test_nav_inside_article_is_dropped() -> None:
    markdown = html_to_markdown("<article><nav><a href='/m'>menu</a></nav><p>body</p></article>")

    assert markdown == "body"


def test_main_content_false_keeps_navigation_and_header_contents() -> None:
    html = "<main><header><h1>T</h1><div>lang</div></header><nav>Talk</nav></main>"

    markdown = html_to_markdown(html, main_content=False)

    assert "lang" in markdown
    assert "Talk" in markdown


def test_fetch_result_markdown_converts_html_against_final_url() -> None:
    result = _result("<p><a href='/next'>next</a></p>", final_url="https://example.test/a/")

    assert result.markdown() == "[next](https://example.test/next)"


def test_fetch_result_markdown_rejects_text_only_fetches() -> None:
    result = _result("Readable body", text_only=True)

    with pytest.raises(ValueError, match="text_only"):
        result.markdown()


def test_fetch_result_markdown_cache_follows_final_url() -> None:
    result = _result("<a href='x'>x</a>", final_url="https://a.test/one/")
    assert result.markdown() == "[x](https://a.test/one/x)"

    result.final_url = "https://b.test/two/"
    assert result.markdown() == "[x](https://b.test/two/x)"


def test_fetch_result_markdown_reuses_a_parsed_tree_but_keeps_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parses: list[str] = []

    def counted(html: str) -> Element:
        parses.append(html)
        return parse_html(html)

    monkeypatch.setattr(results, "parse_html", counted)
    queried = _result("<main><a href='x'>x</a></main>")
    assert [element.tag for element in queried.css("a")] == ["a"]
    assert queried.markdown() == "[x](https://example.test/x)"
    assert len(parses) == 1

    converted = _result("<p>only markdown</p>")
    assert converted.markdown() == "only markdown"
    assert converted._document is None


def test_oversized_base_href_is_ignored() -> None:
    base = "https://x.test/" + "a" * 16_000 + "/"
    html = f"<base href='{base}'>" + "".join(f"<a href='r{i}'>link{i}</a>" for i in range(500))

    markdown = html_to_markdown(html)

    assert len(markdown) < 1_500_000
    assert markdown.startswith("link0")


def test_link_output_is_capped_by_a_running_budget() -> None:
    base = "https://x.test/" + "a" * 1_980 + "/"
    html = f"<base href='{base}'>" + "".join(f"<a href='r{i}'>x</a>" for i in range(1_000))

    markdown = html_to_markdown(html)

    assert len(markdown) < 1_200_000
    assert "[x](" in markdown
    assert markdown.endswith("x")


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        pytest.param("<template><main>secret</main></template>ok", "ok", id="template"),
        pytest.param("<main hidden><p>secret</p></main><p>ok</p>", "ok", id="hidden-main"),
        pytest.param(
            "<div hidden><main><p>secret</p></main></div><p>ok</p>", "ok", id="hidden-ancestor"
        ),
        pytest.param(
            "<article aria-hidden='true'><p>secret</p></article><p>ok</p>",
            "ok",
            id="aria-hidden-article",
        ),
        pytest.param(
            "<table><tr><th>a</th></tr><tr hidden><td>secret</td></tr><tr><td>b</td></tr></table>",
            "| a |\n| --- |\n| b |",
            id="hidden-row",
        ),
        pytest.param(
            "<table><tr><th>a</th><th>b</th></tr><tr><td>1</td><td hidden>secret</td></tr></table>",
            "a | b\n1",
            id="hidden-cell",
        ),
    ],
)
def test_hidden_content_is_never_rendered(html: str, expected: str) -> None:
    assert html_to_markdown(html) == expected


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        pytest.param('<a href="http://[">X</a>', "X", id="link-malformed-host"),
        pytest.param('<img src="http://[" alt="pic">', "pic", id="image-malformed-host"),
    ],
)
def test_malformed_urls_keep_the_label(html: str, expected: str) -> None:
    assert html_to_markdown(html) == expected


@pytest.mark.parametrize(
    ("html", "base_url", "expected"),
    [
        pytest.param(
            "&lt;img src=x onerror=alert(1)&gt;",
            None,
            r"\<img src=x onerror=alert(1)\>",
            id="angle-brackets",
        ),
        pytest.param(
            '!<a href="/x">a</a>',
            "https://example.test/",
            r"\![a](https://example.test/x)",
            id="bang-before-link",
        ),
        pytest.param("Hi!", None, "Hi!", id="plain-bang-kept"),
        pytest.param("<p><code>&lt;img&gt;</code></p>", None, "`<img>`", id="code-span-unescaped"),
        pytest.param(
            "<pre>&lt;img&gt; ! [x]</pre>", None, "```\n<img> ! [x]\n```", id="fence-unescaped"
        ),
    ],
)
def test_text_cannot_create_raw_html_or_images(
    html: str, base_url: str | None, expected: str
) -> None:
    assert html_to_markdown(html, base_url=base_url) == expected


def test_root_is_chosen_by_visible_text_not_markup_length() -> None:
    long_href = "https://example.test/" + "p" * 300
    html = f"<body><main><a href='{long_href}'>x</a></main>" + "<p>" + "word " * 60 + "</p></body>"

    assert "word" in html_to_markdown(html)


def test_huge_ordered_list_start_falls_back_to_one() -> None:
    html = f"<ol start='{'9' * 4300}'><li>a</li><li>b</li></ol>"

    assert html_to_markdown(html) == "1. a\n2. b"


@pytest.mark.parametrize("mark", ["¶", "#", "§", "🔗"])
def test_heading_permalink_anchors_are_dropped(mark: str) -> None:
    html = (
        f'<h2>Usage<a class="headerlink" href="#usage">{mark}</a></h2>'
        '<p>See <a href="#usage">usage</a>.</p>'
    )
    assert html_to_markdown(html, base_url="https://docs.test/page") == (
        "## Usage\n\nSee [usage](https://docs.test/page#usage)."
    )

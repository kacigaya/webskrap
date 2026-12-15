import gzip
import time

import pytest

from webskrap.scraping import sitemap
from webskrap.scraping.sitemap import SitemapEntry, SitemapParser, decompress

URLSET = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    "<url><loc>https://h/a</loc><lastmod>2024-01-02</lastmod></url>"
    "<url><loc>https://h/b</loc></url>"
    "</urlset>"
)


def _parse(text: str, chunk: int = 1000) -> SitemapParser:
    parser = SitemapParser()
    for start in range(0, len(text), chunk):
        parser.feed(text[start : start + chunk])
    parser.close()
    return parser


def test_urlset_yields_loc_and_lastmod() -> None:
    parser = _parse(URLSET)
    assert parser.urls == [
        SitemapEntry("https://h/a", "2024-01-02"),
        SitemapEntry("https://h/b", None),
    ]
    assert parser.sitemaps == []
    assert not parser.limited


def test_sitemapindex_yields_child_sitemap_locs() -> None:
    text = (
        "<sitemapindex><sitemap><loc>https://h/s1.xml</loc><lastmod>2024</lastmod></sitemap>"
        "<sitemap><loc> https://h/s2.xml </loc></sitemap></sitemapindex>"
    )
    parser = _parse(text)
    assert parser.sitemaps == ["https://h/s1.xml", "https://h/s2.xml"]
    assert parser.urls == []


@pytest.mark.parametrize(
    ("text", "loc"),
    [
        ("<url><loc><![CDATA[https://h/?a=1&b=2]]></loc></url>", "https://h/?a=1&b=2"),
        ("<url><loc>a<![CDATA[&amp;<b>]]>c</loc></url>", "a&amp;<b>c"),
        ("<url><loc>https://h/&amp;x</loc></url>", "https://h/&x"),
        ("<url><loc>&lt;&gt;&quot;&apos;&amp;</loc></url>", "<>\"'&"),
        ("<url><loc>&#x80;&#65;&#x10FFFF;</loc></url>", "\x80A\U0010ffff"),
        ("<url><loc>&nbsp;x</loc></url>", "&nbsp;x"),
        ("<url><loc>&#0;&#xD800;&#x110000;&#xZZ;</loc></url>", "&#0;&#xD800;&#x110000;&#xZZ;"),
    ],
)
def test_xml_references_and_cdata(text: str, loc: str) -> None:
    assert _parse(text).urls == [SitemapEntry(loc, None)]


@pytest.mark.parametrize("chunk", [1, 2, 3, 5, 7])
def test_references_split_across_chunks(chunk: int) -> None:
    text = "<url><loc>https://h/?a=1&amp;b=&#x80;&#65;&nbsp;</loc><lastmod>2024</lastmod></url>"
    expected = [SitemapEntry("https://h/?a=1&b=\x80A&nbsp;", "2024")]
    assert _parse(text, chunk).urls == expected
    assert _parse(text).urls == expected


def test_cdata_split_across_chunks() -> None:
    text = "<url><loc><![CDATA[https://h/?a=1&b=2]]></loc></url>"
    assert _parse(text, 3).urls == [SitemapEntry("https://h/?a=1&b=2", None)]


@pytest.mark.parametrize(
    "text",
    [
        '<sm:urlset xmlns:sm="http://www.sitemaps.org/schemas/sitemap/0.9">'
        "<sm:url><sm:loc>https://h/a</sm:loc><sm:lastmod>2024</sm:lastmod></sm:url></sm:urlset>",
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        "<url><loc>https://h/a</loc><lastmod>2024</lastmod></url></urlset>",
    ],
)
def test_prefixed_and_default_namespaces(text: str) -> None:
    assert _parse(text).urls == [SitemapEntry("https://h/a", "2024")]


def test_image_loc_is_ignored() -> None:
    text = (
        '<urlset xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">'
        "<url><loc>https://h/page</loc>"
        "<image:image><image:loc>https://h/pic.png</image:loc></image:image>"
        "</url></urlset>"
    )
    assert _parse(text).urls == [SitemapEntry("https://h/page", None)]


def test_unclosed_tag_drops_entries_and_never_adds_wrong_ones() -> None:
    text = (
        "<urlset><url><loc>https://h/a<lastmod>2024</url>"
        "<url><loc>https://h/b</loc></url>"
        "<url><loc>https://h/c</loc>"
    )
    assert _parse(text).urls == [SitemapEntry("https://h/b", None)]


def test_field_closed_implicitly_by_its_parent_is_discarded() -> None:
    text = "<urlset><url><loc>https://h/wrong</url><url><loc>https://h/right</loc></url></urlset>"
    assert _parse(text).urls == [SitemapEntry("https://h/right", None)]


def test_element_depth_limit_stops_parsing() -> None:
    parser = _parse("<x>" * sitemap.MAX_DEPTH)
    assert not parser.limited
    assert _parse("<x>" * (sitemap.MAX_DEPTH + 1)).limited


def test_field_length_limit_stops_parsing() -> None:
    long_loc = "https://h/" + "a" * (sitemap.MAX_FIELD_CHARS - 10)
    assert _parse(f"<url><loc>{long_loc}</loc></url>").urls == [SitemapEntry(long_loc, None)]
    parser = _parse(f"<url><loc>{long_loc}a</loc></url><url><loc>https://h/b</loc></url>")
    assert parser.urls == []
    assert parser.limited


def test_unterminated_field_stops_buffering_at_the_raw_limit() -> None:
    parser = sitemap.SitemapParser()
    chunk = "a" * 1024
    parser.feed("<urlset><url><loc>")
    for _ in range(sitemap.MAX_RAW_FIELD_CHARS // len(chunk) + 1):
        parser.feed(chunk)
    assert parser.limited
    assert parser.urls == []


def test_entry_limit_keeps_entries_before_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sitemap, "MAX_ENTRIES", 2)
    two = "".join(f"<url><loc>https://h/{i}</loc></url>" for i in range(2))
    parser = _parse(two)
    assert len(parser.urls) == 2
    assert not parser.limited
    parser = _parse(
        two + "<url><loc>https://h/3</loc></url><sitemap><loc>https://h/s</loc></sitemap>"
    )
    assert len(parser.urls) == 2
    assert parser.sitemaps == []
    assert parser.limited


def test_parsing_stops_after_a_limit() -> None:
    parser = _parse("<x>" * 20 + "<url><loc>https://h/a</loc></url>")
    assert parser.limited
    parser.feed("<url><loc>https://h/b</loc></url>")
    parser.close()
    assert parser.urls == []


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not xml at all",
        "<url><loc>",
        "</loc></url></urlset>",
        "<url><loc>https://h/a</loc></url",
        "<<<>>>&&&;;;",
    ],
)
def test_malformed_input_yields_no_crash(text: str) -> None:
    parser = _parse(text)
    assert not parser.limited
    assert all(entry.loc.startswith("https://h/") for entry in parser.urls)


def _gzip_members(*parts: bytes) -> bytes:
    return b"".join(gzip.compress(part) for part in parts)


def test_gzip_concatenated_members_are_joined() -> None:
    assert decompress(_gzip_members(b"abc", b"def"), 100) == b"abcdef"


def test_plain_document_passes_through_within_budget() -> None:
    assert decompress(b"<urlset/>", 100) == b"<urlset/>"
    assert decompress(b"", 0) == b""


def test_gzip_exact_budget_succeeds() -> None:
    assert decompress(gzip.compress(b"x" * 10), 10) == b"x" * 10


@pytest.mark.parametrize(
    ("data", "budget", "message"),
    [
        (gzip.compress(b"x" * 10), 9, "size budget"),
        (gzip.compress(b"x"), 0, "size budget"),
        (b"plain text", 4, "size budget"),
        (gzip.compress(b"abcdef")[:-3], 100, "truncated"),
        (b"\x1f\x8b\x08\x00garbage-not-gzip", 100, "malformed gzip"),
        (_gzip_members(b"abc", b"d")[:-2], 100, "truncated"),
    ],
)
def test_decompress_rejects_bombs_zero_budget_and_bad_streams(
    data: bytes, budget: int, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        decompress(data, budget)


def test_decompression_bomb_is_capped() -> None:
    bomb = gzip.compress(b"\x00" * (10 * 1024 * 1024 + 1))
    with pytest.raises(ValueError, match="size budget"):
        decompress(bomb, sitemap.MAX_DECOMPRESSED_BYTES)


def test_gzip_member_cap_accepts_the_limit_and_refuses_one_more() -> None:
    empty = gzip.compress(b"")
    assert sitemap.decompress(empty * sitemap.MAX_GZIP_MEMBERS, 1024) == b""
    with pytest.raises(ValueError, match="too many members"):
        sitemap.decompress(empty * (sitemap.MAX_GZIP_MEMBERS + 1), 1024)


def test_many_empty_gzip_members_are_refused_quickly() -> None:
    data = gzip.compress(b"") * 2000
    started = time.perf_counter()
    with pytest.raises(ValueError):
        sitemap.decompress(data, 1024)
    assert time.perf_counter() - started < 5

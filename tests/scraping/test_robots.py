import pytest

from webskrap.scraping.robots import MAX_CRAWL_DELAY, MAX_RULE_LENGTH, MAX_TEXT_BYTES, RobotsRules


@pytest.mark.parametrize(
    ("text", "path", "expected"),
    [
        ("User-agent: *\nDisallow: /\nAllow: /p", "/p", True),
        ("User-agent: *\nDisallow: /\nAllow: /p", "/p/x", True),
        ("User-agent: *\nDisallow: /\nAllow: /p", "/folder", False),
        ("User-agent: *\nAllow: /folder\nDisallow: /folder", "/folder", True),
        ("User-agent: *\nAllow: /page\nDisallow: /*.htm", "/page.htm", False),
        ("User-agent: *\nAllow: /page\nDisallow: /*.htm", "/page", True),
        ("User-agent: *\nAllow: /page\nDisallow: /*.htm", "/page.php", True),
        ("User-agent: *\nDisallow: /*.php$", "/index.php", False),
        ("User-agent: *\nDisallow: /*.php$", "/index.php?x=1", True),
        ("User-agent: *\nDisallow: /*.php$", "/index.php/x", True),
        ("User-agent: *\nDisallow: /private?x", "/private?x=1", False),
        ("User-agent: *\nDisallow: /private?x", "/private", True),
        ("User-agent: *\nDisallow: /a/*b$", "/a/xb", False),
        ("User-agent: *\nDisallow: /a/*b$", "/a/xbc", True),
        ("User-agent: *\nDisallow: /a/*b$", "/a/b/xb", False),
        ("User-agent: *\nDisallow: /a*/c", "/abb/c/d", False),
        ("User-agent: *\nDisallow: /fish$", "/fish", False),
        ("User-agent: *\nDisallow: /fish$", "/fish.php", True),
        ("User-agent: *\nDisallow:", "/anything", True),
        ("User-agent: *\nDisallow: /a # comment", "/a", False),
        ("User-agent: *\r\nDisallow: /x\r\n", "/x", False),
        ("user-agent: *\nDISALLOW: /x", "/x", False),
        ("User-agent: *\nDisallow: /a%7Eb", "/a~b", False),
        ("User-agent: *\nDisallow: /%7e", "/~", False),
        ("User-agent: *\nDisallow: /a%2fb", "/a/b", True),
        ("User-agent: *\nDisallow: /a%2fb", "/a%2Fb", False),
        ("User-agent: *\nDisallow: /caf%c3%a9", "/caf%C3%A9", False),
    ],
)
def test_allows_follows_rfc9309(text: str, path: str, expected: bool) -> None:
    assert RobotsRules.parse(text).allows(path) is expected


@pytest.mark.parametrize(
    ("text", "path", "expected"),
    [
        ("User-agent: *\nDisallow: /a\n\nUser-agent: *\nDisallow: /b", "/a", False),
        ("User-agent: *\nDisallow: /a\n\nUser-agent: *\nDisallow: /b", "/b", False),
        ("User-agent: bot\nUser-agent: *\nDisallow: /c", "/c", False),
        ("User-agent: bot\nDisallow: /d", "/d", True),
        ("User-agent: bot\nDisallow: /d\n\nUser-agent: *\nAllow: /", "/d", True),
        ("User-agent: *\nSitemap: https://h/s.xml\nDisallow: /e", "/e", False),
    ],
)
def test_group_merging_for_star(text: str, path: str, expected: bool) -> None:
    assert RobotsRules.parse(text).allows(path) is expected


def test_rule_without_user_agent_is_ignored() -> None:
    assert RobotsRules.parse("Disallow: /x").allows("/x")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("User-agent: *\nCrawl-delay: 5", 5.0),
        ("User-agent: *\nCrawl-delay: 100", MAX_CRAWL_DELAY),
        ("User-agent: *\nCrawl-delay: abc", None),
        ("User-agent: *\nCrawl-delay: -1", None),
        ("User-agent: *\nCrawl-delay: nan", None),
        ("User-agent: bot\nCrawl-delay: 9", None),
        ("User-agent: *\nDisallow: /x", None),
    ],
)
def test_crawl_delay(text: str, expected: float | None) -> None:
    assert RobotsRules.parse(text).crawl_delay == expected


def test_sitemap_lines_from_any_group() -> None:
    text = "Sitemap: https://h/a.xml\nUser-agent: bot\nSitemap: https://h/b.xml\n"
    assert RobotsRules.parse(text).sitemaps == ["https://h/a.xml", "https://h/b.xml"]


def test_status_rules() -> None:
    assert RobotsRules.allow_all().allows("/anything?x=1")
    assert not RobotsRules.disallow_all().allows("/")
    assert not RobotsRules.disallow_all().allows("/x?y=1")


def test_text_past_the_read_cap_is_ignored() -> None:
    filler = "#" + "x" * MAX_TEXT_BYTES + "\n"
    text = f"User-agent: *\n{filler}Disallow: /late\n"
    assert len(text.encode()) > MAX_TEXT_BYTES
    assert RobotsRules.parse(text).allows("/late")


def test_rule_over_the_length_limit_is_ignored() -> None:
    rule = "/" + "a" * MAX_RULE_LENGTH
    assert RobotsRules.parse(f"User-agent: *\nDisallow: {rule}").allows(rule)


def test_wildcard_pattern_with_many_stars_is_bounded() -> None:
    pattern = "/" + "*a" * 200 + "*b$"
    assert RobotsRules.parse(f"User-agent: *\nDisallow: {pattern}").allows("/" + "a" * 2000)


@pytest.mark.parametrize("path", ["/café", "/caf%C3%A9", "/caf%c3%a9/menu"])
def test_non_ascii_rule_matches_its_percent_encoded_path(path: str) -> None:
    rules = RobotsRules.parse("User-agent: *\nDisallow: /café\n")

    assert rules.allows(path) is False

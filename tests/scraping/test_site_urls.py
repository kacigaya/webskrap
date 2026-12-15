import pytest

from webskrap.scraping.site_urls import MAX_URL_LENGTH, PathFilter, Scope, normalize


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("HTTP://Example.COM:80/Path?q=1#frag", "http://example.com/Path?q=1"),
        ("https://h:443/", "https://h/"),
        ("http://h:443/", "http://h:443/"),
        ("https://h:80/", "https://h:80/"),
        ("https://h", "https://h/"),
        ("https://h./a", "https://h/a"),
        ("https://h../a", "https://h./a"),
        ("https://[2001:DB8::1]:8443/x", "https://[2001:db8::1]:8443/x"),
        ("http://[::1]/", "http://[::1]/"),
        ("https://h/a%2fb%c3%a9", "https://h/a%2Fb%C3%A9"),
        ("https://h/a?x=%2f", "https://h/a?x=%2f"),
        ("https://h/a#part", "https://h/a"),
    ],
)
def test_normalize_canonical_form(url: str, expected: str) -> None:
    assert normalize(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "ftp://h/",
        "data:text/html,x",
        "about:blank",
        "javascript:alert(1)",
        "https:///path",
        "https://./",
        "https://user@h/",
        "https://user:pw@h/",
        "https://h:99999/",
        "https://h:abc/",
        "https://h:80:90/",
        "https://h:0/",
        "https://::1/",
        "https://[::1/",
        "https://h\\x/",
        "https://h/a\\b",
        "https://h/" + "a" * MAX_URL_LENGTH,
    ],
)
def test_normalize_rejects_unusable_urls(url: str) -> None:
    assert normalize(url) is None


@pytest.mark.parametrize(
    ("start", "url", "expected"),
    [
        ("http://h/x", "https://h/", True),
        ("http://h/", "http://h:80/a", True),
        ("http://h:8080/", "http://h:8080/a", True),
        ("http://h:8080/", "https://h:8080/", True),
        ("http://h:8080/", "http://h/", False),
        ("https://h/", "http://h:8080/", False),
        ("https://h/", "https://a.h/", False),
        ("https://h/", "https://evilh/", False),
        ("https://h/", "ftp://h/", False),
    ],
)
def test_scope_contains_host_and_port(start: str, url: str, expected: bool) -> None:
    assert Scope.from_url(start, include_subdomains=False).contains(url) is expected


@pytest.mark.parametrize(
    ("start", "url", "expected"),
    [
        ("https://www.example.com/", "https://example.com/", True),
        ("https://www.example.com/", "https://a.example.com/", True),
        ("https://www.example.com/", "https://x.a.example.com/", True),
        ("https://www.example.com/", "https://notexample.com/", False),
        ("https://www.example.com/", "https://example.com.evil/", False),
        ("https://example.com/", "https://www.example.com/", True),
        ("https://example.com/", "https://evilexample.com/", False),
    ],
)
def test_scope_include_subdomains(start: str, url: str, expected: bool) -> None:
    assert Scope.from_url(start, include_subdomains=True).contains(url) is expected


def test_scope_without_subdomains_keeps_www_separate() -> None:
    scope = Scope.from_url("https://www.example.com/", include_subdomains=False)
    assert not scope.contains("https://example.com/")
    assert not scope.contains("https://a.www.example.com/")


def test_scope_from_unusable_url_raises() -> None:
    with pytest.raises(ValueError, match="unusable start URL"):
        Scope.from_url("ftp://h/", include_subdomains=False)


@pytest.mark.parametrize(
    ("start", "target", "expected_host"),
    [
        ("http://h/", "https://h/x", "h"),
        ("https://h/", "https://www.h/", "www.h"),
        ("https://www.h/", "http://h/", "h"),
    ],
)
def test_follow_redirect_keeps_host_or_adds_www(
    start: str, target: str, expected_host: str
) -> None:
    scope = Scope.from_url(start, include_subdomains=False)
    followed = scope.follow_redirect(target)
    assert followed is not None
    assert followed.host == expected_host


@pytest.mark.parametrize(
    "target",
    ["https://other/", "https://a.h/", "https://h:8080/", "https://h\\x/", "ftp://h/"],
)
def test_follow_redirect_rejects_other_hosts_and_ports(target: str) -> None:
    scope = Scope.from_url("https://h/", include_subdomains=False)
    assert scope.follow_redirect(target) is None


@pytest.mark.parametrize(
    ("include", "exclude", "path", "expected"),
    [
        (("/docs",), (), "/docs", True),
        (("/docs",), (), "/docs/x", True),
        (("/docs",), (), "/docs-old", False),
        (("/docs",), (), "/", False),
        (("/docs/",), (), "/docs/x", True),
        (("/docs/",), (), "/docs", True),
        ((), (), "/anything", True),
        (("/",), (), "/anything", True),
        ((), ("/docs/private",), "/docs/private/x", False),
        ((), ("/docs/private",), "/docs/x", True),
        (("/docs",), ("/docs/x",), "/docs/x/y", False),
        (("/docs",), ("/docs/x",), "/docs/y", True),
        (("/docs",), ("/docs/x",), "/docs-old/x", False),
    ],
)
def test_path_filter_segment_boundaries(
    include: tuple[str, ...], exclude: tuple[str, ...], path: str, expected: bool
) -> None:
    assert PathFilter(include, exclude).allows(path) is expected


def test_path_filter_limits_prefix_count_and_length() -> None:
    PathFilter(tuple("/p" + str(i) for i in range(20)), ("/" + "a" * 255,))
    with pytest.raises(ValueError, match="at most 20"):
        PathFilter(tuple("/p" + str(i) for i in range(21)))
    with pytest.raises(ValueError, match="256 characters"):
        PathFilter(exclude=("/" + "a" * 256,))

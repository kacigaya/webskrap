from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from webskrap import SessionConfig, WebSkrapClient
from webskrap.driver.cdp_setup import HopGate
from webskrap.scraping import discovery, site_policy, sitemap
from webskrap.scraping.results import Link
from webskrap.scraping.session import WebSkrapSession
from webskrap.scraping.site_fetch import Resource


def _doc(xml: str, *, status: int = 200, content_type: str = "application/xml") -> Resource:
    return Resource(status=status, content_type=content_type, body=xml.encode())


def _urlset(*locs: str) -> str:
    return "<urlset>" + "".join(f"<url><loc>{loc}</loc></url>" for loc in locs) + "</urlset>"


def _index(*locs: str) -> str:
    return (
        "<sitemapindex>"
        + "".join(f"<sitemap><loc>{loc}</loc></sitemap>" for loc in locs)
        + "</sitemapindex>"
    )


def _robots(text: str) -> Resource:
    return Resource(status=200, content_type="text/plain", body=text.encode())


class _Session:
    def __init__(self, docs: dict[str, Resource], links: tuple[str, ...] = ()) -> None:
        self.config = SessionConfig()
        self.docs = docs
        self.links = links
        self.reads: list[str] = []

    async def fetch(self, url: str, *, _hops: HopGate | None = None, **_: Any) -> Any:
        return SimpleNamespace(links=[Link(href=href, text="") for href in self.links])


def _reader(monkeypatch: pytest.MonkeyPatch, session: _Session, delay: float = 0.0) -> None:
    async def read(
        sess: Any, url: str, *, max_bytes: int, check: Any, timeout_s: float
    ) -> Resource:
        session.reads.append(url)
        if delay:
            await asyncio.sleep(delay)
        return session.docs.get(url, Resource(status=404, content_type="text/plain"))

    monkeypatch.setattr(discovery, "read_resource", read)
    monkeypatch.setattr(site_policy, "read_resource", read)


async def _map(session: _Session, url: str = "https://site.test/", **options: Any) -> Any:
    return await discovery.discover(
        session,
        url,
        limit=options.pop("limit", 5000),
        include_subdomains=options.pop("include_subdomains", False),
        sitemap=options.pop("sitemap", True),
        page_links=options.pop("page_links", True),
        max_seconds=options.pop("max_seconds", None),
    )


@pytest.mark.parametrize(
    ("resource", "allowed"),
    [
        (_robots("User-agent: *\nDisallow: /x\n"), False),
        (Resource(status=404, content_type="text/plain"), True),
        (Resource(status=404, content_type="text/html", body=b"<html>"), True),
        (Resource(status=403, content_type="text/plain"), False),
        (Resource(status=429, content_type="text/plain"), False),
        (Resource(status=500, content_type="text/plain"), False),
        (Resource(status=503, content_type="text/html", body=b"<html>"), False),
        (Resource(status=200, content_type="text/html", body=b"<html>"), True),
        (
            Resource(status=200, content_type="text/plain", headers={"cf-mitigated": "challenge"}),
            False,
        ),
        (Resource(error="network"), False),
    ],
)
def test_robots_status_rules(resource: Resource, allowed: bool) -> None:
    rules = site_policy.robots_rules(resource)

    assert rules.allows("/x") is allowed


@pytest.mark.asyncio
async def test_sitemap_entries_precede_page_links_and_dedupe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docs = {
        "https://site.test/robots.txt": _robots(
            "Disallow: /private\nSitemap: https://site.test/s.xml\n"
        ),
        "https://site.test/s.xml": _doc(
            _urlset("https://site.test/a", "https://site.test/b", "https://site.test/private")
        ),
    }
    session = _Session(
        docs, links=("https://site.test/b", "https://site.test/c", "https://other.test/x")
    )
    _reader(monkeypatch, session)

    result = await _map(session)

    assert [(entry.url, entry.source) for entry in result.entries] == [
        ("https://site.test/a", "sitemap"),
        ("https://site.test/b", "sitemap"),
        ("https://site.test/private", "sitemap"),
        ("https://site.test/c", "page"),
    ]
    assert result.stop_reason is None


@pytest.mark.asyncio
async def test_fallback_reads_sitemap_index_after_sitemap_xml_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docs = {
        "https://site.test/sitemap_index.xml": _doc(_index("https://site.test/c.xml")),
        "https://site.test/c.xml": _doc(_urlset("https://site.test/found")),
    }
    session = _Session(docs)
    _reader(monkeypatch, session)

    result = await _map(session, page_links=False)

    assert [entry.url for entry in result.entries] == ["https://site.test/found"]
    assert session.reads == [
        "https://site.test/robots.txt",
        "https://site.test/sitemap.xml",
        "https://site.test/sitemap_index.xml",
        "https://site.test/c.xml",
    ]


@pytest.mark.asyncio
async def test_document_cap_stops_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    children = tuple(f"https://site.test/{n}.xml" for n in range(60))
    docs = {"https://site.test/root.xml": _doc(_index(*children))}
    docs.update({child: _doc(_urlset(child.replace(".xml", ""))) for child in children})
    docs["https://site.test/robots.txt"] = _robots("Sitemap: https://site.test/root.xml\n")
    session = _Session(docs)
    _reader(monkeypatch, session)

    result = await _map(session, page_links=False)

    assert result.stop_reason == "documents"
    assert result.truncated is True
    assert len([url for url in session.reads if url.endswith(".xml") and "root" not in url]) == 49


@pytest.mark.asyncio
async def test_pending_cap_stops_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sitemap, "MAX_PENDING_URLS", 2)
    children = tuple(f"https://site.test/{n}.xml" for n in range(3))
    docs = {
        "https://site.test/robots.txt": _robots("Sitemap: https://site.test/root.xml\n"),
        "https://site.test/root.xml": _doc(_index(*children)),
    }
    session = _Session(docs)
    _reader(monkeypatch, session)

    result = await _map(session, page_links=False)

    assert result.stop_reason == "pending"


@pytest.mark.asyncio
async def test_limit_and_scope_filter_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    docs = {
        "https://site.test/robots.txt": _robots("Sitemap: https://site.test/s.xml\n"),
        "https://site.test/s.xml": _doc(
            _urlset(
                "https://sub.site.test/in",
                "https://site.test:8443/port",
                "https://site.test/one",
                "https://site.test/two",
            )
        ),
    }
    session = _Session(docs)
    _reader(monkeypatch, session)

    subdomains = await _map(session, include_subdomains=True, page_links=False)
    limited = await _map(session, limit=2, page_links=False)

    assert [entry.url for entry in subdomains.entries] == [
        "https://sub.site.test/in",
        "https://site.test/one",
        "https://site.test/two",
    ]
    assert [entry.url for entry in limited.entries] == [
        "https://site.test/one",
        "https://site.test/two",
    ]
    assert limited.stop_reason == "limit"


@pytest.mark.asyncio
async def test_deadline_keeps_entries_found_so_far(monkeypatch: pytest.MonkeyPatch) -> None:
    docs = {
        "https://site.test/robots.txt": _robots(
            "Sitemap: https://site.test/fast.xml\nSitemap: https://site.test/slow.xml\n"
        ),
        "https://site.test/fast.xml": _doc(_urlset("https://site.test/early")),
    }
    session = _Session(docs)

    async def read(sess: Any, url: str, **_: Any) -> Resource:
        if url.endswith("slow.xml"):
            await asyncio.sleep(10)
        return session.docs.get(url, Resource(status=404, content_type="text/plain"))

    monkeypatch.setattr(discovery, "read_resource", read)
    monkeypatch.setattr(site_policy, "read_resource", read)

    result = await _map(session, page_links=False, max_seconds=0.3)

    assert [entry.url for entry in result.entries] == ["https://site.test/early"]
    assert result.stop_reason == "deadline"


@pytest.mark.asyncio
async def test_origin_cap_refuses_robots_for_extra_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(site_policy, "MAX_ORIGINS", 1)
    docs = {
        "https://site.test/robots.txt": _robots("Sitemap: https://site.test/s.xml\n"),
        "https://site.test/s.xml": _doc(_urlset("https://site.test/kept")),
        "http://site.test/robots.txt": _robots("Sitemap: http://site.test/other.xml\n"),
        "http://site.test/other.xml": _doc(_urlset("http://site.test/dropped")),
    }
    session = _Session(docs)
    _reader(monkeypatch, session)

    result = await _map(session, page_links=False)

    assert [entry.url for entry in result.entries] == ["https://site.test/kept"]


@pytest.mark.asyncio
async def test_start_redirect_to_www_moves_the_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Redirecting(_Session):
        async def fetch(self, url: str, *, _hops: HopGate | None = None, **_: Any) -> Any:
            assert _hops is not None
            assert await _hops.check("https://www.site.test/") is None
            return SimpleNamespace(links=[Link(href="https://www.site.test/page", text="")])

    session = _Redirecting({"https://site.test/robots.txt": _robots("")})
    _reader(monkeypatch, session)

    result = await _map(session, sitemap=False)

    assert [entry.url for entry in result.entries] == ["https://www.site.test/page"]


@pytest.mark.asyncio
async def test_map_denies_downloads_in_its_temporary_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class _Temporary:
        async def _deny_downloads(self) -> None:
            calls.append("deny")

        async def map(self, url: str, **_: Any) -> str:
            calls.append("map")
            return "result"

    client = WebSkrapClient()

    async def session(name: str, **_: Any) -> Any:
        return _Temporary()

    monkeypatch.setattr(client, "session", session)
    monkeypatch.setattr(client, "close_session", _noop_close)

    assert await client.map("https://site.test/") == "result"
    assert calls == ["deny", "map"]


async def _noop_close(name: str) -> bool:
    return True


@pytest.mark.asyncio
async def test_deny_downloads_names_the_session_context() -> None:
    sent: list[tuple[str, dict[str, Any]]] = []

    class _Connection:
        async def send(self, method: str, params: dict[str, Any]) -> None:
            sent.append((method, params))

    session = WebSkrapSession(
        name="x",
        browser=SimpleNamespace(connection=_Connection()),
        config=SessionConfig(),
        profile=None,
        context_id="ctx-1",
    )

    await session._deny_downloads()

    assert sent == [
        ("Browser.setDownloadBehavior", {"behavior": "deny", "browserContextId": "ctx-1"})
    ]


@pytest.mark.asyncio
async def test_expired_budget_stops_page_only_discovery_when_robots_disallow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session({"https://site.test/robots.txt": _robots("User-agent: *\nDisallow: /\n")})
    _reader(monkeypatch, session)

    result = await _map(session, sitemap=False, max_seconds=0)

    assert result.stop_reason == "deadline"
    assert result.truncated is True

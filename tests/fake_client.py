from __future__ import annotations

from typing import Any

from webskrap.scraping.results import FetchResult, SearchHit, SearchResult


class FakeClient:
    calls: list[dict[str, Any]]

    async def __aenter__(self) -> FakeClient:
        return self

    async def __aexit__(
        self,
        _exc_type: object,
        _exc: object,
        _traceback: object,
    ) -> None:
        pass

    async def fetch(self, url: str, **kwargs: Any) -> FetchResult:
        self.calls.append({"url": url, **kwargs})
        text = "Readable body" if kwargs.get("text_only") else "<html>abcdef</html>"
        return FetchResult(
            url=url,
            final_url=f"{url}/final",
            status=200,
            ok=True,
            headers={"content-type": "text/html"},
            text=text,
            title="Example",
            cookies=[],
            timings={"elapsed_ms": 12.34},
        )

    async def search(self, query: str, **kwargs: Any) -> SearchResult:
        self.calls.append({"query": query, **kwargs})
        hits = [
            SearchHit(title="Example Domain", url="https://example.com/", snippet="Illustrative."),
            SearchHit(title="IANA", url="https://www.iana.org/help/example-domains"),
        ]
        return SearchResult(
            query=query,
            engine=kwargs["engine"],
            url="https://www.bing.com/search?q=example+domain",
            final_url="https://www.bing.com/search?q=example+domain",
            status=200,
            ok=True,
            hits=hits[: kwargs["max_results"]],
            hits_total=len(hits),
            timings={"elapsed_ms": 12.34},
        )

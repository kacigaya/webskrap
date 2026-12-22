"""Page ownership, fetching, and searching within a browser session."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

from anyio import CancelScope

from webskrap.browser.consent import SETTLED_PAGE_TIMEOUT_MS
from webskrap.browser.consent import decline_cookies as _decline_cookies
from webskrap.challenges import (
    EventRecorder,
    guarded,
    raise_for_challenge,
    record_documents,
    response_headers,
    response_status,
    settle,
)
from webskrap.challenges import clear as clear_challenges
from webskrap.config.models import ResourcePolicy, SessionConfig, WaitUntil
from webskrap.config.profile import BrowserProfile
from webskrap.config.search import SearchEngine
from webskrap.display import VirtualDisplay
from webskrap.driver import cdp_dom, cdp_setup
from webskrap.driver.cdp import CDPPage
from webskrap.driver.cdp_setup import HopGate
from webskrap.driver.launch import CDPBrowser
from webskrap.driver.polling import poll
from webskrap.driver.private_net import PrivateNetGuard
from webskrap.errors import (
    ErrorCode,
    WebSkrapError,
)
from webskrap.scraping.crawl import Crawl, crawl_options
from webskrap.scraping.discovery import discover
from webskrap.scraping.results import FetchResult, Link, MapResult, SearchResult
from webskrap.scraping.search import parse_results, resolve_redirects, search_url
from webskrap.security.urls import validate_url

# Collects every anchor's resolved absolute URL once, in document order, and
# returns the first ``max`` of them plus the unique total. Deduplicating in the
# page keeps a nav bar repeated in a footer from filling the whole budget, and
# `a.href` (not getAttribute) resolves relative paths against the final URL.
LINKS_SCRIPT = """(max) => {
  const seen = new Set();
  const links = [];
  for (const anchor of document.querySelectorAll('a[href]')) {
    const href = anchor.href;
    if (!href || href.startsWith('javascript:') || seen.has(href)) continue;
    seen.add(href);
    if (links.length >= Math.max(0, max)) continue;
    links.push({
      href,
      text: (anchor.innerText || anchor.textContent || '')
        .replace(/\\s+/g, ' ')
        .trim()
        .slice(0, 120),
    });
  }
  return { links, total: seen.size };
}"""

# Matches Playwright's page.content(): doctype plus the serialized document.
_CONTENT_SCRIPT = """() => {
  let html = '';
  if (document.doctype) html = new XMLSerializer().serializeToString(document.doctype);
  if (document.documentElement) html += document.documentElement.outerHTML;
  return html;
}"""
_EXTRACT_SCRIPT = """({ text_only, max_links }) => {
  const text = text_only
    ? (document.body ? document.body.innerText : '')
    : (CONTENT)();
  const collected = max_links === null ? { links: [], total: 0 } : (LINKS)(max_links);
  return {
    url: location.href,
    title: document.title,
    text,
    links: collected.links,
    links_total: collected.total,
  };
}""".replace("CONTENT", _CONTENT_SCRIPT).replace("LINKS", LINKS_SCRIPT)


class WebSkrapSession:
    """One browser context and the helpers that drive pages in it.

    Created by :meth:`WebSkrapClient.session`, not directly. Every page of a
    session shares its cookies and storage. :meth:`close` releases the session
    and its resources; ``async with`` does it for you. Every
    method raises :class:`WebSkrapError` once the session is closed.

    Attributes:
        name: Session name, unique within the owning client.
        browser: The :class:`~webskrap.driver.launch.CDPBrowser` behind the session.
        config: The :class:`~webskrap.config.models.SessionConfig` it was built from.
        profile: The :class:`~webskrap.config.profile.BrowserProfile` applied to it.
    """

    def __init__(
        self,
        *,
        name: str,
        browser: CDPBrowser,
        config: SessionConfig,
        profile: BrowserProfile,
        display: VirtualDisplay | None = None,
        context_id: str | None = None,
        guard: PrivateNetGuard | None = None,
        release: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Adopt a launched browser; :meth:`WebSkrapClient.session` calls this.

        Closing the session releases its context, or the entire browser and
        display when the session owns them. ``release`` then gives up its
        share of a browser the client lent it.
        """
        self.name = name
        self.browser = browser
        self.config = config
        self.profile = profile
        self._display = display
        self._context_id = context_id
        self.guard = guard
        self._release = release
        self._closed = False

    async def __aenter__(self) -> WebSkrapSession:
        """Enter the session unchanged; its browser is already running."""
        return self

    async def __aexit__(
        self,
        _exc_type: object,
        _exc: object,
        _traceback: object,
    ) -> None:
        """Close the session, so a failing block still releases the browser."""
        await self.close()

    async def new_page(self, *, text_only: bool = False, _hops: HopGate | None = None) -> CDPPage:
        """Open a page with the session's profile and policies applied.

        With the auto resource policy, text_only skips images, fonts and media.
        Close it with :meth:`close_page` when done; the browser closes any page
        left open when the session closes.
        """
        self._ensure_open()
        page = await self.browser.new_page(context_id=self._context_id)
        try:
            config = self.config
            if config.resource_policy is ResourcePolicy.AUTO:
                config = config.model_copy(
                    update={
                        "resource_policy": ResourcePolicy.LITE if text_only else ResourcePolicy.ALL
                    }
                )
            await cdp_setup.prepare_page(page, config, self.profile, self.guard, _hops)
        except BaseException:
            with CancelScope(shield=True):
                await self.close_page(page)
            raise
        return page

    async def close_page(self, page: CDPPage) -> None:
        """Close a page from :meth:`new_page`. Idempotent."""
        if self.guard is not None:
            self.guard.blocked.pop(page.target_id, None)
        if self.browser.popups is not None:
            self.browser.popups.forget(page.target_id)
        with suppress(WebSkrapError):
            await self.browser.connection.send(
                "Target.closeTarget", {"targetId": page.target_id}, timeout_s=5
            )

    @asynccontextmanager
    async def _open_page(
        self, *, text_only: bool = False, hops: HopGate | None = None
    ) -> AsyncIterator[tuple[CDPPage, EventRecorder]]:
        """Yield a new page that records documents, and close it on exit."""
        page = await self.new_page(text_only=text_only, _hops=hops)
        documents = record_documents(page)
        try:
            yield page, documents
        finally:
            documents.stop()
            with CancelScope(shield=True):
                if hops is not None:
                    await hops.close()
                await self.close_page(page)

    async def fetch(
        self,
        url: str,
        *,
        wait_until: WaitUntil = "domcontentloaded",
        screenshot: bool | str | Path = False,
        timeout_ms: float | None = None,
        text_only: bool = False,
        include_links: bool = False,
        max_links: int = 50,
        decline_cookies: bool | None = None,
        ready_selector: str | None = None,
        solve_cloudflare: bool | None = None,
        solve_datadome: bool | None = None,
        solve_perimeterx: bool | None = None,
        solve_recaptcha: bool | None = None,
        _hops: HopGate | None = None,
    ) -> FetchResult:
        """Open ``url`` in a new page, read it, and close the page.

        The page is always closed, so nothing survives the call except the
        returned data and any cookies the session picked up. When
        ``SessionConfig.decline_cookies`` is set, a consent notice is dismissed
        after navigation and before the text is read.

        Args:
            url: The URL to load.
            wait_until: Load state to wait for.
            screenshot: True for a generated filename, or a path to write a
                full-page PNG to. The path is used as given, so pass a
                destination you control.
            timeout_ms: Navigation timeout; defaults to the config's.
            text_only: Return visible body text instead of page HTML. The auto
                resource policy skips images, fonts and media unless a screenshot
                is requested.
            include_links: Also collect the page's outbound links. Off by
                default because a link-heavy page costs more to return than the
                caller may want.
            max_links: How many links to keep. ``FetchResult.links_total``
                reports how many there were before the cap.
            decline_cookies: Per-call consent override; None uses the config.
            ready_selector: Optional CSS selector or snapshot ref that must
                become visible after consent dismissal. Uses the navigation
                timeout separately.
            solve_cloudflare: Per-call override of
                ``SessionConfig.solve_cloudflare``; None uses the config. When
                on, Cloudflare's Turnstile checkbox is clicked and the real page
                is awaited for up to 60 s, apart from the navigation timeout.
            solve_datadome: Per-call override of
                ``SessionConfig.solve_datadome``; None uses the config. When on,
                DataDome's slider CAPTCHA is dragged and the real page is
                awaited for up to 60 s, apart from the navigation timeout.
            solve_perimeterx: Per-call override of
                ``SessionConfig.solve_perimeterx``; None uses the config. When
                on, HUMAN's (PerimeterX) Press & Hold button is held and the
                real page is awaited for up to 60 s, apart from the navigation
                timeout.
            solve_recaptcha: Per-call override of
                ``SessionConfig.solve_recaptcha``; None uses the config. When
                on, a reCAPTCHA v2 or hCaptcha checkbox on a 403, 429 or 503
                page is clicked and the real page is awaited for up to 60 s,
                apart from the navigation timeout.

        Returns:
            A :class:`~webskrap.scraping.results.FetchResult`. ``ok`` reflects the HTTP
            status, so a 404 returns normally with ``ok=False``.

        Raises:
            WebSkrapError: If the session is closed, the readiness selector is
                blank or invalid (``usage``), a known challenge is detected
                (``blocked``), a main-frame hop reaches a private address under
                the MCP guard (``private_network``), the network fails
                (``navigation``), or a wait runs out (``timeout``).
        """
        self._ensure_open()
        url = validate_url(url)
        if ready_selector is not None and not ready_selector.strip():
            raise WebSkrapError("ready_selector cannot be blank", code=ErrorCode.USAGE)
        started = time.perf_counter()
        timeout_s = (timeout_ms or self.config.navigation_timeout_ms) / 1000
        async with self._open_page(text_only=text_only and not screenshot, hops=_hops) as (
            page,
            documents,
        ):
            try:
                deadline = time.monotonic() + timeout_s
                response = await page.goto(url, wait_until=wait_until, timeout_s=timeout_s)
                solving = {
                    "solve_cloudflare": _override(solve_cloudflare, self.config.solve_cloudflare),
                    "solve_datadome": _override(solve_datadome, self.config.solve_datadome),
                    "solve_perimeterx": _override(solve_perimeterx, self.config.solve_perimeterx),
                    "solve_recaptcha": _override(solve_recaptcha, self.config.solve_recaptcha),
                }
                response = await settle(
                    page, documents, response, wait_until=wait_until, deadline=deadline, **solving
                )
                headers = response_headers(response)
                status = response_status(response)
                await raise_for_challenge(page, headers, status, deadline=deadline, solving=solving)
                declined = await self._decline_after_navigation(
                    page, wait_until, decline_cookies=decline_cookies
                )
                if ready_selector is not None:
                    await _wait_visible(
                        page,
                        ready_selector,
                        timeout_s=timeout_s,
                        headers=headers,
                        status=status,
                        solving=solving,
                    )
                if ready_selector is not None or _override(
                    decline_cookies, self.config.decline_cookies
                ):
                    await raise_for_challenge(
                        page, headers, status, deadline=deadline, solving=solving
                    )
                state = await page.evaluate(
                    _EXTRACT_SCRIPT,
                    {
                        "text_only": text_only,
                        "max_links": (max_links if include_links else None),
                    },
                )
                screenshot_path = await _maybe_screenshot(page, screenshot)
                cookies = await self.cookies()
                self._raise_if_refused(page, _hops)
                return FetchResult(
                    url=url,
                    final_url=(
                        response.get("url", url)
                        if state["url"] == "chrome-error://chromewebdata/"
                        else state["url"]
                    ),
                    status=status,
                    ok=_http_ok(status),
                    headers=headers,
                    text=state["text"],
                    text_only=text_only,
                    title=state["title"],
                    cookies=cookies,
                    timings={"elapsed_ms": (time.perf_counter() - started) * 1000},
                    screenshot_path=screenshot_path,
                    cookie_notice_declined=declined,
                    links=[Link(**link) for link in state["links"]],
                    links_total=state["links_total"],
                )
            except Exception as exc:
                if not (isinstance(exc, WebSkrapError) and exc.code is ErrorCode.PRIVATE_NETWORK):
                    self._raise_if_refused(page, _hops, exc)
                raise

    def _raise_if_refused(
        self, page: CDPPage, hops: HopGate | None, cause: BaseException | None = None
    ) -> None:
        """Raise when the page's main frame reached a refused host or hop.

        ``cause`` is the exception the fetch was already failing with, if any.
        """
        if self.guard is not None and (url := self.guard.blocked.get(page.target_id)):
            msg = f"navigation to a private or local address was blocked: {url}"
            raise WebSkrapError(msg, code=ErrorCode.PRIVATE_NETWORK) from cause
        if hops is None or hops.refusal is None:
            return
        if hops.refusal == "private_network":
            raise WebSkrapError(
                "navigation to a private or local address was blocked",
                code=ErrorCode.PRIVATE_NETWORK,
            ) from cause
        msg = f"navigation was refused: {hops.refusal}"
        raise WebSkrapError(msg, code=ErrorCode.NAVIGATION) from cause

    async def map(
        self,
        url: str,
        *,
        limit: int = 5000,
        include_subdomains: bool = False,
        sitemap: bool = True,
        page_links: bool = True,
        max_seconds: float | None = None,
    ) -> MapResult:
        """List the URLs of ``url``'s site from its robots.txt, sitemaps and links.

        Fetches robots.txt, then the sitemaps it names, then loads ``url`` once for
        its links. Only when robots.txt names no sitemap does it try
        ``/sitemap.xml`` and then ``/sitemap_index.xml``, after the page links.
        Only the start page is loaded; no other page is. Every request follows the
        robots.txt rules of its origin and stays in scope. Entries that robots.txt
        disallows are still listed.

        Args:
            url: Start URL, http or https.
            limit: Most entries to return; discovery stops there with ``limit``.
            include_subdomains: Also keep hosts under the start host.
            sitemap: Read the site's sitemaps.
            page_links: Load the start page and list its links.
            max_seconds: One deadline over every read. When it passes, the entries
                found so far are returned with ``stop_reason="deadline"``.

        Returns:
            A :class:`~webskrap.scraping.results.MapResult`, in discovery order.

        Raises:
            WebSkrapError: If the session is closed, the URL or ``limit`` is
                unusable (``usage``), or the start page is refused under the MCP
                private-network guard (``private_network``).
        """
        self._ensure_open()
        return await discover(
            self,
            url,
            limit=limit,
            include_subdomains=include_subdomains,
            sitemap=sitemap,
            page_links=page_links,
            max_seconds=max_seconds,
        )

    def crawl(
        self,
        url: str,
        *,
        max_pages: int = 50,
        max_depth: int = 2,
        include_paths: tuple[str, ...] | list[str] = (),
        exclude_paths: tuple[str, ...] | list[str] = (),
        include_subdomains: bool = False,
        respect_robots: bool = True,
        output: str = "markdown",
        max_seconds: float | None = None,
        wait_until: WaitUntil = "domcontentloaded",
        timeout_ms: float | None = None,
        ready_selector: str | None = None,
    ) -> Crawl:
        """Return a crawl of ``url``'s site, to be used as an async context manager.

        Pages are read one at a time, breadth-first by depth. Each link is
        followed only when it is in scope, passes the path filters, is not a
        binary file and is allowed by robots.txt of its origin. Each page is
        read with :meth:`fetch`, so consent notices, challenges and the private
        network guard apply to every page.

        Use it as ``async with session.crawl(url) as crawl: async for page in
        crawl: ...``. Leaving the block ends the crawl, also after a ``break``, and
        leaves no tab open. ``crawl.stop_reason`` names why the crawl ended.
        Crawls on one session share cookies but not their frontier or robots
        cache. The session's download behaviour is unchanged.

        Args:
            url: Start URL, http or https.
            max_pages: Most pages to attempt. Skipped links do not count.
            max_depth: Most link hops from the start page.
            include_paths: Crawl only paths under these prefixes.
            exclude_paths: Skip paths under these prefixes; wins over include.
            include_subdomains: Also crawl hosts under the start host.
            respect_robots: Obey robots.txt rules and Crawl-delay (capped at 30 s).
            output: ``"markdown"``, ``"text"`` or ``"html"`` page content.
            max_seconds: One deadline over robots reads, delays and pages.
            wait_until: Load state to wait for on each page.
            timeout_ms: Navigation timeout for each page.
            ready_selector: Optional CSS selector or ref that must be visible.

        Returns:
            A :class:`~webskrap.scraping.crawl.Crawl`.

        Raises:
            WebSkrapError: If the session is closed or an argument is out of range
                (``usage``).
        """
        self._ensure_open()
        return Crawl(
            self,
            crawl_options(
                url,
                max_pages=max_pages,
                max_depth=max_depth,
                include_paths=include_paths,
                exclude_paths=exclude_paths,
                include_subdomains=include_subdomains,
                respect_robots=respect_robots,
                output=output,
                max_seconds=max_seconds,
                wait_until=wait_until,
                timeout_ms=timeout_ms,
                ready_selector=ready_selector,
            ),
        )

    async def _deny_downloads(self) -> None:
        """Refuse downloads in this session's context, or the default context when it has none."""
        params: dict[str, Any] = {"behavior": "deny"}
        if self._context_id is not None:
            params["browserContextId"] = self._context_id
        await self.browser.connection.send("Browser.setDownloadBehavior", params)

    async def search(
        self,
        query: str,
        *,
        engine: SearchEngine = SearchEngine.BING,
        max_results: int = 10,
        timeout_ms: float | None = None,
    ) -> SearchResult:
        """Load ``engine``'s results page for ``query`` and return its hits.

        The page is loaded like a :meth:`fetch` -- same session, so its proxy,
        consent dismissal and persistent profile apply unchanged -- and parsed
        by :mod:`webskrap.scraping.search`. Nothing is retried: an engine that serves a
        challenge page is reported, not argued with.

        Args:
            query: Words to search for; surrounding whitespace is ignored.
            engine: Which engine's results page to load.
            max_results: How many hits to keep. ``SearchResult.hits_total``
                reports how many the page held before the cap.
            timeout_ms: Navigation timeout; defaults to the config's.

        Returns:
            A :class:`~webskrap.scraping.results.SearchResult`.

        Raises:
            WebSkrapError: If the session is closed, the query is blank
                (``usage``), or the engine answered with a bot challenge
                (``blocked``).
        """
        self._ensure_open()
        url = search_url(engine, query)
        started = time.perf_counter()
        timeout_s = (timeout_ms or self.config.navigation_timeout_ms) / 1000
        async with self._open_page() as (page, documents):
            deadline = time.monotonic() + timeout_s
            response = await page.goto(url, wait_until="domcontentloaded", timeout_s=timeout_s)
            # Bing answers a cookie-less session with a head-only interstitial
            # whose script navigates to the real page, and reading at
            # DOMContentLoaded can catch it. Every results, no-results or
            # challenge page renders something in the body, so wait for that;
            # the wait survives the interstitial's navigation.
            await _wait_attached(page, "body > *", timeout_s=timeout_s)
            # The same provider check as fetch, before the engine's own markers.
            solving = self._solving()
            response = await settle(
                page,
                documents,
                response,
                wait_until="domcontentloaded",
                deadline=deadline,
                **solving,
            )
            await raise_for_challenge(
                page,
                response_headers(response),
                response_status(response),
                deadline=deadline,
                solving=solving,
            )
            declined = await self._decline_after_navigation(page, "domcontentloaded")
            state = await page.evaluate(_EXTRACT_SCRIPT, {"text_only": False, "max_links": None})
            hits = parse_results(engine, state["text"])
            shown = await resolve_redirects(page, hits[: max(0, max_results)])
        status = response_status(response)
        return SearchResult(
            query=query,
            engine=engine,
            url=url,
            final_url=state["url"],
            status=status,
            ok=_http_ok(status),
            hits=shown,
            hits_total=len(hits),
            timings={"elapsed_ms": (time.perf_counter() - started) * 1000},
            cookie_notice_declined=declined,
        )

    async def cookies(self) -> list[dict[str, Any]]:
        """Return every cookie in the session, in Playwright's cookie shape."""
        self._ensure_open()
        params = {"browserContextId": self._context_id} if self._context_id is not None else None
        result = await self.browser.connection.send("Storage.getCookies", params)
        return [
            {
                "name": cookie["name"],
                "value": cookie["value"],
                "domain": cookie["domain"],
                "path": cookie["path"],
                "expires": -1 if cookie.get("session") else cookie.get("expires", -1),
                "httpOnly": cookie.get("httpOnly", False),
                "secure": cookie.get("secure", False),
                "sameSite": cookie.get("sameSite", "Lax"),
                **(
                    {
                        "partitionKey": cookie["partitionKey"]["topLevelSite"],
                        "_crHasCrossSiteAncestor": cookie["partitionKey"]["hasCrossSiteAncestor"],
                    }
                    if cookie.get("partitionKey")
                    else {}
                ),
            }
            for cookie in result.get("cookies", [])
        ]

    async def _decline_after_navigation(
        self, page: CDPPage, wait_until: WaitUntil, *, decline_cookies: bool | None = None
    ) -> str | None:
        """Dismiss a consent notice once ``page`` has navigated, if configured."""
        if not _override(decline_cookies, self.config.decline_cookies):
            return None
        budget = self.config.decline_cookies_timeout_ms
        if wait_until == "networkidle":
            # The navigation already waited out the CMP script.
            budget = min(budget, SETTLED_PAGE_TIMEOUT_MS)
        return await self.decline_cookies(page, timeout_ms=budget)

    async def decline_cookies(
        self, page: CDPPage, *, timeout_ms: float | None = None
    ) -> str | None:
        """Click a cookie consent notice's reject control on ``page``.

        Called automatically by :meth:`fetch` unless
        ``SessionConfig.decline_cookies`` is False. Call it directly for pages
        you drive yourself. Returns the strategy that clicked, or None.
        """
        self._ensure_open()
        if timeout_ms is None:
            timeout_ms = self.config.decline_cookies_timeout_ms
        return await _decline_cookies(page, timeout_ms=timeout_ms)

    async def human_click(
        self,
        page: CDPPage,
        selector: str,
        *,
        human: bool = True,
        click_count: int = 1,
        timeout: float | None = None,
    ) -> None:
        """Click ``selector`` (CSS or snapshot ref) along a human cursor path.

        The cursor moves on an eased Bezier curve with jitter and pauses, the
        button is held as long as a person holds it, and a covered element is
        refused. An empty box gets one scroll and measurement retry. The target
        is checked again after moving the cursor, before pressing the button.
        ``human=False`` clicks at the element's center at once.

        The challenges the ``SessionConfig.solve_*`` flags enable are cleared
        first; see :meth:`solve_challenges`. A DataDome slider or HUMAN Press &
        Hold covering the page is also looked for when the click point is
        covered. After one is solved the click is not made: ``challenge_solved``
        is raised so the caller repeats the action whose request was refused.

        Args:
            page: Page from :meth:`new_page`.
            selector: CSS selector or snapshot ref (``e12``) of one element.
            human: Use the humanized path.
            click_count: 1 for a click, 2 for a double-click.
            timeout: Milliseconds to wait for the element; the page default
                when None.

        Raises:
            WebSkrapError: If the session is closed, the selector matches more
                than one element or the element is covered (``usage``), or it
                does not become visible and enabled in time (``timeout``).
                With a ``solve_*`` flag, ``challenge_solved`` after a cover
                was solved, and ``blocked`` when a challenge did not clear.
        """
        self._ensure_open()
        if click_count not in (1, 2):
            raise WebSkrapError("click_count must be 1 or 2", code=ErrorCode.USAGE)

        async def act() -> None:
            if human:
                action = "dblclick" if click_count == 2 else "click"
                await cdp_dom.element_action(page, action, selector, [])
            else:
                await cdp_dom.instant_click(page, selector, click_count=click_count)

        with _PageTimeout(page, timeout):
            await guarded(page, act, self._solving())

    async def human_type(
        self, page: CDPPage, selector: str, text: str, *, timeout: float | None = None
    ) -> None:
        """Click into ``selector`` and type ``text`` with human keystroke timing.

        Keys are held 30 to 90 ms and spaced 40 to 160 ms, with an occasional
        longer pause. ``timeout`` is in milliseconds, as for :meth:`human_click`,
        which also describes the ``solve_*`` handling.

        Raises:
            WebSkrapError: If the session is closed or the field cannot be
                reached; see :meth:`human_click`.
        """
        self._ensure_open()
        with _PageTimeout(page, timeout):
            await guarded(
                page,
                lambda: cdp_dom.element_action(page, "type", selector, [text]),
                self._solving(),
            )

    async def solve_challenges(self, page: CDPPage) -> bool:
        """Solve the challenges the ``SessionConfig.solve_*`` flags enable on ``page``.

        For pages that changed after they loaded. ``solve_datadome`` and
        ``solve_perimeterx`` solve DataDome's slider and HUMAN's Press & Hold
        drawn over the page after a refused request. ``solve_cloudflare`` and
        ``solve_recaptcha`` tick a drawn Turnstile, reCAPTCHA or hCaptcha
        checkbox. Costs one lookup per enabled flag when nothing is drawn;
        ``solve_perimeterx`` reads the whole DOM, so it grows with the page.
        :meth:`human_click` and :meth:`human_type` call it themselves.

        Returns:
            True when a slider or Press & Hold was solved. The request it
            refused was not replayed: repeat the action that triggered it.

        Raises:
            WebSkrapError: ``blocked`` when a challenge did not clear in time,
                or an image challenge opened.
        """
        self._ensure_open()
        return await clear_challenges(page, self._solving())

    def _solving(self) -> dict[str, bool]:
        return {
            "solve_cloudflare": self.config.solve_cloudflare,
            "solve_datadome": self.config.solve_datadome,
            "solve_perimeterx": self.config.solve_perimeterx,
            "solve_recaptcha": self.config.solve_recaptcha,
        }

    async def close(self) -> None:
        """Release the owned browser context or the entire browser and display.

        Idempotent; safe to call after a failed fetch.
        """
        if self._closed:
            return
        self._closed = True
        # MCP cancellation is level-triggered; cleanup must survive every checkpoint.
        with CancelScope(shield=True):
            display, self._display = self._display, None
            try:
                if self._context_id is None:
                    await self.browser.close()
                elif self._release is None or not self.browser.connection.closed:
                    await self.browser.connection.send(
                        "Target.disposeBrowserContext",
                        {"browserContextId": self._context_id},
                        timeout_s=5,
                    )
            except BaseException as exc:
                if display is not None:
                    await display.stop_after(exc)
                raise
            finally:
                if self._release is not None:
                    await self._release()
            if display is not None:
                await display.stop()

    def _ensure_open(self) -> None:
        if self._closed:
            msg = f"session '{self.name}' is closed"
            raise WebSkrapError(msg)


class _PageTimeout:
    """Temporarily set ``page.default_timeout_s`` from a millisecond value."""

    def __init__(self, page: CDPPage, timeout_ms: float | None) -> None:
        self.page = page
        self.timeout_ms = timeout_ms
        self.previous = page.default_timeout_s

    def __enter__(self) -> None:
        if self.timeout_ms is not None:
            self.page.default_timeout_s = self.timeout_ms / 1000

    def __exit__(self, *_: object) -> None:
        self.page.default_timeout_s = self.previous


def _http_ok(status: int | None) -> bool:
    return status is not None and 200 <= status < 400


def _override(value: bool | None, default: bool) -> bool:
    """Return ``value``, or ``default`` when the caller left it None."""
    return default if value is None else value


async def _wait_visible(
    page: CDPPage,
    target: str,
    *,
    timeout_s: float,
    headers: dict[str, str],
    status: int | None,
    solving: dict[str, bool],
) -> None:
    """Wait for ``target`` (CSS or ref) to be visible; check for a challenge on timeout."""

    async def visible() -> bool:
        return await cdp_dom.element_state(page, target) == "visible"

    try:
        await poll(visible, timeout_s * 1000, f"{target} to be visible")
    except WebSkrapError as exc:
        if exc.code is not ErrorCode.TIMEOUT:
            raise
        # A challenge can replace the page while readiness is pending.
        await raise_for_challenge(page, headers, status, deadline=time.monotonic(), solving=solving)
        raise


async def _wait_attached(page: CDPPage, selector: str, *, timeout_s: float) -> None:
    async def attached() -> bool:
        return await cdp_dom.element_state(page, selector) != "detached"

    await poll(attached, timeout_s * 1000, selector)


async def _maybe_screenshot(page: CDPPage, screenshot: bool | str | Path) -> Path | None:
    if not screenshot:
        return None
    path = Path(f"webskrap-{uuid4().hex}.png") if screenshot is True else Path(screenshot)
    path.parent.mkdir(parents=True, exist_ok=True)
    image = await page.screenshot(full_page=True)
    await asyncio.to_thread(path.write_bytes, image)
    return path

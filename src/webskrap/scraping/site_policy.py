"""Scope, path and robots decisions for the hops of a map or crawl.

One :class:`HopPolicy` holds the scope, the robots.txt cache and the deadline
of a discovery or a crawl, so both judge every hop the same way.
"""

from __future__ import annotations

import time
from urllib.parse import urlsplit

from webskrap.scraping import robots
from webskrap.scraping.site_fetch import Resource, Session, read_resource
from webskrap.scraping.site_urls import PathFilter, Scope, normalize

MAX_ORIGINS = 32
ROBOTS_TIMEOUT_S = 10.0
_CHALLENGE_HEADERS = {"cf-mitigated": ("challenge",), "x-amzn-waf-action": ("challenge", "captcha")}
_UNREACHABLE_STATUSES = frozenset({401, 403, 429, 503})


def origin_of(url: str) -> str:
    """Return the scheme and authority of ``url``."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def path_and_query(url: str) -> str:
    """Return the path and query of ``url``, the part robots.txt rules match."""
    parts = urlsplit(url)
    return parts.path + (f"?{parts.query}" if parts.query else "")


def robots_rules(resource: Resource) -> robots.RobotsRules:
    """Return the rules a robots.txt read allows, per the RFC 9309 status rules."""
    status = resource.status
    challenged = any(
        resource.headers.get(name) in values for name, values in _CHALLENGE_HEADERS.items()
    )
    if resource.error is not None or status is None or challenged:
        return robots.RobotsRules.disallow_all()
    if status in _UNREACHABLE_STATUSES:
        return robots.RobotsRules.disallow_all()
    if 400 <= status < 500:
        return robots.RobotsRules.allow_all()
    if 200 <= status < 300:
        if "html" in resource.content_type.lower():
            return robots.RobotsRules.allow_all()
        return robots.RobotsRules.parse(resource.body.decode("utf-8", errors="replace"))
    return robots.RobotsRules.disallow_all()


class HopPolicy:
    """Judges the URLs of one discovery or crawl against its scope and robots.txt.

    Attributes:
        scope: Current scope; a start-page redirect may move it.
        origins: Robots rules read so far, by origin.
    """

    def __init__(
        self,
        session: Session,
        scope: Scope,
        *,
        deadline: float | None,
        path_filter: PathFilter | None = None,
        respect_robots: bool = True,
    ) -> None:
        """Start judging hops for ``scope``, ending at the monotonic ``deadline``."""
        self.session = session
        self.scope = scope
        self.deadline = deadline
        self.path_filter = path_filter or PathFilter()
        self.respect_robots = respect_robots
        self.origins: dict[str, robots.RobotsRules] = {}
        self.last_request: dict[str, float] = {}

    def budget(self, cap: float) -> float:
        """Return ``cap`` seconds, shortened to what the deadline leaves."""
        if self.deadline is None:
            return cap
        return min(cap, max(0.0, self.deadline - time.monotonic()))

    def check_deadline(self) -> None:
        """Raise TimeoutError once the deadline has passed."""
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise TimeoutError

    def wait_before(self, origin: str) -> float:
        """Return the seconds to wait before the next request to ``origin``."""
        rules = self.origins.get(origin)
        last = self.last_request.get(origin)
        if rules is None or rules.crawl_delay is None or last is None:
            return 0.0
        return max(0.0, last + rules.crawl_delay - time.monotonic())

    def passes_deadline(self, seconds: float) -> bool:
        """Return True when waiting ``seconds`` more would reach the deadline."""
        return self.deadline is not None and time.monotonic() + seconds >= self.deadline

    def mark(self, origin: str) -> None:
        """Record that a request to ``origin`` was just made."""
        self.last_request[origin] = time.monotonic()

    async def scope_refusal(self, url: str) -> str | None:
        """Return "off_scope" when ``url`` is out of scope, else None."""
        normalized = normalize(url)
        return None if normalized is not None and self.scope.contains(normalized) else "off_scope"

    async def refusal(self, url: str, *, start_page: bool) -> str | None:
        """Return why a hop to ``url`` is refused, or None when it is allowed.

        ``start_page`` lets a start-page redirect move the scope, as
        :meth:`Scope.follow_redirect` allows.
        """
        normalized = normalize(url)
        if normalized is None:
            return "off_scope"
        if not self.scope.contains(normalized):
            moved = self.scope.follow_redirect(normalized) if start_page else None
            if moved is None:
                return "off_scope"
            self.scope = moved
        if not self.path_filter.allows(urlsplit(normalized).path):
            return "off_scope"
        if not self.respect_robots:
            return None
        rules = await self.rules(origin_of(normalized))
        return None if rules.allows(path_and_query(normalized)) else "robots"

    async def rules(self, origin: str) -> robots.RobotsRules:
        """Return the origin's robots rules, reading robots.txt once per origin.

        A read that outlives the deadline, or a network failure, disallows the origin.
        """
        known = self.origins.get(origin)
        if known is not None:
            return known
        if len(self.origins) >= MAX_ORIGINS:
            return robots.RobotsRules.disallow_all()
        try:
            self.check_deadline()
            resource = await read_resource(
                self.session,
                f"{origin}/robots.txt",
                max_bytes=robots.MAX_TEXT_BYTES,
                check=self.scope_refusal,
                timeout_s=self.budget(ROBOTS_TIMEOUT_S),
            )
        except TimeoutError:
            rules = robots.RobotsRules.disallow_all()
        else:
            rules = robots_rules(resource)
        self.origins[origin] = rules
        self.mark(origin)
        return rules

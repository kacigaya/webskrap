"""URL normalization and scope rules shared by map and crawl.

Private helpers for the map and crawl code. Inputs come from browser-produced
links and start URLs, so :func:`normalize` returns ``None`` instead of raising
for URLs it cannot canonicalize.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

MAX_URL_LENGTH = 2048
MAX_PATH_PREFIXES = 20
MAX_PREFIX_LENGTH = 256
_DEFAULT_PORTS = {"http": 80, "https": 443}
_PERCENT_ESCAPE = re.compile(r"%[0-9a-fA-F]{2}")


def _parts(url: str) -> tuple[str, str, int | None, str, str] | None:
    if len(url) > MAX_URL_LENGTH or "\\" in url:
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = parts.hostname
    if scheme not in _DEFAULT_PORTS or "@" in parts.netloc or not host:
        return None
    if host.endswith("."):
        host = host[:-1]
    if ":" in host:
        if not parts.netloc.startswith("["):
            return None
        host = f"[{host}]"
    if not host or port == 0:
        return None
    if port == _DEFAULT_PORTS[scheme]:
        port = None
    path = _PERCENT_ESCAPE.sub(lambda match: match.group().upper(), parts.path or "/")
    return scheme, host, port, path, parts.query


def normalize(url: str) -> str | None:
    """Return the canonical form of an http or https URL, or None if it is unusable.

    Lower-cases the scheme and host, drops one trailing host dot, the fragment
    and default ports, and upper-cases percent-escape hex digits in the path.

    Args:
        url: Absolute URL, usually a browser-produced link.

    Returns:
        The normalized URL, or None for other schemes, credentials, invalid
        ports, backslashes, a missing host, or URLs over 2,048 characters.
    """
    parts = _parts(url)
    if parts is None:
        return None
    scheme, host, port, path, query = parts
    netloc = host if port is None else f"{host}:{port}"
    return urlunsplit((scheme, netloc, path, query, ""))


@dataclass(frozen=True)
class Scope:
    """Hosts and port that a map or crawl may visit."""

    host: str
    port: int | None
    include_subdomains: bool

    @classmethod
    def from_url(cls, url: str, *, include_subdomains: bool) -> Scope:
        """Build the scope of a start URL.

        Args:
            url: Start URL, in any form :func:`normalize` accepts.
            include_subdomains: Also match subdomains of the base host.

        Returns:
            The scope for the start URL's host and port.

        Raises:
            ValueError: If the URL cannot be normalized.
        """
        parts = _parts(url)
        if parts is None:
            msg = f"unusable start URL: {url!r}"
            raise ValueError(msg)
        _, host, port, _, _ = parts
        return cls(host, port, include_subdomains)

    def contains(self, url: str) -> bool:
        """Return True when ``url`` belongs to this scope.

        Args:
            url: Candidate URL. Unusable URLs are never in scope.

        Returns:
            True when the host and port match this scope's rules.
        """
        parts = _parts(url)
        if parts is None:
            return False
        _, host, port, _, _ = parts
        if port != self.port:
            return False
        if host == self.host:
            return True
        if not self.include_subdomains:
            return False
        base = self.host.removeprefix("www.")
        return host == base or host.endswith(f".{base}")

    def follow_redirect(self, url: str) -> Scope | None:
        """Return the scope that a start-page redirect to ``url`` moves to.

        Args:
            url: Redirect target of the start page.

        Returns:
            A new scope when ``url`` keeps the host (or adds or removes
            ``www.``) and the port, else None.
        """
        parts = _parts(url)
        if parts is None:
            return None
        _, host, port, _, _ = parts
        alternate = (
            self.host.removeprefix("www.") if self.host.startswith("www.") else f"www.{self.host}"
        )
        if port != self.port or host not in (self.host, alternate):
            return None
        return Scope(host, port, self.include_subdomains)


def _under(path: str, prefix: str) -> bool:
    base = prefix.rstrip("/")
    return path == base or path.startswith(f"{base}/")


@dataclass(frozen=True)
class PathFilter:
    """Include and exclude path prefixes, matched on segment boundaries."""

    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Reject filters over the prefix count or length limits."""
        for prefixes in (self.include, self.exclude):
            if len(prefixes) > MAX_PATH_PREFIXES:
                msg = f"at most {MAX_PATH_PREFIXES} path prefixes are allowed"
                raise ValueError(msg)
            if any(len(prefix) > MAX_PREFIX_LENGTH for prefix in prefixes):
                msg = f"a path prefix is limited to {MAX_PREFIX_LENGTH} characters"
                raise ValueError(msg)

    def allows(self, path: str) -> bool:
        """Return True when the URL path passes the filter.

        Args:
            path: URL path, without the query string.

        Returns:
            False when an exclude prefix matches, else True when the include
            list is empty or an include prefix matches.
        """
        if any(_under(path, prefix) for prefix in self.exclude):
            return False
        return not self.include or any(_under(path, prefix) for prefix in self.include)

"""RFC 9309 robots.txt matcher for the ``*`` user agent.

Rules are matched without regular expressions, so no pattern can backtrack
catastrophically. ``Crawl-delay`` and ``Sitemap`` follow the common extensions.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

MAX_TEXT_BYTES = 500 * 1024
MAX_RULE_LENGTH = 2048
MAX_CRAWL_DELAY = 30.0
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_ESCAPE = re.compile(r"%([0-9A-Fa-f]{2})")
_LINE_BREAK = re.compile(r"\r\n|\r|\n")


def _decode_unreserved(match: re.Match[str]) -> str:
    char = chr(int(match.group(1), 16))
    return char if char in _UNRESERVED else f"%{match.group(1).upper()}"


def _encode_non_ascii(text: str) -> str:
    return "".join(
        char if char.isascii() else "".join(f"%{byte:02X}" for byte in char.encode("utf-8"))
        for char in text
    )


def _normalize(text: str) -> str:
    return _ESCAPE.sub(_decode_unreserved, _encode_non_ascii(text))


def _matches(pattern: str, path: str) -> bool:
    anchored = pattern.endswith("$")
    if anchored:
        pattern = pattern[:-1]
    first, *rest = pattern.split("*")
    if not path.startswith(first):
        return False
    if not rest:
        return not anchored or len(path) == len(first)
    *middle, last = rest
    position = len(first)
    for segment in middle:
        found = path.find(segment, position)
        if found < 0:
            return False
        position = found + len(segment)
    if anchored:
        return len(path) - len(last) >= position and path.endswith(last)
    return path.find(last, position) >= 0


def _crawl_delay(value: str) -> float | None:
    try:
        seconds = float(value)
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return min(seconds, MAX_CRAWL_DELAY)


@dataclass
class RobotsRules:
    """Rules for the ``*`` user agent, plus the Crawl-delay and Sitemap lines."""

    rules: list[tuple[bool, str]] = field(default_factory=list)
    crawl_delay: float | None = None
    sitemaps: list[str] = field(default_factory=list)

    @classmethod
    def parse(cls, text: str) -> RobotsRules:
        """Parse robots.txt text.

        Args:
            text: Decoded robots.txt body. Only its first 500 KiB is read.

        Returns:
            The merged rules of every group for ``*``, the first valid
            Crawl-delay of those groups, and every Sitemap line.
        """
        text = (
            text[:MAX_TEXT_BYTES]
            .encode("utf-8", "replace")[:MAX_TEXT_BYTES]
            .decode("utf-8", "ignore")
        )
        result = cls()
        in_group_header = False
        applies = False
        for raw_line in _LINE_BREAK.split(text):
            line = raw_line.split("#", 1)[0].strip()
            name, separator, value = line.partition(":")
            if not separator:
                continue
            name = name.strip().lower()
            value = value.strip()
            if name == "sitemap":
                if value:
                    result.sitemaps.append(value)
            elif name == "user-agent":
                if not in_group_header:
                    applies = False
                in_group_header = True
                applies = applies or value == "*"
            elif name in ("allow", "disallow", "crawl-delay"):
                in_group_header = False
                if not applies:
                    continue
                if name == "crawl-delay":
                    if result.crawl_delay is None:
                        result.crawl_delay = _crawl_delay(value)
                elif value and len(value) <= MAX_RULE_LENGTH:
                    result.rules.append((name == "allow", _normalize(value)))
        return result

    @classmethod
    def allow_all(cls) -> RobotsRules:
        """Return rules for a 4xx robots.txt response, which allows everything."""
        return cls()

    @classmethod
    def disallow_all(cls) -> RobotsRules:
        """Return rules for a 5xx, network error or challenge, which disallows everything."""
        return cls(rules=[(False, "/")])

    def allows(self, path_and_query: str) -> bool:
        """Return True when the ``*`` user agent may fetch the path.

        Args:
            path_and_query: Request target, starting with ``/``. The query
                string is part of the match.

        Returns:
            The verdict of the longest matching rule, where Allow wins a tie.
            True when no rule matches.
        """
        target = _normalize(path_and_query)
        best: tuple[int, bool] | None = None
        for allow, pattern in self.rules:
            if _matches(pattern, target):
                key = (len(pattern), allow)
                if best is None or key > best:
                    best = key
        return best is None or best[1]

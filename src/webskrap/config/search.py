"""Supported search engines."""

from __future__ import annotations

from enum import StrEnum


class SearchEngine(StrEnum):
    """Which search engine's results page a search loads.

    ``BING`` is the default because DuckDuckGo frequently serves bot challenges.
    ``DDG`` selects DuckDuckGo's no-JavaScript HTML endpoint. ``GOOGLE`` loads
    Google's results page; a headless session usually gets its reCAPTCHA, so
    use it with ``virtual_display`` or a headed browser.
    """

    DDG = "ddg"
    BING = "bing"
    GOOGLE = "google"

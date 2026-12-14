"""Match a profile's timezone and languages to the browser's exit IP.

A page compares ``Intl`` and ``navigator.languages`` with the location of the
address it sees. :func:`localize` asks one HTTPS geolocation service, through
the same proxy the browser uses, where that address is, and returns the
profile with the matching timezone and the country's main language.

The lookup runs before launch, because Linux sets both through the browser's
environment. The service sees the exit IP: the proxy's, or this host's own
address when no proxy is set. A rotating proxy can give the browser another
exit than the lookup saw.
"""

from __future__ import annotations

import json
import re
import urllib.request
from typing import Any
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from webskrap.config.models import SessionConfig
from webskrap.config.profile import BrowserProfile
from webskrap.errors import ErrorCode, WebSkrapError

LOOKUP_URL = "https://ipinfo.io/json"
LOOKUP_TIMEOUT_S = 10
MAX_RESPONSE_BYTES = 64 * 1024

#: Main browser language by ISO country code, where it is not English.
COUNTRY_LANGUAGES: dict[str, str] = {
    "AE": "ar", "AR": "es", "AT": "de", "AZ": "az", "BA": "bs", "BD": "bn",
    "BE": "nl", "BG": "bg", "BH": "ar", "BO": "es", "BR": "pt", "BY": "ru",
    "CH": "de", "CL": "es", "CN": "zh", "CO": "es", "CR": "es", "CY": "el",
    "CZ": "cs", "DE": "de", "DK": "da", "DO": "es", "DZ": "fr", "EC": "es",
    "EE": "et", "EG": "ar", "ES": "es", "FI": "fi", "FR": "fr", "GE": "ka",
    "GR": "el", "GT": "es", "HK": "zh", "HN": "es", "HR": "hr", "HU": "hu",
    "ID": "id", "IL": "he", "IQ": "ar", "IR": "fa", "IS": "is", "IT": "it",
    "JO": "ar", "JP": "ja", "KR": "ko", "KW": "ar", "KZ": "ru", "LB": "ar",
    "LT": "lt", "LU": "fr", "LV": "lv", "MA": "fr", "MD": "ro", "ME": "sr",
    "MK": "mk", "MX": "es", "MY": "ms", "NI": "es", "NL": "nl", "NO": "nb",
    "PA": "es", "PE": "es", "PL": "pl", "PT": "pt", "PY": "es", "QA": "ar",
    "RO": "ro", "RS": "sr", "RU": "ru", "SA": "ar", "SE": "sv", "SI": "sl",
    "SK": "sk", "SV": "es", "TH": "th", "TN": "fr", "TR": "tr", "TW": "zh",
    "UA": "uk", "UY": "es", "UZ": "uz", "VE": "es", "VN": "vi",
}  # fmt: skip


def lookup_proxy(config: SessionConfig) -> str | None:
    """Return the proxy URL the lookup must use, credentials included.

    That is ``config.proxy``, else a ``--proxy-server`` launch argument, else
    None, which leaves urllib on the same proxy environment variables
    Chromium reads on Linux.

    Raises:
        WebSkrapError: If the proxy is not ``http://`` (``usage``); urllib
            cannot tunnel through an HTTPS or SOCKS proxy.
    """
    server = config.proxy.server if config.proxy is not None else None
    for arg in config.launch_args:
        if server is None and arg.startswith("--proxy-server="):
            server = arg.split("=", 1)[1]
    if server is None:
        return None
    parts = urlsplit(server)
    if parts.scheme != "http" or not parts.hostname:
        msg = "geoip needs an http:// proxy for its lookup; set the profile's timezone instead"
        raise WebSkrapError(msg, code=ErrorCode.USAGE)
    if config.proxy is None or config.proxy.username is None:
        return f"http://{parts.netloc}"
    credentials = quote(config.proxy.username, safe="")
    if config.proxy.password is not None:
        credentials += ":" + quote(config.proxy.password, safe="")
    return f"http://{credentials}@{parts.netloc}"


def fetch_location(proxy: str | None) -> dict[str, Any]:
    """Return the geolocation service's JSON answer for the exit IP.

    Raises:
        WebSkrapError: If the service cannot be reached or answers with
            something other than a JSON object (``navigation``).
    """
    handlers = [urllib.request.ProxyHandler({"https": proxy})] if proxy else []
    opener = urllib.request.build_opener(*handlers)
    request = urllib.request.Request(LOOKUP_URL, headers={"Accept": "application/json"})
    try:
        with opener.open(request, timeout=LOOKUP_TIMEOUT_S) as response:  # nosec B310
            body = json.loads(response.read(MAX_RESPONSE_BYTES))
    except (OSError, ValueError) as exc:
        msg = f"geoip lookup failed: {type(exc).__name__}"
        raise WebSkrapError(msg, code=ErrorCode.NAVIGATION) from exc
    if not isinstance(body, dict):
        msg = "geoip lookup returned no location"
        raise WebSkrapError(msg, code=ErrorCode.NAVIGATION)
    return body


def localized(profile: BrowserProfile, location: dict[str, Any]) -> BrowserProfile:
    """Return ``profile`` with the timezone and languages of ``location``.

    Raises:
        WebSkrapError: If ``location`` has no known IANA timezone or no
            two-letter country code (``navigation``).
    """
    timezone = location.get("timezone")
    country = location.get("country")
    try:
        ZoneInfo(str(timezone))
    except (ZoneInfoNotFoundError, ValueError) as exc:
        msg = "geoip lookup returned no known timezone"
        raise WebSkrapError(msg, code=ErrorCode.NAVIGATION) from exc
    if not isinstance(country, str) or not re.fullmatch(r"[A-Z]{2}", country):
        msg = "geoip lookup returned no country code"
        raise WebSkrapError(msg, code=ErrorCode.NAVIGATION)
    language = COUNTRY_LANGUAGES.get(country, "en")
    locale = f"{language}-{country}"
    return BrowserProfile.model_validate(
        {
            **profile.model_dump(),
            "timezone_id": timezone,
            "locale": locale,
            "navigator_languages": [locale, language],
        }
    )


def localize(profile: BrowserProfile, config: SessionConfig) -> BrowserProfile:
    """Return ``profile`` matched to the exit IP of ``config``'s proxy.

    Blocking: call it from a worker thread.

    Raises:
        WebSkrapError: If the proxy is unsupported (``usage``), or the lookup
            fails or returns no usable location (``navigation``).
    """
    return localized(profile, fetch_location(lookup_proxy(config)))

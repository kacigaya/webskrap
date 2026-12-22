"""One call that answers "why is this not working here?".

:func:`diagnose` collects everything the CLI's ``doctor`` and the MCP tool of
the same name report: whether a browser launches, which versions are installed,
where WebSkrap reads and writes, which environment overrides are in force, and
which browser sessions exist, plus host facts pages can read, such as a
UTC timezone. A caller debugging a failure otherwise has to ask
five separate questions and already know which five.

Only paths, version strings and the browser's own identity values are
reported. Nothing here reads cookies, storage state, or proxy credentials,
and the fingerprint probe makes no network request.
"""

from __future__ import annotations

import asyncio
import os
import platform
import shutil
import subprocess  # nosec B404  # noqa: S404 - fixed fc-list argv, never a shell
import time
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from webskrap.browser import browser_session
from webskrap.browser.gpu import lavapipe_available
from webskrap.browser.probe import browser_doctor
from webskrap.security.paths import (
    MCP_PROFILE_DIR_ENV,
    OUTPUT_DIR_ENV,
    mcp_profile_root,
    output_root,
)

#: Environment variables that change where WebSkrap reads and writes, or how it
#: launches. All hold paths or flags; none holds a credential.
ENVIRONMENT_VARIABLES = (
    "WEBSKRAP_BROWSER_DIR",
    browser_session.SANDBOX_ENV,
    MCP_PROFILE_DIR_ENV,
    OUTPUT_DIR_ENV,
)


#: Zone names that all mean UTC. A browser reporting one is almost always a
#: server: consumer machines keep a local zone.
UTC_ZONES = frozenset(
    {"UTC", "Etc/UTC", "Etc/Universal", "Universal", "Zulu", "Etc/Zulu", "GMT", "Etc/GMT"}
)


def host_timezone() -> str:
    """Return the timezone a browser launched from here inherits.

    ``TZ`` wins, then the ``/etc/localtime`` symlink target, then the C
    library's abbreviation, which is less precise but never empty.
    """
    if zone := os.environ.get("TZ", "").lstrip(":"):
        return zone
    localtime = Path("/etc/localtime")
    if localtime.is_symlink():
        target = str(localtime.resolve())
        if "/zoneinfo/" in target:
            return target.split("/zoneinfo/", 1)[1]
    return time.tzname[0]


def package_version(name: str) -> str | None:
    """Return an installed distribution's version, or None when it is absent."""
    try:
        return version(name)
    except PackageNotFoundError:  # pragma: no cover - depends on the install
        return None


def font_count() -> int | None:
    """Count distinct primary Fontconfig families, or return None if unavailable."""
    executable = shutil.which("fc-list")
    if executable is None:
        return None
    try:
        result = subprocess.run(  # nosec B603  # noqa: S603
            [str(Path(executable).resolve()), "--format=%{family}\n"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return len(
        {
            line.split(",", 1)[0].strip().casefold()
            for line in result.stdout.splitlines()
            if line.strip()
        }
    )


def fingerprint_warnings(fingerprint: object) -> list[str]:
    """Return advice for values a default one-shot fetch shows pages.

    Each warning names a native fix: a launch setting or a host change,
    never a JavaScript patch, which pages can detect.
    """
    if not isinstance(fingerprint, dict) or not fingerprint:
        return []
    warnings: list[str] = []
    if fingerprint.get("webdriver"):
        warnings.append(
            "navigator.webdriver is true. Keep the default launch flags; a caller "
            "--disable-blink-features flag replaces AutomationControlled."
        )
    if "HeadlessChrome" in str(fingerprint.get("user_agent", "")):
        warnings.append(
            "Headless fetches report HeadlessChrome in the user agent. Use "
            "virtual_display=True or headed mode."
        )
    renderer = fingerprint.get("webgl_renderer")
    if renderer is None:
        warnings.append(
            "WebGL is unavailable, as in a browser with graphics acceleration turned "
            "off. Use gpu='mesa' (Linux with mesa-vulkan-drivers) for a page that "
            "needs WebGL, or a host with a GPU."
        )
    elif "SwiftShader" in str(renderer):
        warnings.append(
            "WebGL renders with SwiftShader, which current Chrome no longer reports "
            "without a GPU. Use gpu='off' or a host with a GPU."
        )
    elif "llvmpipe" in str(renderer):
        warnings.append(
            "WebGL renders with Mesa llvmpipe, an uncommon software renderer. Use "
            "gpu='off' unless the page needs WebGL, or a host with a GPU."
        )
    if fingerprint.get("media_devices") == 0:
        warnings.append(
            "No camera, microphone or speaker is listed; most desktops list some. "
            "Use fake_media_devices=True."
        )
    if fingerprint.get("architecture") == "arm" and "x86" in str(fingerprint.get("platform", "")):
        warnings.append(
            "Client hints report an ARM CPU while navigator.platform reports x86_64. "
            "Chrome does this on ARM Linux, but few visitors do; an x86_64 host "
            "removes it."
        )
    return warnings


async def diagnose() -> dict[str, Any]:
    """Return the full readiness report.

    Launches one headless Chromium through :func:`~webskrap.browser.probe.browser_doctor`
    and adds the surrounding facts. ``ok`` reflects the launch alone, so a
    report can be ``ok`` while listing sessions that are not running.
    """
    probe = await browser_doctor(chromium_sandbox=browser_session.sandbox_enabled(None))
    timezone = host_timezone()
    warnings: list[str] = []
    if timezone in UTC_ZONES:
        warnings.append(
            f"Host timezone is {timezone}, which pages read as a server. Apply a profile "
            "timezone that matches your exit IP (geoip=True / --geoip, or "
            "profile_mode='locale' / --profile-mode locale) or set TZ."
        )
    if probe.get("channel") == "chromium":
        # Bare Chromium is honest, but its Sec-CH-UA names only "Chromium" and
        # a GREASE brand while its user agent says "Chrome". Faking the brand
        # needs a per-page CDP override, which leaks to workers and is avoided.
        warnings.append(
            "Browser is bare Chromium: Sec-CH-UA lists no vendor brand such as "
            '"Google Chrome", which some detectors score as a weak bot signal. '
            "Install Google Chrome or Microsoft Edge where available."
        )
    warnings.extend(fingerprint_warnings(probe.get("fingerprint")))
    return {
        **probe,
        "versions": {
            "webskrap": package_version("webskrap"),
            "mcp": package_version("mcp"),
            "python": platform.python_version(),
        },
        "platform": f"{platform.system()} {platform.machine()}",
        "cpu_architecture": platform.machine(),
        "font_count": await asyncio.to_thread(font_count),
        "paths": {
            "sessions_root": str(browser_session.sessions_root()),
            "output_root": str(output_root()),
            "mcp_profile_root": str(mcp_profile_root()),
        },
        # Reported as None when unset, so a caller can tell "left at the
        # default" from "explicitly set to the default".
        "environment": {name: os.environ.get(name) for name in ENVIRONMENT_VARIABLES},
        "chromium_sandbox": browser_session.sandbox_enabled(),
        # One-shot fetch/search resolve the same default through their own
        # config: sandboxed unless the operator opted out above.
        "chromium_sandbox_one_shot": browser_session.sandbox_enabled(None),
        "sessions_root_symlink": browser_session.sessions_root().is_symlink(),
        "sessions": browser_session.list_sessions(),
        "host_timezone": timezone,
        # Whether gpu="mesa" can start here.
        "mesa_gpu_available": lavapipe_available(),
        "warnings": warnings,
    }

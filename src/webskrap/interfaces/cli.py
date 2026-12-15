"""Typer entry point for the ``webskrap`` command.

Subcommands cover installing browsers, listing profiles, checking the
install, fetching pages, and searching; persistent-session commands live in
:mod:`webskrap.browser_cli` under ``webskrap browser``. This layer parses
arguments, formats output, and turns failures into one-line errors with a
non-zero exit code.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Annotated, Any, NoReturn, TypeVar

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from webskrap.browser.browser_session import sandbox_enabled
from webskrap.browser.channels import with_channel_fallback
from webskrap.browser.diagnostics import diagnose
from webskrap.browser.install import install as install_browser
from webskrap.config.models import GpuBackend, ResourcePolicy, SessionConfig
from webskrap.config.parsing import (
    parse_profile_mode,
    parse_wait_until,
    parse_webrtc_ip_handling_policy,
)
from webskrap.config.profile import BrowserProfile
from webskrap.config.profiles import get_profile, list_profiles
from webskrap.config.search import SearchEngine
from webskrap.errors import (
    EXIT_CODES,
    ErrorCode,
    WebSkrapError,
    first_line,
    is_launch_failure,
    is_sandbox_failure,
)
from webskrap.interfaces.browser_cli import (
    FakeMediaDevicesOption,
    FormatOption,
    GpuOption,
    NoSandboxOption,
    ProfileOption,
    SolveCloudflareOption,
    SolveDatadomeOption,
    SolvePerimeterxOption,
    SolveRecaptchaOption,
    VirtualDisplayOption,
    browser_app,
)
from webskrap.interfaces.cli_output import (
    OutputFormat,
    fail,
    parse_cli_value,
    parse_output_format,
    print_json,
    stderr_console,
)
from webskrap.interfaces.cli_schema import describe_command
from webskrap.scraping.client import WebSkrapClient
from webskrap.scraping.crawl import Crawl, CrawlOptions, crawl_options
from webskrap.scraping.results import shape_fetch_result, shape_search_result
from webskrap.scraping.session import WebSkrapSession

app = typer.Typer(help="WebSkrap browser scraping toolkit.")
app.add_typer(browser_app, name="browser")
console = Console()

T = TypeVar("T")

ChannelOption = Annotated[
    str | None,
    typer.Option("--channel", help="Browser: chrome, msedge, or chromium (Chrome for Testing)."),
]
UserDataDirOption = Annotated[
    Path | None,
    typer.Option("--user-data-dir", help="Persistent browser profile directory."),
]
DeclineCookiesTimeoutMsOption = Annotated[
    float,
    typer.Option(
        "--decline-cookies-timeout-ms",
        min=0,
        help="How long to wait for a cookie consent notice on a page with a consent platform.",
    ),
]
ProfileModeOption = Annotated[
    str,
    typer.Option(
        "--profile-mode",
        help=(
            "How much of --profile pages see: native (none, the default), locale "
            "(locale, timezone, media, headers) or full (also viewport and user agent)."
        ),
    ),
]
ReduceFingerprintSurfaceOption = Annotated[
    bool,
    typer.Option(
        "--reduce-fingerprint-surface",
        help="Disable Chromium WebGL and canvas readback with native browser flags.",
    ),
]
MaskHeadlessUserAgentOption = Annotated[
    bool,
    typer.Option(
        "--mask-headless-user-agent",
        help=(
            "Rewrite HeadlessChrome to Chrome via Chromium's user-agent flag. "
            "Empties high-entropy client hints; prefer --virtual-display."
        ),
    ),
]
LaunchArgsOption = Annotated[
    list[str] | None,
    typer.Option(
        "--launch-arg",
        help="Additional browser launch argument. Repeat for multiple args.",
    ),
]
GeoipOption = Annotated[
    bool,
    typer.Option(
        "--geoip",
        help=(
            "Match the profile's timezone and language to the exit IP, looked up at "
            "ipinfo.io through the proxy. Implies --profile-mode locale."
        ),
    ),
]
WebrtcIpHandlingPolicyOption = Annotated[
    str | None,
    typer.Option(
        "--webrtc-ip-handling-policy",
        help=(
            "Chromium WebRTC IP policy: default, default_public_and_private_interfaces, "
            "default_public_interface_only, or disable_non_proxied_udp."
        ),
    ),
]


@app.command("install")
def install_command(
    force: Annotated[
        bool,
        typer.Option("--force", help="Download again even when this version is installed."),
    ] = False,
    format: FormatOption = "human",
) -> None:
    """Download Chrome for Testing, the browser WebSkrap drives by default."""
    output_format = parse_output_format(format)
    try:
        result = install_browser(force=force)
    except WebSkrapError as exc:
        fail(exc, output_format)
    if output_format == "json":
        print_json({"ok": True, **result})
        return
    state = "Installed" if result["installed"] else "Already installed:"
    console.print(
        f"[green]{state} Chrome for Testing {result['version']}[/green] ({result['platform']})"
    )
    console.print(f"[bold]Executable:[/bold] {result['executable']}", soft_wrap=True)


@app.command("profiles")
def profiles_command(
    format: FormatOption = "human",
) -> None:
    """List the bundled browser profiles."""
    output_format = parse_output_format(format)
    profiles = list_profiles()
    if output_format == "json":
        print_json({"profiles": [profile.model_dump(mode="json") for profile in profiles]})
        return

    table = Table("Name", "Viewport", "Locale", "Timezone", "Mobile", title="WebSkrap Profiles")
    for profile in profiles:
        table.add_row(
            profile.name,
            f"{profile.viewport.width}x{profile.viewport.height}",
            profile.locale,
            profile.timezone_id,
            "yes" if profile.is_mobile else "no",
        )

    console.print(table)


@app.command("schema")
def schema_command(
    format: Annotated[
        str,
        typer.Option("--format", help="Output format: json or human."),
    ] = "json",
) -> None:
    """Describe every command, option and default as one JSON document.

    Written for callers that generate invocations rather than read help text:
    one payload instead of a `--help` run per subcommand.
    """
    output_format = parse_output_format(format)
    schema = describe_command(typer.main.get_command(app), "webskrap")
    if output_format == "json":
        print_json(schema)
        return

    table = Table("Command", "Summary", title="WebSkrap Commands")
    for path, summary in _walk_command_summaries(schema, ()):
        table.add_row(path, summary)
    console.print(table)


def _walk_command_summaries(
    schema: dict[str, Any], prefix: tuple[str, ...]
) -> list[tuple[str, str]]:
    """Flatten a schema into ``("browser open", "Start ...")`` rows."""
    path = (*prefix, str(schema["name"]))
    rows = [] if schema.get("commands") else [(" ".join(path[1:]) or path[0], str(schema["help"]))]
    for child in schema.get("commands", []):
        rows.extend(_walk_command_summaries(child, path))
    return rows


@app.command("mcp")
def mcp_command() -> None:
    """Run the MCP server over stdio, the same server as `webskrap-mcp`."""
    from webskrap.interfaces.mcp_server import main as run_mcp_server

    run_mcp_server()


@app.command("doctor")
def doctor_command(
    format: FormatOption = "human",
) -> None:
    """Check that Chromium is installed and can launch."""
    output_format = parse_output_format(format)
    result = asyncio.run(_doctor())
    if output_format == "json":
        print_json(result)
    else:
        _print_doctor_result(result)
    if not result["ok"]:
        raise typer.Exit(code=1)


async def _doctor() -> dict[str, Any]:
    return await diagnose()


@app.command("fetch")
def fetch_command(
    url: Annotated[str, typer.Argument(help="URL to fetch.")],
    profile: ProfileOption = "desktop-chrome",
    channel: ChannelOption = "chrome",
    user_data_dir: UserDataDirOption = None,
    screenshot: Annotated[
        Path | None,
        typer.Option("--screenshot", help="Write a full-page screenshot to this path."),
    ] = None,
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Write fetched content to this file."),
    ] = None,
    output_format: FormatOption = "human",
    max_chars: Annotated[
        int,
        typer.Option("--max-chars", min=0, help="Maximum JSON text characters."),
    ] = 20_000,
    offset: Annotated[
        int,
        typer.Option(
            "--offset",
            min=0,
            help="Start JSON text at this character; pass back next_text_offset to continue.",
        ),
    ] = 0,
    stdout: Annotated[
        bool,
        typer.Option("--stdout", help="Write fetched content to stdout."),
    ] = False,
    text_only: Annotated[
        bool,
        typer.Option("--text-only", help="Return readable body text instead of HTML."),
    ] = False,
    markdown: Annotated[
        bool,
        typer.Option("--markdown", help="Return the page as Markdown instead of HTML."),
    ] = False,
    links: Annotated[
        bool,
        typer.Option("--links", help="Also collect the page's outbound links."),
    ] = False,
    max_links: Annotated[
        int,
        typer.Option("--max-links", min=0, help="Maximum links to collect."),
    ] = 50,
    quiet: Annotated[
        bool,
        typer.Option("--quiet", help="Suppress human summary output."),
    ] = False,
    wait_until: Annotated[
        str,
        typer.Option("--wait-until", help="commit, domcontentloaded, load, or networkidle."),
    ] = "domcontentloaded",
    ready_selector: Annotated[
        str | None,
        typer.Option("--ready-selector", help="Wait for this CSS selector or ref to be visible."),
    ] = None,
    timeout_ms: Annotated[
        float,
        typer.Option("--timeout-ms", min=1, help="Timeout for navigation and each readiness wait."),
    ] = 30_000,
    resource_policy: Annotated[
        ResourcePolicy,
        typer.Option(
            "--resource-policy",
            help="auto: lite for text without screenshots; all otherwise. Or all, lite, documents.",
        ),
    ] = ResourcePolicy.AUTO,
    decline_cookies: Annotated[
        bool,
        typer.Option(
            "--decline-cookies/--no-decline-cookies",
            help="Click the reject button of a cookie consent notice after load.",
        ),
    ] = True,
    decline_cookies_timeout_ms: DeclineCookiesTimeoutMsOption = 2_000,
    solve_cloudflare: SolveCloudflareOption = False,
    solve_datadome: SolveDatadomeOption = False,
    solve_perimeterx: SolvePerimeterxOption = False,
    solve_recaptcha: SolveRecaptchaOption = False,
    profile_mode: ProfileModeOption = "native",
    reduce_fingerprint_surface: ReduceFingerprintSurfaceOption = False,
    mask_headless_user_agent: MaskHeadlessUserAgentOption = False,
    virtual_display: VirtualDisplayOption = False,
    gpu: GpuOption = GpuBackend.AUTO,
    fake_media_devices: FakeMediaDevicesOption = False,
    launch_args: LaunchArgsOption = None,
    no_sandbox: NoSandboxOption = False,
    webrtc_ip_handling_policy: WebrtcIpHandlingPolicyOption = None,
    geoip: GeoipOption = False,
) -> None:
    """Fetch a URL in headless Chromium and report the result."""
    if markdown and text_only:
        raise typer.BadParameter("cannot be combined with --text-only", param_hint="--markdown")
    parsed_output_format = parse_output_format(output_format)
    selected_profile = get_profile(profile)
    config = _session_config(
        channel=channel,
        no_sandbox=no_sandbox,
        user_data_dir=user_data_dir,
        timeout_ms=timeout_ms,
        resource_policy=resource_policy,
        decline_cookies=decline_cookies,
        decline_cookies_timeout_ms=decline_cookies_timeout_ms,
        solve_cloudflare=solve_cloudflare,
        solve_datadome=solve_datadome,
        solve_perimeterx=solve_perimeterx,
        solve_recaptcha=solve_recaptcha,
        profile_mode=profile_mode,
        reduce_fingerprint_surface=reduce_fingerprint_surface,
        mask_headless_user_agent=mask_headless_user_agent,
        virtual_display=virtual_display,
        gpu=gpu,
        fake_media_devices=fake_media_devices,
        launch_args=launch_args or [],
        webrtc_ip_handling_policy=webrtc_ip_handling_policy,
        geoip=geoip,
    )

    parsed_wait_until = parse_cli_value(wait_until, parse_wait_until)
    result = asyncio.run(
        _run_command(
            lambda client, resolved: client.fetch(
                config=resolved,
                url=url,
                profile=selected_profile,
                wait_until=parsed_wait_until,
                ready_selector=ready_selector,
                screenshot=screenshot or False,
                timeout_ms=timeout_ms,
                text_only=text_only,
                include_links=links,
                max_links=max_links,
            ),
            config,
            parsed_output_format,
        )
    )
    if markdown:
        result = result.model_copy(update={"text": result.markdown()})

    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(result.text, encoding="utf-8")

    if parsed_output_format == "json":
        print_json(shape_fetch_result(result, max_chars, offset))
        return

    if stdout:
        typer.echo(result.text, nl=False)
        return

    if quiet:
        return

    console.print(f"[bold]Status:[/bold] {result.status}")
    console.print(f"[bold]Final URL:[/bold] {result.final_url}")
    console.print(f"[bold]Title:[/bold] {escape(result.title)}")
    if result.cookie_notice_declined:
        console.print(f"[bold]Cookie notice:[/bold] declined ({result.cookie_notice_declined})")
    if links:
        console.print(f"[bold]Links:[/bold] {len(result.links)} of {result.links_total}")
    if result.screenshot_path:
        console.print(f"[bold]Screenshot:[/bold] {result.screenshot_path}", soft_wrap=True)
    if output:
        label = "Markdown" if markdown else "Text" if text_only else "HTML"
        console.print(f"[bold]{label}:[/bold] {output}", soft_wrap=True)


@app.command("search")
def search_command(
    query: Annotated[str, typer.Argument(help="Words to search for.")],
    engine: Annotated[
        SearchEngine,
        typer.Option(
            "--engine", "-e", help="Search engine: bing (default), ddg (DuckDuckGo) or google."
        ),
    ] = SearchEngine.BING,
    max_results: Annotated[
        int,
        typer.Option("--max-results", "-n", min=0, help="Maximum hits to return."),
    ] = 10,
    profile: ProfileOption = "desktop-chrome",
    channel: ChannelOption = "chrome",
    user_data_dir: UserDataDirOption = None,
    output_format: FormatOption = "human",
    timeout_ms: Annotated[
        float,
        typer.Option("--timeout-ms", min=1, help="Navigation timeout."),
    ] = 30_000,
    resource_policy: Annotated[
        ResourcePolicy,
        typer.Option("--resource-policy", help="Resource routing preset."),
    ] = ResourcePolicy.ALL,
    decline_cookies: Annotated[
        bool,
        typer.Option(
            "--decline-cookies/--no-decline-cookies",
            help="Click the reject button of a cookie consent notice on the results page.",
        ),
    ] = True,
    decline_cookies_timeout_ms: DeclineCookiesTimeoutMsOption = 2_000,
    profile_mode: ProfileModeOption = "native",
    reduce_fingerprint_surface: ReduceFingerprintSurfaceOption = False,
    mask_headless_user_agent: MaskHeadlessUserAgentOption = False,
    virtual_display: VirtualDisplayOption = False,
    gpu: GpuOption = GpuBackend.AUTO,
    fake_media_devices: FakeMediaDevicesOption = False,
    launch_args: LaunchArgsOption = None,
    no_sandbox: NoSandboxOption = False,
    webrtc_ip_handling_policy: WebrtcIpHandlingPolicyOption = None,
    geoip: GeoipOption = False,
) -> None:
    """Search the web through the stealth browser and list the organic hits.

    Loads Bing's results page (or DuckDuckGo's HTML page with --engine ddg, or
    Google's with --engine google) and prints each hit's title, URL and snippet
    with the engine's click-tracking unwrapped. Google needs --virtual-display.
    A `blocked` failure means the engine
    served a bot challenge: switch engine or exit IP rather than retrying.
    """
    parsed_output_format = parse_output_format(output_format)
    config = _session_config(
        channel=channel,
        no_sandbox=no_sandbox,
        user_data_dir=user_data_dir,
        timeout_ms=timeout_ms,
        resource_policy=resource_policy,
        decline_cookies=decline_cookies,
        decline_cookies_timeout_ms=decline_cookies_timeout_ms,
        profile_mode=profile_mode,
        reduce_fingerprint_surface=reduce_fingerprint_surface,
        mask_headless_user_agent=mask_headless_user_agent,
        virtual_display=virtual_display,
        gpu=gpu,
        fake_media_devices=fake_media_devices,
        launch_args=launch_args or [],
        webrtc_ip_handling_policy=webrtc_ip_handling_policy,
        geoip=geoip,
    )

    result = asyncio.run(
        _run_command(
            lambda client, resolved: client.search(
                config=resolved,
                query=query,
                engine=engine,
                max_results=max_results,
                profile=get_profile(profile),
                timeout_ms=timeout_ms,
            ),
            config,
            parsed_output_format,
        )
    )

    if parsed_output_format == "json":
        print_json(shape_search_result(result))
        return

    console.print(f"[bold]Engine:[/bold] {result.engine.value}")
    console.print(f"[bold]Status:[/bold] {result.status}")
    console.print(f"[bold]Hits:[/bold] {len(result.hits)} of {result.hits_total}")
    if result.cookie_notice_declined:
        console.print(f"[bold]Cookie notice:[/bold] declined ({result.cookie_notice_declined})")
    # Titles and snippets are page-controlled text; escaped so a "[/bold]" in
    # a result cannot break the render or inject a terminal hyperlink.
    for index, hit in enumerate(result.hits, start=1):
        console.print(f"\n[bold]{index}. {escape(hit.title)}[/bold]")
        console.print(f"   {escape(hit.url)}")
        if hit.snippet:
            console.print(f"   {escape(hit.snippet)}")


@app.command("map")
def map_command(
    url: Annotated[str, typer.Argument(help="Start URL, http or https.")],
    limit: Annotated[
        int,
        typer.Option("--limit", "-n", min=1, help="Most URLs to return."),
    ] = 5000,
    include_subdomains: Annotated[
        bool,
        typer.Option("--include-subdomains", help="Also list URLs on subdomains of the host."),
    ] = False,
    no_sitemap: Annotated[
        bool,
        typer.Option("--no-sitemap", help="Do not read robots.txt sitemaps."),
    ] = False,
    no_page_links: Annotated[
        bool,
        typer.Option("--no-page-links", help="Do not list the start page's links."),
    ] = False,
    max_seconds: Annotated[
        float | None,
        typer.Option("--max-seconds", help="Stop discovery after this many seconds."),
    ] = None,
    profile: ProfileOption = "desktop-chrome",
    channel: ChannelOption = "chrome",
    timeout_ms: Annotated[
        float,
        typer.Option("--timeout-ms", min=1, help="Timeout for each page load and robots read."),
    ] = 30_000,
    no_sandbox: NoSandboxOption = False,
    virtual_display: VirtualDisplayOption = False,
    geoip: GeoipOption = False,
) -> None:
    """List a site's URLs from robots.txt, its sitemaps and the start page's links.

    Prints one JSON object: the entries in discovery order, ``truncated``, and
    ``stop_reason`` when a cap or the deadline ended discovery. Downloads are
    refused in the browser this command starts.
    """
    selected_profile = get_profile(profile)
    config = _session_config(
        channel=channel,
        no_sandbox=no_sandbox,
        user_data_dir=None,
        timeout_ms=timeout_ms,
        resource_policy=ResourcePolicy.AUTO,
        decline_cookies=True,
        decline_cookies_timeout_ms=2_000,
        profile_mode="native",
        reduce_fingerprint_surface=False,
        mask_headless_user_agent=False,
        virtual_display=virtual_display,
        gpu=GpuBackend.AUTO,
        fake_media_devices=False,
        launch_args=[],
        webrtc_ip_handling_policy=None,
        geoip=geoip,
    )
    result = asyncio.run(
        _run_command(
            lambda client, resolved: client.map(
                url,
                config=resolved,
                profile=selected_profile,
                limit=limit,
                include_subdomains=include_subdomains,
                sitemap=not no_sitemap,
                page_links=not no_page_links,
                max_seconds=max_seconds,
            ),
            config,
            "json",
        )
    )
    print_json(result.model_dump(mode="json"))


@app.command("crawl")
def crawl_command(
    url: Annotated[str, typer.Argument(help="Start URL, http or https.")],
    max_pages: Annotated[
        int,
        typer.Option("--max-pages", min=1, help="Most pages to attempt."),
    ] = 50,
    max_depth: Annotated[
        int,
        typer.Option("--max-depth", min=0, help="Most link hops from the start page."),
    ] = 2,
    include_path: Annotated[
        list[str] | None,
        typer.Option("--include-path", help="Crawl only paths under this prefix. Repeatable."),
    ] = None,
    exclude_path: Annotated[
        list[str] | None,
        typer.Option("--exclude-path", help="Skip paths under this prefix. Repeatable."),
    ] = None,
    include_subdomains: Annotated[
        bool,
        typer.Option("--include-subdomains", help="Also crawl hosts under the start host."),
    ] = False,
    ignore_robots: Annotated[
        bool,
        typer.Option("--ignore-robots", help="Do not read or obey robots.txt."),
    ] = False,
    output: Annotated[
        str,
        typer.Option("--output", help="Page content: markdown, text or html."),
    ] = "markdown",
    max_seconds: Annotated[
        float | None,
        typer.Option("--max-seconds", help="Stop the crawl after this many seconds."),
    ] = None,
    max_chars: Annotated[
        int | None,
        typer.Option("--max-chars", min=0, help="Cut each page's content to this many characters."),
    ] = None,
    profile: ProfileOption = "desktop-chrome",
    channel: ChannelOption = "chrome",
    timeout_ms: Annotated[
        float,
        typer.Option("--timeout-ms", min=1, help="Timeout for each page load."),
    ] = 30_000,
    no_sandbox: NoSandboxOption = False,
    virtual_display: VirtualDisplayOption = False,
    geoip: GeoipOption = False,
) -> None:
    """Crawl a site breadth-first and print one JSON line per page.

    Each page is printed as it finishes, then one line holds stop_reason.
    Exits 0 when at least one page was read. Otherwise the exit status is that
    of the failure kind, or navigation when the kinds differ.
    """
    selected_profile = get_profile(profile)
    options = _crawl_options_or_fail(
        url,
        max_pages=max_pages,
        max_depth=max_depth,
        include_paths=include_path or [],
        exclude_paths=exclude_path or [],
        include_subdomains=include_subdomains,
        respect_robots=not ignore_robots,
        output=output,
        max_seconds=max_seconds,
        timeout_ms=timeout_ms,
    )
    config = _session_config(
        channel=channel,
        no_sandbox=no_sandbox,
        user_data_dir=None,
        timeout_ms=timeout_ms,
        resource_policy=ResourcePolicy.AUTO,
        decline_cookies=True,
        decline_cookies_timeout_ms=2_000,
        profile_mode="native",
        reduce_fingerprint_surface=False,
        mask_headless_user_agent=False,
        virtual_display=virtual_display,
        gpu=GpuBackend.AUTO,
        fake_media_devices=False,
        launch_args=[],
        webrtc_ip_handling_policy=None,
        geoip=geoip,
    )
    try:
        successes, failures = asyncio.run(
            _stream_crawl(options, config, selected_profile, max_chars)
        )
    except (typer.Exit, typer.Abort, typer.BadParameter):
        raise
    except Exception as exc:
        _fail_run(exc, "human")
    if successes == 0:
        raise typer.Exit(code=_crawl_exit_status(failures))


def _crawl_options_or_fail(url: str, **options: Any) -> CrawlOptions:
    try:
        return crawl_options(url, **options)
    except WebSkrapError as exc:
        fail(exc, "human")


async def _stream_crawl(
    options: CrawlOptions,
    config: SessionConfig,
    profile: BrowserProfile,
    max_chars: int | None,
) -> tuple[int, list[str]]:
    """Print each crawled page as a JSON line; return the success and failure codes."""
    successes = 0
    failures: list[str] = []
    async with WebSkrapClient() as client, AsyncExitStack() as stack:

        async def open_session(resolved: SessionConfig) -> WebSkrapSession:
            return await stack.enter_async_context(
                client._crawl_session(config=resolved, profile=profile)
            )

        session = await with_channel_fallback(open_session, config, on_retry=_announce_retry)
        crawl = Crawl(session, options)
        async with crawl:
            async for page in crawl:
                if max_chars is not None and len(page.content) > max_chars:
                    page = page.model_copy(
                        update={"content": page.content[:max_chars], "truncated": True}
                    )
                print_json(page.model_dump(mode="json"))
                if page.error is None:
                    successes += 1
                else:
                    failures.append(page.error["code"])
        print_json({"stop_reason": crawl.stop_reason})
    return successes, failures


def _crawl_exit_status(failures: list[str]) -> int:
    kinds = set(failures)
    if len(kinds) == 1:
        try:
            return EXIT_CODES[ErrorCode(kinds.pop())]
        except ValueError:
            pass
    return EXIT_CODES[ErrorCode.NAVIGATION]


def _session_config(
    *,
    channel: str | None,
    no_sandbox: bool,
    user_data_dir: Path | None,
    timeout_ms: float,
    resource_policy: ResourcePolicy,
    decline_cookies: bool,
    decline_cookies_timeout_ms: float,
    profile_mode: str,
    reduce_fingerprint_surface: bool,
    mask_headless_user_agent: bool,
    virtual_display: bool,
    gpu: GpuBackend,
    fake_media_devices: bool,
    launch_args: list[str],
    webrtc_ip_handling_policy: str | None,
    geoip: bool = False,
    solve_cloudflare: bool = False,
    solve_datadome: bool = False,
    solve_perimeterx: bool = False,
    solve_recaptcha: bool = False,
) -> SessionConfig:
    """Build the headless session config that ``fetch`` and ``search`` share."""
    return SessionConfig(
        headless=True,
        channel=channel,
        chromium_sandbox=sandbox_enabled(False if no_sandbox else None),
        user_data_dir=user_data_dir,
        navigation_timeout_ms=timeout_ms,
        resource_policy=resource_policy,
        decline_cookies=decline_cookies,
        decline_cookies_timeout_ms=decline_cookies_timeout_ms,
        solve_cloudflare=solve_cloudflare,
        solve_datadome=solve_datadome,
        solve_perimeterx=solve_perimeterx,
        solve_recaptcha=solve_recaptcha,
        profile_mode=parse_cli_value(profile_mode, parse_profile_mode),
        reduce_fingerprint_surface=reduce_fingerprint_surface,
        mask_headless_user_agent=mask_headless_user_agent,
        virtual_display=virtual_display,
        gpu=gpu,
        fake_media_devices=fake_media_devices,
        launch_args=launch_args,
        webrtc_ip_handling_policy=parse_cli_value(
            webrtc_ip_handling_policy, parse_webrtc_ip_handling_policy
        ),
        geoip=geoip,
    )


async def _run_command(
    run: Callable[[WebSkrapClient, SessionConfig], Awaitable[T]],
    config: SessionConfig,
    output_format: OutputFormat,
) -> T:
    """Run a command with channel fallback and the shared failure format."""

    async def attempt(resolved: SessionConfig) -> T:
        async with WebSkrapClient() as client:
            return await run(client, resolved)

    try:
        return await with_channel_fallback(attempt, config, on_retry=_announce_retry)
    except (typer.Exit, typer.Abort, typer.BadParameter):
        raise
    except Exception as exc:
        _fail_run(exc, output_format)


def _announce_retry(failed: str | None, retry: str | None) -> None:
    stderr_console.print(
        f"[yellow]channel '{failed}' did not launch; retrying with {retry}[/yellow]"
    )


def _fail_run(exc: Exception, output_format: OutputFormat) -> NoReturn:
    if is_sandbox_failure(exc):
        # The first line only says the browser closed; the cause is in the
        # browser log below it.
        message = "Browser did not launch: Chromium's OS sandbox could not start"
        fail(WebSkrapError(message, code=ErrorCode.SANDBOX), output_format)
    if is_launch_failure(exc):
        message = f"Browser did not launch: {first_line(exc)}"
        fail(WebSkrapError(message, code=ErrorCode.BROWSER_LAUNCH), output_format)
    fail(exc, output_format)


def _print_doctor_result(result: dict[str, Any]) -> None:
    message = str(result["message"])
    if result["ok"]:
        console.print(f"[green]{message}[/green]")
    else:
        console.print("[yellow]Chromium is unavailable.[/yellow]")
        console.print(message)
        if hint := result.get("hint"):
            console.print(str(hint))
    _print_doctor_details(result)


def _print_doctor_details(result: dict[str, Any]) -> None:
    """Print the surrounding facts, skipping any a caller stubbed out."""
    if identity := result.get("browser_identity"):
        console.print(f"[bold]Browser:[/bold] {identity}")
    if architecture := result.get("cpu_architecture"):
        console.print(f"[bold]CPU architecture:[/bold] {architecture}")
    if (fonts := result.get("font_count")) is not None:
        console.print(f"[bold]Font families:[/bold] {fonts}")
    if versions := result.get("versions"):
        installed = ", ".join(f"{name} {value or 'missing'}" for name, value in versions.items())
        console.print(f"[bold]Versions:[/bold] {installed}")
    if executable := result.get("executable_path"):
        console.print(f"[bold]Chromium:[/bold] {executable}", soft_wrap=True)
    if paths := result.get("paths"):
        for label, path in paths.items():
            console.print(f"[bold]{label}:[/bold] {path}", soft_wrap=True)
    if environment := result.get("environment"):
        overrides = {name: value for name, value in environment.items() if value is not None}
        console.print(f"[bold]Environment:[/bold] {overrides or 'defaults'}")
    if (sessions := result.get("sessions")) is not None:
        running = sum(1 for entry in sessions if entry["running"])
        console.print(f"[bold]Sessions:[/bold] {len(sessions)} ({running} running)")
    if timezone := result.get("host_timezone"):
        console.print(f"[bold]Host timezone:[/bold] {timezone}")
    if (mesa := result.get("mesa_gpu_available")) is not None:
        console.print(
            f"[bold]Mesa GPU (gpu=mesa):[/bold] {'available' if mesa else 'not installed'}"
        )
    for warning in result.get("warnings") or []:
        console.print(f"[yellow]warning:[/yellow] {warning}")

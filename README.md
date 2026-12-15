<p align="center">
  <img src="https://raw.githubusercontent.com/kacigaya/webskrap/main/assets/webskrap-logo.svg" alt="WebSkrap logo" width="200">
</p>

<h1 align="center">WebSkrap</h1>

<p align="center">
  <strong>Async-first Python scraping on its own Chrome DevTools Protocol
  client, with persistent sessions, resource routing, stealth defaults, web
  search, a CLI, and an MCP server for agents.</strong>
</p>

<p align="center">
  <a href="https://pypi.org/project/webskrap/"><img alt="WebSkrap version on PyPI" src="https://shieldcn.dev/pypi/webskrap.svg?variant=secondary&amp;logo=pypi"></a>
  <a href="https://www.python.org/"><img alt="Python 3.11 or newer" src="https://shieldcn.dev/badge/Python-3.11%2B-3776ab.svg?variant=secondary&amp;logo=python"></a>
  <a href="https://github.com/kacigaya/webskrap/blob/main/LICENSE"><img alt="Apache 2.0 License" src="https://shieldcn.dev/github/license/kacigaya/webskrap.svg?variant=secondary"></a>
</p>

<p align="center">
  <a href="https://github.com/kacigaya/webskrap/blob/main/assets/demo.mp4"><img src="https://raw.githubusercontent.com/kacigaya/webskrap/main/assets/demo-poster.jpg" alt="Play the 24-second WebSkrap demo video: real Chrome passes public bot tests, and an AI agent drives it through the WebSkrap MCP server." width="760"></a>
</p>

## Install

```bash
pip install webskrap
webskrap install
```

`webskrap install` downloads Chrome for Testing. WebSkrap drives it through its
own CDP client, with no Playwright. To upgrade from 2.x, read the
[migration guide](docs/migration-3.0.md).

## Quickstart

```python
import asyncio

from webskrap import WebSkrapClient


async def main() -> None:
    async with WebSkrapClient() as client:
        result = await client.fetch("https://example.com")
        print(result.status, result.title)
        print([a.attrs["href"] for a in result.css("a[href]")])

        pages = await client.fetch_many(
            ["https://example.com", "https://example.org"], text_only=True
        )

        print([page.status for page in pages])

        found = await client.search("example domain", max_results=5)
        for hit in found.hits:
            print(hit.title, hit.url)


asyncio.run(main())
```

`fetch_many` fetches a finite batch in order with one browser. The pages share
cookies and storage, and the first page error stops the batch. For large inputs
or state across batches, use a [named session](https://kacigaya.github.io/webskrap/docs/user-guide/sessions/).

Search uses Bing by default, DuckDuckGo with `engine="ddg"`, or Google with
`engine="google"`. Google needs a virtual display or a headed browser.

```bash
webskrap fetch https://example.com --format json
webskrap fetch https://example.com --stdout --markdown
webskrap search "example domain" --engine ddg --max-results 10
webskrap map https://example.com --limit 200
webskrap crawl https://example.com --max-pages 20 --output text
webskrap mcp
```

## Challenge pages

Known challenge and block pages raise `blocked`. WebSkrap never retries a
refusal. Four opt-in options answer one widget each:

| Python | CLI | Action |
| --- | --- | --- |
| `solve_cloudflare=True` | `--solve-cloudflare` | Clicks the Turnstile checkbox. |
| `solve_datadome=True` | `--solve-datadome` | Drags the DataDome slider. |
| `solve_perimeterx=True` | `--solve-perimeterx` | Holds the HUMAN Press & Hold button. |
| `solve_recaptcha=True` | `--solve-recaptcha` | Clicks a reCAPTCHA v2 or hCaptcha checkbox. |

WebSkrap reads, copies and injects no token, and uses no outside solving
service. For any other CAPTCHA, complete it by hand in a headed session, then
keep the same session, profile and proxy:

```bash
webskrap browser open --headed --session manual URL
```

Use these options only where the site's terms and applicable law allow
automated access. The [Stealth guide](https://kacigaya.github.io/webskrap/docs/user-guide/stealth/)
covers solvers, browser identity and [virtual displays](docs/virtual-display.md).

## Documentation

- [Quickstart](https://kacigaya.github.io/webskrap/docs/getting-started/quickstart/)
- [Python client](https://kacigaya.github.io/webskrap/docs/user-guide/client/) and [API reference](https://kacigaya.github.io/webskrap/docs/api-reference/)
- [CLI](https://kacigaya.github.io/webskrap/docs/user-guide/cli/)
- [MCP server](https://kacigaya.github.io/webskrap/docs/user-guide/mcp/)
- [Stealth](https://kacigaya.github.io/webskrap/docs/user-guide/stealth/)
- [Resource policy](https://kacigaya.github.io/webskrap/docs/user-guide/resource-policy/)
- [Benchmarks](https://kacigaya.github.io/webskrap/docs/benchmarks/)
- [Agent skill](.agents/skills/webskrap/SKILL.md)

The `.claude/skills/webskrap/` and `.codex/skills/webskrap/` folders are
symbolic links to `.agents/skills/webskrap/`. On Windows, enable Developer Mode
and Git's `core.symlinks` before you clone.

## Security and contributing

Read [SECURITY.md](SECURITY.md) for the security model and vulnerability
reports, [CONTRIBUTING.md](CONTRIBUTING.md) for setup and checks, and
[CHANGELOG.md](CHANGELOG.md) for changes.

<!-- mcp-name: io.github.kacigaya/webskrap -->

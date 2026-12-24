---
title: Developing WebSkrap
description: Development notes for contributing to WebSkrap, running tests, browser integrations, and maintaining the Python scraping package.
---

# Development

Clone the repository:

```bash
git clone https://github.com/kacigaya/webskrap.git
cd webskrap
```

Install development dependencies:

```bash
pip install -e ".[dev]"
webskrap install
```

Run tests and lint:

```bash
pytest -q -m "not browser and not live"
ruff check .
ruff format --check .
```

Before you open a pull request, also run the browser tests and the coverage
gate that CI enforces:

```bash
pytest -q -m "not live" --cov=webskrap --cov-report=term-missing --cov-fail-under=85
```

CI runs the unit tests on Python 3.11 to 3.15, type-checks `src/webskrap` with
Pyright in `standard` mode, audits dependencies with `pip-audit`, and validates
package metadata with `twine check` before any release upload.
[CONTRIBUTING.md](https://github.com/kacigaya/webskrap/blob/main/CONTRIBUTING.md)
has the full list.

Hosts that cannot start Chromium's sandbox (unprivileged containers, images
without user namespaces) still run the session tests: the suite probes sandbox
support once and falls back to `WEBSKRAP_CHROMIUM_SANDBOX=0` for those tests.

Build the web docs:

```bash
cd web
bun install --frozen-lockfile
bun audit
bun run lint
NEXT_PUBLIC_BASE_PATH=/webskrap bun run build
```

Run the opt-in live tests only to check third-party bot-detection behavior:

```bash
WEBSKRAP_LIVE=1 pytest -q -m live
```

They need network access, an installed Google Chrome, and public demo sites
that can change without notice.

Generate the headed and headless stealth report:

```bash
WEBSKRAP_LIVE=1 python scripts/live_stealth_report.py --no-open --report-only
```

PowerShell:

```powershell
$env:WEBSKRAP_LIVE=1
python scripts\live_stealth_report.py --no-open --report-only
```

Open `.webskrap/reports/live-stealth-results.html`. For proxy DNS checks, set
`WEBSKRAP_LIVE_EXPECTED_PUBLIC_IP` or `WEBSKRAP_LIVE_EXPECTED_COUNTRY`.

## With uv

The repository includes `uv.lock`, so `uv` runs the same commands without an
activated environment:

```bash
uv run pytest -q
uv run ruff check .
```

## Publishing docs

GitHub Actions deploys the docs when a push to `main` changes `web/`. In the
repository, set Settings > Pages > Source to GitHub Actions.

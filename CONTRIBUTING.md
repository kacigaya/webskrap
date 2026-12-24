# Contributing

Thanks for looking at WebSkrap. This file covers the setup, the checks, and
what a reviewable pull request looks like.

## Requirements

- Python 3.11, 3.12, 3.13, 3.14, or 3.15 (CI runs all five).
- [uv](https://docs.astral.sh/uv/) for environments and dependencies.
- A Chromium build for browser tests, installed via `webskrap install`.

## Setup

```bash
git clone https://github.com/kacigaya/webskrap && cd webskrap
uv sync --extra dev
uv run webskrap install    # downloads Chrome for Testing
uv run webskrap doctor     # confirms a browser actually launches
```

## Checks

Run what CI runs:

```bash
uv run --extra dev ruff check .
uv run --extra dev ruff format --check .
uvx --from pyright==1.1.411 pyright --pythonpath .venv/bin/python src/webskrap
uv run --extra dev pytest -q -m "not browser and not live"
```

Before opening a pull request, add the browser tests and the coverage gate:

```bash
uv run --extra dev pytest -q -m "not live" \
  --cov=webskrap --cov-report=term-missing --cov-fail-under=85
```

CI measures coverage differently: each Python version runs the unit tests, the
browser job runs the browser tests, and a `coverage` job combines every data
file and enforces the 85% bar over the union. That job needs all the test jobs,
so the gate cannot pass on a partial run. To reproduce it locally:

```bash
COVERAGE_FILE=.coverage.unit uv run --extra dev pytest -q -m "not browser and not live" --cov
COVERAGE_FILE=.coverage.browser uv run --extra dev pytest -q -m "browser and not live" --cov
uv run --extra dev coverage combine
uv run --extra dev coverage report --fail-under=85
```

Security and packaging checks:

```bash
uv run --extra dev bandit -c pyproject.toml -q -r src/
uv run --extra dev --with pip-audit pip-audit
package_dir="$(mktemp -d)"
trap 'rm -r -- "$package_dir"' EXIT
uv build --out-dir "$package_dir"
uv run --with twine twine check "$package_dir"/*
```

The temporary output directory keeps metadata checks limited to artifacts from
the current tree. Existing files under `dist/` are neither checked nor removed.

`ruff format .` fixes formatting; `ruff check . --fix` fixes what it safely
can. Ruff enforces security (`S`) and docstring (`D`) rules on `src/`, and
Bandit runs the same class of checks independently. If a finding is a false
positive, suppress that one line and say why — Ruff reads `# noqa: <rule>`,
Bandit reads `# nosec <id>`, and both fit on one line:

```python
import subprocess  # nosec B404  # noqa: S404 - fixed argv, never a shell
```

Never skip a rule globally or for a whole file: a line-scoped suppression still
lets the same rule catch an unsafe use somewhere else.

## Test markers

| Marker | What it means | How to run |
| ------ | ------------- | ---------- |
| (none) | Unit tests, no browser, no network | `pytest -m "not browser and not live"` |
| `browser` | Launches a local Chromium | `pytest -m browser` |
| `live` | Hits public bot-detection demos | `WEBSKRAP_LIVE=1 pytest -m live` |

After a merge to `main`, CI runs the official Turnstile, reCAPTCHA, and hCaptcha
test keys in `tests/live/`. The other live tests are opt-in because they depend on
third-party sites. Browser tests need `webskrap install` to have run. Live suites
honor `WEBSKRAP_CHROMIUM_SANDBOX=0`, and `WEBSKRAP_LIVE_VIRTUAL_DISPLAY=1` runs
the headless suite on a private Xvfb display (Linux) instead of masking the
headless user agent. On hosts without a GPU, `WEBSKRAP_LIVE_GPU=mesa` renders
WebGL through Mesa's lavapipe driver so WebGL checks do not fail on the host.
A demo site answering with a 5xx status skips its test instead of failing it.

Hosts without a working Chromium sandbox (unprivileged containers, images with
user namespaces disabled) are handled by the `persistent_session_env` fixture,
which probes once and falls back to `WEBSKRAP_CHROMIUM_SANDBOX=0` for session
tests. Do not hardcode that variable in new tests.

New tests should be deterministic and independent: no shared mutable state, no
ordering assumptions, no sleeping on wall-clock time. Use `parametrize` for
input matrices, and assert against the public API rather than private
attributes.

## Pull requests

- One topic per pull request. Unrelated cleanups belong in their own.
- Describe what changed and why. Link the issue if there is one.
- Add or adjust tests for changed behavior, especially parsing, path handling,
  session state, and anything security-relevant.
- Keep the public API stable. New parameters should be keyword-only and typed,
  and exported names go in `__all__`.
- Update docstrings and the docs site when behavior changes. Public functions,
  classes, and modules need docstrings — Ruff enforces this.
- Make sure the checks above pass locally. On a pull request, CI runs unit tests
  on five Python versions, on macOS, and on Windows, and browser tests on Linux.
- Browser tests on macOS and Windows, and the live CAPTCHA test keys, run after
  the merge to `main`. For a platform-specific change, run them on your branch
  first: `gh workflow run ci.yml --ref <branch>`.
- The Pages workflow runs only when `web/` or `pages.yml` changes.

## Releases

Publishing a GitHub release starts the Publish workflow. It does not run the
tests again. It waits up to 45 minutes for the CI run that the push to `main`
started on the release commit, and uploads to PyPI only if that run succeeds.
If the run failed or is missing, nothing is published. Get a green run for that
commit, then re-run the Publish workflow.

## Changelog

Add an entry to the `Unreleased` section of `CHANGELOG.md` for anything a user
would notice: behavior changes, new options, fixes, and especially security
changes. Follow the existing Keep a Changelog headings (`Added`, `Changed`,
`Fixed`, `Removed`, `Security`). Internal refactors that change nothing
observable do not need one.

Breaking changes need a `Migration` note saying what callers must do.

## Security

Do not report vulnerabilities through issues or pull requests. Follow
[SECURITY.md](SECURITY.md) for private disclosure.

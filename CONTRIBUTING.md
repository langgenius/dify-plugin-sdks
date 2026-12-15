# Contributing to Dify Plugin SDK

`dify-plugin-sdk` ships the async API in `dify_plugin_sdk` and the synchronous API in `dify_plugin_sdk.sync`.
Both use the same runtime, data models, lockfile and test suite.
Run the commands below from the repository root.

## Development Setup

### Requirements

- Python 3.12+ (CI tests 3.12 and 3.13)
- [`uv`](https://docs.astral.sh/uv/)
- [`just`](https://github.com/casey/just)
- `git`

### Bootstrap

```bash
just dev
# optional for interactive work
source .venv/bin/activate
```

`just dev` runs `uv sync` to install the SDK and development dependencies from [`pyproject.toml`](pyproject.toml).

### Git Hooks

`just dev` installs [`prek`](https://prek.j178.dev/) hooks from [`prek.toml`](prek.toml).

The current hook set includes:

- trailing whitespace and end-of-file cleanup
- large file, case conflict, symlink, merge conflict, and private key checks
- JSON, JSON5, TOML, YAML, and XML validation
- line ending normalization and BOM cleanup
- executable shebang checks
- local `just check`

Useful direct commands:

```bash
uv run prek install
uv run prek run -a
uv run prek list
uv run prek validate-config
```

For targeted checks, select a file or a pytest node ID.

```bash
uv run ruff check src/dify_plugin_sdk/tool.py
just test tests/test_tool_actions.py
```

## Testing and Validation

- `just fmt` (also `just format`) runs `uv run ruff format`.
- `just lint` runs `just fmt`, then `uv run ruff check --fix`.
- `just check` checks the lockfile, formatting and linting without applying fixes.
- `just test` runs the SDK tests.
- `just coverage` requires at least 95% line coverage and 95% branch coverage across the SDK.
- `just build` writes the source distribution and wheel to `dist/`.
- `just docs` prepares the README and schema reference in `.mkdocs/docs/index.md` and `.mkdocs/docs/schema.md`.
- `just clean` removes local build, documentation, test and lint artifacts.

If you change dependencies, refresh and commit [`uv.lock`](uv.lock) before opening a pull request.

Run `just check` for every change, plus `just test` for behavior changes, `just build` for packaging changes, and `just docs` for schema changes.

### Compare with the released SDK

Use a separate interpreter for the published `dify-plugin==0.11.1` and its [pinned dependencies](tests/acceptance/release-0.11.1.txt).
Set `DIFY_TEST_RELEASE_PYTHON` to include comparison tests in `just test` or `just coverage`.

```bash
release_env=$(mktemp -d)
uv venv --python 3.12 "$release_env"
uv pip install --python "$release_env/bin/python" -c tests/acceptance/release-0.11.1.txt 'dify-plugin==0.11.1'
export DIFY_TEST_RELEASE_PYTHON="$release_env/bin/python"
just coverage
just build
just test-forward "$DIFY_TEST_RELEASE_PYTHON" dist/*.whl
```

`just test-forward` installs the wheel and compares async and synchronous plugin responses with the release across all 38 forward actions.
Pass a single wheel path if `dist/` contains multiple builds.
On Linux, run `just test-daemon /path/to/dify-plugin-daemon` with a daemon checkout and Go to exercise plugin packaging and installation.
See the [forward action](tests/acceptance/README.md), [daemon image](tests/daemon/README.md) and [Dify product](tests/dify/README.md) checks for details.

### CI Checks

Pull requests targeting `main` currently run these checks:

1. PR title validation with `amannn/action-semantic-pull-request`
2. `just check` on Python 3.12, including `uv.lock` freshness validation
3. Coverage and wheel comparison tests on Python 3.12 and 3.13 through the reusable test workflow

Pushes to `main` also run the MkDocs workflow.
It runs `just docs` on Python 3.12 and deploys `.mkdocs` to GitHub Pages.

## Git Commits

This repository enforces
[Conventional Commits](https://www.conventionalcommits.org/) for commit
messages. The same format is required for pull request titles.

The PR title validator currently accepts these types:

- `feat`
- `fix`
- `docs`
- `style`
- `refactor`
- `perf`
- `test`
- `build`
- `ci`
- `chore`
- `revert`

Rules:

- use an optional scope when it improves clarity
- mark breaking changes with `!`
- keep branch names aligned with the same type and scope vocabulary
- remember that the pull request title becomes the squash merge commit message

Examples:

```text
feat(model): add polling result validation
fix(runtime): close sessions after stream errors
docs(contributing): clarify local validation
refactor(server)!: remove deprecated transport entrypoint
```

Branch name examples:

```text
feat/model-polling-validation
fix/runtime-session-cleanup
docs/contributing-guide
```

## Issues

Before you start implementation or open a new issue, search the existing open
and closed issues and pull requests to confirm the work is not already tracked
or in progress.

Rules:

- self-assign every issue you create or work on
- do not open duplicate issues or parallel pull requests for the same change
- if related work already exists, continue that discussion instead of starting a
  new thread
- if no issue exists for the change, create one before opening a pull request
- if GitHub presents an issue template or issue form, fill out every required
  field and keep the provided structure intact

## Pull Requests

Every pull request must be linked to an issue. Use a closing or reference
keyword such as `Closes #123`, `Fixes #123`, or `Refs #123` in the pull request
body.

Before you open a pull request:

- search existing pull requests again to confirm there is no duplicate review in
  progress
- self-assign the pull request
- make sure the change stays focused and reviewable
- run `just check` and `just test`
- also run `just build` when the change affects packaging, project metadata, or SDK distribution behavior

When you open a pull request:

- use a Conventional Commits title, and mark breaking changes with `!`, because
  the pull request title becomes the squash merge commit message
- link the related issue in the pull request body
- follow
  [`.github/pull_request_template.md`](.github/pull_request_template.md)
  exactly
- do not delete required headings or checklist items from the template; if a
  section is not applicable, say so explicitly
- add or update tests for behavior changes unless the change genuinely does not
  require them
- update contributor-facing or user-facing documentation when needed
- describe compatibility impact for changes that affect SDK APIs, plugin
  manifests, generated schema documentation, or runtime behavior

## Maintainer Notes

Version updates are managed manually with [`uv`](https://docs.astral.sh/uv/)
`version`:

```bash
uv version --no-sync --bump patch
uv version --no-sync --bump minor
uv version --no-sync --bump major
```

Those commands update the package version in
[`pyproject.toml`](pyproject.toml). If the lock file also needs to reflect the
new root package version, refresh and commit [`uv.lock`](uv.lock) as part of
the version bump change.

Release tags use the `v` prefix and are intended to be created from `main`
after the version bump pull request has been merged. The pushed tag must match
`[project].version` in [`pyproject.toml`](pyproject.toml).

Before the first release, configure Trusted Publishing for `dify-plugin-sdk` on TestPyPI and PyPI.
Run `just test -q tests/acceptance/tls_release.py` to check TLS cleanup separately from the regular suite.
The release workflow requires this check to pass.
GitHub marks alpha, beta, release candidate and development versions as prereleases.

Pushing a matching version tag triggers the release workflow, which

1. verifies the tag matches `pyproject.toml` and points to a commit reachable
   from `main`
2. runs the test matrix and strict TLS checks before building release distributions
3. builds source and wheel distributions with `just build`
4. creates or updates a GitHub draft release
5. publishes the same build artifacts to TestPyPI
6. waits for approval on the `pypi` environment
7. publishes the same build artifacts to PyPI and publishes the GitHub draft
   release

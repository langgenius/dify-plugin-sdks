dev:
    uv sync
    uv run prek install

fmt:
    uv run ruff format

format: fmt

lint: fmt
    uv run ruff check --fix

check:
    uv lock --check
    uv run ruff format --check --diff
    uv run ruff check

[positional-arguments]
test *args:
    uv run --locked python -m pytest "$@"

[positional-arguments]
test-forward release_python wheel:
    #!/usr/bin/env bash
    set -euo pipefail
    suite_tmp=$(mktemp -d)
    trap 'rm -rf -- "$suite_tmp"' EXIT
    uv venv --quiet --python "$1" "$suite_tmp/native"
    uv export --quiet --locked --no-dev --no-emit-project --no-hashes -o "$suite_tmp/constraints.txt"
    native_python="$suite_tmp/native/bin/python"
    uv pip install --quiet --python "$native_python" -c "$suite_tmp/constraints.txt" "$2"
    "$1" -m tests.acceptance.forward_actions record "$1" "$suite_tmp/contract.json" "$suite_tmp/published-plugin"
    "$native_python" -m tests.acceptance.forward_actions verify "$native_python" "$suite_tmp/contract.json" "$suite_tmp/native-plugin"

[positional-arguments]
test-daemon daemon:
    uv run --locked python tests/daemon/check.py "$1"

coverage:
    just test --cov \
        --cov-report=json:reports/coverage.json \
        --cov-report=xml:reports/coverage.xml \
        --junitxml=reports/junit.xml
    uv run --locked python scripts/check_coverage.py reports/coverage.json

build:
    uv build --no-create-gitignore --no-sources

docs:
    uv run --locked python scripts/generate_docs.py

clean:
    git clean -fdX -- 'src/**/__pycache__' 'tests/**/__pycache__' 'scripts/**/__pycache__'
    rm -rf dist/ .pytest_cache/ .ruff_cache/ .coverage .coverage.* reports/
    rm -f .mkdocs/docs/index.md .mkdocs/docs/schema.md

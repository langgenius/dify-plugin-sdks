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
    uv lock --project packages/dify-plugin-async --check
    uv run ruff format --check --diff
    uv run ruff check

[positional-arguments]
test *args:
    uv run --locked python scripts/run_tests.py "$@"

[working-directory: "packages/dify-plugin-async"]
[positional-arguments]
test-async *args:
    uv run --locked python -m pytest "$@"

[positional-arguments]
test-async-forward release_python wheel:
    #!/usr/bin/env bash
    set -euo pipefail
    release_python=$(realpath -s "$1")
    wheel=$(realpath "$2")
    suite_tmp=$(mktemp -d)
    trap 'rm -rf -- "$suite_tmp"' EXIT
    cd packages/dify-plugin-async
    uv venv --quiet --python "$release_python" "$suite_tmp/native"
    uv export --quiet --locked --no-dev --no-emit-project --no-hashes -o "$suite_tmp/constraints.txt"
    native_python="$suite_tmp/native/bin/python"
    uv pip install --quiet --python "$native_python" -c "$suite_tmp/constraints.txt" "$wheel"
    "$release_python" -m tests.acceptance.forward_actions record "$release_python" "$suite_tmp/contract.json" "$suite_tmp/published-plugin"
    "$native_python" -m tests.acceptance.forward_actions verify "$native_python" "$suite_tmp/contract.json" "$suite_tmp/native-plugin"

[positional-arguments]
test-async-daemon daemon:
    uv run --locked --project packages/dify-plugin-async python packages/dify-plugin-async/tests/daemon/check.py "$1"

[working-directory: "packages/dify-plugin-async"]
build-async:
    uv build --no-create-gitignore --no-sources

coverage:
    uv run --locked python -m tests --cov \
        --cov-report=json:reports/coverage.json \
        --cov-report=xml:reports/coverage.xml \
        --junitxml=reports/junit.xml
    uv run --locked python scripts/check_coverage.py reports/coverage.json

coverage-async:
    COVERAGE_FILE="{{justfile_directory()}}/.coverage.async" just test-async --cov \
        --cov-report=json:"{{justfile_directory()}}/reports/async-coverage.json" \
        --cov-report=xml:"{{justfile_directory()}}/reports/async-coverage.xml" \
        --junitxml="{{justfile_directory()}}/reports/async-junit.xml"
    uv run --locked python scripts/check_coverage.py --async-sdk reports/async-coverage.json

build:
    uv build --no-create-gitignore --no-sources

docs:
    uv run python -m dify_plugin.cli generate-docs
    mkdir -p .mkdocs/docs
    mv docs.md .mkdocs/docs/schema.md

clean:
    find . -type d -name '__pycache__' -prune -exec rm -rf {} +
    rm -rf dist/ packages/dify-plugin-async/dist/ .pytest_cache/ packages/dify-plugin-async/.pytest_cache/ .ruff_cache/ packages/dify-plugin-async/.ruff_cache/ .coverage .coverage.* reports/
    rm -f docs.md langgenius-openai.difypkg
    uv run ruff clean

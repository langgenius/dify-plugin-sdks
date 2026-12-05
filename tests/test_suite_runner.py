import json
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
from pathlib import Path
from xml.etree import ElementTree as ET  # ruff: ignore[suspicious-xml-etree-import]

import pytest

pytestmark = pytest.mark.integration

SYNC_NODE = "tests/test_prompt_message.py::test_dump_prompt_message"
ASYNC_FILE = "packages/dify-plugin-async/tests/test_drive.py"
ASYNC_NODE = f"{ASYNC_FILE}::test_browse_scopes_files_to_each_user"


def run_tests(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]
        [sys.executable, "-m", "scripts.run_tests", "-q", *args],
        check=False,
        capture_output=True,
        text=True,
    )


def reported_tests(report: Path) -> list[str | None]:
    cases = ET.parse(report).iter("testcase")  # ruff: ignore[suspicious-xml-element-tree-usage]
    return [case.get("name") for case in cases]


def test_mixed_sdk_nodes_appear_in_one_report(tmp_path: Path) -> None:
    report = tmp_path / "tests.xml"
    result = run_tests("-p", "no:cov", "--junitxml", str(report), SYNC_NODE, ASYNC_NODE)
    assert result.returncode == pytest.ExitCode.OK, result.stdout + result.stderr
    assert reported_tests(report) == [
        node.split("::")[1] for node in (SYNC_NODE, ASYNC_NODE)
    ]


def test_collected_async_node_can_be_deselected() -> None:
    result = run_tests("-p", "no:junitxml", "--collect-only", ASYNC_NODE)
    assert result.returncode == pytest.ExitCode.OK, result.stdout + result.stderr
    assert ASYNC_NODE in result.stdout.splitlines()
    result = run_tests(f"--deselect={ASYNC_NODE}", ASYNC_NODE)
    assert result.returncode == pytest.ExitCode.NO_TESTS_COLLECTED, (
        result.stdout + result.stderr
    )
    assert "1 deselected" in result.stdout


@pytest.mark.parametrize(("limit", "expected"), [("-x", 1), ("--maxfail=2", 2)])
def test_failure_budget_spans_both_suites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str, expected: int
) -> None:
    (tmp_path / "fail_each_test.py").write_text(
        "def pytest_runtest_call():\n    raise AssertionError('intentional failure')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path), prepend=os.pathsep)
    report = tmp_path / "tests.xml"
    nodes = (
        SYNC_NODE,
        ASYNC_NODE,
        f"{ASYNC_FILE}::test_confirmed_consumer_gets_complete_chunks",
    )
    result = run_tests("-p", "fail_each_test", "--junitxml", str(report), limit, *nodes)
    assert result.returncode == pytest.ExitCode.TESTS_FAILED, (
        result.stdout + result.stderr
    )
    assert reported_tests(report) == [node.split("::")[1] for node in nodes[:expected]]


def test_coverage_threshold_uses_the_combined_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "coverage_sample.py").write_text(
        "def exercise(is_async):\n    if is_async:\n        return 1\n    return 2\n",
        encoding="utf-8",
    )
    (tmp_path / "exercise_coverage.py").write_text(
        "def pytest_runtest_call(item):\n"
        "    from coverage_sample import exercise\n"
        "    exercise(item.nodeid.startswith('packages/'))\n",
        encoding="utf-8",
    )
    config = tmp_path / ".coveragerc"
    config.write_text("[run]\nbranch = true\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path), prepend=os.pathsep)
    monkeypatch.setenv("COVERAGE_FILE", str(tmp_path / ".coverage"))
    report = tmp_path / "coverage.json"
    result = run_tests(
        "-p",
        "exercise_coverage",
        "--cov=coverage_sample",
        f"--cov-config={config}",
        f"--cov-report=json:{report}",
        "--cov-fail-under=100",
        "-x",
        SYNC_NODE,
        ASYNC_NODE,
    )
    assert result.returncode == pytest.ExitCode.OK, result.stdout + result.stderr
    assert (
        json.loads(report.read_text(encoding="utf-8"))["totals"]["percent_covered"]
        == 100
    )

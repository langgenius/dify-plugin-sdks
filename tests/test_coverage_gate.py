from copy import deepcopy

import pytest

from scripts.check_coverage import check_coverage


def _file(lines: tuple[int, int], branches: tuple[int, int]) -> dict:
    return {
        "summary": {
            "covered_lines": lines[0],
            "num_statements": lines[1],
            "covered_branches": branches[0],
            "num_branches": branches[1],
        }
    }


@pytest.fixture
def report() -> dict:
    return {
        "meta": {"branch_coverage": True},
        "files": {"tests/test_plugin.py": _file(lines=(0, 10), branches=(0, 5))},
    }


def test_coverage_accepts_exact_sdk_totals_without_mutating_report(
    report: dict,
) -> None:
    report["files"]["src/dify_plugin_sdk/plugin.py"] = _file(
        lines=(9, 10), branches=(4, 5)
    )
    report["files"]["src/dify_plugin_sdk/sync/__init__.py"] = _file(
        lines=(86, 90), branches=(34, 35)
    )
    original = deepcopy(report)

    assert check_coverage(report) == []
    assert report == original


@pytest.mark.parametrize(
    ("lines", "branches", "metric"),
    [(94_999, 100_000, "lines"), (100_000, 94_999, "branches")],
)
def test_coverage_cannot_round_up_or_offset_a_shortfall_in_one_metric(
    report: dict, lines: int, branches: int, metric: str
) -> None:
    report["files"]["src/dify_plugin_sdk/plugin.py"] = _file(
        lines=(lines, 100_000), branches=(branches, 100_000)
    )
    assert check_coverage(report) == [f"SDK {metric}: 94999/100000 (94.9990%) < 95%"]


def test_coverage_rejects_missing_branch_measurements(report: dict) -> None:
    report["meta"]["branch_coverage"] = False
    assert check_coverage(report) == ["Branch coverage was not collected"]


def test_coverage_rejects_reports_without_sdk_sources(report: dict) -> None:
    assert check_coverage(report) == [
        "SDK: no matching source files in coverage report"
    ]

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
        "files": {
            path: _file(lines=(90, 100), branches=(85, 100))
            for path in (
                "src/dify_plugin/core/runtime.py",
                "src/dify_plugin/file/file.py",
                "src/dify_plugin/entities/model/llm.py",
            )
        },
    }


def test_coverage_accepts_exact_thresholds_without_mutating_report(
    report: dict,
) -> None:
    original = deepcopy(report)
    assert check_coverage(report) == []
    assert report == original


@pytest.mark.parametrize(
    ("field", "value", "metric"),
    [("covered_lines", 89, "lines"), ("covered_branches", 84, "branches")],
)
def test_coverage_checks_risk_groups_independently(
    report: dict, field: str, value: int, metric: str
) -> None:
    report["files"]["src/dify_plugin/core/runtime.py"]["summary"][field] = value

    failures = check_coverage(report)

    assert len(failures) == 1
    assert failures[0].startswith(f"runtime {metric}:")


def test_coverage_does_not_round_up_below_a_threshold(report: dict) -> None:
    summary = report["files"]["src/dify_plugin/file/file.py"]["summary"]
    summary.update(covered_lines=89999, num_statements=100000)

    assert check_coverage(report) == ["HTTP lines: 89999/100000 (89.9990%) < 90%"]


def test_async_coverage_requires_its_own_line_and_branch_totals(report: dict) -> None:
    assert check_coverage(report, async_sdk=True) == [
        "async SDK: no matching source files in coverage report"
    ]
    # Both totals reach 95% even though the smaller file is below the gate.
    report["files"]["src/dify_plugin_async/plugin.py"] = _file(
        lines=(9, 10), branches=(4, 5)
    )
    report["files"]["src/dify_plugin_async/session.py"] = _file(
        lines=(86, 90), branches=(34, 35)
    )
    assert check_coverage(report, async_sdk=True) == []


@pytest.mark.parametrize(
    ("lines", "branches", "metric"),
    [(94_999, 100_000, "lines"), (100_000, 94_999, "branches")],
)
def test_async_coverage_cannot_offset_a_shortfall_in_one_metric(
    report: dict, lines: int, branches: int, metric: str
) -> None:
    report["files"]["src/dify_plugin_async/plugin.py"] = _file(
        lines=(lines, 100_000), branches=(branches, 100_000)
    )
    assert check_coverage(report, async_sdk=True) == [
        f"async SDK {metric}: 94999/100000 (94.9990%) < 95%"
    ]


def test_coverage_rejects_missing_branch_measurements(report: dict) -> None:
    report["meta"]["branch_coverage"] = False
    assert check_coverage(report) == ["Branch coverage was not collected"]


def test_coverage_rejects_empty_reports(report: dict) -> None:
    report["files"] = {}
    assert check_coverage(report)

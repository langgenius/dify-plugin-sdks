import json
import sys
from argparse import ArgumentParser
from pathlib import Path

MINIMUM = 95


def check_coverage(report: dict) -> list[str]:
    if not report["meta"]["branch_coverage"]:
        return ["Branch coverage was not collected"]
    summaries = [
        data["summary"]
        for path, data in report["files"].items()
        if path.startswith("src/dify_plugin_sdk/")
    ]
    if not summaries:
        return ["SDK: no matching source files in coverage report"]

    failures = []
    for metric, covered_key, total_key in (
        ("lines", "covered_lines", "num_statements"),
        ("branches", "covered_branches", "num_branches"),
    ):
        covered = sum(summary[covered_key] for summary in summaries)
        total = sum(summary[total_key] for summary in summaries)
        percent = 100 * covered / total if total else 0
        if percent < MINIMUM:
            failures.append(
                f"SDK {metric}: {covered}/{total} ({percent:.4f}%) < {MINIMUM}%"
            )
        else:
            sys.stdout.write(f"SDK {metric}: {percent:.2f}% (minimum {MINIMUM}%)\n")
    return failures


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    failures = check_coverage(json.loads(args.report.read_text(encoding="utf-8")))
    if failures:
        sys.stderr.write("\n".join(failures) + "\n")
    raise SystemExit(bool(failures))

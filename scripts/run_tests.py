"""Run the gevent and asyncio suites in their respective project environments."""

import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET  # ruff: ignore[suspicious-xml-etree-import]

import pytest

ROOT = Path(__file__).resolve().parents[1]
ASYNC = ROOT / "packages/dify-plugin-async"


# Both pytest processes load these hooks when sharing a failure limit.
def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--suite-failure-count-file", type=Path)


def pytest_sessionfinish(session: pytest.Session) -> None:
    if path := session.config.getoption("suite_failure_count_file"):
        path.write_text(str(session.testsfailed), encoding="ascii")


class Argument(str):  # ruff: ignore[subclass-builtin]
    """Give each CLI position its own identity, including repeated '.' arguments."""

    __slots__ = ()


def expand_args(args: Iterable[str]) -> Iterator[Argument]:
    for arg in args:
        if arg.startswith("@"):
            yield from expand_args(
                Path(arg[1:]).read_text(encoding="utf-8").splitlines()
            )
        else:
            yield Argument(arg)


def suite_targets(selectors: list[str], project: Path) -> list[str]:
    suite = project / "tests"
    if not selectors:
        return [str(suite)]
    targets = []
    for selector in selectors:
        filename, separator, node = selector.partition("::")
        path = Path(filename).resolve()
        if suite.is_relative_to(path):
            targets.append(f"{suite}{separator}{node}")
        elif path.is_relative_to(ASYNC):
            if project == ASYNC:
                targets.append(selector)
        elif project == ROOT and path not in ASYNC.parents:
            targets.append(selector)
    return targets


def merge_reports(reports: list[Path], destination: Path) -> None:
    root = ET.Element("testsuites")
    for path in reports:
        if path.exists():
            root.extend(ET.parse(path).getroot())  # ruff: ignore[suspicious-xml-element-tree-usage]
    if len(root):
        destination.parent.mkdir(parents=True, exist_ok=True)
        ET.ElementTree(root).write(destination, encoding="utf-8", xml_declaration=True)
        sys.stdout.write(f"JUnit report written to {destination}\n")


def main(argv: list[str]) -> int:
    args = list(expand_args(argv))
    # Pytest distinguishes selectors from option values such as "--ignore tests".
    # Only the two actual runs should start coverage or load project fixtures.
    parsing_flags = ["--noconftest"]
    if any(arg.startswith("--cov") for arg in args):
        parsing_flags.append("--no-cov")
    options = pytest.Config.fromdictargs({}, [*parsing_flags, *args]).option
    if options.help or options.version:
        return pytest.main(["--noconftest", "--help" if options.help else "--version"])
    selectors = options.file_or_dir
    positions = {id(selector) for selector in selectors}
    flags = [arg for arg in args if id(arg) not in positions and arg != "--"]
    suites = {
        project: targets
        for project in (ROOT, ASYNC)
        if (targets := suite_targets(selectors, project))
    }
    status = pytest.ExitCode.NO_TESTS_COLLECTED
    reports = []
    mixed = len(suites) > 1
    coverage = getattr(options, "cov_source", None)
    junit = getattr(options, "xmlpath", None)
    remaining_failures = options.maxfail
    with TemporaryDirectory() as temporary:
        failures = Path(temporary) / "failures"
        for project, targets in suites.items():
            config = str(project / "pyproject.toml")
            cmd = [sys.executable, "-m", "tests"]
            extra = []
            if project == ASYNC:
                uv = ["uv", "run", "--locked", "--isolated", "--project", str(ASYNC)]
                cmd = [*uv, "--python", sys.executable, "python", "-m", "pytest"]
                if coverage:
                    if options.cov_config == ".coveragerc":
                        extra.append("--cov-config=" + config)
                    if mixed:
                        extra.append("--cov-append")
            elif coverage and mixed:
                # The final suite checks the threshold on the combined data.
                extra.append("--cov-fail-under=0")
            if mixed and remaining_failures:
                extra.extend([
                    "-p",
                    "scripts.run_tests",
                    f"--suite-failure-count-file={failures}",
                    f"--maxfail={remaining_failures}",
                ])
            if junit and mixed:
                report = Path(temporary) / (
                    "async.xml" if project == ASYNC else "sync.xml"
                )
                reports.append(report)
                extra.append("--junitxml=" + str(report))
            result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]
                [
                    *cmd,
                    "-c",
                    config,
                    f"--rootdir={ROOT}",
                    *flags,
                    *extra,
                    "--",
                    *targets,
                ],
                check=False,
            ).returncode
            if result not in {pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED}:
                status = result
                if result != pytest.ExitCode.TESTS_FAILED:
                    break
                if mixed and remaining_failures:
                    remaining_failures -= int(failures.read_text(encoding="ascii"))
                    if remaining_failures <= 0:
                        break
            elif (
                result == pytest.ExitCode.OK
                and status == pytest.ExitCode.NO_TESTS_COLLECTED
            ):
                status = pytest.ExitCode.OK
        if reports:
            merge_reports(reports, Path(junit))
    return status


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, pytest.UsageError) as exc:
        sys.stderr.write(f"{exc}\n")
        sys.exit(pytest.ExitCode.USAGE_ERROR)

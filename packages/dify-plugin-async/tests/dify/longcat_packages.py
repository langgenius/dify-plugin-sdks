"""Build the upstream, released SDK and migrated LongCat packages."""

import argparse
import shutil
import tarfile
import tempfile
from pathlib import Path
from subprocess import run

from packaging.utils import parse_wheel_filename

from ..daemon.check import build_archives, lock_dependencies

_SOURCE = "009711fe4a3636427dec77f8b912127a73abafbe:models/longcat"


def prepare(
    official: Path, daemon: Path, wheel: Path, output: Path, root: Path
) -> None:
    tests = Path(__file__).resolve().parent
    name, version, _, _ = parse_wheel_filename(wheel.name)
    if name != "dify-plugin-async":
        msg = f"Expected a dify-plugin-async wheel, received {wheel.name}"
        raise ValueError(msg)
    original = root / "longcat_original"
    snapshot = root / "upstream.tar"
    run(
        ["git", "-C", str(official), "archive", "-o", str(snapshot), _SOURCE],
        check=True,
    )
    with tarfile.open(snapshot) as archive:
        archive.extractall(original, filter="data")
    published = root / "longcat_published"
    migrated = root / "longcat_async"
    shutil.copytree(original, published)
    shutil.copytree(original, migrated)
    project = (original / "pyproject.toml").read_text()
    dependency = '"dify_plugin>=0.9.0"'
    assert dependency in project
    (published / "pyproject.toml").write_text(
        project.replace(dependency, '"dify-plugin==0.11.1"')
    )
    lock_dependencies(published)
    run(["git", "apply", str(tests / "longcat.patch")], cwd=migrated, check=True)
    shutil.copyfile(wheel, migrated / wheel.name)
    (migrated / "pyproject.toml").write_text(
        project.replace(dependency, f'"dify-plugin-async=={version}"')
        + f'\n[tool.uv.sources]\ndify-plugin-async = {{path = "{wheel.name}"}}\n'
    )
    shutil.copyfile(tests.parents[1] / "uv.lock", migrated / "uv.lock")
    lock_dependencies(migrated)
    build_archives(daemon, root, output, (original.name, published.name, migrated.name))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "official", type=Path, help="dify-official-plugins git repository"
    )
    parser.add_argument("daemon", type=Path, help="dify-plugin-daemon 0.6.15 checkout")
    parser.add_argument("wheel", type=Path, help="Candidate dify-plugin-async wheel")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temp:
        prepare(
            args.official.resolve(),
            args.daemon.resolve(),
            args.wheel.resolve(),
            args.output.resolve(),
            Path(temp),
        )

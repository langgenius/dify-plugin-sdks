"""Package the examples and run them with an existing Dify plugin daemon checkout."""

import argparse
import json
import os
import shutil
import sys
import tempfile
import tomllib
from pathlib import Path
from subprocess import run

import yaml


def lock_dependencies(fixture: Path) -> None:
    run(["uv", "lock", "--python", sys.executable], cwd=fixture, check=True)
    run(
        [
            "uv",
            "export",
            "--frozen",
            "--no-dev",
            "--no-emit-project",
            "--output-file",
            "requirements.txt",
            "--quiet",
        ],
        cwd=fixture,
        check=True,
    )


def prepare_fixtures(temporary: Path) -> Path:
    source = Path(__file__).resolve().parent
    package = source.parent.parent
    materials = temporary / "dependencies"
    materials.mkdir()
    run(
        ["uv", "build", "--wheel", "--no-sources", "--out-dir", str(materials)],
        cwd=package,
        check=True,
    )
    (wheel,) = materials.glob("*.whl")
    version = tomllib.loads((package / "pyproject.toml").read_text())["project"][
        "version"
    ]
    project = materials / "pyproject.toml"
    project.write_text(
        '[project]\nname = "async-stdio-fixture"\nversion = "0.1.0"\n'
        'requires-python = ">=3.12"\n'
        f'dependencies = ["dify-plugin-sdk=={version}"]\n'
        f'[tool.uv.sources]\ndify-plugin-sdk = {{path = "{wheel.name}"}}\n'
    )
    shutil.copyfile(package / "uv.lock", materials / "uv.lock")
    lock_dependencies(materials)
    for category in ("tool", "model", "drive"):
        fixture = temporary / category
        shutil.copytree(
            source.parent / "plugin" / category,
            fixture,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        for file in (
            project,
            wheel,
            materials / "uv.lock",
            materials / "requirements.txt",
        ):
            shutil.copyfile(file, fixture / file.name)
    return wheel


def prepare_sync_tool(temporary: Path) -> None:
    tests = Path(__file__).resolve().parent.parent
    fixture = temporary / "sync_tool"
    shutil.copytree(
        tests / "plugin" / "tool",
        fixture,
        ignore=shutil.ignore_patterns("*.py", "__pycache__"),
    )
    manifest = fixture / "manifest.yaml"
    declaration = yaml.safe_load(manifest.read_text())
    declaration["name"] = "sync_tool"
    declaration["meta"]["runner"]["entrypoint"] = "actions"
    manifest.write_text(yaml.safe_dump(declaration, sort_keys=False))
    shutil.copyfile(tests / "dify" / "sync_tool.py", fixture / "actions.py")
    constraints = (tests / "acceptance/release-0.11.1.txt").read_text().splitlines()
    pins = [line for line in constraints if line and not line.startswith("#")]
    (fixture / "pyproject.toml").write_text(
        '[project]\nname = "sync-tool-fixture"\nversion = "0.1.0"\n'
        'requires-python = ">=3.12"\ndependencies = ["dify-plugin==0.11.1"]\n'
        f"[tool.uv]\nconstraint-dependencies = {json.dumps(pins)}\n"
    )
    lock_dependencies(fixture)


def build_archives(
    daemon: Path, fixtures: Path, output: Path, categories: tuple[str, ...]
) -> None:
    cli = fixtures / "dify"
    run(["go", "build", "-o", str(cli), "./cmd/commandline"], cwd=daemon, check=True)
    output.mkdir(parents=True, exist_ok=True)
    for category in categories:
        archive = fixtures / f"{category}.difypkg"
        run(
            [
                str(cli),
                "plugin",
                "package",
                str(fixtures / category),
                "-o",
                str(archive),
            ],
            check=True,
        )
        if not archive.is_file():
            msg = f"The daemon CLI did not create {archive}"
            raise RuntimeError(msg)
        if output != fixtures:
            shutil.copyfile(archive, output / archive.name)


def check(daemon: Path, temporary: Path) -> None:
    source = Path(__file__).resolve().parent
    target = daemon / "internal/core/plugin_manager/async_sdk_test.go"
    overlay = temporary / "overlay.json"
    overlay.write_text(
        json.dumps({"Replace": {str(target): str(source / "stdio_test.go")}})
    )
    run(
        [
            "go",
            "test",
            "-overlay",
            str(overlay),
            "-count=1",
            "-timeout",
            "12m",
            "-run",
            "^TestAsyncSDKStdio$",
            "-v",
            "./internal/core/plugin_manager",
        ],
        cwd=daemon,
        check=True,
        env={
            **os.environ,
            "ASYNC_SDK_FIXTURES": str(temporary),
            "ASYNC_SDK_PYTHON": sys.executable,
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("daemon", type=Path)
    parser.add_argument(
        "--package-dir",
        type=Path,
        help="Write the SDK wheel and daemon CLI .difypkg archives for product tests.",
    )
    args = parser.parse_args()
    daemon = args.daemon.resolve()
    with tempfile.TemporaryDirectory() as temporary:
        fixtures = Path(temporary)
        wheel = prepare_fixtures(fixtures)
        categories = ("tool", "model", "drive")
        output = args.package_dir.resolve() if args.package_dir else fixtures
        if args.package_dir is not None:
            prepare_sync_tool(fixtures)
            categories += ("sync_tool",)
        build_archives(daemon, fixtures, output, categories)
        if args.package_dir:
            shutil.copyfile(wheel, output / wheel.name)
        else:
            check(daemon, fixtures)

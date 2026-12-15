"""Package the forward contract by category for the plugin daemon."""

import argparse
import json
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import]
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import yaml
from packaging.utils import parse_wheel_filename

from ..daemon.check import lock_dependencies
from .forward_actions import TESTS, prepare, validate_cases


def category(request: dict) -> str:
    if request["type"] == "datasource":
        return request["provider"]
    return {
        "tool": "tools",
        "model": "models",
        "agent_strategy": "agent_strategies",
        "endpoint": "endpoints",
        "trigger": "triggers",
        "oauth": "triggers",
        "dynamic_parameter": "triggers",
    }[request["type"]]


def build(
    cli: Path, wheel: Path, reference: Path, output: Path, *, sync: bool = False
) -> None:
    cases = json.loads(reference.read_text(encoding="utf-8"))
    validate_cases(cases)
    packages: dict[str, list] = {}
    for case in cases:
        packages.setdefault(category(case["request"]), []).append(case)
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as temporary:
        work = Path(temporary)
        template = work / "plugin"
        prepare(template, native=True, sync=sync)
        wheel_contents = wheel.read_bytes()
        (template / wheel.name).write_bytes(wheel_contents)
        name, version, _, _ = parse_wheel_filename(wheel.name)
        assert name == "dify-plugin-sdk"
        (template / "pyproject.toml").write_text(
            '[project]\nname = "forward-stdio-contract"\nversion = "0.1.0"\n'
            'requires-python = ">=3.12"\n'
            f'dependencies = ["{name}=={version}"]\n'
            f'[tool.uv.sources]\n{name} = {{path = "{wheel.name}"}}\n'
        )
        shutil.copyfile(TESTS.parent / "uv.lock", template / "uv.lock")
        lock_dependencies(template)
        manifest = yaml.safe_load((template / "manifest.yaml").read_text())
        packaged = set()
        # The daemon requires separate packages for several manifest categories.
        # It publishes only one datasource provider from each archive.
        for kind, paths in manifest["plugins"].items():
            for path in paths:
                group = Path(path).stem if kind == "datasources" else kind
                directory = work / group
                shutil.copytree(template, directory)
                declaration = {
                    **manifest,
                    "name": f"contract_{group}",
                    "plugins": {kind: [path]},
                }
                (directory / "manifest.yaml").write_text(
                    yaml.safe_dump(declaration, sort_keys=False)
                )
                archive = output / f"{group}.difypkg"
                subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]
                    [str(cli), "plugin", "package", str(directory), "-o", str(archive)],
                    check=True,
                )
                with ZipFile(archive) as packed:
                    assert packed.read(wheel.name) == wheel_contents, archive
                packaged.add(group)
    assert packaged == packages.keys()
    (output / "forward.json").write_text(json.dumps(packages, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path, help="Released dify plugin package CLI")
    parser.add_argument("wheel", type=Path, help="Installed candidate wheel to embed")
    parser.add_argument("reference", type=Path, help="Recorded 0.11.1 forward contract")
    parser.add_argument(
        "output", type=Path, help="Archive and daemon request directory"
    )
    parser.add_argument(
        "--sync", action="store_true", help="Package the synchronous plugin handlers"
    )
    args = parser.parse_args()
    build(
        args.cli.absolute(),
        args.wheel,
        args.reference,
        args.output.absolute(),
        sync=args.sync,
    )

"""Package stop fixtures with the same SDKs and dependency locks as the daemon tests."""

import argparse
import shutil
from pathlib import Path
from zipfile import ZipFile

import yaml

from ...daemon.check import build_archives


def prepare(daemon: Path, packages: Path, output: Path, vendor_url: str) -> None:
    fixtures = Path(__file__).resolve().parent
    output.mkdir(parents=True, exist_ok=True)
    (wheel,) = packages.glob("dify_plugin_async-*.whl")
    for sdk, original in (("async", "tool"), ("sync", "sync_tool")):
        fixture = output / f"{sdk}_stop"
        (fixture / "_assets").mkdir(parents=True)
        with ZipFile(packages / f"{original}.difypkg") as archive:
            for file in (
                "_assets/icon.svg",
                "lookup.yaml",
                "provider.yaml",
                "pyproject.toml",
                "requirements.txt",
                "uv.lock",
            ):
                (fixture / file).write_bytes(archive.read(file))
            if sdk == "async":
                assert archive.read(wheel.name) == wheel.read_bytes()
                shutil.copyfile(wheel, fixture / wheel.name)
            declaration = yaml.safe_load(archive.read("manifest.yaml"))
        declaration["name"] = fixture.name
        declaration["version"] = "0.3.7"
        declaration["description"]["en_US"] = "Read a controlled slow response."
        declaration["meta"]["runner"]["entrypoint"] = "actions"
        (fixture / "manifest.yaml").write_text(
            yaml.safe_dump(declaration, sort_keys=False)
        )
        shutil.copyfile(fixtures / f"{sdk}_tool.py", fixture / "actions.py")
        (fixture / "vendor.txt").write_text(vendor_url)
    build_archives(daemon, output, output, ("sync_stop", "async_stop"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("daemon", type=Path)
    parser.add_argument("packages", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("vendor_url")
    args = parser.parse_args()
    prepare(
        args.daemon.resolve(),
        args.packages.resolve(),
        args.output.resolve(),
        args.vendor_url,
    )

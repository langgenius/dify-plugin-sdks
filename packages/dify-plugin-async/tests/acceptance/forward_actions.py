"""Record the 0.11.1 stdio contract and replay it against an installed async wheel."""

import argparse
import asyncio
import json
import re
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
from collections import Counter
from pathlib import Path

from .forward_stdio import invoke, plugin_process

if not __debug__:
    msg = "Forward acceptance requires Python assertions (remove -O or PYTHONOPTIMIZE)"
    raise RuntimeError(msg)

TESTS = Path(__file__).resolve().parents[1]
REPOSITORY = TESTS.parents[2]
RELEASE = REPOSITORY / "tests" / "fixtures" / "plugins" / "contract_plugin"
NATIVE = TESTS / "plugin" / "contract"

_INVENTORY = """
import hashlib, inspect, json
from importlib.metadata import distribution
from types import SimpleNamespace
from urllib.parse import urlsplit
import dify_plugin
from dify_plugin.core.entities.plugin import request
from dify_plugin.core.plugin_executor import PluginExecutor
from dify_plugin.plugin import Plugin

sdk = distribution("dify-plugin")
assert sdk.version == "0.11.1", sdk.version
origin = json.loads(sdk.read_text("direct_url.json") or "{}")
if origin:
    assert "archive_info" in origin and urlsplit(origin["url"]).path.endswith(".whl"), (
        "Expected a release wheel", origin)
installed = sdk.locate_file("dify_plugin/__init__.py")
assert installed.samefile(dify_plugin.__file__), dify_plugin.__file__
# The 0.11.1 PyPI wheel's Python sources, sorted by archive path.
published_digest = "4f55383e3a83ad2e6c618d18274f8ceb853e9262ec4deca81a50d9c0ba0244d7"
digest = hashlib.sha256()
files = (f for f in sdk.files if f.parts[0] == "dify_plugin" and f.suffix == ".py")
for name in sorted(str(f) for f in files):
    digest.update((name + "\\n").encode())
    digest.update(hashlib.sha256(sdk.locate_file(name).read_bytes()).digest())
assert digest.hexdigest() == published_digest, (
    "Sources differ from the published dify-plugin 0.11.1 wheel", digest.hexdigest())
routes = []
registry = SimpleNamespace(plugin_executer=PluginExecutor,
    register_route=lambda handler, condition: routes.append((handler, condition)))
Plugin._register_request_routes(registry)
names = [action.value for name, group in vars(request).items()
         if name.endswith("Actions") for action in group]
inventory = {}
for kind in request.PluginInvokeType:
    for name in names:
        matches = [handler for handler, condition in routes
                   if condition({"type": kind.value, "action": name})]
        if matches:
            handler, = matches
            parameters = inspect.signature(handler).parameters.values()
            annotation = list(parameters)[-1].annotation
            inventory[name] = {
                "type": kind.value,
                "request_schema": getattr(annotation, "__name__", str(annotation)),
            }
assert len(inventory) == len(routes) == 38
print(json.dumps(inventory))
"""
_CASES = """
import json
from tests.core.test_plugin_routes import CASES, CREDENTIALS
print(json.dumps([{"request":{"user_id":"user-1","credentials":CREDENTIALS,
    "type":kind,"action":action,**payload},"expected":expected}
    for kind,action,payload,expected in CASES]))
"""
_WHEEL = """
from hashlib import file_digest
from importlib.metadata import distribution
from importlib.util import find_spec
import json
from pathlib import Path
from urllib.parse import unquote, urlsplit
from zipfile import ZipFile

import dify_plugin_async

sdk = distribution("dify-plugin-async")
installed = sdk.locate_file("dify_plugin_async/__init__.py")
assert installed.samefile(dify_plugin_async.__file__)
origin = json.loads(sdk.read_text("direct_url.json"))
url = urlsplit(origin["url"])
wheel = Path(unquote(url.path))
assert url.scheme == "file" and wheel.suffix == ".whl"
assert find_spec("dify_plugin") is None and find_spec("gevent") is None
with ZipFile(wheel) as archive:
    for name in archive.namelist():
        if name.startswith("dify_plugin_async/") and not name.endswith("/"):
            assert archive.read(name) == sdk.locate_file(name).read_bytes(), name
with wheel.open("rb") as data:
    print(file_digest(data, "sha256").hexdigest())
"""


def prepare(directory: Path, *, native: bool) -> None:
    if native:
        shutil.copytree(
            RELEASE, directory, ignore=shutil.ignore_patterns("*.py", "__pycache__")
        )
        for marker in RELEASE.rglob("__init__.py"):
            (directory / marker.relative_to(RELEASE)).touch()
        shutil.copytree(
            NATIVE,
            directory,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        shutil.copyfile(
            TESTS / "plugin/agent/agents/echo.py", directory / "agents/echo.py"
        )
        # Keep the published YAML's single model source and its six declared types.
        (directory / "models/implementations.py").write_text(
            "from models.llm import EchoLLM\n"
            "from models.modal import (ContractEmbedding, ContractModeration,"
            " ContractRerank, ContractSpeechToText, ContractTTS)\n"
        )
        main = "from dify_plugin_async import Plugin\nPlugin().run()\n"
    else:
        shutil.copytree(
            RELEASE, directory, ignore=shutil.ignore_patterns("__pycache__")
        )
        # The repository fixture's entrypoint imports a coverage hook for SDK tests.
        main = (
            "from dify_plugin import DifyPluginEnv, Plugin\n"
            "Plugin(DifyPluginEnv(INSTALL_METHOD='local', _env_file=None)).run()\n"
        )
    (directory / "main.py").write_text(main)


def contains(actual: object, expected: object) -> None:
    if isinstance(expected, dict):
        assert isinstance(actual, dict), actual
        for key, value in expected.items():
            contains(actual[key], value)
    elif isinstance(expected, list):
        assert isinstance(actual, list), actual
        for value, wanted in zip(actual, expected, strict=True):
            contains(value, wanted)
    else:
        assert actual == expected, (actual, expected)


async def check_case(
    process: asyncio.subprocess.Process, case: dict, *, record: bool
) -> None:
    request = case["request"]
    action = request["action"]
    invalid = {key: request[key] for key in ("type", "action", "user_id")}
    error, end = await invoke(process, invalid, f"{action}-invalid")
    assert error["type"] == "error", error
    assert end == {"type": "end", "data": {}}

    frames = await invoke(process, request, action)
    assert [frame["type"] for frame in frames] == [
        *["stream"] * len(case["expected"]),
        "end",
    ], frames
    assert frames[-1] == end
    output = [frame["data"] for frame in frames[:-1]]
    contains(output, case["expected"])
    problem = error["data"]
    assert problem["message"]
    assert problem["error_type"] in problem["args"]["traceback"]
    # Pydantic includes different local file paths, input values and field order.
    missing = sorted(
        re.findall(r"^([^\s\n]+)\n  Field required ", problem["message"], re.MULTILINE)
    )
    assert missing, problem
    result = {"output": output, "error_type": problem["error_type"], "missing": missing}
    if record:
        case.update(result)
    else:
        for key, value in result.items():
            assert json.dumps(value, sort_keys=True) == json.dumps(
                case[key], sort_keys=True
            ), (key, value, case[key])


async def exercise(
    python: Path, directory: Path, cases: list[dict], *, record: bool
) -> None:
    failures = []
    async with plugin_process(python, directory, release=record) as (process, _):
        for case in cases:
            request = case["request"]
            try:
                await check_case(process, case, record=record)
            except AssertionError as exc:
                exc.add_note(f"Request {request['type']}.{request['action']}")
                failures.append(exc)
    if failures:
        message = "Forward action contract"
        raise ExceptionGroup(message, failures)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["record", "verify"])
    parser.add_argument(
        "python", type=Path, help="Interpreter with the SDK wheel installed"
    )
    parser.add_argument(
        "reference", type=Path, help="Record or read the published contract"
    )
    parser.add_argument(
        "plugin", type=Path, help="New directory for the working plugin"
    )
    args = parser.parse_args()
    python = args.python.absolute()
    if args.mode == "record":
        inventory = json.loads(
            subprocess.check_output(  # ruff: ignore[subprocess-without-shell-equals-true]
                [str(python), "-I", "-c", _INVENTORY]
            )
        )
        uv = shutil.which("uv")
        assert uv
        cases = json.loads(
            subprocess.check_output(  # ruff: ignore[subprocess-without-shell-equals-true]
                [uv, "run", "--locked", "python", "-c", _CASES], cwd=REPOSITORY
            )
        )
        pairs = {(c["request"]["type"], c["request"]["action"]) for c in cases}
        assert len(cases) == 38
        assert pairs == {(v["type"], k) for k, v in inventory.items()}
        for case in cases:
            case["request_schema"] = inventory[case["request"]["action"]][
                "request_schema"
            ]
    else:
        digest = subprocess.check_output(  # ruff: ignore[subprocess-without-shell-equals-true]
            [str(python), "-I", "-c", _WHEEL], text=True
        ).strip()
        sys.stdout.write(f"SDK wheel SHA-256 {digest}\n")
        cases = json.loads(args.reference.read_text())
        assert len(cases) == 38
    prepare(args.plugin, native=args.mode == "verify")
    asyncio.run(exercise(python, args.plugin, cases, record=args.mode == "record"))
    if args.mode == "record":
        args.reference.write_text(
            json.dumps(cases, indent=2, ensure_ascii=False) + "\n"
        )
    counts = Counter(case["request"]["type"] for case in cases)
    sys.stdout.write(json.dumps(counts, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()

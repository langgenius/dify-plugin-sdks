"""Record the 0.11.1 stdio contract and replay it with async and sync plugins."""

import argparse
import asyncio
import json
import re
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
from collections import Counter
from operator import itemgetter
from pathlib import Path
from tempfile import TemporaryDirectory

from .forward_cases import CASES, CREDENTIALS
from .forward_stdio import invoke, plugin_process

if not __debug__:
    msg = "Forward acceptance requires Python assertions (remove -O or PYTHONOPTIMIZE)"
    raise RuntimeError(msg)

TESTS = Path(__file__).resolve().parents[1]
CONTRACT = TESTS / "fixtures/plugins/contract_plugin"
route = itemgetter("type", "action")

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
names = {action.value for name, group in vars(request).items()
         if name.endswith("Actions") for action in group}
inventory = []
for kind in request.PluginInvokeType:
    for name in names:
        matches = [handler for handler, condition in routes
                   if condition({"type": kind.value, "action": name})]
        if matches:
            handler, = matches
            parameters = inspect.signature(handler).parameters.values()
            annotation = list(parameters)[-1].annotation
            inventory.append({
                "type": kind.value,
                "action": name,
                "request_schema": getattr(annotation, "__name__", str(annotation)),
            })
assert len(inventory) == len(routes) == 38
print(json.dumps(inventory))
"""
_WHEEL = """
from hashlib import file_digest
from importlib.metadata import distribution
from importlib.util import find_spec
import json
from pathlib import Path
from urllib.parse import unquote, urlsplit
from zipfile import ZipFile

import dify_plugin_sdk
from dify_plugin_sdk import AppInvocation, remote, remote_declarations, serverless, sync

sdk = distribution("dify-plugin-sdk")
installed = sdk.locate_file("dify_plugin_sdk/__init__.py")
assert installed.samefile(dify_plugin_sdk.__file__)
origin = json.loads(sdk.read_text("direct_url.json"))
url = urlsplit(origin["url"])
wheel = Path(unquote(url.path))
assert url.scheme == "file" and wheel.suffix == ".whl"
assert find_spec("dify_plugin") is None and find_spec("gevent") is None
with ZipFile(wheel) as archive:
    for name in archive.namelist():
        if name.startswith("dify_plugin_sdk/") and not name.endswith("/"):
            assert archive.read(name) == sdk.locate_file(name).read_bytes(), name
with wheel.open("rb") as data:
    print(file_digest(data, "sha256").hexdigest())
"""


def cases() -> list[dict]:
    base: list[dict] = [
        {
            "request": {
                "user_id": "user-1",
                "credentials": CREDENTIALS,
                "type": kind,
                "action": action,
                **payload,
            },
            "expected": expected,
        }
        for kind, action, payload, expected in CASES
    ]
    requests = {route(case["request"]): case["request"] for case in base}
    empty_prompt = {**requests["model", "get_llm_num_tokens"], "prompt_messages": []}
    del empty_prompt["tools"]
    browse = requests["datasource", "invoke_online_drive_browse_files"]
    cursor = {"next_page_parameters": {"cursor": "next"}}
    last_page = {
        "bucket": None,
        "files": [{"id": "last-file"}],
        "is_truncated": False,
        "next_page_parameters": None,
    }
    return [
        *base,
        {
            "case_id": "model.empty_prompt",
            "invalid_request": empty_prompt,
            "missing": ["tools"],
            "request": {**empty_prompt, "tools": None},
            "expected": [{"num_tokens": 0}],
        },
        {
            "case_id": "drive.last_page",
            "invalid_request": {**browse, "request": cursor},
            "missing": ["request.prefix"],
            "request": {**browse, "request": {**cursor, "prefix": None}},
            "expected": [{"result": [last_page]}],
        },
    ]


def validate_cases(cases: list[dict]) -> set[tuple[str, str]]:
    """Fill defaults for old recordings and check case IDs and route coverage."""
    ids = set()
    routes = set()
    for case in cases:
        request = case["request"]
        kind, action = route(request)
        # Older recordings had a single case per route and no explicit ID.
        case_id = case.setdefault("case_id", f"{kind}.{action}")
        assert isinstance(case_id, str), case
        assert case_id, case
        assert case_id not in ids, f"Duplicate case ID {case_id}"
        ids.add(case_id)
        routes.add((kind, action))
        invalid = case.setdefault(
            "invalid_request",
            {key: request[key] for key in ("type", "action", "user_id")},
        )
        assert route(invalid) == (kind, action), case_id
    assert len(routes) == 38, f"Expected 38 routes, got {len(routes)}"
    return routes


def prepare(directory: Path, *, native: bool, sync: bool = False) -> None:
    if native:
        shutil.copytree(
            CONTRACT, directory, ignore=shutil.ignore_patterns("*.py", "__pycache__")
        )
        for marker in CONTRACT.rglob("__init__.py"):
            (directory / marker.relative_to(CONTRACT)).touch()
        shutil.copytree(
            TESTS / "plugin" / ("sync_contract" if sync else "contract"),
            directory,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        if not sync:
            shutil.copyfile(
                TESTS / "plugin/agent/agents/echo.py", directory / "agents/echo.py"
            )
            # Keep the published YAML's single model source and its six declared types.
            (directory / "models/implementations.py").write_text(
                "from models.llm import EchoLLM\n"
                "from models.modal import (ContractEmbedding, ContractModeration,"
                " ContractRerank, ContractSpeechToText, ContractTTS)\n"
            )
        main = "from dify_plugin_sdk import Plugin\nPlugin().run()\n"
    else:
        shutil.copytree(
            CONTRACT, directory, ignore=shutil.ignore_patterns("__pycache__")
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
        assert type(actual) is type(expected), (actual, expected)
        assert actual == expected, (actual, expected)


async def check_case(
    process: asyncio.subprocess.Process, case: dict, *, record: bool
) -> None:
    request = case["request"]
    case_id = case["case_id"]
    error, end = await invoke(process, case["invalid_request"], f"invalid-{case_id}")
    assert error["type"] == "error", error
    assert end == {"type": "end", "data": {}}

    frames = await invoke(process, request, f"valid-{case_id}")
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
        if "missing" in case:
            assert missing == case["missing"], (missing, case["missing"])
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
                exc.add_note(f"Case {case['case_id']} for {route(request)}")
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
        registered = json.loads(
            subprocess.check_output(  # ruff: ignore[subprocess-without-shell-equals-true]
                [str(python), "-I", "-c", _INVENTORY]
            )
        )
        suite = cases()
        inventory = {route(entry): entry["request_schema"] for entry in registered}
        routes = validate_cases(suite)
        assert routes == inventory.keys()
        for case in suite:
            case["request_schema"] = inventory[route(case["request"])]
    else:
        digest = subprocess.check_output(  # ruff: ignore[subprocess-without-shell-equals-true]
            [str(python), "-I", "-c", _WHEEL], text=True
        ).strip()
        sys.stdout.write(f"SDK wheel SHA-256 {digest}\n")
        suite = json.loads(args.reference.read_text())
        validate_cases(suite)
    prepare(args.plugin, native=args.mode == "verify")
    asyncio.run(exercise(python, args.plugin, suite, record=args.mode == "record"))
    if args.mode == "record":
        args.reference.write_text(
            json.dumps(suite, indent=2, ensure_ascii=False) + "\n"
        )
    else:
        with TemporaryDirectory() as temporary:
            plugin = Path(temporary) / "sync"
            prepare(plugin, native=True, sync=True)
            asyncio.run(exercise(python, plugin, suite, record=False))
    counts = Counter(case["request"]["type"] for case in suite)
    sys.stdout.write(json.dumps(counts, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()

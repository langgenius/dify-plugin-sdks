"""Set DIFY_TEST_RELEASE_PYTHON for a live comparison with dify-plugin==0.11.1."""

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from uuid import UUID

import pytest
import yaml

from .acceptance.forward_stdio import drain_stdout
from .wire import call, receive, send, startup


async def _capture(directory: Path, python: str, *, released: bool) -> list[dict]:
    fixture = Path(__file__).parent / "plugin" / "tool"
    shutil.copytree(fixture, directory, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copyfile(
        Path(__file__).with_name("tool_output_samples.py"), directory / "samples.py"
    )
    module = "dify_plugin" if released else "dify_plugin_async"
    prefix = "" if released else "async "
    validate = "_validate_credentials" if released else "validate_credentials"
    (directory / "actions.py").write_text(
        f"from {module} import Tool, ToolProvider\n"
        "from samples import messages\n"
        "class Provider(ToolProvider):\n"
        f"    {prefix}def {validate}(self, credentials): pass\n"
        "class Lookup(Tool):\n"
        f"    {prefix}def _invoke(self, tool_parameters):\n"
        "        for message in messages(self, tool_parameters['echo']):\n"
        "            yield message\n"
    )
    check = (
        "from importlib.metadata import version\n"
        "assert version('dify-plugin') == '0.11.1'\n"
        if released
        else ""
    )
    (directory / "main.py").write_text(
        f"{check}from {module} import DifyPluginEnv, Plugin\n"
        "Plugin(DifyPluginEnv(INSTALL_METHOD='local', HEARTBEAT_INTERVAL=60)).run()\n"
    )
    child = await asyncio.create_subprocess_exec(
        python,
        "-m",
        "main",
        cwd=directory,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        manifest = await startup(child, "Installed tool: store")
        assert manifest == json.loads(
            Path(__file__).with_name("tool_manifest.json").read_bytes()
        )
        responses = []
        ids: dict[str, str] = {}
        for outcome in (
            "outputs",
            "empty",
            "error",
            "invalid",
            "invalid-text",
            "invalid-type",
            "recovered",
        ):
            await send(child, call(outcome, echo=outcome))
            while True:
                frame = await receive(child)
                assert frame["event"] == "session"
                assert frame["session_id"] == outcome
                _normalize(frame["data"], ids)
                responses.append(frame)
                if frame["data"]["type"] == "end":
                    break
        await drain_stdout(child, release=released)
        return responses
    finally:
        if child.returncode is None:
            child.terminate()
        await child.communicate()


def _normalize(event: dict, ids: dict[str, str]) -> None:
    if event["type"] == "error":
        error = event["data"]
        # Tracebacks contain implementation paths. Pydantic names each SDK's class.
        error["args"].pop("traceback", None)
        if error["error_type"] == "ValidationError":
            assert error["message"]
            error["message"] = "<validation>"
    elif event["type"] == "stream" and event["data"]["type"] in {"log", "blob_chunk"}:
        chunk = event["data"]
        payload = chunk["message"]
        for key in ("id", "parent_id"):
            value = payload.get(key)
            if value is not None:
                uid = UUID(value)
                assert value == (uid.hex if chunk["type"] == "blob_chunk" else str(uid))
                payload[key] = ids.setdefault(value, f"<id{len(ids) + 1}>")


@pytest.mark.anyio
async def test_tool_outputs_and_errors_match_the_released_protocol(
    tmp_path: Path,
) -> None:
    snapshot = Path(__file__).with_name("tool_outputs.jsonl")
    expected = [json.loads(line) for line in snapshot.read_text().splitlines()]
    assert (
        await _capture(tmp_path / "async", sys.executable, released=False) == expected
    )
    if released_python := os.getenv("DIFY_TEST_RELEASE_PYTHON"):
        assert (
            await _capture(tmp_path / "released", released_python, released=True)
            == expected
        )


@pytest.mark.anyio
async def test_startup_reports_each_tool_provider_before_the_models(
    tmp_path: Path,
) -> None:
    fixtures = Path(__file__).with_name("plugin")
    for category in ("model", "tool"):
        shutil.copytree(
            fixtures / category,
            tmp_path,
            ignore=shutil.ignore_patterns("__pycache__"),
            dirs_exist_ok=True,
        )
    manifest = tmp_path / "manifest.yaml"
    data = yaml.safe_load(manifest.read_text())
    data["plugins"] = {
        "models": ["models.yaml"],
        "tools": ["provider.yaml", "second.yaml"],
    }
    manifest.write_text(yaml.safe_dump(data, sort_keys=False))
    provider = yaml.safe_load((tmp_path / "provider.yaml").read_text())
    provider["identity"]["name"] = "second"
    provider["tools"].append("second_tool.yaml")
    (tmp_path / "second.yaml").write_text(yaml.safe_dump(provider))
    tool = yaml.safe_load((tmp_path / "lookup.yaml").read_text())
    tool["identity"]["name"] = "second_tool"
    (tmp_path / "second_tool.yaml").write_text(yaml.safe_dump(tool))
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "main",
        cwd=tmp_path,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        await startup(
            child,
            "Installed tool: store",
            "Installed tool: second",
            "Installed model: local",
        )
        await drain_stdout(child, release=False)
    finally:
        if child.returncode is None:
            child.terminate()
        await child.communicate()

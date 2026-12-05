import asyncio
import base64
import os
import shutil
import sys
from pathlib import Path

import pytest

from .wire import receive, reply, results, send, startup


async def _agent_responses(python: str, directory: Path) -> dict[str, list[dict]]:
    process = await asyncio.create_subprocess_exec(
        python,
        "-m",
        "main",
        cwd=directory,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        manifest = await startup(process, "Installed agent: contract_agents")
        assert manifest["plugins"]["agent_strategies"] == ["agents/provider.yaml"]
        responses = {}
        for session, changes in _requests():
            await send(
                process,
                {
                    "event": "request",
                    "session_id": session,
                    "data": {
                        "type": "agent_strategy",
                        "action": "invoke_agent_strategy",
                        "user_id": "user",
                        "agent_strategy_provider": "contract_agents",
                        "agent_strategy": "echo",
                        "agent_strategy_params": {"message": "healthy"},
                        **changes,
                    },
                },
            )
            if session == "tool-replies":
                outgoing = await receive(process)
                assert outgoing["session_id"] == session
                call = outgoing["data"]["data"]
                assert call["type"] == "tool"
                rid = call["backwards_request_id"]
                await send(
                    process,
                    reply(session, rid, {"type": "text", "message": {"text": "ready"}}),
                    reply(
                        session,
                        rid,
                        {"type": "json", "message": {"json_object": {"found": True}}},
                    ),
                    reply(session, rid),
                )
            elif session in {"callback", "agent-config"}:
                frame = await receive(process)
                assert frame["session_id"] == session
                data = frame["data"]["data"]
                assert data["type"] == "llm"
                request = data["request"]
                assert ("history_prompt_messages" in request) == (
                    session == "agent-config"
                )
                assert ("entity" in request) == (session == "agent-config")
                assert request["prompt_messages"][1]["tool_call_id"] == "call"
                assert (
                    request["prompt_messages"][1]["content"][1]["url"]
                    == "https://local/p"
                )
                delta = {
                    "model": "chat",
                    "delta": {
                        "index": 0,
                        "message": {"role": "assistant", "content": "received"},
                    },
                }
                callback_id = data["backwards_request_id"]
                await send(
                    process,
                    reply(session, callback_id, delta),
                    reply(session, callback_id),
                )
            responses.update(await results(process, session))
        return responses
    finally:
        if process.returncode is None:
            process.terminate()
        await process.communicate()


_SELECTOR = {
    "dify_model_identity": "__dify__tool_selector__",
    "provider_id": "mock",
    "tool_name": "echo",
    "tool_description": "Say it",
    "tool_parameters": {},
    "tool_configuration": {},
}
_FILE = {
    "dify_model_identity": "__dify__file__",
    "filename": "sample.txt",
    "type": "document",
    "url": "http://127.0.0.1/sample.txt",
}


def _requests() -> list[tuple[str, dict]]:
    label = {"en_US": "echo"}
    field = {"form": "llm", "label": label, "human_description": label}
    tool = {
        "identity": {
            "author": "author",
            "provider": "mock",
            "name": "echo",
            "label": label,
        },
        "parameters": [
            {**field, "name": "skip", "type": "file", "required": True},
            {**field, "name": "form", "type": "string", "form": "form"},
            {
                **field,
                "name": "mode",
                "type": "select",
                "options": [{"label": label, "value": "detail"}],
                "required": True,
                "input_schema": {"type": "string", "description": "Choose"},
            },
        ],
    }
    model = {
        "provider": "local",
        "model": "chat",
        "mode": "chat",
        "completion_params": {"limit": 30},
        "entity": {
            "model": "chat",
            "model_type": "llm",
            "model_properties": {"context_size": 24},
            "parameter_rules": [{"name": "limit", "use_template": "max_tokens"}],
        },
        "history_prompt_messages": [
            {"role": "user", "content": "alpha"},
            {
                "role": "tool",
                "tool_call_id": "call",
                "content": [
                    {"type": "text", "data": "be"},
                    {
                        "type": "image",
                        "format": "png",
                        "mime_type": "image/png",
                        "url": "https://local/p",
                    },
                    {"type": "text", "data": "ta"},
                ],
            },
        ],
    }
    return [
        ("tool-replies", {"agent_strategy_params": {"op": "tool-replies"}}),
        ("local-file", {"agent_strategy_params": {"op": "local-file", "size": 8193}}),
        (
            "runtime",
            {
                "agent_strategy_params": {
                    "op": "runtime",
                    "tools": [_SELECTOR],
                    "file": _FILE,
                    "files": [_FILE, {**_FILE, "filename": "other.txt"}],
                    "mixed": [_SELECTOR, _FILE],
                }
            },
        ),
        (
            "helpers",
            {"agent_strategy_params": {"op": "helpers", "tool": tool, "model": model}},
        ),
        *[
            (
                session,
                {
                    "agent_strategy_params": {
                        "op": "callback",
                        "model": model,
                        "use_agent_config": session == "agent-config",
                    }
                },
            )
            for session in ("callback", "agent-config")
        ],
        ("zero", {"agent_strategy_params": {"op": "blob", "size": 0}}),
        ("large", {"agent_strategy_params": {"op": "blob", "size": 8193}}),
        ("empty", {"agent_strategy_params": {"op": "empty"}}),
        ("failure", {"agent_strategy_params": {"op": "failure"}}),
        ("unknown", {"agent_strategy_provider": "missing"}),
        ("bad-user", {"user_id": None}),
        ("recovered", {}),
    ]


@pytest.mark.anyio
async def test_agent_strategy_protocol(tmp_path: Path) -> None:
    fixture = Path(__file__).with_name("plugin") / "agent"
    runs = [(sys.executable, fixture)]
    if released_python := os.getenv("DIFY_TEST_RELEASE_PYTHON"):
        directory = tmp_path / "released"
        shutil.copytree(
            fixture, directory, ignore=shutil.ignore_patterns("__pycache__")
        )
        (directory / "main.py").write_text(
            "from importlib.metadata import version\n"
            "from dify_plugin import DifyPluginEnv, Plugin\n"
            "assert version('dify-plugin') == '0.11.1'\n"
            "config = DifyPluginEnv(INSTALL_METHOD='local', HEARTBEAT_INTERVAL=60)\n"
            "Plugin(config).run()\n"
        )
        source = directory / "agents" / "echo.py"
        source.write_text(
            source
            .read_text()
            .replace("dify_plugin_async.agent", "dify_plugin.interfaces.agent")
            .replace("dify_plugin_async.model_schema", "dify_plugin.entities.model.llm")
            .replace(
                "dify_plugin_async.model import Usage",
                "dify_plugin.entities.model.llm import LLMUsage as Usage",
            )
            .replace("Usage.empty()", "Usage.empty_usage()")
            .replace("await self.recalc_llm_max_tokens", "self.recalc_llm_max_tokens")
            .replace(
                "await self.session.model.llm.invoke", "self.session.model.llm.invoke"
            )
            .replace(
                "from dify_plugin_async import Tool, ToolInvokeMessage",
                "from dify_plugin import Tool\n"
                "from dify_plugin.entities.tool import ToolInvokeMessage",
            )
            .replace("aclosing", "closing")
            .replace("async with ", "with ")
            .replace("async for ", "for ")
            .replace("await self.session.tool.", "self.session.tool.")
            .replace("async def _invoke", "def _invoke")
            .replace("AsyncGenerator", "Generator")
        )
        runs.append((released_python, directory))
    for python, directory in runs:
        replies = await _agent_responses(python, directory)
        end = {"type": "end", "data": {}}
        assert replies["tool-replies"] == [
            _stream("json", {"json_object": ["text", "ready"]}),
            _stream("json", {"json_object": ["json", {"found": True}]}),
            end,
        ]
        *chunks, terminal = replies["local-file"]
        assert terminal == end
        assert all(
            frame["type"] == "stream" and frame["data"]["type"] == "blob_chunk"
            for frame in chunks
        )
        assert all(
            frame["data"]["meta"] == {"filename": "report.pdf"} for frame in chunks
        )
        blocks = [frame["data"]["message"] for frame in chunks]
        assert [(block["sequence"], block["end"]) for block in blocks] == [
            (0, False),
            (1, False),
            (2, True),
        ]
        assert (
            b"".join(base64.b64decode(block["blob"]) for block in blocks) == b"z" * 8193
        )
        assert replies["runtime"] == [
            _stream(
                "json",
                {
                    "json_object": {
                        "user": "user",
                        "session": "runtime",
                        "tool": {
                            "name": "echo",
                            "description": "Say it",
                            "parameters": {
                                "type": "object",
                                "properties": {},
                                "required": [],
                            },
                        },
                        "file": "sample.txt",
                        "files": ["sample.txt", "other.txt"],
                        "mixed": [_SELECTOR, _FILE],
                    }
                },
            ),
            end,
        ]
        for session, size in (("zero", 0), ("large", 8193)):
            blob = base64.b64encode(b"\xff" * size).decode()
            assert replies[session] == [
                _stream("blob", {"blob": blob}, {"file_name": "data"}),
                end,
            ]
        assert replies["empty"] == [end]
        assert (
            replies["callback"]
            == replies["agent-config"]
            == [_stream("text", {"text": "received"}), end]
        )
        assert replies["helpers"] == [
            _stream(
                "json",
                {
                    "json_object": {
                        "log": ["start", True],
                        "field": ["llm", True, True],
                        "prompt": {
                            "name": "echo",
                            "description": "",
                            "parameters": {
                                "type": "object",
                                "required": ["mode"],
                                "properties": {
                                    "mode": {
                                        "type": "string",
                                        "description": "Choose",
                                        "enum": ["detail"],
                                    }
                                },
                            },
                        },
                        "params": {"limit": 22},
                        "history": [["user", "alpha"], ["tool", "beta"]],
                        "tokens": [7, 14],
                        "meta": {"time_cost": 0, "error": "failed", "tool_config": {}},
                    }
                },
            ),
            end,
        ]
        assert replies["failure"][0] == _stream("text", {"text": "partial"})
        for session, kind, message in (
            ("failure", "PermissionError", "agent denied"),
            ("unknown", "ValueError", "Agent `echo` not found for provider `missing`"),
            ("bad-user", "ValidationError", "\nuser_id\n"),
        ):
            *previous, error, terminal = replies[session]
            assert len(previous) == (1 if session == "failure" else 0)
            assert terminal == end
            assert error["type"] == "error"
            assert error["data"]["error_type"] == kind
            assert message in error["data"]["message"]
            assert error["data"]["args"]["traceback"]
        assert replies["recovered"] == [_stream("text", {"text": "healthy"}), end]


def _stream(kind: str, message: dict, meta: dict | None = None) -> dict:
    return {"type": "stream", "data": {"type": kind, "message": message, "meta": meta}}

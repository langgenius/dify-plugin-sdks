import asyncio
import base64
import os
import shutil
import sys
from collections.abc import AsyncGenerator
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import tiktoken

from dify_plugin_async import (
    ToolEntity,
    ToolInvokeMessage,
    ToolSelector,
    Usage,
)
from dify_plugin_async.agent import AgentRuntime, Agents, AgentStrategy
from dify_plugin_async.frames import encode_frame, session_message
from dify_plugin_async.model_schema import ModelSchema

from .plugin.agent.agents.echo import EchoAgent
from .sessions import action_session
from .wire import receive, reply, results, send, startup


async def _agent_responses(python: str, directory: Path) -> dict[str, list[dict]]:
    process = await asyncio.create_subprocess_exec(
        python,
        "-m",
        "main",
        cwd=directory,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    completed = False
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
                assert call["request"] == {
                    "tool_type": "builtin",
                    "provider": "lookup",
                    "tool": "echo",
                    "tool_parameters": {},
                }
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
                if session == "agent-config" and python == sys.executable:
                    history = request["history_prompt_messages"]
                    assert history == request["prompt_messages"]
                    assert history[0]["tool_calls"][0]["id"] == "call"
                    assert history[0]["opaque_body"] == {"signature": "signed"}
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
        completed = True
        return responses
    finally:
        if process.returncode is None and python == sys.executable:
            assert process.stdin is not None
            process.stdin.close()
            try:
                _, stderr = await asyncio.wait_for(process.communicate(), timeout=5)
            except TimeoutError:
                process.terminate()
                _, stderr = await process.communicate()
            if completed:
                assert process.returncode == 0, stderr.decode()
                assert stderr == b""
        else:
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
            {
                "role": "assistant",
                "content": "alpha",
                "opaque_body": {"signature": "signed"},
                "tool_calls": [
                    {
                        "id": "call",
                        "type": "function",
                        "function": {"name": "echo", "arguments": "{}"},
                    }
                ],
            },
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
            .replace(
                "total.accumulate(usage)",
                'self.increase_usage({"usage": total}, usage)',
            )
            .replace("await self.recalc_llm_max_tokens", "self.recalc_llm_max_tokens")
            .replace("request = LLMInvocation(", "request = dict(")
            .replace(
                "await self.session.model.llm.complete(request)",
                'self.session.model.llm.invoke(request["config"], '
                'request["prompt_messages"], stream=False)',
            )
            .replace("request = ToolInvocation(", "request = dict(")
            .replace(
                "self.session.tool.stream(request)",
                "closing(self.session.tool.invoke(**request))",
            )
            .replace(
                "dify_plugin_async.tool_invocations import ToolInvocation, "
                "ToolProviderType",
                "dify_plugin.entities.tool import ToolProviderType",
            )
            .replace(
                "from dify_plugin_async import LLMInvocation, Tool, ToolInvokeMessage",
                "from dify_plugin import Tool\n"
                "from dify_plugin.entities.tool import ToolInvokeMessage",
            )
            .replace("aclosing", "closing")
            .replace("async with ", "with ")
            .replace("async for ", "for ")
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
                        "history": [["assistant", "alpha"], ["tool", "beta"]],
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


@pytest.fixture
def paid_usage() -> Usage:
    usage = Usage.empty()
    usage.prompt_tokens = 2
    usage.completion_tokens = 1
    usage.total_tokens = 3
    usage.prompt_price = Decimal("0.02")
    usage.completion_price = Decimal("0.03")
    usage.total_price = Decimal("0.05")
    usage.currency = "EUR"
    return usage


def test_usage_rejects_mixed_charges_before_changing_totals(paid_usage: Usage) -> None:
    total = paid_usage.model_copy()
    other = paid_usage.model_copy(update={"currency": "USD"})
    for amount in (other.total_price, Decimal(0)):
        other.total_price = amount
        other.completion_price = amount - other.prompt_price
        with pytest.raises(ValueError, match="currencies"):
            total.accumulate(other)
        assert total == paid_usage


def test_usage_counts_free_calls_and_sums_charges_in_the_paid_currency(
    paid_usage: Usage,
) -> None:
    free = Usage.empty()
    free.prompt_tokens = free.total_tokens = 4
    total = Usage.empty()
    for usage in (free, paid_usage, paid_usage, free):
        total.accumulate(usage)
    assert total.currency == "EUR"
    assert total.prompt_tokens == 12
    assert total.completion_tokens == 2
    assert total.total_tokens == 14
    assert total.prompt_price == Decimal("0.04")
    assert total.completion_price == Decimal("0.06")
    assert total.total_price == Decimal("0.10")


@pytest.mark.parametrize(
    ("kind", "multiple", "schema"),
    [
        (
            "select",
            True,
            {"type": "array", "items": {"type": "string", "enum": ["blue"]}},
        ),
        ("dynamic-select", True, {"type": "array", "items": {"type": "string"}}),
        ("dynamic-select", False, {"type": "string"}),
    ],
)
def test_selection_in_agent_and_tool_prompts(
    kind: str, multiple: bool, schema: dict
) -> None:
    label = {"en_US": "Tags"}
    parameter = {
        "name": "tags",
        "type": kind,
        "required": True,
        "multiple": multiple,
        "default": ["blue"] if multiple else "blue",
        "options": [{"value": "blue", "label": label}],
    }
    selector = ToolSelector.model_validate({
        **_SELECTOR,
        "tool_parameters": {"tags": {**parameter, "description": "Tags"}},
    })
    tool = ToolEntity.model_validate({
        "identity": {"author": "a", "provider": "p", "name": "echo", "label": label},
        "provider_type": "plugin",
        "parameters": [
            {
                **parameter,
                "label": label,
                "human_description": None,
                "form": "llm",
                "llm_description": "Tags",
            }
        ],
    })
    assert tool.provider_type == "plugin"
    prompt = selector.to_prompt_message()
    expected = {"tags": {**schema, "description": "Tags"}}
    assert prompt.parameters["properties"] == expected
    prompt.parameters["properties"].clear()
    AgentStrategy.update_prompt_message_tool(tool, prompt)
    assert prompt.parameters["properties"] == expected
    assert prompt.parameters["required"] == ["tags"]


def test_workflow_tool_prompt_omits_files_and_exposes_checkbox_as_text() -> None:
    label = {"en_US": "Report"}
    field = {
        "form": "llm",
        "label": label,
        "human_description": label,
        "required": True,
    }
    tool = ToolEntity.model_validate({
        "identity": {"author": "a", "provider": "p", "name": "report", "label": label},
        "provider_type": "workflow",
        "parameters": [
            {**field, "name": "uploads", "type": "system-files"},
            {
                **field,
                "name": "summary",
                "type": "checkbox",
                "llm_description": "Summarize",
            },
        ],
    })
    prompt = ToolSelector.model_validate(_SELECTOR).to_prompt_message()
    AgentStrategy.update_prompt_message_tool(tool, prompt)
    assert prompt.parameters == {
        "type": "object",
        "properties": {"summary": {"type": "string", "description": "Summarize"}},
        "required": ["summary"],
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("properties", "rules", "expected"),
    [
        ({}, [], -1),
        ({"context_size": 5}, [], None),
        ({"context_size": 5}, [{"name": "limit", "use_template": "max_tokens"}], None),
    ],
)
async def test_agent_preserves_token_limit_when_no_reduction_is_needed(
    properties: dict, rules: list[dict], expected: int | None
) -> None:
    agent = EchoAgent(AgentRuntime("u"), action_session("s"))
    model = ModelSchema.model_validate({
        "model": "chat",
        "model_type": "llm",
        "model_properties": properties,
        "parameter_rules": rules,
    })
    parameters = {"limit": 5}
    assert await agent.recalc_llm_max_tokens(model, [], parameters) == expected
    assert parameters == {"limit": 5}


def test_agent_gpt2_token_count_chunks_long_prompts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chunk_sizes = []

    def encode_ordinary(text: str) -> list[int]:
        chunk_sizes.append(len(text))
        return [0] * len(text)

    monkeypatch.setattr(
        tiktoken,
        "get_encoding",
        lambda _name: SimpleNamespace(encode_ordinary=encode_ordinary),
    )
    total = AgentStrategy._get_num_tokens_by_gpt2([
        {"role": "user", "content": "a" * 150_000}
    ])
    assert total == 150_000
    assert chunk_sizes == [100_000, 50_000]


@pytest.mark.anyio
async def test_agent_forwarded_blob_adapts_to_custom_frame_limit() -> None:
    raw = (bytes(range(256)) * 80)[:20_000]

    class ForwardBlob(AgentStrategy):
        async def _invoke(
            self, parameters: dict
        ) -> AsyncGenerator[ToolInvokeMessage, None]:
            del parameters
            yield ToolInvokeMessage(
                type="blob", message=raw, meta={"filename": "report.bin"}
            )

    agents = Agents()
    agents.providers["p"] = {"s": ForwardBlob}
    session = action_session("agent-blob", 4096)
    frames = [
        frame
        async for frame in agents.dispatch(
            session,
            {
                "action": "invoke_agent_strategy",
                "user_id": "u",
                "agent_strategy_provider": "p",
                "agent_strategy": "s",
                "agent_strategy_params": {},
            },
        )
    ]
    assert len(frames) > 2
    assert frames[-1]["message"]["end"] is True
    assert all(
        len(encode_frame(session_message(session.session_id, "stream", frame))) <= 4096
        for frame in frames
    )
    assert (
        b"".join(base64.b64decode(frame["message"]["blob"]) for frame in frames) == raw
    )

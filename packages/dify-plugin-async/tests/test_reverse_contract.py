"""Replay the same stdio contracts against the installed package and, optionally,
the original 0.11.1 wheel in the interpreter named by DIFY_TEST_RELEASE_PYTHON.
"""

import asyncio
import os
import shutil
import signal
import sys
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest

from dify_plugin_async import DifyPluginEnv, Session, ToolMessage
from dify_plugin_async.session import BufferBudget, Frame

from .conftest import PLUGIN
from .wire import call, receive, reply, results, send

pytestmark = pytest.mark.anyio
RELEASE_PYTHON = (
    Path.cwd() / interpreter
    if (interpreter := os.environ.get("DIFY_TEST_RELEASE_PYTHON"))
    else None
)
BIG = 9_007_199_254_740_993
CALL = {
    "id": "a",
    "type": "function",
    "function": {"name": "lookup", "arguments": '{"q":"你好"}'},
}
USAGE = {
    "prompt_tokens": 2,
    "completion_tokens": 3,
    "total_tokens": 5,
    "prompt_unit_price": "0.1",
    "prompt_price_unit": "0.01",
    "prompt_price": "0.002",
    "completion_unit_price": "0.2",
    "completion_price_unit": "0.01",
    "completion_price": "0.006",
    "total_price": "0.008",
    "currency": "CNY",
    "latency": 0.125,
}
EMPTY_USAGE = dict.fromkeys(USAGE, "0.0") | {
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "total_tokens": 0,
    "currency": "USD",
    "latency": 0.0,
}


@pytest.fixture(params=["async", *(["0.11.1"] if RELEASE_PYTHON else [])])
def sdk(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
async def reverse(
    sdk: str, tmp_path: Path
) -> AsyncGenerator[asyncio.subprocess.Process]:
    fixture = shutil.copytree(
        PLUGIN / "tool",
        tmp_path / "plugin",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copyfile(PLUGIN / "reverse_adapter.py", fixture / "actions.py")
    package = "dify_plugin_async" if sdk == "async" else "dify_plugin"
    entrypoint = (
        f"from {package} import DifyPluginEnv, Plugin\nPlugin(DifyPluginEnv()).run()"
    )
    if sdk == "0.11.1":
        entrypoint = (
            "from importlib.metadata import version\n"
            "assert version('dify-plugin') == '0.11.1'\n" + entrypoint
        )
    executable = sys.executable if sdk == "async" else RELEASE_PYTHON
    child = await asyncio.create_subprocess_exec(
        executable,
        "-c",
        entrypoint,
        cwd=fixture,
        env={
            **os.environ,
            "INSTALL_METHOD": "local",
            "DIFY_REVERSE_SDK": sdk,
            "HEARTBEAT_INTERVAL": "100",
            "MAX_PENDING_INVOCATIONS": "1",
        },
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert (await receive(child))["name"] == "async_tool"
        while (frame := await receive(child))["event"] == "log":
            pass
        assert frame["event"] == "heartbeat"
        yield child
    finally:
        if child.returncode is None:
            child.terminate()
        _, stderr = await child.communicate()
        assert child.returncode in {0, -signal.SIGTERM}, stderr.decode()


async def invocation(
    process: asyncio.subprocess.Process, sid: str, kind: str
) -> tuple[str, dict]:
    frame = await receive(process)
    assert (frame["event"], frame["session_id"], frame["data"]["type"]) == (
        "session",
        sid,
        "invoke",
    )
    data = frame["data"]["data"]
    assert data["type"] == kind
    assert len(data["backwards_request_id"]) == 32
    return data["backwards_request_id"], data["request"]


def output(frame: dict) -> dict:
    assert frame["type"] == "stream"
    return frame["data"]["message"]["json_object"]


def remote_error(sid: str, request_id: str, message: str) -> dict:
    frame = reply(sid, request_id)
    frame["data"].update(event="error", message=message)
    return frame


def tool_call(method: str = "invoke_builtin_tool", **options: object) -> dict:
    return {
        "method": method,
        "provider": "acme/search",
        "tool_name": "lookup",
        "parameters": {"query": "文档", "options": {"size": BIG}},
        **options,
    }


async def test_named_tool_provider_routing_and_credentials(
    reverse: asyncio.subprocess.Process,
) -> None:
    operations = [
        (tool_call(), "builtin", "session-key"),
        (tool_call("invoke_workflow_tool"), "workflow", "session-key"),
        (tool_call("invoke_api_tool", provider="other"), "api", None),
        (tool_call("invoke", provider_type="app"), "app", "session-key"),
        (
            tool_call("invoke", provider_type="dataset-retrieval", credential_id=""),
            "dataset-retrieval",
            "",
        ),
        (
            tool_call("invoke", provider_type="mcp", credential_id="explicit"),
            "mcp",
            "explicit",
        ),
    ]
    request = call("routing", tool_calls=[args for args, _, _ in operations])
    request.update(
        app_id="app-id",
        context={"credentials": {"tool_credentials": {"acme/search": "session-key"}}},
    )
    await send(reverse, request)
    for args, kind, credential_id in operations:
        rid, payload = await invocation(reverse, "routing", "tool")
        expected = {
            "tool_type": kind,
            "provider": args["provider"],
            "tool": "lookup",
            "tool_parameters": args["parameters"],
            "app_id": "app-id",
        }
        if credential_id is not None:
            expected["credential_id"] = credential_id
        assert payload == expected
        await send(reverse, reply("routing", rid))
    assert (await results(reverse, "routing"))["routing"] == [
        {"type": "end", "data": {}}
    ]


async def test_named_tool_forwards_typed_inputs_as_json(
    reverse: asyncio.subprocess.Process,
) -> None:
    document = {
        "dify_model_identity": "__dify__file__",
        "type": "document",
        "url": "https://files.example/document",
        "filename": "会议.pdf",
        "mime_type": "application/pdf",
        "extension": ".pdf",
        "size": 4,
    }
    selection = {
        "provider_id": "example/report",
        "tool_name": "report",
        "tool_description": "报告",
        "tool_configuration": {},
        "tool_parameters": {},
    }
    await send(
        reverse,
        call(
            "forward",
            files=[document],
            selection={"dify_model_identity": "__dify__tool_selector__", **selection},
        ),
    )
    rid, request = await invocation(reverse, "forward", "tool")
    assert request["tool_parameters"] == {
        "source": {"files": [document], "tool": selection},
        "date": "2026-12-03",
        "amount": "2.50",
        "score": None,
    }
    await send(reverse, reply("forward", rid))
    assert (await results(reverse, "forward"))["forward"] == [
        {"type": "end", "data": {}}
    ]


async def test_named_tool_decodes_each_response(
    reverse: asyncio.subprocess.Process,
) -> None:
    await send(reverse, call("messages", tool_calls=[tool_call()]))
    rid, payload = await invocation(reverse, "messages", "tool")
    assert "credential_id" not in payload
    assert "app_id" not in payload
    messages = [
        {"type": "text", "message": {"text": "片段"}, "meta": None},
        {
            "type": "json",
            "message": {"json_object": [BIG, False, None]},
            "meta": {"name": "结果"},
        },
        {
            "type": "binary_link",
            "message": {"text": "/files/tools/document"},
            "meta": {"mime_type": "application/pdf"},
        },
        {
            "type": "image",
            "message": {"text": "https://example.org/image"},
            "meta": None,
        },
        {"type": "image_link", "message": {"text": "/files/tools/photo"}, "meta": None},
        {"type": "link", "message": {"text": "https://example.org"}, "meta": None},
        {"type": "blob", "message": {"blob": "AP8="}, "meta": None},
        {"type": "file", "message": {"text": "file reference"}, "meta": None},
        {
            "type": "blob_chunk",
            "message": {
                "id": "chunk",
                "sequence": 0,
                "total_length": 2,
                "blob": "AP8=",
                "end": True,
            },
            "meta": None,
        },
        {
            "type": "variable",
            "message": {
                "variable_name": "progress",
                "variable_value": "now",
                "stream": True,
            },
            "meta": None,
        },
        {
            "type": "retriever_resources",
            "message": {"context": "资料", "retriever_resources": []},
            "meta": None,
        },
        {
            "type": "log",
            "message": {
                "id": "log-id",
                "label": "lookup",
                "status": "success",
                "parent_id": None,
                "error": None,
                "data": {"count": BIG},
                "metadata": {"total_tokens": 2},
            },
            "meta": None,
        },
        {"type": "text", "message": None, "meta": None},
    ]
    wires = [
        {**frame, "message": {**frame["message"], "unknown": True}}
        if frame["type"] == "file"
        else frame
        for frame in messages
    ]
    await send(
        reverse,
        *(reply("messages", rid, frame) for frame in wires),
        reply("messages", rid),
    )
    *records, end = (await results(reverse, "messages"))["messages"]
    assert [output(record) for record in records] == messages
    assert end == {"type": "end", "data": {}}


async def test_named_tool_closes_before_next_call_in_the_same_session(
    reverse: asyncio.subprocess.Process,
) -> None:
    await send(
        reverse,
        call(
            "early",
            tool_calls=[tool_call(), tool_call("invoke_api_tool")],
            first_only=True,
        ),
    )
    ids = []
    for kind in ("builtin", "api"):
        rid, request = await invocation(reverse, "early", "tool")
        assert request["tool_type"] == kind
        message = {"type": "text", "message": {"text": kind}, "meta": None}
        if ids:
            assert ids[0] != rid
            await send(
                reverse,
                reply("early", ids[0], {"type": "broken"}),
                reply("early", ids[0]),
            )
        await send(reverse, reply("early", rid, message))
        assert output((await receive(reverse))["data"]) == message
        ids.append(rid)
    assert (await results(reverse, "early"))["early"] == [{"type": "end", "data": {}}]


async def test_named_tool_keeps_partial_results_and_recovers_from_errors(
    reverse: asyncio.subprocess.Process,
) -> None:
    for source in ("remote", "invalid", "invalid_file"):
        await send(reverse, call("failed", tool_calls=[tool_call()]))
        rid, _ = await invocation(reverse, "failed", "tool")
        message = {"type": "text", "message": {"text": "started"}, "meta": None}
        if source == "remote":
            failure = remote_error("failed", rid, "remote tool failed")
        elif source == "invalid_file":
            failure = reply(
                "failed",
                rid,
                {"type": "file", "message": {"file_marker": "file_marker"}},
            )
        else:
            failure = reply("failed", rid, {"type": "text", "message": {"text": []}})
        await send(
            reverse, reply("failed", rid, message), failure, reply("failed", rid)
        )
        stream, error, end = (await results(reverse, "failed"))["failed"]
        assert output(stream) == message
        assert error["type"] == "error"
        assert error["data"]["error_type"] == "Exception"
        if source == "remote":
            assert error["data"]["message"] == "remote tool failed"
        else:
            assert error["data"]["message"].startswith("Failed to parse response:")
        assert end == {"type": "end", "data": {}}
    await send(reverse, call("failed", tool_calls=[tool_call()]))
    rid, _ = await invocation(reverse, "failed", "tool")
    await send(reverse, reply("failed", rid))
    assert (await results(reverse, "failed"))["failed"] == [{"type": "end", "data": {}}]


async def test_named_tool_owns_its_reverse_iterator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = asyncio.Queue()
    budget = BufferBudget(256)
    session = Session(
        Frame(event="request", session_id="s", data={}),
        sent.put,
        DifyPluginEnv(MAX_PENDING_INVOCATIONS=1),
        budget,
    )
    retained = []
    invoke = session.invoke

    def retain(kind: str, payload: dict) -> AsyncGenerator:
        stream = invoke(kind, payload)
        retained.append(stream)
        return stream

    monkeypatch.setattr(session, "invoke", retain)
    unused = await session.tool.invoke_api_tool("provider", "tool", {})
    await unused.aclose()
    assert not retained
    assert sent.empty()

    for cancel in (False, True):
        stream = await session.tool.invoke_builtin_tool("provider", "tool", {})
        first = asyncio.create_task(anext(stream))
        rid = (await sent.get())["data"]["data"]["backwards_request_id"]
        answer = reply("s", rid, {"type": "text", "message": {"text": "one"}})["data"]
        if cancel:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        else:
            session.deliver(answer, 32)
            session.deliver(answer, 32)
            message = (await first).message
            assert isinstance(message, ToolMessage.TextMessage)
            assert message.text == "one"
            assert budget.used == 32
        await stream.aclose()
        assert retained[-1].ag_frame is None
        session.deliver(answer, 32)
        assert budget.used == 0


def model_args(**options: object) -> dict:
    return {
        "model_config": {
            "provider": "local",
            "model": "requested",
            "mode": "chat",
            "unknown": "discard",
        },
        "prompt_messages": [
            {"role": "user", "content": [{"type": "text", "data": "text"}]},
            {"role": "assistant", "tool_calls": [CALL], "opaque_body": {"seed": BIG}},
            {"role": "tool", "content": "ok", "tool_call_id": "a"},
        ],
        "tools": [],
        "stop": ["停止"],
        **options,
    }


@pytest.mark.parametrize(
    ("stream", "structured"),
    [(True, False), (False, False), (True, True), (False, True)],
)
async def test_model_roundtrip(
    reverse: asyncio.subprocess.Process, sdk: str, *, stream: bool, structured: bool
) -> None:
    args = model_args(stream=stream)
    if structured:
        args["structured_output_schema"] = {}
    await send(reverse, call("model", model=args))
    rid, request = await invocation(
        reverse, "model", "llm_structured_output" if structured else "llm"
    )
    assert request == {
        "provider": "local",
        "model": "requested",
        "mode": "chat",
        "model_type": "llm",
        "completion_params": {},
        "prompt_messages": [
            {
                "role": "user",
                "name": None,
                "content": [{"type": "text", "data": "text", "opaque_body": None}],
            },
            {
                "role": "assistant",
                "name": None,
                "content": None,
                "tool_calls": [CALL],
                "opaque_body": {"seed": BIG},
            },
            {"role": "tool", "name": None, "content": "ok", "tool_call_id": "a"},
        ],
        "tools": None,
        "stop": ["停止"],
        "stream": stream,
        **({"structured_output_schema": {}} if structured else {}),
    }
    snapshot = {"state": [BIG, "你好"]}
    first_delta = {
        "index": 0,
        "message": {
            "role": "assistant",
            "name": "actor",
            "content": "A",
            "tool_calls": [CALL],
            "opaque_body": snapshot,
        },
        "usage": None,
        "finish_reason": None,
    }
    last_delta = {
        "index": 1,
        "message": {
            "role": "assistant",
            "name": None,
            "content": [{"type": "text", "data": "B", "opaque_body": None}],
            "tool_calls": [],
            "opaque_body": None,
        },
        "usage": USAGE,
        "finish_reason": "stop",
    }
    for delta, structured_value, fingerprint in [
        (first_delta, {"n": BIG}, "provider"),
        (last_delta, {}, None),
    ]:
        chunk = {
            "model": "resolved",
            "system_fingerprint": fingerprint,
            "prompt_messages": [],
            "delta": delta,
        }
        await send(
            reverse,
            reply(
                "model",
                rid,
                {
                    **chunk,
                    "prompt_messages": [{"deprecated": True}],
                    "structured_output": structured_value,
                    "delta": {
                        **delta,
                        "message": {**delta["message"], "tool_call_id": ""},
                    },
                },
            ),
        )
        if stream:
            assert output((await receive(reverse))["data"]) == {
                **chunk,
                **({"structured_output": structured_value} if structured else {}),
            }
    await send(reverse, reply("model", rid))
    remaining = (await results(reverse, "model"))["model"]
    assert remaining[-1] == {"type": "end", "data": {}}
    if stream:
        assert len(remaining) == 1
    else:
        assert len(remaining) == 2
        assert output(remaining[0])["value"] == {
            "model": "requested",
            "system_fingerprint": "provider" if sdk == "async" else None,
            "prompt_messages": [],
            "message": {
                "role": "assistant",
                "name": None,
                "content": [
                    {"type": "text", "data": "A", "opaque_body": None},
                    {"type": "text", "data": "B", "opaque_body": None},
                ],
                "tool_calls": [CALL],
                "opaque_body": snapshot,
            },
            "usage": USAGE,
            **({"structured_output": {"n": BIG}} if structured else {}),
        }


async def test_model_empty_and_invalid_reply(
    reverse: asyncio.subprocess.Process,
) -> None:
    await send(reverse, call("empty", model=model_args(stream=False)))
    rid, _ = await invocation(reverse, "empty", "llm")
    await send(reverse, reply("empty", rid))
    stream, end = (await results(reverse, "empty"))["empty"]
    assert end["type"] == "end"
    assert output(stream)["value"]["usage"] == EMPTY_USAGE
    assert output(stream)["value"]["system_fingerprint"] is None

    await send(reverse, call("invalid", model=model_args(stream=True)))
    rid, _ = await invocation(reverse, "invalid", "llm")
    malformed = {
        "model": "resolved",
        "delta": {"index": 0, "message": {"tool_calls": [{}]}},
    }
    await send(reverse, reply("invalid", rid, malformed), reply("invalid", rid))
    error, end = (await results(reverse, "invalid"))["invalid"]
    assert (error["type"], error["data"]["error_type"], end["type"]) == (
        "error",
        "Exception",
        "end",
    )
    assert error["data"]["message"].startswith("Failed to parse response:")
    assert "tool_calls.0.function" in error["data"]["message"]


async def test_reverse_tools_accept_selected_tools_and_dictionary_schemas(
    reverse: asyncio.subprocess.Process,
) -> None:
    definition = {
        "name": "lookup",
        "description": "Search by topic",
        "parameters": {
            "type": "object",
            "properties": {"topic": {"type": "string", "description": "主题"}},
            "required": ["topic"],
        },
    }
    selector = {
        "provider_id": "provider",
        "tool_name": "lookup",
        "tool_description": "Search by topic",
        "tool_configuration": {"token": "private"},
        "tool_parameters": {
            "topic": {
                "name": "topic",
                "type": "string",
                "description": "主题",
                "required": True,
            }
        },
    }
    for params, expected in [
        ({"model": model_args(stream=False, tools=None)}, None),
        (
            {
                "model": model_args(
                    stream=False, tools=[{**definition, "extra": "ignored"}]
                )
            },
            [definition],
        ),
        ({"model": model_args(stream=False), "selector": selector}, [definition]),
    ]:
        await send(reverse, call("tools", **params))
        rid, request = await invocation(reverse, "tools", "llm")
        assert request["tools"] == expected
        await send(reverse, reply("tools", rid))
        stream, end = (await results(reverse, "tools"))["tools"]
        assert output(stream)["value"]["model"] == "requested"
        assert end["type"] == "end"


async def test_partial_stream_and_duplicate_tool_call(
    reverse: asyncio.subprocess.Process,
) -> None:
    chunk = {
        "model": "resolved",
        "delta": {"index": 0, "message": {"tool_calls": [CALL]}},
    }
    for streaming in [True, False]:
        await send(reverse, call("s", model=model_args(stream=streaming)))
        rid, _ = await invocation(reverse, "s", "llm")
        await send(reverse, reply("s", rid, chunk))
        if streaming:
            assert output((await receive(reverse))["data"])["delta"]["message"][
                "tool_calls"
            ] == [CALL]
            await send(reverse, remote_error("s", rid, "dispatch failed"))
            expected = ("Exception", "dispatch failed")
        else:
            await send(reverse, reply("s", rid, chunk))
            expected = ("ValueError", "Duplicate tool call ID: a")
        await send(reverse, reply("s", rid))
        error, end = (await results(reverse, "s"))["s"]
        assert (error["type"], end["type"]) == ("error", "end")
        assert (error["data"]["error_type"], error["data"]["message"]) == expected


async def test_storage_recovers_within_one_session(
    reverse: asyncio.subprocess.Process,
) -> None:
    await send(
        reverse,
        call("store", storage=["get", "set", "get", "exist", "delete"], recover=True),
    )
    ids = []
    for operation, data, expected in [
        ("get", None, {"error": "Exception", "message": "storage unavailable"}),
        ("set", {"data": "ok"}, {"value": None}),
        ("get", {"data": "00ff"}, {"value": "00ff"}),
        ("exist", {"data": True, "count": 1}, {"value": True}),
        ("del", {"data": "ok", "count": 1}, {"value": None}),
    ]:
        rid, request = await invocation(reverse, "store", "storage")
        assert request == {
            "opt": operation,
            "key": "文件/状态",
            **({"value": "00ff"} if operation == "set" else {}),
        }
        assert rid not in ids
        if ids:
            await send(reverse, reply("store", ids[-1], {"data": "stale"}))
        ids.append(rid)
        await send(
            reverse,
            remote_error("store", rid, "storage unavailable")
            if data is None
            else reply("store", rid, data),
            reply("store", rid),
        )
        assert output((await receive(reverse))["data"]) == expected
    assert (await results(reverse, "store"))["store"] == [{"type": "end", "data": {}}]


async def test_invalid_user_id_ends_the_request_and_allows_session_reuse(
    reverse: asyncio.subprocess.Process,
) -> None:
    invalid = call("tool", storage=["get"])
    invalid["data"]["user_id"] = 123
    await send(reverse, invalid)
    error, end = (await results(reverse, "tool"))["tool"]
    assert (error["type"], error["data"]["error_type"], end["type"]) == (
        "error",
        "ValidationError",
        "end",
    )
    assert "user_id" in error["data"]["message"]
    await send(reverse, call("tool", storage=["get"]))
    rid, _ = await invocation(reverse, "tool", "storage")
    await send(reverse, reply("tool", rid, {"data": "00ff"}), reply("tool", rid))
    stream, end = (await results(reverse, "tool"))["tool"]
    assert output(stream) == {"value": "00ff"}
    assert end["type"] == "end"


async def test_storage_and_upload_terminal_events(
    reverse: asyncio.subprocess.Process,
) -> None:
    for method, data, error_type, message in [
        ("set", None, None, None),
        ("get", None, "StorageInvocationError", "no data found"),
        (
            "delete",
            {"data": "refused"},
            "StorageInvocationError",
            "unexpected data: refused",
        ),
        ("exist", None, "StorageInvocationError", "no data found"),
        (
            "upload_file",
            None,
            "Exception",
            "upload file failed, empty response from server",
        ),
        (
            "upload_file",
            {},
            "Exception",
            "upload file failed, could not get signed url",
        ),
    ]:
        await send(
            reverse,
            call(
                "s",
                **(
                    {"storage": [method]}
                    if method != "upload_file"
                    else {"upload": True}
                ),
            ),
        )
        rid, request = await invocation(
            reverse, "s", "upload_file" if method == "upload_file" else "storage"
        )
        if method == "upload_file":
            assert request == {"filename": "test.txt", "mimetype": "text/plain"}
        if data is not None:
            await send(reverse, reply("s", rid, data))
        await send(reverse, reply("s", rid))
        result, end = (await results(reverse, "s"))["s"]
        assert end["type"] == "end"
        if error_type is None:
            assert output(result) == {"value": None}
        else:
            assert (
                result["type"],
                result["data"]["error_type"],
                result["data"]["message"],
            ) == ("error", error_type, message)

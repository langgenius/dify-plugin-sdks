import asyncio
import json
import os
import sys
import tracemalloc
from collections.abc import AsyncGenerator
from pathlib import Path
from unittest.mock import Mock

import httpx2
import pytest

from dify_plugin_async import (
    AssistantMessage,
    Delta,
    InvokeError,
    LargeLanguageModel,
    LLMResultChunk,
    LLMResultWithStructuredOutput,
    OpenAICompatibleLLM,
    Session,
    Usage,
)
from dify_plugin_async import model as model_module
from dify_plugin_async import openai_compatible as provider
from dify_plugin_async.messages import (
    AudioPromptMessageContent,
    TextPromptMessageContent,
)
from dify_plugin_async.model_invocations import LLMClient, LLMInvocation

from .acceptance.forward_actions import prepare
from .acceptance.forward_stdio import invoke as invoke_stdio
from .acceptance.forward_stdio import plugin_process
from .vendor import USAGE, Fragments, model_call, respond, vendor
from .wire import results, send

pytestmark = pytest.mark.anyio


async def invoke(
    monkeypatch: pytest.MonkeyPatch,
    body: str,
    *,
    stream: bool,
    delimiter: str = "\n\n",
    content_type: str = "application/json",
    mode: str = "chat",
    call_mode: str = "tool_call",
    tools: list[dict] | None = None,
    prompt: str | None = "Hello",
) -> list:
    def endpoint(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, headers={"content-type": content_type}, stream=Fragments(body.encode())
        )

    monkeypatch.setattr(
        provider,
        "request_client",
        lambda **_kwargs: httpx2.AsyncClient(transport=httpx2.MockTransport(endpoint)),
    )
    return [
        chunk.delta
        async for chunk in OpenAICompatibleLLM().invoke(
            model="chat",
            credentials={
                "mode": mode,
                "endpoint_url": "https://model.test/v1",
                "function_calling_type": call_mode,
                "stream_mode_delimiter": delimiter,
            },
            prompt_messages=[{"role": "user", "content": prompt}],
            model_parameters={},
            tools=tools,
            stop=None,
            stream=stream,
            user_id="user",
        )
    ]


@pytest.mark.usefixtures("byte_encoding")
@pytest.mark.parametrize("stream", [False, True])
async def test_usage_of_an_empty_completion_prompt(
    monkeypatch: pytest.MonkeyPatch, *, stream: bool
) -> None:
    body = json.dumps({"choices": [{"text": "ok"}], "usage": {"completion_tokens": 1}})
    if stream:
        body += "\n\n[DONE]"
    deltas = await invoke(
        monkeypatch, body, stream=stream, mode="completion", prompt=None
    )
    assert deltas[-1].usage.prompt_tokens == 0


@pytest.mark.usefixtures("byte_encoding")
@pytest.mark.parametrize("stream", [False, True])
async def test_estimated_usage_bills_only_transmitted_tools(
    monkeypatch: pytest.MonkeyPatch, *, stream: bool
) -> None:
    choice = {"delta" if stream else "message": {"content": "answer"}}
    body = json.dumps({"choices": [choice], "usage": {"completion_tokens": 1}})
    if stream:
        body += "\n\n[DONE]"
    deltas = await invoke(
        monkeypatch,
        body,
        stream=stream,
        call_mode="no_call",
        tools=[{"name": "weather", "description": "city", "parameters": {}}],
    )
    # With one token per byte the user role and "Hello" take nine plus six for chat.
    assert deltas[-1].usage.prompt_tokens == 15


@pytest.mark.usefixtures("byte_encoding")
async def test_buffered_function_call_preserves_its_id_and_costs_only_function_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call = {"id": "server-id", "name": "read", "arguments": "{}"}
    body = json.dumps({
        "choices": [{"message": {"function_call": call, "content": None}}],
        "usage": {"prompt_tokens": 1},
    })
    (delta,) = await invoke(monkeypatch, body, stream=False, call_mode="function_call")
    assert delta.message.tool_calls[0].id == "server-id"
    assert delta.usage.completion_tokens == len("namereadarguments{}")


@pytest.mark.parametrize(
    ("mode", "choice", "error"),
    [
        (
            "chat",
            {"text": "wrong endpoint"},
            "Model response has neither content nor tool calls",
        ),
        ("completion", {"message": {"content": "wrong endpoint"}}, "'text'"),
    ],
)
async def test_buffered_response_must_match_requested_mode(
    monkeypatch: pytest.MonkeyPatch, mode: str, choice: dict, error: str
) -> None:
    with pytest.raises(InvokeError, match=error):
        await invoke(
            monkeypatch,
            json.dumps({"choices": [choice], "usage": USAGE}),
            stream=False,
            mode=mode,
        )


async def test_chat_sends_supported_parts_of_a_user_message(
    model_process: asyncio.subprocess.Process,
) -> None:
    requests = []

    async def endpoint(
        _path: str, _headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        requests.append(json.loads(body))
        await respond(
            writer,
            json.dumps({
                "choices": [{"message": {"content": "ok"}}],
                "usage": USAGE,
            }).encode(),
            "application/json",
        )

    async with vendor(endpoint) as url:
        frame = model_call("parts", url, stream=False)
        frame["data"]["prompt_messages"][0]["content"] = [
            {"type": "text", "data": "read"},
            {
                "type": "document",
                "format": "pdf",
                "mime_type": "application/pdf",
                "url": "https://example.invalid/doc",
            },
            {
                "type": "audio",
                "format": "wav",
                "mime_type": "audio/wav",
                "url": "https://example.invalid/audio",
            },
            {"type": "text", "data": "this"},
        ]
        await send(model_process, frame)
        events = (await results(model_process, "parts"))["parts"]
    assert [event["type"] for event in events] == ["stream", "end"]
    (payload,) = requests
    assert payload["messages"] == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "read"},
                {"type": "text", "text": "this"},
            ],
        }
    ]


@pytest.mark.parametrize(
    ("delimiter", "media_type", "body"),
    [
        (r"\n", "application/x-ndjson", "CHUNK\r\n[DONE]\r\n"),
        (
            r"\n\n",
            "text/event-stream",
            ": hello\r\n\r\ndata: CHUNK\r\n\r\ndata: [DONE]",
        ),
        ("\r\n\r\n", "text/event-stream", "data: CHUNK\r\n\r\n[DONE]"),
        (r"\r\n\r\n", "text/event-stream", "data: CHUNK\r\n\r\n[DONE]"),
        ("\n\n", "text/event-stream", "CHUNK\n\n[DONE]"),
        ("\n\n", "text/event-stream", "data:\nCHUNK\n\n[DONE]"),
        ("\n\n", "application/json", "data: {\nMEMBERS\n}\n\ndata: [DONE]"),
        ("\n\n", "text/event-stream", "id: 1\ndata: {\nMEMBERS\n}\n\n[DONE]"),
        (
            "\n\n",
            "text/event-stream",
            "data: {\ndata: MEMBERS\ndata: }\n\ndata: [DONE]",
        ),
        ("|", "application/json", ": ping|event: chunk\nid: 1\ndata: CHUNK|[DONE]"),
    ],
)
async def test_fragmented_stream(
    monkeypatch: pytest.MonkeyPatch, delimiter: str, media_type: str, body: str
) -> None:
    record = json.dumps(
        {"choices": [{"delta": {"content": "猫"}}], "usage": USAGE}, ensure_ascii=False
    )
    deltas = await invoke(
        monkeypatch,
        "\ufeff" + body.replace("CHUNK", record).replace("MEMBERS", record[1:-1]),
        stream=True,
        delimiter=delimiter,
        content_type=media_type,
    )
    assert [delta.message.content for delta in deltas] == ["猫", ""]
    assert deltas[-1].usage.total_tokens == 2


@pytest.mark.parametrize("stream", [False, True])
async def test_only_choice_zero_provides_text_and_state(
    monkeypatch: pytest.MonkeyPatch, *, stream: bool
) -> None:
    field = "delta" if stream else "message"
    other = {
        "index": 1,
        field: {
            "content": "wrong",
            "reasoning": "other",
            "tool_calls": [
                {"id": "other", "function": {"name": "ignored", "arguments": "{}"}}
            ],
            "opaque_body": "wrong",
        },
        "finish_reason": "length",
    }
    primary = {"index": 0, field: {"content": "answer", "opaque_body": {"key": 2}}}
    body = json.dumps({"choices": [other, primary], "usage": USAGE})
    if stream:
        body = "\n\n".join([
            body,
            json.dumps({
                "choices": [
                    {
                        "index": 0,
                        "delta": {"opaque_body": False},
                        "finish_reason": "stop",
                    }
                ]
            }),
            json.dumps({"choices": [other], "usage": {"completion_tokens": 4}}),
            "[DONE]",
        ])
    deltas = await invoke(monkeypatch, body, stream=stream)
    assert "".join(d.message.content for d in deltas) == "answer"
    assert not any(d.message.tool_calls for d in deltas)
    assert deltas[0].message.opaque_body == {"key": 2}
    if stream:
        assert deltas[1].message.opaque_body is False
        assert deltas[-1].finish_reason == "stop"
        assert deltas[-1].usage.completion_tokens == 4


async def test_stream_cannot_charge_for_an_unselected_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = '{"choices":[{"index":1,"delta":{"content":"other"}}]}\n\n[DONE]'
    with pytest.raises(InvokeError, match="index 0"):
        await invoke(monkeypatch, body, stream=True)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("error", [None, {"message": "provider rejected the request"}])
async def test_provider_error(
    monkeypatch: pytest.MonkeyPatch, *, stream: bool, error: dict | None
) -> None:
    choice = {"delta" if stream else "message": {"content": "answer"}}
    body = json.dumps({"choices": [choice], "usage": USAGE, "error": error})
    if stream:
        body = "data: " + body + "\n\ndata: [DONE]"
    if error is None or not stream:
        assert (await invoke(monkeypatch, body, stream=stream))[
            0
        ].message.content == "answer"
    else:
        with pytest.raises(InvokeError, match="provider rejected the request"):
            await invoke(monkeypatch, body, stream=stream)


@pytest.mark.parametrize("stream", [False, True])
async def test_complete_tool_calls(
    monkeypatch: pytest.MonkeyPatch, *, stream: bool
) -> None:
    first = {"name": "read", "arguments": "{}"}
    second = {"name": "write"}
    malformed = [
        {"id": "function-missing"},
        {"function": {"arguments": "{}"}},
        {"type": "custom", "function": first},
        {"id": ["invalid"], "function": first},
        {"function": {"name": "partial", "arguments": "{"}},
        {"function": {"name": "wrong-type", "arguments": {}}},
    ]
    if stream:
        fragments = [
            [{"index": 0, "id": "real"}],
            [{"index": 0, "function": {"name": "read", "arguments": "{"}}],
            [{"index": 0, "function": {"arguments": "}"}}],
            [{"index": 1, "function": second}],
            [{"index": i, **piece} for i, piece in enumerate(malformed, start=2)],
        ]
        body = (
            "\n\n".join(
                "data: "
                + json.dumps({
                    "choices": [{"delta": {"tool_calls": pieces}}],
                    "usage": USAGE,
                })
                for pieces in fragments
            )
            + "\n\ndata: [DONE]"
        )
    else:
        calls = [{"id": "real", "function": first}, {"function": second}, *malformed]
        body = json.dumps({
            "choices": [{"message": {"tool_calls": calls}}],
            "usage": USAGE,
        })
    deltas = await invoke(monkeypatch, body, stream=stream)
    calls = deltas[-1].message.tool_calls
    assert [call.function.model_dump() for call in calls] == [
        first,
        {**second, "arguments": ""},
    ]
    assert [call.type for call in calls] == ["function", "function"]
    assert calls[0].id == "real"
    assert calls[1].id
    assert calls[1].id != "real"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("content", [None, "explanation"])
@pytest.mark.parametrize("truncated", [False, True])
async def test_unusable_tool_calls_preserve_text_only(
    monkeypatch: pytest.MonkeyPatch,
    *,
    stream: bool,
    content: str | None,
    truncated: bool,
) -> None:
    calls = (
        [
            {"id": "a", "function": {"name": "send", "arguments": ""}},
            {"id": "b", "function": {"name": "write", "arguments": "{}"}},
        ]
        if truncated
        else [{"id": "orphan"}]
    )
    message = {"tool_calls": calls, "content": content}
    choice = {"delta" if stream else "message": message}
    if truncated:
        choice["finish_reason"] = "length"
    body = json.dumps({"choices": [choice], "usage": USAGE})
    if stream:
        body += "\n\n[DONE]"
    if content:
        deltas = await invoke(monkeypatch, body, stream=stream)
        assert deltas[0].message.content == content
        assert deltas[-1].message.tool_calls == []
    else:
        with pytest.raises(InvokeError, match="neither content nor tool calls"):
            await invoke(monkeypatch, body, stream=stream)


@pytest.mark.usefixtures("byte_encoding")
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("supplied", [None, "chatcmpl-tool-provider"])
async def test_only_provider_call_ids_contribute_to_estimated_usage(
    monkeypatch: pytest.MonkeyPatch, *, stream: bool, supplied: str | None
) -> None:
    call = {"function": {"name": "read", "arguments": "{}"}}
    if supplied:
        call["id"] = supplied
    choice = {"delta" if stream else "message": {"tool_calls": [call]}}
    body = json.dumps({"choices": [choice], "usage": {"prompt_tokens": 1}})
    if stream:
        body += "\n\n[DONE]"
    last = (await invoke(monkeypatch, body, stream=stream))[-1]
    (result,) = last.message.tool_calls
    assert result.id == supplied if supplied else result.id.startswith("chatcmpl-tool-")
    assert last.usage.completion_tokens == 43 + (4 + len(supplied) if supplied else 0)


async def test_truncated_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(InvokeError, match="before the model finished"):
        await invoke(
            monkeypatch,
            'data: {"choices":[{"delta":{"content":"partial"}}]}',
            stream=True,
        )


@pytest.mark.parametrize(
    ("status", "body", "stream", "error_type", "detail"),
    [
        (401, b"denied", False, "InvokeError", "status code 401: denied"),
        (429, b"rate limit", False, "InvokeError", "status code 429: rate limit"),
        (503, b"unavailable", False, "InvokeError", "status code 503: unavailable"),
        (200, b"{bad", False, "InvokeError", "Expecting property name"),
        (200, b"data: {bad\n\n", True, "InvokeError", "Invalid JSON"),
        (
            200,
            b'data: {"choices":[{"delta":{"content":"part"}}]}\n\n',
            True,
            "InvokeError",
            "before the model finished",
        ),
        (200, b'data: {"error":{"message":"busy"}}\n\n', True, "InvokeError", "busy"),
        (200, b'{"error":{"message":"busy"}}', False, "InvokeError", "busy"),
        (None, b"", False, "InvokeServerUnavailableError", "Server Unavailable Error"),
    ],
)
async def test_forward_model_errors_on_stdio(
    model_process: asyncio.subprocess.Process,
    status: int | None,
    body: bytes,
    *,
    stream: bool,
    error_type: str,
    detail: str,
) -> None:
    async def endpoint(
        _path: str, _headers: dict, _body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        if status is not None:
            await respond(
                writer,
                body,
                "text/event-stream" if stream else "application/json",
                status,
            )

    async with vendor(endpoint) as url:
        await send(model_process, model_call("failure", url, stream=stream))
        frames = (await results(model_process, "failure"))["failure"]
    assert [f["type"] for f in frames[-2:]] == ["error", "end"]
    error = frames[-2]["data"]
    assert error["error_type"] == error_type
    assert detail in error["message"]
    assert error["args"]["description"] == error["message"]
    assert error["args"]["traceback"]


@pytest.mark.parametrize("stream", [False, True])
async def test_provider_rejects_forwarded_model_parameters(
    model_process: asyncio.subprocess.Process, *, stream: bool
) -> None:
    parameters = {
        "max_tokens": 8193,
        "vendor_option": {"mode": "strict"},
        "json_schema": {"vendor": True},
    }
    reason = b'{"error":{"param":"max_tokens","message":"must be at most 8192"}}'

    async def endpoint(
        _path: str, _headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        request = json.loads(body)
        assert {key: request[key] for key in parameters} == parameters
        assert request["stream"] is stream
        await respond(writer, reason, "application/json", 400)

    async with vendor(endpoint) as url:
        request = model_call("parameters", url, stream=stream)
        request["data"].update(model="priced-chat", model_parameters=parameters)
        await send(model_process, request)
        error, end = (await results(model_process, "parameters"))["parameters"]
    assert error["type"] == "error"
    assert error["data"]["error_type"] == "InvokeError"
    assert error["data"]["message"] == error["data"]["args"]["description"]
    assert (
        error["data"]["message"]
        == f"API request failed with status code 400: {reason.decode()}"
    )
    assert end == {"type": "end", "data": {}}


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (
            '{"name":"answer","schema":{"type":"object"}}',
            {"name": "answer", "schema": {"type": "object"}},
        ),
        ("invalid schema", "invalid schema"),
    ],
)
async def test_structured_output_shorthand_reaches_the_provider(
    model_process: asyncio.subprocess.Process, schema: str, expected: object
) -> None:
    received = []

    async def endpoint(
        _path: str, _headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        received.append(json.loads(body))
        await respond(writer, b"rejected by provider", "text/plain", 422)

    async with vendor(endpoint) as url:
        request = model_call("schema", url, stream=False)
        request["data"]["model_parameters"] = {
            "response_format": "json_schema",
            "json_schema": schema,
        }
        await send(model_process, request)
        error, end = (await results(model_process, "schema"))["schema"]
    (outgoing,) = received
    assert "json_schema" not in outgoing
    assert outgoing["response_format"] == {
        "type": "json_schema",
        "json_schema": expected,
    }
    assert "422: rejected by provider" in error["data"]["message"]
    assert end["type"] == "end"


@pytest.mark.parametrize(
    ("status", "body", "stream", "error_message"),
    [
        (None, b"", False, "Could not validate"),
        (401, b"secret response body", False, "401"),
        (401, b"secret response body", True, "401"),
        (200, b'{"object":"secret model name"}', False, "chat.completion"),
        (200, b'{"error":{"message":"secret body"}}', False, "error"),
        (200, b'{"object":"chat.completion","error":null}', False, None),
        (200, b'{"error":{"message":"secret body"}}', True, "error"),
        (200, b': connected\n\ndata: {"error":"secret"}\n\n', True, "error"),
        (200, b'data: {"choices":[]}\n\ndata: {"error":"secret"}\n\n', True, "error"),
        (
            200,
            (
                b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
                b'data: {"error":"secret"}\n\n'
            ),
            True,
            "error",
        ),
        (200, b'data: [DONE]\n\ndata: {"error":"ignored"}\n\n', True, None),
        (200, b"<html>Sign in</html>", True, "Could not validate"),
        (200, b": connected\n\n", True, None),
    ],
)
async def test_wire_credential_validation(
    model_process: asyncio.subprocess.Process,
    status: int | None,
    body: bytes,
    *,
    stream: bool,
    error_message: str | None,
) -> None:
    async def endpoint(
        _path: str, _headers: dict, _body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        if status is not None:
            media_type = "text/event-stream" if stream else "application/json"
            if body.startswith(b"<html>"):
                media_type = "text/html"
            await respond(writer, body, media_type, status)

    async with vendor(endpoint) as url:
        request = model_call("validate", f"{url}/secret/", stream=stream)
        request["data"]["action"] = "validate_model_credentials"
        request["data"]["credentials"]["stream_mode_auth"] = (
            "use" if stream else "not_use"
        )
        await send(model_process, request)
        frames = (await results(model_process, "validate"))["validate"]
    if error_message is None:
        assert frames[0]["data"]["result"] is True
    else:
        assert [frame["type"] for frame in frames] == ["error", "end"]
        error = frames[0]["data"]
        assert error["error_type"] == "CredentialsValidateFailedError"
        assert error_message in error["message"]
        assert "secret" not in error["message"]
        assert url not in error["message"]


@pytest.mark.parametrize(
    "native",
    [True, *([False] if os.getenv("DIFY_TEST_RELEASE_PYTHON") else [])],
    ids=lambda native: "async" if native else "0.11.1",
)
async def test_declared_response_format_on_stdio_and_at_supplier(
    tmp_path: Path, native: bool
) -> None:
    plugin = tmp_path / "format"
    prepare(plugin, native=native)
    implementation = (
        "from dify_plugin_async import OpenAICompatibleLLM as Base"
        if native
        else "from dify_plugin import OAICompatLargeLanguageModel as Base"
    )
    with (plugin / "models/implementations.py").open("a", encoding="utf-8") as source:
        source.write(f"\n{implementation}\nclass FormattedModel(Base):\n    pass\n")
    with (plugin / "models/llm.yaml").open("a", encoding="utf-8") as schema:
        schema.write(
            "  - {name: response_format, use_template: response_format}\n"
            "  - {name: max_output_tokens, use_template: max_tokens}\n"
            "  - {name: beam_count, type: int, required: true, default: 4}\n"
        )
    requests = []

    async def endpoint(
        _path: str, _headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        query = json.loads(body)
        requests.append(query)
        language = "JSON" if "JSON object" in query["messages"][0]["content"] else "XML"
        text = '{"ok":true}' if language == "JSON" else "<ok/>"
        parts = [
            "`",
            f"``{language.lower()}\n",
            text,
            "\n```",
            "after the closing fence",
        ]
        if query["stream"]:
            records = (
                {"choices": [{"delta": {"content": part}}], "usage": USAGE}
                for part in parts
            )
            payload = "".join(
                "data: " + json.dumps(record) + "\n\n" for record in records
            )
            await respond(
                writer, (payload + "data: [DONE]\n\n").encode(), "text/event-stream"
            )
        else:
            payload = {"choices": [{"message": {"content": text}}], "usage": USAGE}
            await respond(writer, json.dumps(payload).encode(), "application/json")

    python = Path(sys.executable if native else os.environ["DIFY_TEST_RELEASE_PYTHON"])
    async with vendor(endpoint) as url, plugin_process(python, plugin) as (child, _):
        for language, stream in [("JSON", True), ("XML", True), ("JSON", False)]:
            call = model_call("formatted", url, stream=stream)["data"]
            call.update(
                provider="contract_models",
                model="echo",
                stop=["END"],
                prompt_messages=[
                    {"role": "system", "content": "Follow these rules."},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "data": "read "},
                            {"type": "text", "data": "this"},
                        ],
                    },
                ],
                model_parameters={
                    "response_format": language,
                    "max_tokens": 42,
                    "vendor_extension": True,
                },
            )
            frames = await invoke_stdio(child, call, "formatted")
            assert frames[-1] == {"type": "end", "data": {}}
            assert all(frame["type"] == "stream" for frame in frames[:-1]), frames
            payload = requests[-1]
            assert "response_format" not in payload
            assert "max_tokens" not in payload
            assert payload["max_output_tokens"] == 42
            assert payload["beam_count"] == 4
            if native:
                assert payload["vendor_extension"] is True
            assert payload["stop"] == ["END", "\n```", "```\n"]
            system, user = payload["messages"]
            assert f"valid {language} object." in system["content"]
            assert (
                "<instructions>\nFollow these rules.\n</instructions>"
                in system["content"]
            )
            assert [block["text"] for block in user["content"]] == [
                "read ",
                f"this\n```{language}\n",
            ]
            deltas = [frame["data"]["delta"] for frame in frames[:-1]]
            text = '{"ok":true}' if language == "JSON" else "<ok/>"
            assert [delta["message"]["content"] for delta in deltas] == (
                ["", "", "", text, "", "\n", "", ""] if stream else [text]
            )
            assert [delta["index"] for delta in deltas] == (
                [1, 3, 5, 0, 7, 0, 9, 10] if stream else [0]
            )
            assert deltas[-1]["usage"]["total_tokens"] == 2


def _format_call(
    monkeypatch: pytest.MonkeyPatch,
    source: AsyncGenerator[LLMResultChunk, None],
    language: str,
) -> AsyncGenerator[LLMResultChunk, None]:
    model = LargeLanguageModel.from_declarations({
        "example": {
            "model": "example",
            "model_type": "llm",
            "model_properties": {},
            "parameter_rules": [
                {"name": "response_format", "use_template": "response_format"}
            ],
        }
    })
    monkeypatch.setattr(model, "_invoke", lambda _request: source)
    return model.invoke(
        model="example",
        credentials={},
        prompt_messages=[],
        model_parameters={"response_format": language},
        tools=None,
        stop=None,
        stream=True,
        user_id="user",
    )


@pytest.mark.parametrize(
    ("language", "body"),
    [("JSON", '{"answer":"a`b"}'), ("XML", "<answer>a``b</answer>")],
)
@pytest.mark.parametrize("fenced", [True, False])
async def test_template_preserves_metadata_before_text(
    monkeypatch: pytest.MonkeyPatch, language: str, body: str, *, fenced: bool
) -> None:
    def frame(index: int, message: dict, **fields: object) -> LLMResultChunk:
        return LLMResultChunk.model_validate({
            "model": "example",
            "system_fingerprint": "supplier",
            "delta": {"index": index, "message": message, **fields},
        })

    leading = [
        frame(1, {"role": "assistant", "content": None}),
        frame(
            2,
            {
                "content": "",
                "tool_calls": [
                    {
                        "id": "lookup",
                        "type": "function",
                        "function": {"name": "read", "arguments": "{}"},
                    }
                ],
            },
            usage=Usage.empty(),
        ),
        frame(
            3,
            {
                "content": [
                    {
                        "type": "audio",
                        "format": "wav",
                        "mime_type": "audio/wav",
                        "base64_data": "YQ==",
                    }
                ]
            },
        ),
    ]
    terminal = frame(20, {"content": None}, finish_reason="stop", usage=Usage.empty())
    parts = (
        ["`", f"``{language.lower()}\n", body, "\n`", "``", " prose after the fence"]
        if fenced
        else [body[:3], body[3:]]
    )

    async def source() -> AsyncGenerator[LLMResultChunk, None]:
        for packet in [
            *leading,
            *(frame(i, {"content": text}) for i, text in enumerate(parts, 4)),
            terminal,
        ]:
            await asyncio.sleep(0)
            yield packet

    chunks = [chunk async for chunk in _format_call(monkeypatch, source(), language)]
    assert chunks[: len(leading)] == leading
    assert chunks[-1] == terminal
    text = "".join(
        content
        for chunk in chunks
        if isinstance(content := chunk.delta.message.content, str)
    )
    assert text == body + ("\n" if fenced else "")


async def test_template_can_be_cancelled_before_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waiting = asyncio.Event()
    closed = asyncio.Event()
    first = LLMResultChunk(
        model="example", delta=Delta(index=0, message=AssistantMessage())
    )

    async def source() -> AsyncGenerator[LLMResultChunk, None]:
        try:
            yield first
            waiting.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    output = _format_call(monkeypatch, source(), "JSON")
    assert await anext(output) == first
    pending = asyncio.create_task(anext(output))
    await waiting.wait()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert closed.is_set()


async def test_template_accepts_a_usage_only_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    final = LLMResultChunk(
        model="example",
        delta=Delta(
            index=7,
            message=AssistantMessage(),
            finish_reason="stop",
            usage=Usage.empty(),
        ),
    )

    async def source(*chunks: LLMResultChunk) -> AsyncGenerator[LLMResultChunk, None]:
        for chunk in chunks:
            await asyncio.sleep(0)
            yield chunk

    assert [
        chunk async for chunk in _format_call(monkeypatch, source(final), "JSON")
    ] == [final]
    with pytest.raises(InvokeError) as failure:
        await anext(_format_call(monkeypatch, source(), "JSON"))
    assert isinstance(failure.value.__cause__, EOFError)


@pytest.mark.parametrize(
    ("batches", "expected"),
    [
        (
            [
                [
                    {
                        "id": "B",
                        "function": {"name": "traffic", "arguments": '{"city":"Be'},
                    },
                    {
                        "id": "A",
                        "function": {"name": "weather", "arguments": '{"city":"Am'},
                    },
                ],
                [
                    {"id": "A", "index": 0, "function": {"arguments": 'sterdam"}'}},
                    {"id": "B", "index": 1, "function": {"arguments": 'rlin"}'}},
                ],
            ],
            [
                ("B", "traffic", '{"city":"Berlin"}'),
                ("A", "weather", '{"city":"Amsterdam"}'),
            ],
        ),
        (
            [
                [{"id": "A", "index": 0}, {"id": "B", "index": 1}],
                [{"index": 1, "function": {"name": "second", "arguments": "{}"}}],
                [{"index": 0, "function": {"name": "first", "arguments": "["}}],
                [{"id": "C", "index": 2}],
                [{"function": {"arguments": "]"}}],
            ],
            [("B", "second", "{}"), ("A", "first", "[]")],
        ),
        (
            [
                [{"id": "A"}, {"id": "B"}],
                [{"index": 0, "function": {"name": "traffic", "arguments": '{"n":'}}],
                [{"id": "B", "index": 0, "function": {"arguments": "2}"}}],
                [
                    {
                        "id": "A",
                        "index": 1,
                        "function": {"name": "weather", "arguments": "{}"},
                    }
                ],
            ],
            [("B", "traffic", '{"n":2}'), ("A", "weather", "{}")],
        ),
        (
            [
                [{"id": "A", "function": {"name": "first", "arguments": "["}}],
                [{"index": 0, "function": {"arguments": "]"}}],
                [{"function": {"name": "second", "arguments": "{"}}],
                [{"id": "B", "index": 1, "function": {"arguments": "}"}}],
            ],
            [("A", "first", "[]"), ("B", "second", "{}")],
        ),
        (
            [
                [{"function": {"name": "read", "arguments": "{"}}],
                [{"id": "A", "index": 0}],
                [{"index": 0, "function": {"arguments": "}"}}],
            ],
            [("A", "read", "{}")],
        ),
        (
            [
                [{"id": "A"}],
                [{"index": 0, "function": {"name": "read", "arguments": "{}"}}],
            ],
            [("A", "read", "{}")],
        ),
        (
            [
                [{"function": {"name": "read", "arguments": "[]"}}],
                [{"id": "B", "index": 1}],
                [{"index": 1, "function": {"name": "read", "arguments": "{}"}}],
            ],
            [(None, "read", "[]"), ("B", "read", "{}")],
        ),
        (
            [
                [{"function": {"name": "first", "arguments": "[]"}}],
                [{"id": "B", "index": 1, "function": {"name": "", "arguments": ""}}],
                [{"index": 1, "function": {"name": "second", "arguments": "{}"}}],
            ],
            [(None, "first", "[]"), ("B", "second", "{}")],
        ),
        # Parallel tools with one omitted index bind to the single unclaimed open slot.
        (
            [
                [
                    {
                        "index": 0,
                        "id": "A",
                        "type": "function",
                        "function": {"name": "weather", "arguments": '{"city":"'},
                    },
                    {
                        "index": 1,
                        "id": "B",
                        "type": "function",
                        "function": {"name": "traffic", "arguments": '{"city":"'},
                    },
                ],
                [
                    {"function": {"arguments": "New "}},
                    {"index": 0, "function": {"arguments": "Del"}},
                ],
                [
                    {"index": 0, "function": {"arguments": 'hi"}'}},
                    {"index": 1, "function": {"arguments": 'York"}'}},
                ],
            ],
            [
                ("A", "weather", '{"city":"Delhi"}'),
                ("B", "traffic", '{"city":"New York"}'),
            ],
        ),
        (
            [
                [
                    {
                        "index": 0,
                        "id": "A",
                        "function": {"name": "weather", "arguments": '{"city":"'},
                    },
                    {
                        "index": 1,
                        "id": "B",
                        "function": {"name": "weather", "arguments": '{"city":"'},
                    },
                ],
                [
                    {"function": {"arguments": "New "}},
                    {"index": 0, "function": {"arguments": "Del"}},
                ],
                [
                    {"index": 0, "function": {"arguments": 'hi"}'}},
                    {"index": 1, "function": {"arguments": 'York"}'}},
                ],
            ],
            [
                ("A", "weather", '{"city":"Delhi"}'),
                ("B", "weather", '{"city":"New York"}'),
            ],
        ),
        # Sequential unindexed zero-arg tool followed by unindexed streaming tool.
        (
            [
                [{"id": "A", "function": {"name": "get_time", "arguments": ""}}],
                [{"id": "B", "function": {"name": "weather", "arguments": '{"city":'}}],
                [{"function": {"arguments": '"Paris"}'}}],
            ],
            [("A", "get_time", ""), ("B", "weather", '{"city":"Paris"}')],
        ),
        # Wire order is preserved when an anonymous new call precedes an explicit one.
        (
            [
                [
                    {"function": {"name": "first", "arguments": "{}"}},
                    {
                        "index": 1,
                        "id": "B",
                        "function": {"name": "second", "arguments": "{}"},
                    },
                ],
            ],
            [(None, "first", "{}"), ("B", "second", "{}")],
        ),
        # Split tool names concatenate; repeated full names and empty IDs stay clean.
        (
            [
                [
                    {
                        "index": 0,
                        "id": "A",
                        "function": {"name": "lookup_", "arguments": '{"city":'},
                    },
                    {
                        "index": 1,
                        "id": "B",
                        "function": {"name": "check_", "arguments": '{"city":'},
                    },
                ],
                [
                    {
                        "index": 0,
                        "id": "",
                        "function": {"name": "weather", "arguments": '"Paris"}'},
                    },
                    {
                        "index": 1,
                        "id": "",
                        "function": {"name": "traffic", "arguments": '"Lima"}'},
                    },
                ],
                [
                    {"index": 0, "function": {"name": "   ", "arguments": ""}},
                ],
            ],
            [
                ("A", "lookup_weather", '{"city":"Paris"}'),
                ("B", "check_traffic", '{"city":"Lima"}'),
            ],
        ),
        (
            [
                [
                    {
                        "index": 0,
                        "id": "A",
                        "function": {"name": "weather", "arguments": "{"},
                    }
                ],
                [
                    {
                        "index": 0,
                        "function": {"name": "weather", "arguments": '"city":"Rome"}'},
                    }
                ],
            ],
            [("A", "weather", '{"city":"Rome"}')],
        ),
    ],
)
async def test_streaming_tool_identity_and_function_order(
    monkeypatch: pytest.MonkeyPatch, batches: list, expected: list
) -> None:
    records = [
        json.dumps({"choices": [{"delta": {"tool_calls": batch}}], "usage": USAGE})
        for batch in batches
    ]
    deltas = await invoke(monkeypatch, "\n\n".join([*records, "[DONE]"]), stream=True)
    calls = deltas[-1].message.tool_calls
    assert [(c.function.name, c.function.arguments) for c in calls] == [
        (name, arguments) for _, name, arguments in expected
    ]
    assert len({c.id for c in calls}) == len(calls)
    for call, (call_id, _, _) in zip(calls, expected, strict=True):
        if call_id is None:
            assert call.id.startswith("chatcmpl-tool-")
        else:
            assert call.id == call_id


async def test_streaming_rejects_conflicting_ids_for_one_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = [
        json.dumps({"choices": [{"delta": {"tool_calls": [piece]}}], "usage": USAGE})
        for piece in (
            {"id": "A", "index": 0},
            {"id": "B", "index": 0, "function": {"name": "write", "arguments": "{}"}},
        )
    ]
    with pytest.raises(InvokeError, match="Conflicting tool call IDs for index 0"):
        await invoke(monkeypatch, "\n\n".join([*records, "[DONE]"]), stream=True)


@pytest.mark.parametrize(
    "batches",
    [
        # Two open unindexed parallel calls followed by an anonymous continuation.
        [
            [{"function": {"name": name, "arguments": "["}} for name in ("one", "two")],
            [{"function": {"arguments": ""}}, {"function": {"arguments": "2"}}],
        ],
        # Three open indexed parallel calls where only one index is claimed in batch 2.
        [
            [
                {"index": 0, "id": "A", "function": {"name": "a", "arguments": "["}},
                {"index": 1, "id": "B", "function": {"name": "b", "arguments": "["}},
                {"index": 2, "id": "C", "function": {"name": "c", "arguments": "["}},
            ],
            [
                {"function": {"arguments": "1"}},
                {"index": 0, "function": {"arguments": "0]"}},
            ],
        ],
        # Two open indexed calls followed by two anonymous continuations.
        [
            [
                {"index": 0, "id": "A", "function": {"name": "a", "arguments": "["}},
                {"index": 1, "id": "B", "function": {"name": "b", "arguments": "["}},
            ],
            [
                {"function": {"arguments": "1]"}},
                {"function": {"arguments": "2]"}},
            ],
        ],
    ],
)
async def test_streaming_rejects_ambiguous_anonymous_tool_continuations(
    monkeypatch: pytest.MonkeyPatch, batches: list
) -> None:
    records = [
        json.dumps({"choices": [{"delta": {"tool_calls": batch}}], "usage": USAGE})
        for batch in batches
    ]
    with pytest.raises(InvokeError, match="Ambiguous tool call delta"):
        await invoke(monkeypatch, "\n\n".join([*records, "[DONE]"]), stream=True)


async def test_streaming_tool_name_doubled_prefix_cumulative_and_non_str(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools = [
        {"name": "aa_search", "description": "search", "parameters": {}},
        {"name": "get_weather", "description": "weather", "parameters": {}},
    ]
    batches = [
        [
            {"index": 0, "id": "A", "function": {"name": "a", "arguments": "{}"}},
            {"index": 1, "id": "B", "function": {"name": "get", "arguments": "{}"}},
            {"index": 2, "id": "C", "function": {"name": 123, "arguments": "{}"}},
        ],
        [
            {"index": 0, "function": {"name": "a", "arguments": ""}},
            {"index": 1, "function": {"name": "get_weather", "arguments": ""}},
        ],
        [
            {"index": 0, "function": {"name": "_search", "arguments": ""}},
        ],
    ]
    records = [
        json.dumps({"choices": [{"delta": {"tool_calls": batch}}], "usage": USAGE})
        for batch in batches
    ]
    deltas = await invoke(
        monkeypatch, "\n\n".join([*records, "[DONE]"]), stream=True, tools=tools
    )
    calls = deltas[-1].message.tool_calls
    assert [(c.id, c.function.name, c.function.arguments) for c in calls] == [
        ("A", "aa_search", "{}"),
        ("B", "get_weather", "{}"),
    ]


def test_fragmented_parallel_tool_calls_fit_in_one_megabyte() -> None:
    buffer = provider.ToolCallBuffer()
    width = 4
    rounds = 4096
    buffer.add([
        {"index": i, "id": str(i), "function": {"name": "read", "arguments": '"'}}
        for i in range(width)
    ])
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        for step in range(rounds):
            buffer.add([
                {"index": i, "function": {"arguments": str(i) * (1 + (step + i) % 8)}}
                for i in range(width)
            ])
        retained = tracemalloc.get_traced_memory()[0] - before
    finally:
        if not tracing:
            tracemalloc.stop()
    assert retained < 1024 * 1024
    buffer.add([{"index": i, "function": {"arguments": '"'}} for i in range(width)])
    arguments = [
        (call["id"], json.loads(call["function"]["arguments"]))
        for call in buffer.complete()
    ]
    expected_length = rounds // 8 * sum(range(1, 9))
    assert arguments == [(str(i), str(i) * expected_length) for i in range(width)]


async def test_streaming_ignores_malformed_tool_call_indices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    malformed = [
        {"index": "0", "function": {"name": "bad_str", "arguments": "{}"}},
        {"index": True, "function": {"name": "bad_bool", "arguments": "{}"}},
        {"index": -1, "function": {"name": "bad_neg", "arguments": "{}"}},
        {"index": [], "function": {"name": "bad_list", "arguments": "{}"}},
        {"index": 0, "id": "ok-1", "function": {"name": "read", "arguments": "{}"}},
    ]
    body = (
        "data: "
        + json.dumps({
            "choices": [{"delta": {"tool_calls": malformed}}],
            "usage": USAGE,
        })
        + "\n\ndata: [DONE]"
    )
    deltas = await invoke(monkeypatch, body, stream=True)
    calls = deltas[-1].message.tool_calls
    assert [(call.id, call.function.name) for call in calls] == [("ok-1", "read")]

    for bad_calls in (malformed[:4], {"index": 0, "id": "not-a-list"}, 123):
        only_malformed = (
            "data: "
            + json.dumps({
                "choices": [{"delta": {"tool_calls": bad_calls}}],
                "usage": USAGE,
            })
            + "\n\ndata: [DONE]"
        )
        with pytest.raises(InvokeError, match="neither content nor tool calls"):
            await invoke(monkeypatch, only_malformed, stream=True)

    reasoning_stream = (
        "\n\n".join(
            "data: " + json.dumps({"choices": [{"delta": delta}], "usage": USAGE})
            for delta in (
                {"reasoning_content": "step 1 "},
                {"tool_calls": malformed[:2]},
                {"reasoning_content": "step 2"},
                {"content": "done"},
            )
        )
        + "\n\ndata: [DONE]"
    )
    reasoning_deltas = await invoke(monkeypatch, reasoning_stream, stream=True)
    joined = "".join(delta.message.content for delta in reasoning_deltas)
    assert joined == "<think>\nstep 1 step 2\n</think>done"


async def test_streaming_tool_call_edge_cases_and_malformed_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unhashable & falsy names, poisoned siblings, double anonymous continuations,
    # 3-chunk cumulative name, whitespace echo, primitive JSON "1" + ".5",
    # empty anonymous deltas, and trailing whitespace after complete JSON.
    tools = [
        {"name": "get_weather", "description": "weather", "parameters": {}},
    ]
    batches = [
        [
            {"index": 0, "id": "A", "function": {"name": "get", "arguments": ""}},
            {
                "index": 1,
                "id": "B",
                "function": {"name": ["unhashable"], "arguments": "{}"},
            },
            {"index": 2, "id": "C", "function": {"name": 0, "arguments": "{}"}},
            {
                "index": 3,
                "id": "D",
                "type": 0,
                "function": {"name": "bad_type", "arguments": "{"},
            },
        ],
        [
            {"index": 0, "function": {"name": "get_wea", "arguments": "1"}},
            {"function": {}},
            {},
        ],
        [
            {"index": 0, "function": {"name": " get_weather ", "arguments": ""}},
        ],
        [
            {"function": {"name": "   ", "arguments": "."}},
            {"function": {"arguments": "5"}},
        ],
        [
            {"index": 0, "function": {"name": "get_weather", "arguments": ""}},
            {"function": {"arguments": "   \n"}},
        ],
    ]
    records = [
        json.dumps({"choices": [{"delta": {"tool_calls": batch}}], "usage": USAGE})
        for batch in batches
    ]
    deltas = await invoke(
        monkeypatch, "\n\n".join([*records, "[DONE]"]), stream=True, tools=tools
    )
    calls = deltas[-1].message.tool_calls
    assert [(c.id, c.function.name, c.function.arguments) for c in calls] == [
        ("A", "get_weather", "1.5"),
    ]

    # Reject non-standard JSON constants (NaN / Infinity) instead of completing them.
    nan_stream = "\n\n".join([
        json.dumps({
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "N",
                                "function": {"name": "f", "arguments": "NaN"},
                            }
                        ]
                    }
                }
            ],
            "usage": USAGE,
        }),
        "[DONE]",
    ])
    with pytest.raises(InvokeError, match="neither content nor tool calls"):
        await invoke(monkeypatch, nan_stream, stream=True)

    # Duplicate unindexed call ID on completed call raises Duplicate tool call ID.
    dup_stream = "\n\n".join([
        json.dumps({
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {"id": "dup", "function": {"name": "a", "arguments": "{}"}}
                        ]
                    }
                }
            ],
            "usage": USAGE,
        }),
        json.dumps({
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {"id": "dup", "function": {"name": "b", "arguments": "{}"}}
                        ]
                    }
                }
            ],
            "usage": USAGE,
        }),
        "[DONE]",
    ])
    with pytest.raises(InvokeError, match="Duplicate tool call ID: dup"):
        await invoke(monkeypatch, dup_stream, stream=True)

    # Late key does NOT hijack complete last call, and fails closed with 2 open calls.
    late_complete = "\n\n".join([
        json.dumps({
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {"function": {"name": "done", "arguments": "{}"}}
                        ]
                    }
                }
            ],
            "usage": USAGE,
        }),
        json.dumps({
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {"index": 1, "id": "B", "function": {"arguments": "bad"}}
                        ]
                    }
                }
            ],
            "usage": USAGE,
        }),
        "[DONE]",
    ])
    late_deltas = await invoke(monkeypatch, late_complete, stream=True)
    assert [
        (c.function.name, c.function.arguments)
        for c in late_deltas[-1].message.tool_calls
    ] == [
        ("done", "{}"),
    ]

    for ambiguous_batches in (
        # Parallel unindexed calls: one zero-arg, one partial -> fail closed!
        [
            [
                {"id": "A", "function": {"name": "noop", "arguments": ""}},
                {"id": "B", "function": {"name": "search", "arguments": '{"q":'}},
            ],
            [{"function": {"arguments": '"hi"}'}}],
        ],
        # Late-keyed continuation with 2 compatible open calls -> fail closed!
        [
            [
                {"function": {"name": "a", "arguments": "["}},
                {"function": {"name": "b", "arguments": "["}},
            ],
            [{"index": 0, "function": {"arguments": "1]"}}],
        ],
    ):
        body = "\n\n".join([
            *(
                json.dumps({
                    "choices": [{"delta": {"tool_calls": batch}}],
                    "usage": USAGE,
                })
                for batch in ambiguous_batches
            ),
            "[DONE]",
        ])
        with pytest.raises(InvokeError, match="Ambiguous tool call delta"):
            await invoke(monkeypatch, body, stream=True)


async def test_stream_and_result_defensive_parsing_and_empty_completion_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # _result with message: null and non-list tool_calls raises InvokeError cleanly.
    for payload in (
        {"choices": [{"message": None}], "usage": USAGE},
        {
            "choices": [{"message": {"tool_calls": "not-a-list", "content": None}}],
            "usage": USAGE,
        },
    ):
        with pytest.raises(InvokeError, match="neither content nor tool calls"):
            await invoke(monkeypatch, json.dumps(payload), stream=False)

    # Empty delimiter defaults to "\n\n", function_call preserves id and ignores
    # non-dict values, and empty delta.content does not fall back to choice.text.
    fn_stream = "\n\n".join([
        json.dumps({
            "choices": [
                {"delta": {"content": "", "function_call": "ignored"}, "text": "wrong"}
            ],
            "usage": USAGE,
        }),
        json.dumps({
            "choices": [
                {
                    "delta": {
                        "function_call": {
                            "id": "fn-9",
                            "name": "calc",
                            "arguments": "{}",
                        }
                    }
                }
            ],
            "usage": USAGE,
        }),
        "[DONE]",
    ])
    deltas = await invoke(
        monkeypatch, fn_stream, stream=True, delimiter="", call_mode="function_call"
    )
    assert not "".join(
        d.message.content for d in deltas if isinstance(d.message.content, str)
    )
    assert [
        (c.id, c.function.name, c.function.arguments)
        for c in deltas[-1].message.tool_calls
    ] == [
        ("fn-9", "calc", "{}"),
    ]

    # Empty prompt_messages in completion mode returns 0 tokens instead of IndexError.
    assert (
        await OpenAICompatibleLLM().get_num_tokens("m", {"mode": "completion"}, []) == 0
    )


@pytest.mark.usefixtures("byte_encoding")
async def test_usage_handles_non_user_multimodal_content_parts() -> None:
    model = OpenAICompatibleLLM()
    tokens = await model.get_num_tokens(
        "m",
        {"mode": "chat"},
        [
            AssistantMessage(
                content=[
                    TextPromptMessageContent(data="hello"),
                    AudioPromptMessageContent(
                        format="wav", mime_type="audio/wav", base64_data="YQ=="
                    ),
                ]
            )
        ],
    )
    assert tokens == 20


@pytest.mark.parametrize(
    ("parts", "expected"),
    [
        (["`foo`"], "`foo`"),
        (["``foo``"], "``foo``"),
        (["\n", "```json\n", '{"ok":1}', "\n```", " trailing"], '{"ok":1}\n'),
        (["hello", "`"], "hello`"),
        (["hello", "``"], "hello``"),
        (["   "], "   "),
    ],
)
async def test_code_block_handles_leading_trailing_backticks_and_whitespace(
    monkeypatch: pytest.MonkeyPatch, parts: list[str], expected: str
) -> None:
    terminal = LLMResultChunk(
        model="example",
        delta=Delta(
            index=99,
            message=AssistantMessage(content=None),
            finish_reason="stop",
            usage=Usage.empty(),
        ),
    )

    async def source() -> AsyncGenerator[LLMResultChunk, None]:
        for idx, part in enumerate(parts, start=1):
            await asyncio.sleep(0)
            yield LLMResultChunk(
                model="example",
                delta=Delta(index=idx, message=AssistantMessage(content=part)),
            )
        yield terminal

    chunks = [chunk async for chunk in _format_call(monkeypatch, source(), "JSON")]
    assert chunks[-1] == terminal
    text = "".join(
        content
        for chunk in chunks
        if isinstance(content := chunk.delta.message.content, str)
    )
    assert text == expected


async def test_llm_invocation_preserves_empty_structured_output_dict() -> None:
    async def fake_invoke(_kind: str, _payload: dict) -> AsyncGenerator[dict, None]:
        await asyncio.sleep(0)
        yield {
            "model": "m",
            "structured_output": {},
            "delta": {
                "index": 0,
                "message": {"role": "assistant", "content": "{}"},
                "finish_reason": "stop",
            },
        }

    session = Mock(spec=Session, invoke=fake_invoke)
    request = LLMInvocation.model_validate({
        "config": {"provider": "p", "model": "m", "mode": "chat"},
        "prompt_messages": [{"role": "user", "content": "hi"}],
        "structured_output_schema": {"type": "object"},
    })
    result = await LLMClient(session).complete(request)
    assert isinstance(result, LLMResultWithStructuredOutput)
    assert result.structured_output == {}


async def test_concurrent_shared_model_calls_keep_independent_started_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticks = iter([10.0, 25.0, 30.0, 65.0])
    monkeypatch.setattr(model_module, "perf_counter", lambda: next(ticks))
    first_done = asyncio.Event()
    second_entered = asyncio.Event()
    model = LargeLanguageModel.from_declarations({
        "m": {"model": "m", "model_type": "llm", "model_properties": {}}
    })

    async def fast_call() -> float:
        with model.invoke_errors():
            await second_entered.wait()
            usage = await model._calc_response_usage("m", {}, 1, 1)
            return usage.latency

    async def slow_call() -> float:
        with model.invoke_errors():
            second_entered.set()
            await first_done.wait()
            usage = await model._calc_response_usage("m", {}, 1, 1)
            return usage.latency

    async def run_fast() -> float:
        try:
            return await fast_call()
        finally:
            first_done.set()

    fast_latency, slow_latency = await asyncio.gather(run_fast(), slow_call())
    assert fast_latency == pytest.approx(20.0)
    assert slow_latency == pytest.approx(40.0)
    assert model.started_at == 0

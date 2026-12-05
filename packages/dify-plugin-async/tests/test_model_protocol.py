import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator, AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import httpx2
import pytest
import tiktoken

from dify_plugin_async import (
    AssistantMessage,
    Delta,
    InvokeError,
    LargeLanguageModel,
    LLMResultChunk,
    OpenAICompatibleLLM,
    Usage,
)
from dify_plugin_async import openai_compatible as provider

from .acceptance.forward_actions import prepare
from .acceptance.forward_stdio import invoke as invoke_stdio
from .acceptance.forward_stdio import plugin_process
from .test_http_calls import model_call, respond, vendor
from .wire import results, send

pytestmark = pytest.mark.anyio
USAGE = {"prompt_tokens": 1, "completion_tokens": 1}


class Fragments(httpx2.AsyncByteStream):
    def __init__(self, content: bytes) -> None:
        self.content = content

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for offset in range(len(self.content)):
            yield self.content[offset : offset + 1]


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


@pytest.fixture
def byte_encoding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        tiktoken, "get_encoding", lambda _: SimpleNamespace(encode_ordinary=str.encode)
    )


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
async def test_tools_without_a_function(
    monkeypatch: pytest.MonkeyPatch, *, stream: bool, content: str | None
) -> None:
    message = {"tool_calls": [{"id": "orphan"}], "content": content}
    choice = {"delta" if stream else "message": message}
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
    monkeypatch.setattr(model, "_invoke", lambda **_kwargs: source)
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

import asyncio
import json
from collections.abc import AsyncIterator, Iterable
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest

from dify_plugin_async import (
    CredentialsValidateFailedError,
    InvokeError,
    LLMModelConfig,
    LLMResultChunkWithStructuredOutput,
    LLMResultWithStructuredOutput,
    OpenAICompatibleLLM,
    Session,
    TextPromptMessageContent,
    ToolChoice,
)
from dify_plugin_async.http import decode_requests_content
from dify_plugin_async.model_invocations import LLMClient, LLMInvocation

from .vendor import CHAT, IMAGE, USAGE, Fragments, complete

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("byte_encoding")]
LEGACY = {**CHAT, "function_calling_type": "function_call"}
MODEL = LLMModelConfig(provider="p", model="m", mode="chat")


def invocation(deltas: Iterable[dict]) -> LLMClient:
    async def replies(_kind: str, _payload: dict) -> AsyncIterator[dict]:
        await asyncio.sleep(0)
        for index, fields in enumerate(deltas):
            yield {
                "model": "m",
                "delta": {"index": index, "message": fields["message"]},
                "structured_output": fields.get("structured_output"),
            }

    return LLMClient(Mock(spec=Session, invoke=replies))


async def test_buffered_invocation_joins_many_small_text_deltas() -> None:
    call = invocation({"message": {"content": "a"}} for _ in range(10_000))
    result = await call.complete(LLMInvocation(config=MODEL, prompt_messages=[]))
    assert result.message.content == "a" * 10_000


async def test_buffered_result_can_start_with_an_image() -> None:
    call = invocation([{"message": {"content": [IMAGE.model_dump(mode="json")]}}])
    result = await call.complete(LLMInvocation(config=MODEL, prompt_messages=[]))
    assert result.message.content == [IMAGE]


async def test_buffered_result_keeps_mixed_blocks_and_nonempty_output() -> None:
    call = invocation([
        {"message": {"content": []}},
        {"message": {"content": "ab"}},
        {
            "message": {"content": [IMAGE.model_dump(mode="json")]},
            "structured_output": {},
        },
        {"message": {"content": "c"}, "structured_output": {"ok": True}},
        {"message": {"content": "d"}, "structured_output": {}},
    ])
    result = await call.complete(
        LLMInvocation(
            config=MODEL,
            prompt_messages=[],
            structured_output_schema={"type": "object"},
        )
    )
    assert isinstance(result, LLMResultWithStructuredOutput)
    assert result.message.content == [
        TextPromptMessageContent(data="ab"),
        IMAGE,
        TextPromptMessageContent(data="c"),
        TextPromptMessageContent(data="d"),
    ]
    assert result.structured_output == {"ok": True}


async def test_buffered_invocation_rejects_tool_calls_with_empty_ids() -> None:
    tool = {"id": "", "type": "function", "function": {"name": "a", "arguments": "{}"}}
    call = invocation([{"message": {"content": "", "tool_calls": [tool]}}])
    with pytest.raises(ValueError, match="nonempty ID"):
        await call.complete(LLMInvocation(config=MODEL, prompt_messages=[]))


def stream_response(*deltas: dict) -> httpx2.Response:
    events = [
        json.dumps({"choices": [{"delta": delta}], "usage": USAGE}) for delta in deltas
    ]
    body = "".join(f"data: {event}\n\n" for event in [*events, "[DONE]"])
    return httpx2.Response(
        200, text=body, headers={"content-type": "text/event-stream"}
    )


@pytest.mark.parametrize("stream", [False, True])
async def test_usage_hook_receives_full_text_and_calls_without_synthetic_ids(
    model_endpoint: Mock, monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    model = OpenAICompatibleLLM()
    usage = AsyncMock(wraps=model._response_usage)
    monkeypatch.setattr(model, "_response_usage", usage)
    call = {"type": "function", "function": {"name": "read", "arguments": "{}"}}
    if stream:
        model_endpoint.return_value = stream_response(
            {"content": "你"}, {"content": "好", "tool_calls": [call]}
        )
    else:
        message = {"content": "你好", "tool_calls": [call]}
        model_endpoint.return_value = httpx2.Response(
            200, json={"choices": [{"message": message}], "usage": USAGE}
        )
    deltas = await complete(
        model=model,
        stream=stream,
        credentials={**CHAT, "function_calling_type": "tool_call"},
    )
    assert usage.await_args is not None
    assert usage.await_args.args[3:] == (USAGE, "你好", [call])
    assert deltas[-1].message.tool_calls[0].id.startswith("chatcmpl-tool-")


async def test_usage_only_stream_merges_partial_counts_without_emitting_choices(
    model_endpoint: Mock,
) -> None:
    records = [
        {"choices": [], "usage": {"prompt_tokens": 0}},
        {"usage": {"prompt_tokens": True, "completion_tokens": 3}},
        {"usage": {"prompt_tokens": -1, "completion_tokens": 0.5}},
    ]
    model_endpoint.return_value = httpx2.Response(
        200, text="\n\n".join([*map(json.dumps, records), "[DONE]"])
    )
    (final,) = await complete(stream=True)
    assert (final.index, final.message.content) == (0, "")
    assert final.usage is not None
    assert (final.usage.prompt_tokens, final.usage.completion_tokens) == (0, 3)


async def test_reasoning_precedes_text_and_invalid_usage_is_estimated(
    model_endpoint: Mock,
) -> None:
    model_endpoint.return_value = httpx2.Response(
        200,
        json={
            "choices": [{"message": {"reasoning_content": "plan", "content": "ans"}}],
            "usage": {"prompt_tokens": 1.5, "completion_tokens": -3},
        },
    )
    (delta,) = await complete(credentials=LEGACY)
    assert delta.message.content == "<think>\nplan\n</think>ans"
    assert delta.usage is not None
    assert delta.usage.prompt_tokens > 0
    assert delta.usage.completion_tokens == len("<think>\nplan\n</think>ans")


@pytest.mark.parametrize("mode", ["function_call", "tool_call"])
async def test_missing_prompt_usage_matches_the_estimate_for_multiple_tools(
    model_endpoint: Mock, mode: str
) -> None:
    credentials = {**CHAT, "function_calling_type": mode}
    messages = [{"role": "user", "content": "hi"}]
    tools = [
        {"name": name, "description": "查询", "parameters": {"type": "object"}}
        for name in ("weather", "time")
    ]
    model_endpoint.return_value = httpx2.Response(
        200,
        json={
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"completion_tokens": 0},
        },
    )
    (delta,) = await complete(credentials=credentials, messages=messages, tools=tools)
    expected = await OpenAICompatibleLLM().get_num_tokens(
        "m", credentials, messages, tools
    )
    assert delta.usage is not None
    assert delta.usage.prompt_tokens == expected
    assert delta.usage.completion_tokens == 0


async def test_reasoning_precedes_content_blocks_and_legacy_calls_receive_a_default_id(
    model_endpoint: Mock,
) -> None:
    model_endpoint.return_value = httpx2.Response(
        200,
        json={
            "choices": [
                {
                    "message": {
                        "reasoning": "step",
                        "content": [{"type": "text", "data": "ok"}],
                        "function_call": {"name": "calc", "arguments": "{}"},
                    }
                }
            ]
        },
    )
    (delta,) = await complete(credentials=LEGACY)
    assert delta.message.content == [
        TextPromptMessageContent(data="<think>\nstep\n</think>"),
        TextPromptMessageContent(data="ok"),
    ]
    assert delta.message.tool_calls[0].id == "tool_call_id"


async def test_empty_function_call_does_not_hide_text(model_endpoint: Mock) -> None:
    model_endpoint.return_value = httpx2.Response(
        200, json={"choices": [{"message": {"content": "ok", "function_call": {}}}]}
    )
    (delta,) = await complete(credentials=LEGACY)
    assert delta.message.content == "ok"
    assert not delta.message.tool_calls


@pytest.mark.parametrize("stream", [False, True])
async def test_malformed_function_call_without_content_is_rejected(
    model_endpoint: Mock, stream: bool
) -> None:
    message = {"function_call": "bad", "content": None}
    model_endpoint.return_value = (
        stream_response(message)
        if stream
        else httpx2.Response(200, json={"choices": [{"message": message}]})
    )
    with pytest.raises(InvokeError, match="neither content nor tool calls"):
        await complete(credentials=LEGACY, stream=stream)


async def test_stream_uses_a_function_id_supplied_after_the_name(
    model_endpoint: Mock,
) -> None:
    model_endpoint.return_value = stream_response(
        {"reasoning": 123, "function_call": {}},
        {"function_call": {"name": "calc", "arguments": "{"}},
        {"function_call": {"id": "srv-2", "arguments": "}"}},
    )
    (delta,) = await complete(credentials=LEGACY, stream=True)
    (tool,) = delta.message.tool_calls
    assert (tool.id, tool.function.name, tool.function.arguments) == (
        "srv-2",
        "calc",
        "{}",
    )


async def test_stream_closes_reasoning_before_first_image(model_endpoint: Mock) -> None:
    model_endpoint.return_value = stream_response(
        {"reasoning_content": "hmm"},
        {"content": []},
        {"content": 123},
        {"content": [IMAGE.model_dump(mode="json")]},
    )
    thought, content, _ = await complete(credentials=LEGACY, stream=True)
    assert thought.message.content == "<think>\nhmm"
    assert content.message.content == [
        TextPromptMessageContent(data="\n</think>"),
        IMAGE,
    ]


async def test_stream_keeps_an_image_alongside_a_malformed_function_call(
    model_endpoint: Mock,
) -> None:
    model_endpoint.return_value = stream_response({
        "content": [IMAGE.model_dump(mode="json")],
        "function_call": "bad",
    })
    deltas = await complete(credentials=LEGACY, stream=True)
    assert deltas[0].message.content == [IMAGE]


async def test_finish_reason_closes_thinking_at_end_of_stream(
    model_endpoint: Mock,
) -> None:
    record = {
        "choices": [{"delta": {"reasoning_content": "ponder"}, "finish_reason": "stop"}]
    }
    model_endpoint.return_value = httpx2.Response(
        200,
        text=f": comment\n\ndata: {json.dumps(record)}\n\n",
        headers={"content-type": "text/event-stream"},
    )
    deltas = await complete(stream=True)
    assert [delta.index for delta in deltas] == [1, 2, 3]
    assert (
        "".join(delta.message.get_text_content() for delta in deltas)
        == "<think>\nponder\n</think>"
    )
    assert deltas[-1].finish_reason == "stop"
    assert deltas[-1].usage is not None
    assert deltas[-1].usage.completion_tokens == len("<think>\nponder\n</think>")


@pytest.mark.parametrize(
    "record",
    ["<html>\n\n502</html>", "error\nid", "data", "data\nfoo", "not-json-garbage"],
)
async def test_non_event_stream_rejects_invalid_json(
    model_endpoint: Mock, record: str
) -> None:
    model_endpoint.return_value = httpx2.Response(200, text=record)
    with pytest.raises(InvokeError, match="Invalid JSON in the model response stream"):
        await complete(stream=True)


async def test_sse_ignores_blank_records_and_unknown_fields_after_data_and_done(
    model_endpoint: Mock,
) -> None:
    model_endpoint.return_value = httpx2.Response(
        200,
        text=(
            'data: {"choices":[{"delta":{"content":"ok"}}]}\nx-trace: abc\n\n'
            " \t \n\n"
            "data: [DONE]\nx-trace: abc\n\n"
        ),
        headers={"content-type": "text/event-stream"},
    )
    first, final = await complete(stream=True)
    assert first.message.content == "ok"
    assert final.usage is not None


async def test_sse_uses_only_data_fields_when_other_lines_also_form_valid_json(
    model_endpoint: Mock,
) -> None:
    model_endpoint.return_value = httpx2.Response(
        200,
        text=(
            'data: {\n"error": "ignored field",\n'
            'data: "choices":[{"delta":{"content":"ok"}}]\n'
            "data: }\n\ndata: [DONE]\n\n"
        ),
        headers={"content-type": "text/event-stream"},
    )
    first, _ = await complete(stream=True)
    assert first.message.content == "ok"


@pytest.mark.parametrize(
    ("stream", "choices"),
    [
        (False, []),
        (False, [None]),
        (False, "bad"),
        (False, {"0": 1}),
        (True, "bad"),
        (True, [None]),
    ],
)
async def test_invalid_choices_raise_a_model_error(
    model_endpoint: Mock, stream: bool, choices: object
) -> None:
    model_endpoint.return_value = httpx2.Response(200, json={"choices": choices})
    with pytest.raises(InvokeError, match="choices"):
        await complete(stream=stream)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({"index": -1}, "Invalid choice index"),
        ({"index": False}, "Invalid choice index"),
        ({"finish_reason": 42}, "Invalid finish_reason"),
    ],
)
async def test_invalid_choice_metadata_rejects_otherwise_valid_text(
    model_endpoint: Mock, stream: bool, fields: dict, error: str
) -> None:
    choice = {"delta" if stream else "message": {"content": "ok"}, **fields}
    body = json.dumps({"choices": [choice], "usage": USAGE})
    model_endpoint.return_value = httpx2.Response(
        200, text=body + ("\n\n[DONE]" if stream else "")
    )
    with pytest.raises(InvokeError, match=error):
        await complete(stream=stream)


@pytest.mark.parametrize("stream", [False, True])
async def test_deep_json_raises_a_model_error(
    model_endpoint: Mock, stream: bool
) -> None:
    model_endpoint.return_value = httpx2.Response(200, text="[" * 12_000 + "]" * 12_000)
    with pytest.raises(
        InvokeError, match="Invalid JSON" if stream else "recursion depth"
    ):
        await complete(stream=stream)


async def test_deep_json_is_rejected_during_credential_validation(
    model_endpoint: Mock,
) -> None:
    model_endpoint.return_value = httpx2.Response(200, text="[" * 12_000 + "]" * 12_000)
    with pytest.raises(CredentialsValidateFailedError):
        await OpenAICompatibleLLM().validate_credentials("m", CHAT)


async def test_buffered_model_response_requires_a_json_object(
    model_endpoint: Mock,
) -> None:
    model_endpoint.return_value = httpx2.Response(200, json=[])
    with pytest.raises(InvokeError, match="JSON object"):
        await complete()


async def test_error_status_survives_non_utf8_body(model_endpoint: Mock) -> None:
    model_endpoint.return_value = httpx2.Response(500, content=b"gateway\xff\xfeerror")
    with pytest.raises(InvokeError, match="status code 500: gateway\ufffd\ufffderror"):
        await complete()


async def test_model_error_reads_at_most_64_kib(model_endpoint: Mock) -> None:
    class ErrorBody(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for _ in range(8):
                yield b"E" * 8192
            pytest.fail("Read past the diagnostic prefix")

    model_endpoint.return_value = httpx2.Response(502, stream=ErrorBody())
    with pytest.raises(InvokeError, match="status code 502") as error:
        await complete()
    assert str(error.value).endswith("E" * 65536)


@pytest.mark.parametrize("oversized", [False, True])
async def test_stream_closes_the_iterator_before_the_response_in_the_request_task(
    model_endpoint: Mock, monkeypatch: pytest.MonkeyPatch, oversized: bool
) -> None:
    closed = []

    class Body(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            try:
                yield b"data: [DONE]\n\n"
                pytest.fail("Read past the end of the stream")
            finally:
                closed.append(("iterator", asyncio.current_task()))

        async def aclose(self) -> None:
            closed.append(("response", asyncio.current_task()))

    model_endpoint.return_value = httpx2.Response(200, stream=Body())
    if oversized:
        monkeypatch.setenv("MAX_MODEL_RESPONSE_BYTES", "1")
        with pytest.raises(InvokeError, match="byte limit"):
            await complete(stream=True)
    else:
        await complete(stream=True)
    task = asyncio.current_task()
    assert closed == [("iterator", task), ("response", task)]


INVALID_CHARSETS = [
    "punycode",
    "unicode_escape",
    "raw-unicode-escape",
    "zlib",
    "idna",
    "undefined",
    "unknown-xyz",
    "utf-8\x00",
]


@pytest.mark.parametrize("charset", [*INVALID_CHARSETS, "utf-16", "utf-7"])
@pytest.mark.parametrize("stream", [False, True])
async def test_model_text_uses_supported_charsets_and_falls_back_to_utf8(
    model_endpoint: Mock, charset: str, stream: bool
) -> None:
    content = r"文本-\u00e9" + "z" * 4096
    body = json.dumps(
        {
            "choices": [{"delta" if stream else "message": {"content": content}}],
            "usage": USAGE,
        },
        ensure_ascii=False,
    )
    if stream:
        body += "\n\n[DONE]"
    raw = body.encode("utf-8" if charset in INVALID_CHARSETS else charset)
    model_endpoint.return_value = httpx2.Response(
        200,
        stream=Fragments(raw),
        headers={"content-type": f"text/plain; charset={charset}"},
    )
    deltas = await complete(stream=stream)
    assert deltas[0].message.content == content


@pytest.mark.parametrize("charset", INVALID_CHARSETS)
def test_invalid_json_charset_preserves_raw_bytes(charset: str) -> None:
    response = httpx2.Response(
        200, headers={"content-type": f"text/plain; charset={charset}"}
    )
    raw = b"\xff" + b"z" * 64
    assert decode_requests_content(response, raw) == raw


def test_json_charset_decodes_utf16() -> None:
    response = httpx2.Response(
        200, headers={"content-type": "text/plain; charset=utf-16"}
    )
    assert (
        decode_requests_content(response, "hi\n\nbye".encode("utf-16")) == "hi\n\nbye"
    )


async def test_stream_decodes_many_records_in_one_chunk(model_endpoint: Mock) -> None:
    record = b'{"choices":[{"delta":{"content":"x"}}]}\n\n'
    model_endpoint.return_value = httpx2.Response(
        200, content=record * 10_000 + b"[DONE]"
    )
    deltas = await complete(stream=True)
    assert "".join(delta.message.get_text_content() for delta in deltas) == "x" * 10_000


async def test_single_byte_fragments_preserve_the_final_record_without_a_delimiter(
    model_endpoint: Mock,
) -> None:
    body = (
        b'\xef\xbb\xbf{"choices":[{"delta":{"content":"'
        + b"a" * 20_000
        + b'\xff\xfe"},"finish_reason":"stop"}]}'
    )
    model_endpoint.return_value = httpx2.Response(200, stream=Fragments(body))
    deltas = await complete(stream=True)
    assert deltas[0].message.content == "a" * 20_000 + "\ufffd\ufffd"


async def test_one_character_delimiter_across_fragments(model_endpoint: Mock) -> None:
    body = (
        b'{"choices":[{"delta":{"content":"a"}}]}\n'
        b'{"choices":[{"delta":{"content":"b"}}]}\n[DONE]'
    )
    model_endpoint.return_value = httpx2.Response(200, stream=Fragments(body))
    deltas = await complete(
        credentials={**CHAT, "stream_mode_delimiter": "\n"}, stream=True
    )
    assert [delta.message.content for delta in deltas] == ["a", "b", ""]


async def test_delimiter_that_decodes_to_empty_is_rejected(
    model_endpoint: Mock,
) -> None:
    model_endpoint.return_value = httpx2.Response(200, text="[DONE]")
    with pytest.raises(InvokeError, match="Stream delimiter must not be empty"):
        await complete(
            credentials={**CHAT, "stream_mode_delimiter": "\\\n"}, stream=True
        )


async def test_structured_output_trailer_with_daemon_zero_value_message() -> None:
    # The daemon writes the final schema result with just a delta index.
    client = invocation([
        {"message": {"content": "text"}},
        {
            "message": {
                "role": "",
                "content": None,
                "tool_calls": None,
                "name": "",
                "tool_call_id": "",
            },
            "structured_output": {"n": 1},
        },
    ])
    request = LLMInvocation(
        config=MODEL,
        prompt_messages=[],
        structured_output_schema={},
        tool_choice=ToolChoice(mode="none"),
    )
    assert request.to_payload(stream=True)["tool_choice"] == {"mode": "none"}
    result = await client.complete(request)
    assert isinstance(result, LLMResultWithStructuredOutput)
    assert result.message.content == "text"
    assert result.structured_output == {"n": 1}
    async with client.stream(request) as chunks:
        first, last = [chunk async for chunk in chunks]
    assert first.delta.message.content == "text"
    assert isinstance(last, LLMResultChunkWithStructuredOutput)
    assert last.structured_output == {"n": 1}

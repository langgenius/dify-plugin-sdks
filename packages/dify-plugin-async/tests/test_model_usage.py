import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
import tiktoken

from dify_plugin_async import LLMRequest, OpenAICompatibleLLM, ToolPromptMessage
from dify_plugin_async.usage import count_text_tokens, prompt_tokens, response_tokens

from .vendor import CHAT, complete

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("byte_encoding")]


@pytest.mark.parametrize("stream", [False, True])
async def test_usage_hook_receives_provider_billing_details(
    model_endpoint: Mock, monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    model = OpenAICompatibleLLM()
    usage = AsyncMock(wraps=model._response_usage)
    monkeypatch.setattr(model, "_response_usage", usage)
    prompt = {"prompt_tokens": 20, "prompt_tokens_details": {"cached_tokens": 12}}
    completion = {
        "completion_tokens": 6,
        "completion_tokens_details": {"reasoning_tokens": 4},
    }
    if stream:
        records = [
            {"usage": prompt},
            {"usage": {**completion, "prompt_tokens_details": None}},
        ]
        model_endpoint.return_value = httpx2.Response(
            200, text="\n\n".join([*map(json.dumps, records), "[DONE]"])
        )
    else:
        model_endpoint.return_value = httpx2.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": prompt | completion,
            },
        )
    (delta,) = await complete(model=model, stream=stream)
    assert usage.await_args is not None
    assert usage.await_args.args[3] == prompt | completion
    assert delta.usage is not None
    assert delta.usage.total_tokens == 26


async def test_disabled_calling_counts_the_tool_name_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        tiktoken, "get_encoding", lambda _: SimpleNamespace(encode_ordinary=str.split)
    )
    tool = ToolPromptMessage(
        name="name alias", tool_call_id="call-id", content="result"
    )
    tokens = await OpenAICompatibleLLM().get_num_tokens(
        "m", {"mode": "chat", "function_calling_type": "no_call"}, [tool]
    )
    assert tokens == 9


@pytest.mark.parametrize("stream", [False, True])
async def test_function_history_matches_published_estimates_and_input_charges(
    model_endpoint: Mock, stream: bool
) -> None:
    function = {"name": "calc", "arguments": "{}"}
    call = {"id": "id", "type": "function", "function": function}
    history = [{"role": "assistant", "content": "calling", "tool_calls": [call]}]
    credentials = {
        **CHAT,
        "function_calling_type": "function_call",
        "input_price": 1,
        "unit": 1,
    }
    choice = {
        "delta" if stream else "message": {"content": "ok"},
        "finish_reason": "stop",
    }
    body = json.dumps({"choices": [choice]})
    model_endpoint.return_value = httpx2.Response(
        200, text=f"data: {body}\n\ndata: [DONE]\n\n" if stream else body
    )
    # SDK 0.11.1 counts the complete string form of a historical function call.
    assert await OpenAICompatibleLLM().get_num_tokens("m", credentials, history) == 57
    result = await complete(credentials=credentials, messages=history, stream=stream)
    usage = result[-1].usage
    assert usage is not None
    assert usage.prompt_tokens == usage.prompt_price == 57


async def test_usage_handles_malformed_content_and_circular_parameters() -> None:
    circular: dict[str, object] = {"a": float("nan"), "obj": object()}
    circular["self"] = circular
    payload = {
        "messages": [
            "not-a-dict",
            {
                "role": "assistant",
                "tool_calls": None,
                "function_call": {"name": "calc", "arguments": 123},
            },
        ],
        "tools": [
            "bad",
            {"function": {"name": "calc", "description": 42, "parameters": circular}},
        ],
    }
    content = [
        "not-a-block",
        {"type": "image", "data": "x"},
        {"type": "text", "data": 123, "text": 456},
        {"type": "text", "data": None, "text": "hello"},
    ]
    call = {"id": 1, "function": {"name": "calc", "arguments": 99}}
    prompt, completion = await response_tokens(
        payload, {}, content, ["bad-call", call], "tool_call"
    )
    assert prompt > 0
    assert (
        completion == (await response_tokens({}, {}, "hello", [call], "tool_call"))[1]
    )


async def test_function_usage_skips_malformed_calls_and_nontext_content() -> None:
    calls = [
        "bad-call",
        {"function": None},
        {"function": {"name": "fn", "arguments": "{}"}},
    ]
    prompt, completion = await response_tokens(
        {"messages": "not-a-list", "tools": [{"function": None}]},
        {},
        123,
        calls,
        "function_call",
    )
    assert prompt == 3
    assert completion == len("namefnarguments{}")


@pytest.mark.parametrize("payload", [{}, {"prompt": None}, {"prompt": 12345}])
async def test_nontext_completion_prompts_count_as_empty(payload: dict) -> None:
    assert await prompt_tokens(payload, None) == 0


async def test_prompt_count_includes_tool_parameters_with_nonfinite_numbers() -> None:
    tools = [{"parameters": {"x": float("nan")}}]
    assert await prompt_tokens({"prompt": "hi"}, tools) > 2


def test_unpaired_surrogate_is_counted_as_a_replacement_character() -> None:
    assert count_text_tokens("ok\ud800end") == count_text_tokens("ok?end")


async def test_count_includes_tool_history_enabled_by_preparation() -> None:
    class Vendor(OpenAICompatibleLLM):
        def prepare_request(self, request: LLMRequest) -> None:
            request.credentials["mode"] = "chat"
            request.credentials["function_calling_type"] = "tool_call"

    messages = [ToolPromptMessage(tool_call_id="f", content="result " * 1000)]
    credentials = {}
    count = await Vendor().get_num_tokens("m", credentials, messages)
    expected = await OpenAICompatibleLLM().get_num_tokens(
        "m",
        {"mode": "chat", "function_calling_type": "tool_call"},
        messages,
    )
    assert count == expected
    assert not credentials

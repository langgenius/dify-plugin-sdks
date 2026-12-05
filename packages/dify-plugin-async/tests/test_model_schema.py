import asyncio
import json
from decimal import Decimal

import pytest

from dify_plugin_async import OpenAICompatibleLLM

from .test_http_calls import model_call, respond, vendor
from .wire import results, send

pytestmark = pytest.mark.anyio


async def test_llm_validates_the_request_before_calling_the_provider(
    model_process: asyncio.subprocess.Process,
) -> None:
    calls: list[dict] = []

    async def handler(
        _path: str, _headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        calls.append(json.loads(body))
        await respond(
            writer,
            b'{"choices":[{"message":{"content":"ok"}}],"usage":{"prompt_tokens":1,"completion_tokens":1}}',
            "application/json",
        )

    async with vendor(handler) as url:
        for action, missing, values in (
            ("invoke_llm", "stop", {}),
            ("invoke_llm", "model_parameters", {}),
            ("invoke_llm", "", {"json_schema": []}),
            ("get_llm_num_tokens", "tools", {}),
            (
                "start_polling",
                "",
                {"tools": [{"parameters": {}, "description": "bad"}]},
            ),
            (
                "invoke_llm",
                "",
                {"prompt_messages": [{"role": "unknown", "content": "x"}]},
            ),
            (
                "get_llm_num_tokens",
                "",
                {"prompt_messages": [{"role": "tool", "content": "x"}]},
            ),
        ):
            frame = model_call("validate", url, stream=False)
            data = frame["data"]
            data.update(values, action=action)
            if missing:
                del data[missing]
            await send(model_process, frame)
            error, end = (await results(model_process, "validate"))["validate"]
            assert end["type"] == "end"
            assert error["data"]["error_type"] == "ValidationError"
            assert (missing or next(iter(values))) in error["data"]["message"]
        assert calls == []
        frame = model_call("healthy", url, stream=False)
        frame["data"]["model_parameters"] = {
            "temperature": 2,
            "vendor_option": "custom",
        }
        await send(model_process, frame)
        chunk, end = (await results(model_process, "healthy"))["healthy"]
        assert end["type"] == "end"
        assert chunk["data"]["delta"]["message"]["content"] == "ok"
        assert [(call["temperature"], call["vendor_option"]) for call in calls] == [
            (2, "custom")
        ]


async def test_model_actions_select_the_requested_provider_and_type(
    model_process: asyncio.subprocess.Process,
) -> None:
    for action in (
        "get_ai_model_schemas",
        "validate_model_credentials",
        "get_llm_num_tokens",
        "invoke_llm",
    ):
        request = model_call(action, "http://127.0.0.1:1", stream=False)
        request["data"].update(action=action, model_type="text-embedding")
        await send(model_process, request)
        error, end = (await results(model_process, action))[action]
        assert end["type"] == "end"
        assert error["type"] == "error"
        assert error["data"]["error_type"] == "KeyError"
        assert error["data"]["message"] == (
            "<ModelType.TEXT_EMBEDDING: 'text-embedding'>"
        )

        request["data"].update(provider="missing", model_type="llm")
        await send(model_process, request)
        error, end = (await results(model_process, action))[action]
        assert end["type"] == "end"
        assert error["data"]["error_type"] == "ValueError"
        assert error["data"]["message"] == (
            "Provider `missing` not found"
            if action == "validate_model_credentials"
            else "Model `ModelType.LLM` not found for provider `missing`"
        )


@pytest.mark.parametrize(
    ("name", "currency", "total"),
    [
        ("priced-chat", "CNY", "0.023"),
        ("chat", "USD", "0"),
        ("custom-chat", "EUR", "0.34"),
    ],
)
async def test_model_schema_is_the_source_for_streaming_and_buffered_usage(
    model_process: asyncio.subprocess.Process, name: str, currency: str, total: str
) -> None:
    async def handler(
        path: str, _headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        request = json.loads(body)
        stream = request["stream"]
        if name == "custom-chat":
            assert path == "/completions"
            choice = {"text": "answer"}
        else:
            assert path == "/chat/completions"
            choice = {"delta" if stream else "message": {"content": "answer"}}
        answer = {
            "choices": [{**choice, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 5},
        }
        encoded = json.dumps(answer).encode()
        if stream:
            await respond(
                writer,
                b"data: " + encoded + b"\n\ndata: [DONE]\n\n",
                "text/event-stream",
            )
        else:
            await respond(writer, encoded, "application/json")

    async with vendor(handler) as url:
        request = model_call("pricing", url, stream=False)
        request["data"].update(model=name, action="get_ai_model_schemas")
        request["data"]["credentials"].update(
            mode="completion" if name == "custom-chat" else "chat",
            context_size="8192",
            max_tokens_to_sample="2048",
            function_calling_type="tool_call",
            stream_function_calling="not_supported",
            vision_support="support",
            temperature="0.25",
            input_price="2",
            output_price="4",
            unit="0.01",
            currency="EUR",
        )
        await send(model_process, request)
        (schema_event, end) = (await results(model_process, "pricing"))["pricing"]
        assert end["type"] == "end"
        schema = schema_event["data"]["model_schema"]
        assert schema["model"] == name
        if name == "custom-chat":
            assert schema["fetch_from"] == "customizable-model"
            assert schema["model_properties"] == {
                "mode": "completion",
                "context_size": 8192,
            }
            assert set(schema["features"]) == {"multi-tool-call", "vision"}
            rules = {rule["name"]: rule for rule in schema["parameter_rules"]}
            assert set(rules) == {
                "temperature",
                "top_p",
                "frequency_penalty",
                "presence_penalty",
                "max_tokens",
            }
            assert rules["max_tokens"]["max"] == 2048
            assert rules["temperature"]["default"] == pytest.approx(0.25)
        else:
            assert schema["model_properties"]["mode"] == "chat"
        if name == "chat":
            assert schema.get("pricing") is None
        else:
            assert schema["pricing"]["currency"] == currency
        if name == "priced-chat":
            (rule,) = schema["parameter_rules"]
            assert rule["label"] == {
                "en_US": "Max Tokens",
                "zh_Hans": "最大标记",
                "ja_JP": "Max Tokens",
                "pt_BR": "Max Tokens",
            }
            assert rule["max"] == 8192
            assert rule["type"] == "int"
        request["data"]["action"] = "invoke_llm"
        for stream in (False, True):
            request["data"]["stream"] = stream
            await send(model_process, request)
            events = (await results(model_process, "pricing"))["pricing"]
            chunks = [event["data"] for event in events[:-1]]
            for chunk in chunks:
                assert set(chunk) == {
                    "model",
                    "delta",
                    "prompt_messages",
                    "system_fingerprint",
                }
                assert chunk["prompt_messages"] == []
                assert chunk["system_fingerprint"] is None
                assert set(chunk["delta"]) == {
                    "index",
                    "message",
                    "usage",
                    "finish_reason",
                }
                assert chunk["delta"]["message"]["name"] is None
                assert chunk["delta"]["message"]["opaque_body"] is None
            assert [chunk["delta"]["index"] for chunk in chunks] == (
                [1, 2] if stream else [0]
            )
            if stream:
                assert chunks[0]["delta"]["usage"] is None
                assert chunks[0]["delta"]["finish_reason"] is None
            final = events[-2]["data"]["delta"]
            assert final["finish_reason"] == ("stop" if stream else None)
            assert final["usage"]["total_tokens"] == 12
            assert final["usage"]["currency"] == currency
            assert Decimal(final["usage"]["total_price"]) == Decimal(total)


async def test_optional_output_price_and_independent_declaration_copies() -> None:
    declaration = {
        "model": "example",
        "model_type": "llm",
        "model_properties": {},
        "pricing": {"input": "0.15", "unit": "0.000001", "currency": "USD"},
    }
    model = OpenAICompatibleLLM.from_declarations({"example": declaration})
    schema = await model.get_model_schema("example", {})
    assert schema is not None
    assert schema.pricing is not None
    schema.pricing.input = Decimal(0)
    with model.invoke_errors():
        usage = await model._calc_response_usage("example", {}, 17, 19)
    assert usage.prompt_price == Decimal("0.0000026")
    assert usage.completion_unit_price == 0
    assert usage.completion_price_unit == 0
    assert usage.total_price == usage.prompt_price

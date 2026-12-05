import asyncio
import json
from contextlib import aclosing
from decimal import Decimal
from time import perf_counter

import pytest

from dify_plugin_async import (
    I18nObject,
    ModelFeature,
    OpenAICompatibleEmbedding,
    OpenAICompatibleLLM,
    OpenAICompatibleTTS,
    Usage,
)
from dify_plugin_async.model_schema import (
    LLMMode,
    ModelSchema,
    ParameterType,
    PriceInfo,
    PriceType,
)

from .test_http_calls import respond, vendor

pytestmark = pytest.mark.anyio


class Catalog(OpenAICompatibleLLM):
    def predefined_models(self) -> list[ModelSchema]:
        models = super().predefined_models()
        # A provider may change advertised pricing at runtime.
        assert models[0].pricing is not None
        models[0].pricing.input = Decimal("0.15")
        return models


async def test_schema_and_billing_use_the_provider_catalog() -> None:
    schema = {
        "model": "local",
        "model_type": "llm",
        "model_properties": {"mode": "completion"},
        "parameter_rules": [{"name": "temperature", "use_template": "temperature"}],
        "pricing": {"input": "0.25", "unit": "0.000001", "currency": "EUR"},
    }
    model = Catalog.from_declarations({"local": schema})
    assert await model.get_model_mode("local") is LLMMode.COMPLETION
    (rule,) = await model.get_parameter_rules("local", {})
    assert rule.name == "temperature"
    assert rule.type is ParameterType.FLOAT
    with model.invoke_errors():
        usage = await model._calc_response_usage("local", {}, 17, 19)
    assert usage.prompt_unit_price == Decimal("0.15")
    assert usage.total_price == usage.prompt_price == Decimal("0.0000026")
    assert usage.currency == "EUR"
    assert usage.total_tokens == 36
    assert usage.completion_price_unit == 0
    assert model.started_at == 0
    output = await model.get_price("local", {}, PriceType.OUTPUT, 19)
    assert output.currency == "USD"
    assert schema["pricing"]["input"] == "0.25"
    assert await model.get_model_mode("missing") is LLMMode.CHAT


async def test_custom_schema_drives_embedding_and_speech_helpers() -> None:
    embedding = OpenAICompatibleEmbedding()
    assert await embedding._get_context_size("custom", {"context_size": "256"}) == 256
    assert await embedding._get_context_size("custom", {}) == 1000
    assert await embedding._get_max_chunks("custom", {}) == 1
    tts = OpenAICompatibleTTS()
    credentials = {"word_limit": "3", "voices": "one,two", "audio_type": "ogg"}
    assert await tts._get_model_default_voice("custom", credentials) == "one"
    assert await tts._get_model_workers_limit("custom", credentials) is None
    assert await tts.get_tts_model_mime_type("custom", credentials) == "audio/ogg"
    limit = await tts._get_model_word_limit("custom", credentials)
    assert limit is not None
    assert tts._split_text_into_sentences("ab。cdef", limit) == ["ab。", "cde", "f"]


class CustomBounds(OpenAICompatibleLLM):
    async def get_customizable_model_schema(
        self, model: str, credentials: dict
    ) -> dict:
        assert credentials
        return {
            "model": model,
            "model_type": "llm",
            "model_properties": {},
            "parameter_rules": [
                {"name": "temp", "use_template": "temperature", "max": 0}
            ],
        }


async def test_declared_model_order_and_credential_template_overrides() -> None:
    first = {
        "model": "echo",
        "model_type": "llm",
        "model_properties": {"mode": "chat"},
        "parameter_rules": [{"name": "temp", "use_template": "temperature", "max": 0}],
    }
    last = {**first, "model_properties": {"mode": "completion"}}
    model = CustomBounds.from_declarations([first, last])
    assert [schema.model_properties["mode"] for schema in model.model_schemas] == [
        "chat",
        "completion",
    ]
    assert await model.get_model_mode("echo") is LLMMode.COMPLETION
    (declared,) = await model.get_parameter_rules("echo", {})
    (custom,) = await model.get_parameter_rules("custom", {"key": "test"})
    assert declared.max == 0
    assert custom.max == 1


class CustomerModel(OpenAICompatibleLLM):
    async def get_customizable_model_schema(
        self, model: str, credentials: dict
    ) -> ModelSchema:
        entity = await super().get_customizable_model_schema(model, credentials)
        entity.label = I18nObject(en_us=credentials["display_name"])
        assert entity.features is not None
        entity.features.append(ModelFeature.STRUCTURED_OUTPUT)
        entity.parameter_rules[0].required = True
        return entity

    async def get_price(
        self, *, model: str, credentials: dict, price_type: PriceType, tokens: int
    ) -> PriceInfo:
        assert model == "customer-model"
        rate = Decimal(credentials[price_type.value])
        return PriceInfo(
            unit_price=rate, unit=Decimal(1), total_amount=tokens * rate, currency="EUR"
        )

    async def _calc_response_usage(
        self, model: str, credentials: dict, prompt_tokens: int, completion_tokens: int
    ) -> Usage:
        usage = await super()._calc_response_usage(
            model, credentials, prompt_tokens, completion_tokens
        )
        usage.total_price -= Decimal(credentials["rebate"])
        return usage


@pytest.mark.parametrize("stream", [False, True])
async def test_provider_can_customize_openai_schema_and_bill_each_response(
    stream: bool,
) -> None:
    async def serve(
        _path: str, _headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        streamed = json.loads(body)["stream"]
        choice = {
            "delta" if streamed else "message": {"content": "OK"},
            "finish_reason": "stop",
        }
        record = json.dumps({
            "choices": [choice],
            "usage": {"prompt_tokens": 2, "completion_tokens": 3},
        }).encode()
        if streamed:
            await respond(
                writer,
                b"data: " + record + b"\n\ndata: [DONE]\n\n",
                "text/event-stream",
            )
        else:
            await respond(writer, record, "application/json")

    model = CustomerModel()
    async with vendor(serve) as endpoint:
        credentials = {
            "mode": "chat",
            "endpoint_url": endpoint,
            "display_name": "Customer model",
            "input": "2",
            "output": "3",
            "rebate": "1",
        }
        schema = await model.get_model_schema("customer-model", credentials)
        assert schema is not None
        assert schema.label.en_us == "Customer model"
        assert ModelFeature.STRUCTURED_OUTPUT in (schema.features or [])
        assert schema.parameter_rules[0].required
        started = perf_counter()
        async with aclosing(
            model.invoke(
                model="customer-model",
                credentials=credentials,
                prompt_messages=[{"role": "user", "content": "Hello"}],
                model_parameters={},
                tools=None,
                stop=None,
                stream=stream,
                user_id="user",
            )
        ) as response:
            chunks = [chunk async for chunk in response]
        elapsed = perf_counter() - started
        usage = chunks[-1].delta.usage
        assert usage is not None
        assert (usage.prompt_price, usage.completion_price, usage.total_price) == (
            4,
            9,
            12,
        )
        assert usage.currency == "EUR"
        assert 0 < usage.latency <= elapsed

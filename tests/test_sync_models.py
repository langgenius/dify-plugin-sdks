import asyncio
from collections.abc import Iterator
from contextlib import aclosing
from decimal import Decimal
from threading import current_thread, main_thread
from unittest.mock import AsyncMock

import pytest

from dify_plugin_sdk import (
    AssistantMessage,
    CheckPollingRequest,
    InvokeAuthorizationError,
    InvokeError,
    LLMPollingResult,
    LLMPollingStatus,
    LLMRequest,
    LLMResult,
    LLMResultChunk,
    ModelSchema,
    ModelType,
    ModerationRequest,
    OpenAICompatibleLLM,
    PriceInfo,
    PriceType,
    StartPollingRequest,
    TTSRequest,
    sync,
)
from dify_plugin_sdk.model_actions import Models

from .plugin.contract.models.provider import ContractModelProvider
from .plugin.sync_contract.models.implementations import ContractModeration
from .test_model_hooks import LLM, dispatch

pytestmark = pytest.mark.anyio


class Provider(sync.ModelProvider):
    def validate_provider_credentials(self, credentials: dict) -> None:
        model = self.get_model_instance("llm")
        model.validate_credentials(self.models(ModelType.LLM)[0].model, credentials)


class Chat(sync.LargeLanguageModel):
    def validate_credentials(self, model: str, credentials: dict) -> None:
        assert current_thread() is not main_thread()
        credentials["valid"] = model

    def prepare_request(self, request: LLMRequest) -> None:
        assert current_thread() is not main_thread()
        request.model_parameters["start"] = self.started_at

    def _invoke(self, request: LLMRequest) -> LLMResult | Iterator[LLMResultChunk]:
        worker = current_thread()
        assert worker is not main_thread()
        assert self.started_at == request.model_parameters["start"] > 0
        result = LLMResult(
            model=request.model,
            message=AssistantMessage(content=request.prompt_messages[0].content),
            usage=self._calc_response_usage(request.model, request.credentials, 1, 3),
        )
        if not request.stream:
            return result

        def stream() -> Iterator[LLMResultChunk]:
            yield result.to_llm_result_chunk()
            assert current_thread() is worker
            assert self.started_at == request.model_parameters["start"]

        return stream()

    def get_customizable_model_schema(self, model: str, credentials: dict) -> dict:
        del credentials
        return {
            "model": model,
            "model_type": "llm",
            "model_properties": {},
            "features": ["polling"],
        }

    def _start_polling(self, request: StartPollingRequest) -> LLMPollingResult:
        return LLMPollingResult(
            status=LLMPollingStatus.RUNNING,
            plugin_state={"prompt": request.prompt_messages[0].get_text_content()},
        )

    def _check_polling(self, request: CheckPollingRequest) -> LLMPollingResult:
        return LLMPollingResult(
            status=LLMPollingStatus.SUCCEEDED,
            result=LLMResult(
                model=request.model,
                message=AssistantMessage(content=str(request.plugin_state["prompt"])),
            ),
        )


class Moderate(ContractModeration):
    @property
    def _invoke_error_mapping(self) -> dict:
        return {InvokeAuthorizationError: (PermissionError,)}

    def _invoke(self, request: ModerationRequest) -> bool:
        raise PermissionError(request.credentials["api_key"])


_SOURCE = "tests/test_sync_models.py"


def _registry(*sources: str) -> Models:
    models = Models()
    models.load({
        "provider": "contract",
        "label": {"en_US": "Contract"},
        "supported_model_types": ["llm", "moderation"],
        "configurate_methods": ["predefined-model", "customizable-model"],
        "models": {"llm": {"predefined": ["tests/plugin/model/priced-chat.yaml"]}},
        "extra": {
            "python": {"provider_source": _SOURCE, "model_sources": list(sources)}
        },
    })
    return models


async def test_provider_can_validate_sync_and_native_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    models = _registry(_SOURCE)
    for action in ("validate_provider_credentials", "validate_model_credentials"):
        result = await dispatch(models, action, model="priced-chat", model_type="llm")
        assert result["credentials"]["valid"] == "priced-chat"

    validate = AsyncMock()
    monkeypatch.setattr(OpenAICompatibleLLM, "validate_credentials", validate)
    await dispatch(
        _registry("tests/plugin/model/models.py"), "validate_provider_credentials"
    )
    validate.assert_awaited_once_with("priced-chat", {"api_key": "valid"})


async def test_async_provider_and_schema_lookup_share_sync_catalog() -> None:
    class Catalog(Chat):
        def predefined_models(self) -> list[ModelSchema]:
            assert current_thread() is not main_thread()
            entries = super().predefined_models()
            entries[0].deprecated = True
            return entries

    provider_schema = _registry(_SOURCE).providers["contract"].provider_schema
    model = Catalog._as_async().from_declarations(provider_schema.models)
    provider = ContractModelProvider(provider_schema, {ModelType.LLM: lambda: model})
    schema = await model.get_model_schema("priced-chat")
    assert schema is not None
    assert schema.deprecated
    assert await provider.models(ModelType.LLM) == [schema]


@pytest.mark.parametrize("stream", [True, False])
async def test_llm_uses_shared_timing_and_declared_pricing(stream: bool) -> None:
    result = await dispatch(
        _registry(_SOURCE),
        "invoke_llm",
        model="priced-chat",
        **{**LLM, "stream": stream},
    )
    assert result["delta"]["message"]["content"] == "hi"
    assert Decimal(result["delta"]["usage"]["total_price"]) == Decimal("0.009")


async def test_model_workers_can_all_wait_for_custom_pricing() -> None:
    class Priced(Chat):
        def get_price(
            self, model: str, credentials: dict, price_type: PriceType, tokens: int
        ) -> PriceInfo:
            return super().get_price(model, credentials, price_type, tokens)

    async def invoke() -> None:
        response = Priced._as_async()().invoke(
            model="m",
            credentials={},
            prompt_messages=[{"role": "user", "content": "hi"}],
            model_parameters={},
        )
        (chunk,) = [item async for item in response]
        assert chunk.delta.usage is not None
        assert chunk.delta.usage.total_tokens == 4

    async with asyncio.timeout(5):
        await asyncio.gather(*(invoke() for _ in range(8)))


async def test_polling_requires_declared_feature_and_both_hooks() -> None:
    models = _registry(_SOURCE)
    fields = {**LLM, "stream": False}
    submitted = await dispatch(models, "start_polling", **fields)
    done = await dispatch(
        models,
        "check_polling",
        model_type="llm",
        plugin_state=submitted["plugin_state"],
    )
    assert done["result"]["message"]["content"] == "hi"
    with pytest.raises(ValueError, match="does not support polling"):
        await dispatch(models, "start_polling", model="priced-chat", **fields)

    class Partial(sync.LargeLanguageModel):
        _start_polling = Chat._start_polling

    assert not Partial._as_async().has_polling_hooks()


async def test_stream_is_created_consumed_and_closed_in_one_worker() -> None:
    closed = []

    class Speech(sync.TTSModel):
        def _invoke(self, request: TTSRequest) -> Iterator[bytes]:
            worker, start = current_thread(), self.started_at

            def chunks() -> Iterator[bytes]:
                try:
                    yield request.content_text.encode()
                    pytest.fail("read past the first requested chunk")
                finally:
                    assert current_thread() is worker
                    assert self.started_at == start > 0
                    closed.append(request.voice)

            return chunks()

    response = Speech._as_async()().invoke(
        model="m", credentials={}, content_text="hi", voice="v", tenant_id="t"
    )
    async with aclosing(response):
        assert await anext(response) == b"hi"
    assert closed == ["v"]


@pytest.mark.parametrize("end", [StopIteration, ValueError])
async def test_stream_closes_custom_iterator_on_exit(end: type[Exception]) -> None:
    buffer = bytearray(b"audio")

    class Audio(Iterator[memoryview]):
        sent = False

        def __next__(self) -> memoryview:
            if self.sent:
                raise end
            self.sent = True
            return memoryview(buffer)

        def close(self) -> None:
            buffer.clear()

    class Speech(sync.TTSModel):
        def _invoke(self, request: TTSRequest) -> Iterator[memoryview]:
            del request
            return Audio()

    response = Speech._as_async()().invoke(
        model="m", credentials={}, content_text="hi", voice="v", tenant_id="t"
    )
    assert bytes(await anext(response)) == b"audio"
    with pytest.raises(StopAsyncIteration if end is StopIteration else InvokeError):
        await anext(response)
    assert not buffer


async def test_subclass_wins_over_later_base_and_maps_provider_errors() -> None:
    models = _registry(_SOURCE, "tests/plugin/sync_contract/models/implementations.py")
    with pytest.raises(InvokeAuthorizationError) as error:
        await dispatch(
            models, "invoke_moderation", model_type="moderation", text="private"
        )
    assert "valid" not in str(error.value)
    assert "[tests]" in str(error.value)

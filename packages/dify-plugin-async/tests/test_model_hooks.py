import asyncio
from collections.abc import AsyncGenerator
from io import BytesIO
from unittest.mock import AsyncMock

import pytest

from dify_plugin_async import (
    AssistantMessage,
    InvokeAuthorizationError,
    InvokeError,
    LLMResult,
    LLMResultChunk,
    ModelProviderSchema,
    ModelType,
    ModerationModel,
    MultiModalContent,
    MultiModalContentType,
    RerankModel,
    Speech2TextModel,
    TextEmbeddingModel,
    ToolChoice,
    TTSModel,
)
from dify_plugin_async.messages import ToolPromptMessage, UserPromptMessage
from dify_plugin_async.model import LLMRequest, StartPollingRequest
from dify_plugin_async.model_actions import Models
from dify_plugin_async.model_modal import TTSRequest

from .plugin.contract.models.llm import EchoLLM
from .plugin.contract.models.modal import (
    ContractEmbedding,
    ContractModeration,
    ContractRerank,
)
from .plugin.contract.models.provider import ContractModelProvider
from .sessions import action_session

pytestmark = pytest.mark.anyio


class TypedLLM(EchoLLM):
    async def _invoke(
        self, request: LLMRequest
    ) -> LLMResult | AsyncGenerator[LLMResultChunk, None]:
        if request.model == "broken":
            msg = "llm failed"
            raise RuntimeError(msg)
        assert isinstance(request, LLMRequest)
        assert request.user_id == "u"
        assert not hasattr(request, "json_schema")
        assert isinstance(request.prompt_messages[0], UserPromptMessage)
        return await super()._invoke(request)


class Speech(TTSModel):
    async def _invoke(self, request: TTSRequest) -> AsyncGenerator[bytes, None]:
        if request.model == "broken":
            msg = "speech failed"
            raise RuntimeError(msg)
        yield b"wav"

    async def get_tts_model_voices(
        self, model: str, credentials: dict, language: str | None = None
    ) -> list[dict]:
        del model, credentials
        return [{"name": "English", "value": "en"}] if language == "en" else []


@pytest.fixture
def registry() -> Models:
    models = Models()
    factories = {
        ModelType.LLM: TypedLLM,
        ModelType.TEXT_EMBEDDING: ContractEmbedding,
        ModelType.RERANK: ContractRerank,
        ModelType.TTS: Speech,
        ModelType.MODERATION: ContractModeration,
    }
    schema = ModelProviderSchema.model_validate({
        "provider": "contract",
        "label": {"en_US": "Contract"},
        "supported_model_types": list(factories),
        "configurate_methods": ["predefined-model"],
        "extra": {"python": {"provider_source": "provider.py", "model_sources": []}},
    })
    models.providers["contract"] = ContractModelProvider(schema, factories)
    return models


async def dispatch(registry: Models, action: str, **fields: object) -> dict:
    session = action_session("s")
    data = {
        "provider": "contract",
        "user_id": "u",
        "credentials": {"api_key": "valid"},
        "model": "echo",
        "action": action,
        **fields,
    }
    (frame,) = [item async for item in registry.dispatch(session, data)]
    return frame


LLM = {
    "model_type": "llm",
    "prompt_messages": [{"role": "user", "content": "hi"}],
    "model_parameters": {},
    "tools": None,
    "stop": None,
    "stream": True,
}
SPEECH = {"model_type": "tts", "content_text": "hi", "voice": "v", "tenant_id": "t"}


@pytest.mark.parametrize(
    ("family", "entry"),
    [
        (EchoLLM, "invoke"),
        (EchoLLM, "start_polling"),
        (EchoLLM, "check_polling"),
        (ContractRerank, "invoke_multimodal"),
        (TTSModel, "invoke"),
    ],
)
def test_overriding_sdk_methods_reports_the_replacement(
    family: type, entry: str
) -> None:
    def legacy(self: object, **kwargs: object) -> None:
        del self, kwargs

    with pytest.raises(TypeError, match=rf"Implement _{entry}\(self, request\)"):
        type("Legacy", (family,), {entry: legacy})


def test_mixin_is_rejected_only_when_it_shadows_an_sdk_entry_point() -> None:
    class Mixin:
        def invoke(self) -> None:
            pass

    model = type("Model", (EchoLLM, Mixin), {})
    assert model.invoke is EchoLLM.invoke
    with pytest.raises(TypeError, match="cannot override invoke"):
        type("Shadowed", (Mixin, EchoLLM), {})


async def test_llm_receives_typed_messages_and_user_id(registry: Models) -> None:
    reply = await dispatch(
        registry, "invoke_llm", json_schema={"type": "object"}, **LLM
    )
    assert reply["delta"]["message"]["content"] == "hi"


async def test_polling_hook_keeps_tool_history_and_reuses_schema(
    registry: Models, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = TypedLLM.from_declarations([
        {
            "model": "echo",
            "model_type": "llm",
            "features": ["polling"],
            "model_properties": {},
        }
    ])
    monkeypatch.setattr(
        registry.providers["contract"], "get_model_instance", lambda _kind: model
    )
    start = AsyncMock(wraps=model._start_polling)
    schema = AsyncMock(wraps=model.get_model_schema)
    monkeypatch.setattr(model, "_start_polling", start)
    monkeypatch.setattr(model, "get_model_schema", schema)
    call = {"id": "1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
    tools = [{"name": "f", "description": "tool", "parameters": {}}]
    response = await dispatch(
        registry,
        "start_polling",
        model_type="llm",
        model_parameters={},
        prompt_messages=[
            {"role": "assistant", "tool_calls": [call], "opaque_body": {"id": "a"}},
            {"role": "tool", "tool_call_id": "1", "content": "ok"},
        ],
        tools=tools,
        tool_choice={"mode": "tool", "name": "f"},
        stop=None,
        json_schema={"type": "object"},
    )
    schema.assert_awaited_once()
    assert start.await_args is not None
    (request,) = start.await_args.args
    assert isinstance(request, StartPollingRequest)
    assert request.tool_choice == ToolChoice(mode="tool", name="f")
    assert request.user_id == "u"
    assert request.stream is False
    assistant, tool = request.prompt_messages
    assert isinstance(assistant, AssistantMessage)
    assert [item.model_dump() for item in assistant.tool_calls] == [call]
    assert assistant.opaque_body == {"id": "a"}
    assert isinstance(tool, ToolPromptMessage)
    assert tool.tool_call_id == "1"
    assert request.tools is not None
    assert [item.model_dump() for item in request.tools] == tools
    assert response["plugin_state"]["json_schema"] == {"type": "object"}


async def test_speech_hook_returns_audio(registry: Models) -> None:
    reply = await dispatch(registry, "invoke_tts", **SPEECH)
    assert bytes.fromhex(reply["result"]) == b"wav"


@pytest.mark.parametrize(
    ("action", "request_fields", "error"),
    [("invoke_llm", LLM, "llm failed"), ("invoke_tts", SPEECH, "speech failed")],
)
async def test_model_hooks_map_provider_exceptions(
    registry: Models, action: str, request_fields: dict, error: str
) -> None:
    with pytest.raises(InvokeError, match=error):
        await dispatch(registry, action, model="broken", **request_fields)


async def test_provider_authorization_error_omits_credentials() -> None:
    class PrivateLLM(TypedLLM):
        @property
        def _invoke_error_mapping(self) -> dict:
            return {InvokeAuthorizationError: (PermissionError,)}

        def prepare_request(self, request: LLMRequest) -> None:
            raise PermissionError(request.credentials["api_key"])

    with pytest.raises(InvokeAuthorizationError) as error:
        await anext(
            PrivateLLM().invoke(
                model="m",
                credentials={"api_key": "secret"},
                prompt_messages=[],
                model_parameters={},
            )
        )
    assert "secret" not in str(error.value)


async def test_model_credentials_require_a_model_instance(
    registry: Models, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        registry.providers["contract"], "get_model_instance", lambda _kind: None
    )
    with pytest.raises(ValueError, match="not found for provider"):
        await dispatch(registry, "validate_model_credentials", model_type="moderation")


async def test_provider_validation_returns_the_credentials(registry: Models) -> None:
    assert await dispatch(registry, "validate_provider_credentials") == {
        "result": True,
        "credentials": {"api_key": "valid"},
    }


async def test_token_counts_follow_the_model_type(registry: Models) -> None:
    assert await dispatch(registry, "get_llm_num_tokens", **LLM) == {"num_tokens": 2}
    assert await dispatch(
        registry,
        "get_text_embedding_num_tokens",
        model_type="text-embedding",
        texts=["abc"],
    ) == {"num_tokens": [3]}


@pytest.mark.parametrize(
    ("action", "inputs"),
    [
        (
            "invoke_text_embedding",
            {"model_type": "text-embedding", "texts": ["hi"], "input_type": "document"},
        ),
        (
            "invoke_multimodal_embedding",
            {"documents": [{"content": "hi", "content_type": "text"}]},
        ),
    ],
)
async def test_embedding_dispatch_returns_the_provider_vectors(
    registry: Models, action: str, inputs: dict
) -> None:
    response = await dispatch(registry, action, **inputs)
    assert response["embeddings"] == [[2.0]]


@pytest.mark.parametrize(
    ("action", "inputs"),
    [
        ("invoke_rerank", {"model_type": "rerank", "query": "q", "docs": ["d"]}),
        (
            "invoke_multimodal_rerank",
            {
                "query": {"content": "q", "content_type": "text"},
                "docs": [{"content": "d", "content_type": "text"}],
            },
        ),
    ],
)
async def test_rerank_dispatch_returns_the_ranked_document(
    registry: Models, action: str, inputs: dict
) -> None:
    response = await dispatch(
        registry, action, score_threshold=None, top_n=None, **inputs
    )
    assert response["docs"] == [{"index": 0, "text": "d", "score": 0.9}]


async def test_voice_lookup_forwards_language(registry: Models) -> None:
    assert await dispatch(
        registry, "get_tts_model_voices", model_type="tts", language="en"
    ) == {"voices": [{"name": "English", "value": "en"}]}


def test_speech_file_names_are_stable_for_the_same_text() -> None:
    name = TTSModel._get_file_name("hello")
    assert name == TTSModel._get_file_name("hello")
    assert name != TTSModel._get_file_name("goodbye")


async def test_moderation_returns_the_provider_decision(registry: Models) -> None:
    assert await dispatch(
        registry, "invoke_moderation", model_type="moderation", text="blocked"
    ) == {"result": True}


async def test_missing_multimodal_hooks_report_unsupported_operations() -> None:
    class TextOnly(TextEmbeddingModel):
        async def get_num_tokens(
            self, model: str, credentials: dict, texts: list[str]
        ) -> list[int]:
            del model, credentials
            return [len(text) for text in texts]

    document = MultiModalContent(content="hi", content_type=MultiModalContentType.TEXT)
    with pytest.raises(NotImplementedError):
        await TextOnly().invoke_multimodal(
            model="m", credentials={}, documents=[document]
        )
    with pytest.raises(NotImplementedError):
        await RerankModel().invoke_multimodal(
            model="m", credentials={}, query=document, docs=[]
        )


async def test_missing_speech_and_moderation_hooks_raise_invoke_errors() -> None:
    with pytest.raises(InvokeError) as error:
        await anext(
            TTSModel().invoke(
                model="m", credentials={}, content_text="hi", voice="v", tenant_id="t"
            )
        )
    assert isinstance(error.value.__cause__, NotImplementedError)
    with pytest.raises(InvokeError):
        await Speech2TextModel().invoke(model="m", credentials={}, file=BytesIO())
    with pytest.raises(InvokeError):
        await ModerationModel().invoke(model="m", credentials={}, text="hi")


async def test_daemon_choice_is_validated_before_invocation(
    registry: Models, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def select(_model: TypedLLM, request: LLMRequest) -> LLMResult:
        await asyncio.sleep(0)
        assert request.tool_choice is not None
        assert "valid" not in str(request)
        return LLMResult(
            model=request.model,
            message=AssistantMessage(content=request.tool_choice.mode),
        )

    monkeypatch.setattr(TypedLLM, "_invoke", select)
    frame = await dispatch(registry, "invoke_llm", **LLM, tool_choice={"mode": "none"})
    assert frame["delta"]["message"]["content"] == "none"
    for choice in ({"mode": "tool", "name": "  "}, {"mode": "unsupported"}, {}):
        with pytest.raises(ValueError, match="tool_choice"):
            await dispatch(registry, "invoke_llm", **LLM, tool_choice=choice)

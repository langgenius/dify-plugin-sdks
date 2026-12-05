from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import aclosing, nullcontext
from functools import partial
from inspect import isawaitable
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BeforeValidator, Field, JsonValue

from .audio import speech_file
from .declarations import ProviderCall, declaration, implementation, implementations
from .messages import PromptMessage, parse_prompt_message
from .model import (
    AIModel,
    LargeLanguageModel,
    LLMPollingResult,
    ModelProvider,
    implements_hook,
)
from .model_modal import (
    EmbeddingInputType,
    ModerationModel,
    MultiModalContent,
    RerankModel,
    Speech2TextModel,
    TextEmbeddingModel,
    TTSModel,
)
from .model_schema import ModelProviderSchema, ModelSchema, ModelType
from .session import Session
from .tool_schema import PromptMessageTool

_MODEL_FAMILIES = (
    LargeLanguageModel,
    TextEmbeddingModel,
    RerankModel,
    TTSModel,
    Speech2TextModel,
    ModerationModel,
)


class ModelSelection(ProviderCall):
    model_type: ModelType
    model: str

    def require[M: AIModel](
        self,
        instance: AIModel | None,
        model_class: type[M],
        mismatch: type[Exception] = ValueError,
    ) -> M:
        if not isinstance(instance, model_class):
            msg = f"Model `{self.model_type}` not found for provider `{self.provider}`"
            raise mismatch(msg)
        return instance

    def arguments(self) -> dict:
        # Keep validated model objects and enums intact when calling plugin hooks.
        return {
            name: getattr(self, name)
            for name in type(self).model_fields
            if name not in {"provider", "model_type"}
        }


class LLMTokenRequest(ModelSelection):
    prompt_messages: list[
        Annotated[PromptMessage, BeforeValidator(parse_prompt_message)]
    ]
    tools: list[PromptMessageTool] | None

    def arguments(self, *, public_override: bool = False) -> dict:
        arguments = super().arguments()
        if not public_override:
            return arguments
        arguments["prompt_messages"] = [
            message.model_dump(mode="json") for message in self.prompt_messages
        ]
        if self.tools is not None:
            arguments["tools"] = [tool.model_dump(mode="json") for tool in self.tools]
        return arguments


class LLMCall(LLMTokenRequest):
    model_parameters: dict
    stop: list[str] | None
    stream: bool = True
    # Dify also sends this for ordinary LLM calls. Only start_polling forwards it.
    json_schema: dict[str, JsonValue] | None = Field(None, exclude=True)

    def arguments(self, *, public_override: bool = False) -> dict:
        arguments = super().arguments(public_override=public_override)
        del arguments["json_schema"]
        return arguments


class StartPollingRequest(LLMTokenRequest):
    model_parameters: dict
    stop: list[str] | None
    stream: Literal[False] = False
    json_schema: dict[str, JsonValue] | None = None


class CheckPollingRequest(ModelSelection):
    plugin_state: dict[str, JsonValue] = Field(min_length=1)


class EmbeddingTokenRequest(ModelSelection):
    texts: list[str]


class TextEmbeddingRequest(EmbeddingTokenRequest):
    input_type: EmbeddingInputType


class MultimodalEmbeddingRequest(ModelSelection):
    model_type: ModelType = ModelType.TEXT_EMBEDDING
    documents: list[MultiModalContent]
    input_type: EmbeddingInputType = EmbeddingInputType.DOCUMENT


class RerankRequest(ModelSelection):
    query: str
    docs: list[str]
    score_threshold: float | None
    top_n: int | None


class MultimodalRerankRequest(ModelSelection):
    model_type: ModelType = ModelType.RERANK
    query: MultiModalContent
    docs: Sequence[MultiModalContent]
    score_threshold: float | None
    top_n: int | None


class TTSRequest(ModelSelection):
    content_text: str
    voice: str
    tenant_id: str


class TTSVoicesRequest(ModelSelection):
    language: str | None


class SpeechRequest(ModelSelection):
    file: str


class ModerationRequest(ModelSelection):
    text: str


class Models:
    def __init__(self) -> None:
        self.providers: dict[str, ModelProvider] = {}

    def load(self, entry: dict) -> str:
        name = entry["provider"]
        schemas: dict[ModelType, list[ModelSchema]] = {}
        catalog: list[ModelSchema] = []
        catalogs = entry.get("models", {})
        if not isinstance(catalogs, dict):
            msg = "models should be a glob path list"
            raise TypeError(msg)
        positions = dict(entry.get("position") or {})
        for kind in (
            "llm",
            "text_embedding",
            "rerank",
            "tts",
            "speech2text",
            "moderation",
        ):
            spec = catalogs.get(kind, {})
            for pattern in spec.get("predefined", []):
                for path in Path.cwd().glob(pattern):
                    if path.name.endswith("_position.yaml"):
                        positions[kind] = yaml.safe_load(
                            path.read_text(encoding="utf-8")
                        )
                        continue
                    schema = ModelSchema.model_validate(declaration(str(path)))
                    schemas.setdefault(ModelType(schema.model_type), []).append(schema)
                    catalog.append(schema)
        provider_data = {**entry, "models": catalog}
        if positions:
            provider_data["position"] = positions
        provider_schema = ModelProviderSchema.model_validate(provider_data)
        sources = provider_schema.extra.python
        provider = implementation([sources.provider_source], ModelProvider)
        factories: dict[ModelType, Callable[[], AIModel]] = {}
        for source in sources.model_sources:
            for cls in implementations(source, AIModel, include_imported=True):
                family = next(
                    (base for base in _MODEL_FAMILIES if issubclass(cls, base)), None
                )
                if family is None or not implements_hook(cls, family, "invoke"):
                    continue
                model_type = cls.model_type
                ordered = schemas.get(model_type, [])
                by_name = {item.model: item for item in ordered}
                factories[model_type] = partial(
                    cls.from_declarations, by_name, ordered=ordered
                )
        self.providers[name] = provider(provider_schema, factories)
        return name

    def _provider(self, name: str) -> ModelProvider:
        provider = self.providers.get(name)
        if provider is None:
            msg = f"Provider `{name}` not found"
            raise ValueError(msg)
        return provider

    def _instance(self, request: ModelSelection) -> AIModel | None:
        provider = self.providers.get(request.provider)
        return (
            provider.get_model_instance(request.model_type)
            if provider is not None
            else None
        )

    def _select[R: ModelSelection, M: AIModel](
        self,
        data: dict,
        request_type: type[R],
        model_class: type[M],
        mismatch: type[Exception] = ValueError,
    ) -> tuple[R, M]:
        request = request_type.model_validate(data)
        return request, request.require(self._instance(request), model_class, mismatch)

    async def dispatch(
        self, session: Session, data: dict
    ) -> AsyncGenerator[dict, None]:
        del session
        match data.get("action"):
            case "validate_provider_credentials":
                request = ProviderCall.model_validate(data)
                await self._provider(request.provider).validate_provider_credentials(
                    request.credentials
                )
                yield {"result": True, "credentials": request.credentials}
            case "validate_model_credentials":
                request = ModelSelection.model_validate(data)
                model = self._provider(request.provider).get_model_instance(
                    request.model_type
                )
                await model.validate_credentials(request.model, request.credentials)
                yield {"result": True, "credentials": request.credentials}
            case "get_ai_model_schemas":
                request, model = self._select(data, ModelSelection, AIModel)
                schema = await model.get_model_schema(
                    request.model, request.credentials
                )
                yield {
                    "model_schema": schema.model_dump(mode="json")
                    if schema is not None
                    else None
                }
            case "get_llm_num_tokens":
                request, model = self._select(data, LLMTokenRequest, LargeLanguageModel)
                yield {
                    "num_tokens": await model.get_num_tokens(
                        request.model,
                        request.credentials,
                        request.prompt_messages,
                        request.tools,
                    )
                }
            case "invoke_llm":
                request, model = self._select(data, LLMCall, LargeLanguageModel)
                arguments = request.arguments(
                    public_override=type(model).invoke is not LargeLanguageModel.invoke
                )
                with model.invoke_errors():
                    async with aclosing(model.invoke(**arguments)) as chunks:
                        async for chunk in chunks:
                            yield chunk.model_dump(mode="json")
            case "start_polling" | "check_polling":
                if data["action"] == "start_polling":
                    request, model = self._select(
                        data, StartPollingRequest, LargeLanguageModel, TypeError
                    )
                    hook = model.start_polling
                    public_override = (
                        type(model).start_polling
                        is not LargeLanguageModel.start_polling
                    )
                    arguments = request.arguments(public_override=public_override)
                else:
                    request, model = self._select(
                        data, CheckPollingRequest, LargeLanguageModel, TypeError
                    )
                    hook = model.check_polling
                    public_override = (
                        type(model).check_polling
                        is not LargeLanguageModel.check_polling
                    )
                    arguments = request.arguments()
                try:
                    if public_override:
                        await model.require_polling(request.model, request.credentials)
                    with model.invoke_errors() if public_override else nullcontext():
                        result = await hook(**arguments)
                except NotImplementedError as exc:
                    msg = (
                        f"Model `{request.model}` for provider `{request.provider}` "
                        "does not support polling"
                    )
                    raise ValueError(msg) from exc
                yield LLMPollingResult.model_validate(result).model_dump(mode="json")
            case "invoke_text_embedding":
                request, model = self._select(
                    data, TextEmbeddingRequest, TextEmbeddingModel
                )
                with model.invoke_errors():
                    result = await model.invoke(**request.arguments())
                yield result.model_dump(mode="json")
            case "invoke_multimodal_embedding":
                request, model = self._select(
                    data, MultimodalEmbeddingRequest, TextEmbeddingModel
                )
                with model.invoke_errors(multimodal=True):
                    result = await model.invoke_multimodal(**request.arguments())
                yield result.model_dump(mode="json")
            case "get_text_embedding_num_tokens":
                request, model = self._select(
                    data, EmbeddingTokenRequest, TextEmbeddingModel
                )
                yield {
                    "num_tokens": await model.get_num_tokens(
                        request.model, request.credentials, request.texts
                    )
                }
            case "invoke_rerank":
                request, model = self._select(data, RerankRequest, RerankModel)
                with model.invoke_errors():
                    result = await model.invoke(**request.arguments())
                yield result.model_dump(mode="json")
            case "invoke_multimodal_rerank":
                request, model = self._select(
                    data, MultimodalRerankRequest, RerankModel
                )
                with model.invoke_errors(multimodal=True):
                    result = await model.invoke_multimodal(**request.arguments())
                yield result.model_dump(mode="json")
            case "invoke_tts":
                request, model = self._select(data, TTSRequest, TTSModel, TypeError)
                mime = await model.get_tts_model_mime_type(
                    request.model, request.credentials
                )
                metadata = {"mime_type": mime} if mime is not None else {}
                with model.invoke_errors():
                    audio = model.invoke(**request.arguments())
                    if isawaitable(audio):
                        yield {"result": (await audio).hex(), **metadata}
                    else:
                        async with aclosing(audio) as chunks:
                            async for chunk in chunks:
                                yield {"result": chunk.hex(), **metadata}
            case "get_tts_model_voices":
                request, model = self._select(data, TTSVoicesRequest, TTSModel)
                yield {
                    "voices": await model.get_tts_model_voices(
                        request.model, request.credentials, request.language
                    )
                }
            case "invoke_speech2text":
                request = SpeechRequest.model_validate(data)
                del data
                instance = self._instance(request)
                async with speech_file(request.file) as file:
                    model = request.require(instance, Speech2TextModel)
                    with model.invoke_errors():
                        transcription = model.invoke(
                            model=request.model,
                            credentials=request.credentials,
                            file=file,
                            user_id=request.user_id,
                        )
                        del request
                        result = await transcription
                yield {"result": result}
            case "invoke_moderation":
                request, model = self._select(data, ModerationRequest, ModerationModel)
                with model.invoke_errors():
                    result = await model.invoke(**request.arguments())
                yield {"result": result}

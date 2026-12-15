from collections.abc import AsyncGenerator, Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import Field, JsonValue

from .audio import speech_file
from .declarations import ProviderCall, declaration, implementation, implementations
from .errors import frame_limit_error
from .frames import hex_chunks
from .messages import RolePromptMessage
from .model import (
    AIModel,
    LargeLanguageModel,
    LLMPollingResult,
    ModelProvider,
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
from .tool_schema import PromptMessageTool, ToolChoice

_MODEL_FAMILIES = (
    LargeLanguageModel,
    TextEmbeddingModel,
    RerankModel,
    TTSModel,
    Speech2TextModel,
    ModerationModel,
)


def _implements_model(cls: type[AIModel], family: type[AIModel]) -> bool:
    for hook in ("_invoke", "_invoke_multimodal"):
        default = getattr(family, hook, None)
        if default is not None and getattr(cls, hook) is not default:
            return True
    return issubclass(cls, LargeLanguageModel) and cls.has_polling_hooks()


def _subclass_of(other: type[AIModel], base: type[AIModel]) -> bool:
    # Sync subclasses and their bases are adapted independently.
    child = getattr(other, "_sync_class", other)
    parent = getattr(base, "_sync_class", base)
    return child is not parent and issubclass(child, parent)


def _provider_schema(entry: dict[str, Any]) -> ModelProviderSchema:
    catalogs = entry.get("models", {})
    if not isinstance(catalogs, dict):
        msg = "models should be a glob path list"
        raise TypeError(msg)
    root = Path.cwd().resolve()
    positions = dict(entry.get("position") or {})
    catalog: list[ModelSchema] = []
    for family in _MODEL_FAMILIES:
        kind = family.model_type.name.lower()
        spec = catalogs.get(kind) or {}
        for pattern in spec.get("predefined") or ():
            if not isinstance(pattern, str):
                msg = f"Model glob pattern must be a string: {pattern!r}"
                raise TypeError(msg)
            pattern_path = Path(pattern)
            if not pattern or pattern_path.is_absolute() or ".." in pattern_path.parts:
                msg = f"Invalid model glob pattern: {pattern!r}"
                raise ValueError(msg)
            for path in sorted(root.glob(pattern)):
                resolved = path.resolve()
                if not resolved.is_relative_to(root):
                    msg = f"Model path escapes plugin root: {path}"
                    raise ValueError(msg)
                if path.name.endswith("_position.yaml"):
                    order = yaml.safe_load(resolved.read_text(encoding="utf-8"))
                    if order is not None:
                        positions[kind] = order
                    continue
                data = declaration(str(resolved.relative_to(root)))
                catalog.append(ModelSchema.model_validate(data))
    provider = {**entry, "models": catalog}
    if positions:
        provider["position"] = positions
    return ModelProviderSchema.model_validate(provider)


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


class LLMTokenRequest(ModelSelection):
    prompt_messages: list[RolePromptMessage]
    tools: list[PromptMessageTool] | None


class _PromptCall(LLMTokenRequest):
    tool_choice: ToolChoice | None = None
    model_parameters: dict[str, Any]
    stop: list[str] | None
    # Dify also sends this for ordinary LLM calls. Only start_polling forwards it.
    json_schema: dict[str, JsonValue] | None = None


class LLMCall(_PromptCall):
    stream: bool = True


class StartPollingCall(_PromptCall):
    stream: Literal[False] = False


class CheckPollingCall(ModelSelection):
    plugin_state: dict[str, JsonValue] = Field(min_length=1)


class EmbeddingTokenRequest(ModelSelection):
    texts: list[str]


class TextEmbeddingCall(EmbeddingTokenRequest):
    input_type: EmbeddingInputType


class MultimodalEmbeddingCall(ModelSelection):
    model_type: ModelType = ModelType.TEXT_EMBEDDING
    documents: list[MultiModalContent]
    input_type: EmbeddingInputType = EmbeddingInputType.DOCUMENT


class RerankCall(ModelSelection):
    query: str
    docs: list[str]
    score_threshold: float | None
    top_n: int | None


class MultimodalRerankCall(ModelSelection):
    model_type: ModelType = ModelType.RERANK
    query: MultiModalContent
    docs: Sequence[MultiModalContent]
    score_threshold: float | None
    top_n: int | None


class TTSCall(ModelSelection):
    content_text: str
    voice: str
    tenant_id: str


class TTSVoicesRequest(ModelSelection):
    language: str | None


class SpeechCall(ModelSelection):
    file: str


class ModerationCall(ModelSelection):
    text: str


class Models:
    def __init__(self) -> None:
        self.providers: dict[str, ModelProvider] = {}

    def load(self, entry: dict[str, Any]) -> str:
        name = entry["provider"]
        provider_schema = _provider_schema(entry)
        sources = provider_schema.extra.python
        provider = implementation(sources.provider_source, ModelProvider)
        candidates_by_type: dict[ModelType, list[tuple[type[AIModel], bool]]] = {}
        for source in sources.model_sources:
            module_name = ".".join(Path(source).with_suffix("").parts)
            for cls in implementations(source, AIModel, include_imported=True):
                family = next(
                    (base for base in _MODEL_FAMILIES if issubclass(cls, base)), None
                )
                if family is None or not _implements_model(cls, family):
                    continue
                if cls.model_type not in provider_schema.supported_model_types:
                    continue
                candidates_by_type.setdefault(cls.model_type, []).append((
                    cls,
                    cls.__module__ == module_name,
                ))
        factories: dict[ModelType, Callable[[], AIModel]] = {}
        for model_type, group in candidates_by_type.items():
            # Prefer concrete subclasses over their bases, then local over imported.
            non_base = [
                (cls, local)
                for cls, local in group
                if not any(_subclass_of(other, cls) for other, _ in group)
            ]
            local_only = [cls for cls, local in non_base if local]
            chosen = local_only[-1] if local_only else non_base[-1][0]
            ordered = [
                item for item in provider_schema.models if item.model_type == model_type
            ]
            by_name = {item.model: item for item in ordered}
            factories[model_type] = partial(
                chosen.from_declarations, by_name, ordered=ordered
            )
        self.providers[name] = provider(provider_schema, factories)
        return name

    def _provider(self, name: str) -> ModelProvider:
        provider = self.providers.get(name)
        if provider is None:
            msg = f"Provider `{name}` not found"
            raise ValueError(msg)
        return provider

    def _select[R: ModelSelection, M: AIModel](
        self,
        data: dict[str, Any],
        request_type: type[R],
        model_class: type[M],
        mismatch: type[Exception] = ValueError,
    ) -> tuple[R, M]:
        request = request_type.model_validate(data)
        provider = self.providers.get(request.provider)
        instance = (
            provider.get_model_instance(request.model_type)
            if provider is not None
            else None
        )
        return request, request.require(instance, model_class, mismatch)

    async def dispatch(
        self, session: Session, data: dict[str, Any]
    ) -> AsyncGenerator[dict[str, Any], None]:
        match data.get("action"):
            case "validate_provider_credentials":
                request = ProviderCall.model_validate(data)
                await self._provider(request.provider).validate_provider_credentials(
                    request.credentials
                )
                yield {"result": True, "credentials": request.credentials}
            case "validate_model_credentials":
                request = ModelSelection.model_validate(data)
                model = request.require(
                    self._provider(request.provider).get_model_instance(
                        request.model_type
                    ),
                    AIModel,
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
                chunks = model.invoke(
                    model=request.model,
                    credentials=request.credentials,
                    prompt_messages=request.prompt_messages,
                    model_parameters=request.model_parameters,
                    tools=request.tools,
                    tool_choice=request.tool_choice,
                    stop=request.stop,
                    stream=request.stream,
                    user_id=request.user_id,
                )
                try:
                    async for chunk in chunks:
                        yield chunk.model_dump(mode="json")
                        del chunk
                finally:
                    await chunks.aclose()
            case "start_polling" | "check_polling" as action:
                request_type = (
                    StartPollingCall if action == "start_polling" else CheckPollingCall
                )
                request, model = self._select(
                    data, request_type, LargeLanguageModel, TypeError
                )
                try:
                    if isinstance(request, StartPollingCall):
                        result = await model.start_polling(
                            model=request.model,
                            credentials=request.credentials,
                            prompt_messages=request.prompt_messages,
                            model_parameters=request.model_parameters,
                            tools=request.tools,
                            tool_choice=request.tool_choice,
                            stop=request.stop,
                            stream=request.stream,
                            user_id=request.user_id,
                            json_schema=request.json_schema,
                        )
                    else:
                        result = await model.check_polling(
                            model=request.model,
                            credentials=request.credentials,
                            plugin_state=request.plugin_state,
                            user_id=request.user_id,
                        )
                except NotImplementedError as exc:
                    msg = (
                        f"Model `{request.model}` for provider `{request.provider}` "
                        "does not support polling"
                    )
                    raise ValueError(msg) from exc
                yield LLMPollingResult.model_validate(result).model_dump(mode="json")
            case "invoke_text_embedding":
                request, model = self._select(
                    data, TextEmbeddingCall, TextEmbeddingModel
                )
                result = await model.invoke(
                    model=request.model,
                    credentials=request.credentials,
                    texts=request.texts,
                    input_type=request.input_type,
                    user_id=request.user_id,
                )
                yield result.model_dump(mode="json")
            case "invoke_multimodal_embedding":
                request, model = self._select(
                    data, MultimodalEmbeddingCall, TextEmbeddingModel
                )
                result = await model.invoke_multimodal(
                    model=request.model,
                    credentials=request.credentials,
                    documents=request.documents,
                    input_type=request.input_type,
                    user_id=request.user_id,
                )
                yield result.model_dump(mode="json")
            case "invoke_rerank":
                request, model = self._select(data, RerankCall, RerankModel)
                result = await model.invoke(
                    model=request.model,
                    credentials=request.credentials,
                    query=request.query,
                    docs=request.docs,
                    score_threshold=request.score_threshold,
                    top_n=request.top_n,
                    user_id=request.user_id,
                )
                yield result.model_dump(mode="json")
            case "invoke_multimodal_rerank":
                request, model = self._select(data, MultimodalRerankCall, RerankModel)
                result = await model.invoke_multimodal(
                    model=request.model,
                    credentials=request.credentials,
                    query=request.query,
                    docs=request.docs,
                    score_threshold=request.score_threshold,
                    top_n=request.top_n,
                    user_id=request.user_id,
                )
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
            case "invoke_tts":
                request, model = self._select(data, TTSCall, TTSModel, TypeError)
                with model.invocation():
                    mime = await model.get_tts_model_mime_type(
                        request.model, request.credentials
                    )
                    metadata = {"mime_type": mime} if mime is not None else {}
                    remaining = session.frames.remaining({"result": "", **metadata})
                    max_raw = remaining // 2
                    if max_raw < 1:
                        limit = session.config.MAX_OUTPUT_FRAME_BYTES
                        raise frame_limit_error(limit - remaining + 2, limit)
                    chunks = model.invoke(
                        model=request.model,
                        credentials=request.credentials,
                        tenant_id=request.tenant_id,
                        content_text=request.content_text,
                        voice=request.voice,
                        user_id=request.user_id,
                    )
                try:
                    async for chunk in chunks:
                        parts = hex_chunks(chunk, max_raw)
                        del chunk
                        try:
                            for part in parts:
                                yield {"result": part, **metadata}
                        finally:
                            parts.close()
                finally:
                    await chunks.aclose()
            case "get_tts_model_voices":
                request, model = self._select(data, TTSVoicesRequest, TTSModel)
                yield {
                    "voices": await model.get_tts_model_voices(
                        request.model, request.credentials, request.language
                    )
                }
            case "invoke_speech2text":
                request, model = self._select(data, SpeechCall, Speech2TextModel)
                del data
                async with speech_file(request.file) as file:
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
                request, model = self._select(data, ModerationCall, ModerationModel)
                result = await model.invoke(
                    model=request.model,
                    credentials=request.credentials,
                    text=request.text,
                    user_id=request.user_id,
                )
                yield {"result": result}

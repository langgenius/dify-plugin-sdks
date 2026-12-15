"""Blocking model hooks using the same invocation wrappers as async plugins."""

# ruff: file-ignore[private-member-access]
from __future__ import annotations

from abc import abstractmethod
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Generator,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import aclosing, nullcontext
from functools import cached_property, partial, wraps
from typing import Any, ClassVar, Concatenate, Protocol, cast, overload

from .. import model as core
from .. import model_modal as modal
from ..declarations import SyncPlugin
from ..errors import InvokeError
from ..model import (
    CheckPollingRequest,
    LLMPollingResult,
    LLMRequest,
    LLMResult,
    LLMResultChunk,
    StartPollingRequest,
)
from ..model_schema import ModelProviderSchema, ModelSchema, ModelType
from ..usage import count_text_tokens
from ._bridge import call_async, run_sync, stream_sync
from .session import _iterate


class _Method[**P, T](Protocol):
    @overload
    def __get__(
        self, instance: None, owner: type[AIModel], /
    ) -> Callable[Concatenate[AIModel, P], T]: ...
    @overload
    def __get__(
        self, instance: AIModel, owner: type[AIModel] | None = None, /
    ) -> Callable[P, T]: ...


def _method[M: core.AIModel, **P, T](
    method: Callable[Concatenate[M, P], Awaitable[T]],
) -> _Method[P, T]:
    @wraps(method)
    def invoke(self: AIModel, /, *args: P.args, **kwargs: P.kwargs) -> T:
        adapter = self._adapter
        if not isinstance(adapter, _Adapter):
            # A synchronous provider may also use a native async model.
            return call_async(getattr(adapter, invoke.__name__), *args, **kwargs)
        return call_async(method, cast("M", adapter), *args, **kwargs)

    return cast("_Method[P, T]", invoke)


def _stream[M: core.AIModel, **P, T](
    method: Callable[Concatenate[M, P], AsyncGenerator[T, None]],
) -> _Method[P, Generator[T, None, None]]:
    @wraps(method)
    def invoke(
        self: AIModel, /, *args: P.args, **kwargs: P.kwargs
    ) -> Generator[T, None, None]:
        return _iterate(aclosing(method(cast("M", self._adapter), *args, **kwargs)))

    return cast("_Method[P, Generator[T, None, None]]", invoke)


class AIModel(core._ModelBase, SyncPlugin):
    @cached_property
    def _adapter(self) -> core.AIModel:
        adapter = cast("type[_Adapter]", self.as_async()).from_declarations(
            self._declarations or {}, ordered=self._ordered_declarations
        )
        adapter.sync = self
        return adapter

    get_model_schema = _method(core.AIModel.get_model_schema)
    get_customizable_model_schema_from_credentials = _method(
        core.AIModel.get_customizable_model_schema_from_credentials
    )
    get_price = _method(core.AIModel.get_price)
    _model_properties = _method(core.AIModel._model_properties)
    validate_credentials = _method(core.AIModel.validate_credentials)
    get_customizable_model_schema = _method(core.AIModel.get_customizable_model_schema)

    def _get_num_tokens_by_gpt2(self, text: str) -> int:
        return count_text_tokens(text)

    @classmethod
    def _as_async(cls) -> type[core.AIModel]:
        return _adapt(cls, AIModel, core.AIModel)


class LargeLanguageModel(AIModel):
    model_type = ModelType.LLM
    enforce_stop_tokens = staticmethod(core.LargeLanguageModel.enforce_stop_tokens)
    get_model_mode = _method(core.LargeLanguageModel.get_model_mode)
    get_parameter_rules = _method(core.LargeLanguageModel.get_parameter_rules)
    get_num_tokens = _method(core.LargeLanguageModel.get_num_tokens)
    _calc_response_usage = _method(core.LargeLanguageModel._calc_response_usage)
    supports_polling = _method(core.LargeLanguageModel.supports_polling)
    require_polling = _method(core.LargeLanguageModel.require_polling)
    start_polling = _method(core.LargeLanguageModel.start_polling)
    check_polling = _method(core.LargeLanguageModel.check_polling)
    invoke = _stream(core.LargeLanguageModel.invoke)

    def prepare_request(self, request: LLMRequest) -> None:
        """Adjust the request before the SDK resolves parameter rules and pricing."""

    def _invoke(self, request: LLMRequest) -> LLMResult | Iterator[LLMResultChunk]:
        raise NotImplementedError

    @classmethod
    def has_polling_hooks(cls) -> bool:
        return (
            cls._start_polling is not LargeLanguageModel._start_polling
            and cls._check_polling is not LargeLanguageModel._check_polling
        )

    def _start_polling(self, request: StartPollingRequest) -> LLMPollingResult:
        raise NotImplementedError

    def _check_polling(self, request: CheckPollingRequest) -> LLMPollingResult:
        raise NotImplementedError

    @classmethod
    def _as_async(cls) -> type[core.LargeLanguageModel]:
        return _adapt(cls, LargeLanguageModel, core.LargeLanguageModel)


class TextEmbeddingModel(AIModel):
    model_type = ModelType.TEXT_EMBEDDING
    _get_context_size = _method(modal.TextEmbeddingModel._get_context_size)
    _get_max_chunks = _method(modal.TextEmbeddingModel._get_max_chunks)
    get_num_tokens = _method(modal.TextEmbeddingModel.get_num_tokens)
    invoke = _method(modal.TextEmbeddingModel.invoke)
    invoke_multimodal = _method(modal.TextEmbeddingModel.invoke_multimodal)

    def _invoke(self, request: modal.EmbeddingRequest) -> modal.TextEmbeddingResult:
        raise NotImplementedError

    def _invoke_multimodal(
        self, request: modal.MultimodalEmbeddingRequest
    ) -> modal.MultiModalEmbeddingResult:
        raise NotImplementedError

    @classmethod
    def _as_async(cls) -> type[modal.TextEmbeddingModel]:
        return _adapt(cls, TextEmbeddingModel, modal.TextEmbeddingModel)


class RerankModel(AIModel):
    model_type = ModelType.RERANK
    invoke = _method(modal.RerankModel.invoke)
    invoke_multimodal = _method(modal.RerankModel.invoke_multimodal)

    def _invoke(self, request: modal.RerankRequest) -> modal.RerankResult:
        raise NotImplementedError

    def _invoke_multimodal(
        self, request: modal.MultimodalRerankRequest
    ) -> modal.MultiModalRerankResult:
        raise NotImplementedError

    @classmethod
    def _as_async(cls) -> type[modal.RerankModel]:
        return _adapt(cls, RerankModel, modal.RerankModel)


class TTSModel(AIModel):
    model_type = ModelType.TTS
    _get_model_default_voice = _method(modal.TTSModel._get_model_default_voice)
    _get_model_word_limit = _method(modal.TTSModel._get_model_word_limit)
    _get_model_audio_type = _method(modal.TTSModel._get_model_audio_type)
    _get_model_workers_limit = _method(modal.TTSModel._get_model_workers_limit)
    _split_text_into_sentences = staticmethod(modal.TTSModel._split_text_into_sentences)
    _get_file_name = staticmethod(modal.TTSModel._get_file_name)
    get_tts_model_mime_type = _method(modal.TTSModel.get_tts_model_mime_type)
    get_tts_model_voices = _method(modal.TTSModel.get_tts_model_voices)
    invoke = _stream(modal.TTSModel.invoke)

    def _invoke(
        self, request: modal.TTSRequest
    ) -> modal.AudioChunk | Iterator[modal.AudioChunk]:
        raise NotImplementedError

    @classmethod
    def _as_async(cls) -> type[modal.TTSModel]:
        return _adapt(cls, TTSModel, modal.TTSModel)


class Speech2TextModel(AIModel):
    model_type = ModelType.SPEECH2TEXT
    invoke = _method(modal.Speech2TextModel.invoke)

    def _get_demo_file_path(self) -> str:
        return cast("modal.Speech2TextModel", self._adapter)._get_demo_file_path()

    def _invoke(self, request: modal.SpeechRequest) -> str:
        raise NotImplementedError

    @classmethod
    def _as_async(cls) -> type[modal.Speech2TextModel]:
        return _adapt(cls, Speech2TextModel, modal.Speech2TextModel)


class ModerationModel(AIModel):
    model_type = ModelType.MODERATION
    invoke = _method(modal.ModerationModel.invoke)

    def _invoke(self, request: modal.ModerationRequest) -> bool:
        raise NotImplementedError

    @classmethod
    def _as_async(cls) -> type[modal.ModerationModel]:
        return _adapt(cls, ModerationModel, modal.ModerationModel)


class _Adapter(core.AIModel):
    _sync_class: ClassVar[type[AIModel]]

    @cached_property
    def sync(self) -> AIModel:
        instance = self._sync_class.from_declarations(
            self._declarations or {}, ordered=self._ordered_declarations
        )
        instance._adapter = self
        return instance

    @property
    def _invoke_error_mapping(
        self,
    ) -> Mapping[type[InvokeError], Sequence[type[Exception]]]:
        return self.sync._invoke_error_mapping


def _hook(name: str) -> Callable[..., Awaitable[object]]:
    async def call(self: _Adapter, *args: object, **kwargs: object) -> object:
        state = self._active_invocation()

        def run() -> object:
            with self.sync.invocation(state) if state is not None else nullcontext():
                return getattr(self.sync, name)(*args, **kwargs)

        return await run_sync(run)

    return call


async def _stream_hook(
    self: _Adapter, request: LLMRequest | modal.TTSRequest
) -> object:
    state = self._active_invocation()
    streaming = object()

    def chunks() -> Iterator[object]:
        with self.sync.invocation(state):
            if isinstance(request, LLMRequest):
                result = cast("LargeLanguageModel", self.sync)._invoke(request)
            else:
                result = cast("TTSModel", self.sync)._invoke(request)
            if not isinstance(result, Iterator):
                yield result
                return
            try:
                yield streaming
                for chunk in result:
                    try:
                        yield chunk
                    finally:
                        del chunk
            finally:
                if callable(close := getattr(result, "close", None)):
                    close()

    # Start and consume an iterator on one worker. A single LLMResult must
    # still take the SDK's non-streaming path (including structured output).
    items = stream_sync(chunks)
    first = await anext(items)
    if first is streaming:
        return items
    await items.aclose()
    return first


def _adapt[M: core.AIModel](
    cls: type[AIModel], base: type[AIModel], target: type[M]
) -> type[M]:
    # Registration and polling capability checks rely on unimplemented hooks
    # retaining the original async method.
    methods: dict[str, object] = {"_sync_class": cls}
    if cls.predefined_models is not AIModel.predefined_models:
        methods["_custom_catalog"] = _hook("predefined_models")
    for name in (
        "validate_credentials",
        "get_model_schema",
        "get_customizable_model_schema",
        "get_customizable_model_schema_from_credentials",
        "get_price",
        "_get_num_tokens_by_gpt2",
        "_invoke",
        "_invoke_multimodal",
        "_start_polling",
        "_check_polling",
        "supports_polling",
        "get_model_mode",
        "get_parameter_rules",
        "get_num_tokens",
        "_get_model_audio_type",
        "get_tts_model_mime_type",
        "get_tts_model_voices",
    ):
        if hasattr(base, name) and getattr(cls, name) is not getattr(base, name):
            methods[name] = _hook(name)
    if (
        issubclass(cls, LargeLanguageModel)
        and cls.prepare_request is not LargeLanguageModel.prepare_request
    ):
        methods["_prepare_invoke"] = _hook("prepare_request")
    if "_invoke" in methods and issubclass(cls, (LargeLanguageModel, TTSModel)):
        methods["_invoke"] = _stream_hook
    return cast("type[M]", type(cls.__name__, (_Adapter, target), methods))


_FAMILIES = {
    cls.model_type: cls
    for cls in (
        LargeLanguageModel,
        TextEmbeddingModel,
        RerankModel,
        TTSModel,
        Speech2TextModel,
        ModerationModel,
    )
}


def _instance(factory: Callable[[], core.AIModel]) -> AIModel:
    model = factory()
    if isinstance(model, _Adapter):
        return model.sync
    instance = _FAMILIES[model.model_type].from_declarations(model.predefined_models())
    instance._adapter = model
    return instance


class ModelProvider(core._ModelProviderBase[AIModel], SyncPlugin):
    def models(self, model_type: ModelType) -> list[ModelSchema]:
        if model_type not in self._schema.supported_model_types:
            return []
        return self.get_model_instance(model_type).predefined_models()

    @abstractmethod
    def validate_provider_credentials(self, credentials: dict[str, Any]) -> None: ...

    @classmethod
    def _as_async(cls) -> type[core.ModelProvider]:
        class Adapter(core.ModelProvider):
            def __init__(
                self,
                schema: ModelProviderSchema,
                model_factories: Mapping[ModelType, Callable[[], core.AIModel]],
            ) -> None:
                super().__init__(schema, model_factories)
                self._sync = cls(
                    schema,
                    {
                        kind: partial(_instance, factory)
                        for kind, factory in model_factories.items()
                    },
                )

            async def validate_provider_credentials(
                self, credentials: dict[str, Any]
            ) -> None:
                await run_sync(self._sync.validate_provider_credentials, credentials)

        return Adapter

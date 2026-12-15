from __future__ import annotations

import asyncio
import sys
import threading
from abc import ABC, abstractmethod
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Generator,
    Mapping,
    Sequence,
)
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from enum import StrEnum
from inspect import getattr_static, isawaitable
from time import perf_counter
from types import MethodType
from typing import Any, ClassVar, Literal, Self, final
from weakref import ReferenceType, ref

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PositiveInt,
    field_validator,
    model_validator,
)

from .code_block import CodeBlockText, code_block_prompt
from .errors import (
    InvokeAuthorizationError,
    InvokeError,
    extract_channel_closed,
    is_session_closed,
)
from .messages import (
    AssistantMessage,
    PromptMessage,
    parse_prompt_message,
)
from .model_schema import (
    LLMMode,
    ModelPropertyKey,
    ModelProviderSchema,
    ModelSchema,
    ModelType,
    ParameterRule,
    PriceInfo,
    PriceType,
)
from .tool_schema import PromptMessageTool, ToolChoice
from .usage import Usage, count_text_tokens
from .workers import run_blocking


@dataclass(slots=True, repr=False)
class _PromptRequest:
    model: str
    credentials: dict[str, Any]
    prompt_messages: list[PromptMessage]
    model_parameters: dict[str, Any]
    tools: list[PromptMessageTool] | None = None
    stop: list[str] | None = None
    tool_choice: ToolChoice | None = None


type LLMRequestPurpose = Literal["invoke", "validate", "count"]


@dataclass(slots=True, repr=False)
class LLMRequest(_PromptRequest):
    stream: bool = True
    user_id: str | None = None
    purpose: LLMRequestPurpose = "invoke"


@dataclass(slots=True, repr=False)
class StartPollingRequest(_PromptRequest):
    stream: Literal[False] = False
    user_id: str | None = None
    json_schema: dict[str, JsonValue] | None = None


@dataclass(slots=True, repr=False)
class CheckPollingRequest:
    model: str
    credentials: dict[str, Any]
    plugin_state: dict[str, JsonValue]
    user_id: str | None = None


class Delta(BaseModel):
    index: int
    message: AssistantMessage
    usage: Usage | None = None
    finish_reason: str | None = None


class _Result(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    model: str
    system_fingerprint: str | None = None
    prompt_messages: list[PromptMessage] = Field(default_factory=list)

    @field_validator("prompt_messages", mode="before")
    @classmethod
    def _clear_deprecated_prompts(cls, _value: object) -> list[PromptMessage]:
        return []


class LLMResultChunk(_Result):
    delta: Delta


class LLMResultChunkWithStructuredOutput(LLMResultChunk):
    structured_output: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True, repr=False)
class _SchemaSnapshot:
    model: str
    credentials: dict[str, Any] | None
    schema: ModelSchema | None


@dataclass(slots=True, weakref_slot=True)
class _Invocation:
    started_at: float
    schema: _SchemaSnapshot | None = None


type _Owner = ReferenceType[asyncio.Task[Any] | threading.Thread]
type _InvocationVar = ContextVar[tuple[_Owner, ReferenceType[_Invocation]] | None]


def _current_owner() -> asyncio.Task[Any] | threading.Thread:
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    return task if task is not None else threading.current_thread()


def _error_rank(exc: BaseException | None) -> int:
    if exc is None or isinstance(exc, GeneratorExit):
        return -1
    if not isinstance(exc, Exception):
        return 2
    return 1 if extract_channel_closed(exc) is not None else 0


async def _aclose_stream(
    iterable: AsyncIterable[object] | None,
    iterator: AsyncIterator[object] | None,
    *,
    prior: BaseException | None = None,
) -> None:
    targets = (iterator,) if iterable is iterator else (iterator, iterable)
    active = prior
    for target in targets:
        close = getattr(target, "aclose", None)
        if not callable(close):
            continue
        try:
            with suppress(GeneratorExit):
                result = close()
                if isawaitable(result):
                    await result
        except BaseException as exc:
            if _error_rank(exc) >= _error_rank(active):
                active = exc
    if active is not None and active is not prior:
        raise active


async def stream_model_errors[T](
    model: AIModel,
    factory: Callable[[], AsyncIterable[T] | Awaitable[AsyncIterable[T] | T]],
    *,
    state: _Invocation | None = None,
) -> AsyncGenerator[T, None]:
    with model.invoke_errors(state=state) as invocation:
        raw = factory()
        del factory
        if isawaitable(raw):
            raw = await raw
        if isinstance(raw, AsyncIterable):
            output: AsyncIterable[T] | None = raw
            try:
                iterator = aiter(output)
            except BaseException as exc:
                await _aclose_stream(output, None, prior=exc)
                raise
        else:
            single = raw
            output = None
            iterator = None
    if iterator is None:
        yield single
        return
    exhausted = False
    try:
        while True:
            # Restore the invocation only for provider work. Consumers can switch tasks.
            with model.invoke_errors(state=invocation):
                try:
                    chunk = await anext(iterator)
                except StopAsyncIteration:
                    exhausted = True
                    break
            try:
                yield chunk
            finally:
                # Providers may resize a buffer behind a memoryview on resume or close.
                del chunk
    finally:
        # On exhaustion sys.exception() may belong to the consumer.
        failed = None if exhausted else sys.exception()
        with model.invoke_errors(state=invocation):
            await _aclose_stream(output, iterator, prior=failed)


def _text_chunk(model: str, text: str) -> LLMResultChunk:
    return LLMResultChunk(
        model=model,
        delta=Delta(index=0, message=AssistantMessage(content=text)),
    )


def _parse_code_block_chunk(
    model: str, parser: CodeBlockText, chunk: LLMResultChunk
) -> list[LLMResultChunk]:
    message = chunk.delta.message
    text = ""
    if isinstance(message.content, str) and message.content:
        text = parser.feed(message.content)
        # Keep provider metadata on its original delta. Visible text gets index 0.
        empty = message.model_copy(update={"content": ""})
        delta = chunk.delta.model_copy(update={"message": empty})
        chunk = chunk.model_copy(update={"delta": delta})
    if chunk.delta.finish_reason:
        text += parser.flush()
    if not text:
        return [chunk]
    visible = _text_chunk(model, text)
    return [visible, chunk] if chunk.delta.finish_reason else [chunk, visible]


async def _code_block_chunks(
    model: str, chunks: AsyncIterable[LLMResultChunk]
) -> AsyncGenerator[LLMResultChunk, None]:
    parser = CodeBlockText()
    received = False
    iterator = None
    failed: BaseException | None = None
    try:
        iterator = aiter(chunks)
        async for chunk in iterator:
            received = True
            for out in _parse_code_block_chunk(model, parser, chunk):
                yield out
    except BaseException as exc:
        failed = exc
        raise
    finally:
        await _aclose_stream(chunks, iterator, prior=failed)
    if not received:
        raise EOFError
    if tail := parser.flush():
        yield _text_chunk(model, tail)


class LLMResult(_Result):
    message: AssistantMessage
    usage: Usage = Field(default_factory=Usage.empty)

    def to_llm_result_chunk(self) -> LLMResultChunk:
        delta = Delta(index=0, message=self.message, usage=self.usage)
        if isinstance(self, LLMResultWithStructuredOutput):
            return LLMResultChunkWithStructuredOutput(
                model=self.model,
                system_fingerprint=self.system_fingerprint,
                delta=delta,
                structured_output=self.structured_output,
            )
        return LLMResultChunk(
            model=self.model,
            system_fingerprint=self.system_fingerprint,
            delta=delta,
        )


class LLMResultWithStructuredOutput(LLMResult):
    structured_output: dict[str, Any] | None = None


class LLMPollingStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class LLMPollingResult(BaseModel):
    status: LLMPollingStatus
    plugin_state: dict[str, JsonValue] | None = None
    result: LLMResult | LLMResultWithStructuredOutput | None = None
    error: str | None = None
    next_check_after_seconds: PositiveInt | None = None
    expires_after_seconds: PositiveInt | None = None
    max_attempts: PositiveInt | None = None

    @model_validator(mode="after")
    def check_status(self) -> Self:
        if self.status is LLMPollingStatus.RUNNING and not self.plugin_state:
            msg = "plugin_state is required when polling status is running."
            raise ValueError(msg)
        if self.status is LLMPollingStatus.SUCCEEDED and self.result is None:
            msg = "result is required when polling status is succeeded."
            raise ValueError(msg)
        if self.status is LLMPollingStatus.FAILED and not self.error:
            msg = "error is required when polling status is failed."
            raise ValueError(msg)
        return self


class _ModelBase(ABC):
    model_type: ClassVar[ModelType]
    _started_at: float = 0.0
    _invocation_var: _InvocationVar | None = None
    _declarations: Mapping[str, ModelSchema | dict[str, Any]] | None = None
    _ordered_declarations: Sequence[ModelSchema | dict[str, Any]] | None = None

    def __init_subclass__(cls) -> None:
        super().__init_subclass__()
        for base in cls.__mro__[1:]:
            if not issubclass(base, _ModelBase):
                continue
            for name in (
                "invoke",
                "invoke_multimodal",
                "start_polling",
                "check_polling",
            ):
                method = vars(base).get(name)
                if (
                    getattr(method, "__final__", False)
                    and getattr_static(cls, name) is not method
                ):
                    msg = (
                        f"{cls.__name__} cannot override {name}(). "
                        f"Implement _{name}(self, request) instead."
                    )
                    raise TypeError(msg)

    def _active_invocation(self) -> _Invocation | None:
        if (var := self._invocation_var) is None or (entry := var.get()) is None:
            return None
        return entry[1]() if entry[0]() is _current_owner() else None

    @property
    def started_at(self) -> float:
        if (invocation := self._active_invocation()) is not None:
            return invocation.started_at
        return self._started_at

    @started_at.setter
    def started_at(self, value: float) -> None:
        if (invocation := self._active_invocation()) is not None:
            invocation.started_at = value
            return
        self._started_at = value

    @property
    def _invoke_error_mapping(
        self,
    ) -> Mapping[type[InvokeError], Sequence[type[Exception]]]:
        return {}

    @contextmanager
    def invocation(
        self, state: _Invocation | None = None, *, started: float | None = None
    ) -> Generator[_Invocation, None, None]:
        if state is None:
            if started is None and (active := self._active_invocation()) is not None:
                yield active
                return
            state = _Invocation(
                self._started_at or perf_counter() if started is None else started
            )
        if (var := self._invocation_var) is None:
            created: _InvocationVar = ContextVar(
                "dify_plugin_model_invocation", default=None
            )
            var = self.__dict__.setdefault("_invocation_var", created)
        # Child tasks can retain a copied context after the request ends.
        token = var.set((ref(_current_owner()), ref(state)))
        try:
            yield state
        finally:
            var.reset(token)

    @contextmanager
    def invoke_errors(
        self,
        *,
        multimodal: bool = False,
        started: float | None = None,
        state: _Invocation | None = None,
    ) -> Generator[_Invocation, None, None]:
        with self.invocation(state, started=started) as invocation:
            try:
                yield invocation
            except InvokeError:
                raise
            except Exception as exc:
                if (closed := extract_channel_closed(exc)) is not None:
                    raise closed from None
                if is_session_closed(exc) or (
                    multimodal and isinstance(exc, NotImplementedError)
                ):
                    raise
                provider = type(self).__module__.split(".")[-3:][0]
                for error, causes in self._invoke_error_mapping.items():
                    if isinstance(exc, tuple(causes)):
                        description = f"[{provider}] {error.description}"
                        if error is not InvokeAuthorizationError:
                            description += f", {exc}"
                        raise error(description) from exc
                description = f"[{provider}] Error: {exc}"
                raise InvokeError(description) from exc

    @classmethod
    def from_declarations(
        cls,
        declarations: Mapping[str, ModelSchema | dict[str, Any]]
        | Sequence[ModelSchema | dict[str, Any]],
        *,
        ordered: Sequence[ModelSchema | dict[str, Any]] | None = None,
    ) -> Self:
        instance = cls()
        if isinstance(declarations, Mapping):
            instance._declarations = declarations
            instance._ordered_declarations = ordered
        else:
            schemas = [ModelSchema.model_validate(entry) for entry in declarations]
            instance._declarations = {schema.model: schema for schema in schemas}
            instance._ordered_declarations = schemas
        return instance

    @property
    def model_schemas(self) -> list[ModelSchema]:
        declared = self._declarations or {}
        entries = self._ordered_declarations
        return [
            ModelSchema.model_validate(schema).model_copy(deep=True)
            for schema in (declared.values() if entries is None else entries)
        ]

    def predefined_models(self) -> list[ModelSchema]:
        return self.model_schemas


class AIModel(_ModelBase):
    async def _custom_catalog(self) -> list[ModelSchema] | None:
        if type(self).predefined_models is AIModel.predefined_models:
            return None
        return self.predefined_models()

    async def get_model_schema(
        self, model: str, credentials: dict[str, Any] | None = None
    ) -> ModelSchema | None:
        # Most providers use the declared catalog. Copy only the requested entry.
        if (catalog := await self._custom_catalog()) is None:
            if self._declarations is not None and model in self._declarations:
                return ModelSchema.model_validate(self._declarations[model]).model_copy(
                    deep=True
                )
        else:
            for entry in reversed(catalog):
                if entry.model == model:
                    return entry.model_copy(deep=True)
        if credentials:
            return await self.get_customizable_model_schema_from_credentials(
                model, credentials
            )
        return None

    async def get_customizable_model_schema_from_credentials(
        self, model: str, credentials: dict[str, Any]
    ) -> ModelSchema | None:
        schema = await self.get_customizable_model_schema(model, credentials)
        return (
            ModelSchema.model_validate(schema).customizable_schema()
            if schema is not None
            else None
        )

    async def _invocation_schema(
        self, model: str, credentials: dict[str, Any] | None
    ) -> ModelSchema | None:
        invocation = self._active_invocation()
        if invocation is None:
            return await self.get_model_schema(model, credentials)
        current = invocation.schema
        if (
            current is None
            or current.model != model
            or current.credentials is not credentials
        ):
            schema = await self.get_model_schema(model, credentials)
            # Provider overrides can return a mutable entry shared by all requests.
            if (
                schema is not None
                and type(self).get_model_schema is not AIModel.get_model_schema
            ):
                schema = schema.model_copy(deep=True)
            invocation.schema = _SchemaSnapshot(model, credentials, schema)
            return schema
        return current.schema

    async def get_price(
        self,
        model: str,
        credentials: dict[str, Any],
        price_type: PriceType,
        tokens: int,
    ) -> PriceInfo:
        schema = await self._invocation_schema(model, credentials)
        return PriceInfo.from_pricing(
            schema.pricing if schema else None, price_type, tokens
        )

    async def _model_properties(
        self, model: str, credentials: dict[str, Any] | None
    ) -> dict[ModelPropertyKey, Any]:
        schema = await self._invocation_schema(model, credentials)
        return schema.model_properties if schema else {}

    async def _get_num_tokens_by_gpt2(self, text: str) -> int:
        return await run_blocking(lambda: count_text_tokens(text))

    def _uses_default_gpt2_tokens(self) -> bool:
        counter = self._get_num_tokens_by_gpt2
        return (
            isinstance(counter, MethodType) and counter.__func__ is _DEFAULT_GPT2_TOKENS
        )

    async def validate_credentials(
        self, model: str, credentials: dict[str, Any]
    ) -> None:
        raise NotImplementedError

    async def get_customizable_model_schema(
        self, model: str, credentials: dict[str, Any]
    ) -> ModelSchema | dict[str, Any] | None:
        del model, credentials
        return None


_DEFAULT_GPT2_TOKENS = vars(AIModel)["_get_num_tokens_by_gpt2"]


def _prompt_tools(
    tools: Sequence[Mapping[str, object] | PromptMessageTool] | None,
) -> list[PromptMessageTool] | None:
    if tools is None:
        return None
    return [PromptMessageTool.model_validate(tool) for tool in tools]


class LargeLanguageModel(AIModel):
    model_type = ModelType.LLM

    @staticmethod
    def enforce_stop_tokens(text: str, stop: list[str]) -> str:
        boundaries = (text.find(marker) for marker in stop if marker)
        return text[: min((end for end in boundaries if end >= 0), default=len(text))]

    async def get_model_mode(
        self, model: str, credentials: dict[str, Any] | None = None
    ) -> LLMMode:
        properties = await self._model_properties(model, credentials)
        return LLMMode(properties.get(ModelPropertyKey.MODE) or LLMMode.CHAT)

    async def get_parameter_rules(
        self, model: str, credentials: dict[str, Any]
    ) -> list[ParameterRule]:
        schema = await self._invocation_schema(model, credentials)
        return schema.parameter_rules if schema is not None else []

    async def _parameters(
        self, model: str, credentials: dict[str, Any], supplied: dict[str, Any]
    ) -> tuple[dict[str, Any], str | None]:
        rules = await self.get_parameter_rules(model, credentials)
        declared = {rule.name for rule in rules}
        aliases = {rule.use_template for rule in rules if rule.use_template} - declared
        parameters = {
            k: v for k, v in supplied.items() if k not in aliases and v is not None
        }
        for rule in rules:
            if supplied.get(rule.name) is None:
                if rule.use_template and supplied.get(rule.use_template) is not None:
                    parameters[rule.name] = supplied[rule.use_template]
                elif rule.required and rule.default is not None:
                    parameters[rule.name] = deepcopy(rule.default)
        language = parameters.get("response_format")
        if (
            "response_format" in declared
            and isinstance(language, str)
            and language in {"JSON", "XML"}
        ):
            return parameters, language
        return parameters, None

    async def _calc_response_usage(
        self,
        model: str,
        credentials: dict[str, Any],
        prompt_tokens: int,
        completion_tokens: int,
    ) -> Usage:
        with self.invocation():
            prompt = await self.get_price(
                model=model,
                credentials=credentials,
                price_type=PriceType.INPUT,
                tokens=prompt_tokens,
            )
            completion = await self.get_price(
                model=model,
                credentials=credentials,
                price_type=PriceType.OUTPUT,
                tokens=completion_tokens,
            )
            latency = perf_counter() - self.started_at
        return Usage.from_prices(
            prompt_tokens,
            completion_tokens,
            prompt,
            completion,
            latency,
        )

    async def get_num_tokens(
        self,
        model: str,
        credentials: dict[str, Any],
        prompt_messages: Sequence[PromptMessage],
        tools: Sequence[PromptMessageTool] | None,
    ) -> int:
        raise NotImplementedError

    @classmethod
    def has_polling_hooks(cls) -> bool:
        return (
            cls._start_polling is not LargeLanguageModel._start_polling
            and cls._check_polling is not LargeLanguageModel._check_polling
        )

    async def supports_polling(self, model: str, credentials: dict[str, Any]) -> bool:
        schema = await self._invocation_schema(model, credentials)
        return (
            schema is not None
            and "polling" in (schema.features or [])
            and self.has_polling_hooks()
        )

    async def require_polling(self, model: str, credentials: dict[str, Any]) -> None:
        if not await self.supports_polling(model, credentials):
            msg = f"Model `{model}` does not support polling."
            raise NotImplementedError(msg)

    @final
    async def start_polling(
        self,
        *,
        model: str,
        credentials: dict[str, Any],
        prompt_messages: Sequence[Mapping[str, object] | PromptMessage],
        model_parameters: dict[str, Any],
        tools: Sequence[Mapping[str, object] | PromptMessageTool] | None = None,
        stop: list[str] | None = None,
        tool_choice: ToolChoice | None = None,
        stream: Literal[False] = False,
        user_id: str | None = None,
        json_schema: dict[str, JsonValue] | None = None,
    ) -> LLMPollingResult:
        with self.invocation() as state:
            await self.require_polling(model, credentials)
            parameters, _ = await self._parameters(model, credentials, model_parameters)
        with self.invoke_errors(state=state):
            request = StartPollingRequest(
                model=model,
                credentials=credentials,
                prompt_messages=[
                    parse_prompt_message(message) for message in prompt_messages
                ],
                model_parameters=parameters,
                tools=_prompt_tools(tools),
                tool_choice=tool_choice,
                stop=stop,
                stream=stream,
                user_id=user_id,
                json_schema=json_schema,
            )
            return await self._start_polling(request)

    async def _start_polling(self, request: StartPollingRequest) -> LLMPollingResult:
        raise NotImplementedError

    @final
    async def check_polling(
        self,
        *,
        model: str,
        credentials: dict[str, Any],
        plugin_state: dict[str, JsonValue],
        user_id: str | None = None,
    ) -> LLMPollingResult:
        with self.invocation() as state:
            await self.require_polling(model, credentials)
        with self.invoke_errors(state=state):
            return await self._check_polling(
                CheckPollingRequest(model, credentials, plugin_state, user_id)
            )

    async def _check_polling(self, request: CheckPollingRequest) -> LLMPollingResult:
        raise NotImplementedError

    def prepare_request(self, request: LLMRequest) -> None:
        """Adjust the request before the SDK resolves parameter rules and pricing."""

    def _prepared_request(
        self,
        *,
        purpose: LLMRequestPurpose = "invoke",
        prepare: bool = True,
        model: str,
        credentials: dict[str, Any],
        prompt_messages: Sequence[Mapping[str, object] | PromptMessage],
        model_parameters: dict[str, Any],
        tools: Sequence[Mapping[str, object] | PromptMessageTool] | None = None,
        stop: list[str] | None = None,
        tool_choice: ToolChoice | None = None,
        stream: bool = True,
        user_id: str | None = None,
    ) -> LLMRequest:
        request = LLMRequest(
            purpose=purpose,
            model=model,
            credentials=credentials,
            prompt_messages=[parse_prompt_message(item) for item in prompt_messages],
            model_parameters=model_parameters,
            tools=_prompt_tools(tools),
            stop=stop,
            tool_choice=tool_choice,
            stream=stream,
            user_id=user_id,
        )
        # Validation preserves existing model instances and nested tool parameters.
        request = deepcopy(request)
        if prepare:
            self.prepare_request(request)
        return request

    def _invoke(
        self, request: LLMRequest
    ) -> (
        AsyncGenerator[LLMResultChunk, None]
        | Awaitable[LLMResult | AsyncGenerator[LLMResultChunk, None]]
    ):
        raise NotImplementedError

    async def _prepare_invoke(self, request: LLMRequest) -> None:
        self.prepare_request(request)

    @final
    def invoke(
        self,
        *,
        model: str,
        credentials: dict[str, Any],
        prompt_messages: Sequence[Mapping[str, object] | PromptMessage],
        model_parameters: dict[str, Any],
        tools: Sequence[Mapping[str, object] | PromptMessageTool] | None = None,
        stop: list[str] | None = None,
        tool_choice: ToolChoice | None = None,
        stream: bool = True,
        user_id: str | None = None,
    ) -> AsyncGenerator[LLMResultChunk, None]:
        async def produce() -> AsyncGenerator[LLMResultChunk, None] | LLMResultChunk:
            request = self._prepared_request(
                prepare=False,
                model=model,
                credentials=credentials,
                prompt_messages=prompt_messages,
                model_parameters=model_parameters,
                tools=tools,
                tool_choice=tool_choice,
                stop=stop,
                stream=stream,
                user_id=user_id,
            )
            await self._prepare_invoke(request)
            request.model_parameters, language = await self._parameters(
                request.model, request.credentials, request.model_parameters
            )
            if language is not None:
                del request.model_parameters["response_format"]
                mode = (
                    request.credentials.get("mode")
                    or (
                        await self.get_model_mode(request.model, request.credentials)
                    ).value
                )
                request.prompt_messages = code_block_prompt(
                    request.prompt_messages,
                    language,
                    completion=mode == "completion",
                )
                request.stop = [*(request.stop or []), "\n```", "```\n"]
            output = self._invoke(request)
            if isawaitable(output):
                output = await output
            if not isinstance(output, LLMResult):
                return (
                    _code_block_chunks(request.model, output)
                    if language is not None
                    else output
                )
            chunk = output.to_llm_result_chunk()
            if language is not None and isinstance(output.message.content, str):
                parser = CodeBlockText()
                cleaned = parser.feed(output.message.content) + parser.flush()
                chunk.delta.message = output.message.model_copy(
                    update={"content": cleaned}
                )
            return chunk

        return stream_model_errors(self, produce)


class _ModelProviderBase[M: _ModelBase]:
    def __init__(
        self,
        schema: ModelProviderSchema,
        model_factories: Mapping[ModelType, Callable[[], M]],
    ) -> None:
        self._schema = schema
        self._model_factories = model_factories

    def get_model_instance(self, model_type: str | ModelType) -> M:
        return self._model_factories[ModelType(model_type)]()

    @property
    def provider_schema(self) -> ModelProviderSchema:
        return self._schema.model_copy(deep=True)

    def get_provider_schema(self) -> ModelProviderSchema:
        return self.provider_schema


class ModelProvider(_ModelProviderBase[AIModel], ABC):
    async def models(self, model_type: ModelType) -> list[ModelSchema]:
        if model_type not in self._schema.supported_model_types:
            return []
        model = self.get_model_instance(model_type)
        catalog = await model._custom_catalog()  # ruff: ignore[private-member-access]
        return model.model_schemas if catalog is None else catalog

    @abstractmethod
    async def validate_provider_credentials(
        self, credentials: dict[str, Any]
    ) -> None: ...

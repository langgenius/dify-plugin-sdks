from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Generator,
    Mapping,
    Sequence,
)
from contextlib import aclosing, contextmanager
from copy import deepcopy
from enum import StrEnum
from inspect import isawaitable
from time import perf_counter
from typing import TYPE_CHECKING, ClassVar, Literal, Self, overload

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PositiveInt,
    ValidationError,
    field_validator,
    model_validator,
)

from .code_block import CodeBlockText, code_block_prompt
from .errors import InvokeAuthorizationError, InvokeError
from .messages import (
    AssistantMessage,
    ContentPart,
    PromptMessage,
    TextPromptMessageContent,
    parse_prompt_message,
    prompt_message,
)
from .model_schema import (
    LLMMode,
    LLMModelConfig,
    ModelProviderSchema,
    ModelSchema,
    ModelType,
    ParameterRule,
    PriceInfo,
    PriceType,
)
from .tool_schema import PromptMessageTool
from .usage import Usage, count_text_tokens
from .workers import run_blocking

if TYPE_CHECKING:
    from .session import Session


class Delta(BaseModel):
    index: int
    message: AssistantMessage
    usage: Usage | None = None
    finish_reason: str | None = None


class _Result(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    model: str
    system_fingerprint: str | None = None
    prompt_messages: list = Field(default_factory=list)

    @field_validator("prompt_messages", mode="before")
    @classmethod
    def _clear_deprecated_prompts(cls, _value: object) -> list:
        return []


class LLMResultChunk(_Result):
    delta: Delta


class LLMResultChunkWithStructuredOutput(LLMResultChunk):
    structured_output: dict | None = None


async def _code_block_chunks(
    model: str, chunks: AsyncGenerator[LLMResultChunk, None]
) -> AsyncGenerator[LLMResultChunk, None]:
    parser = None
    received = False
    async with aclosing(chunks):
        async for chunk in chunks:
            received = True
            message = chunk.delta.message
            content = message.content
            if not isinstance(content, str) or not content:
                yield chunk
                continue
            if parser is None:
                parser = CodeBlockText(content)
            # Keep provider metadata on its original delta. Visible text gets index 0.
            delta = chunk.delta.model_copy(
                update={"message": message.model_copy(update={"content": ""})}
            )
            yield chunk.model_copy(update={"delta": delta})
            if text := parser.feed(content):
                yield LLMResultChunk(
                    model=model,
                    delta=Delta(index=0, message=AssistantMessage(content=text)),
                )
        if not received:
            raise EOFError


class LLMResult(_Result):
    message: AssistantMessage
    usage: Usage = Field(default_factory=Usage.empty)

    def to_llm_result_chunk(self) -> LLMResultChunk:
        return LLMResultChunk(
            model=self.model,
            system_fingerprint=self.system_fingerprint,
            delta=Delta(index=0, message=self.message, usage=self.usage),
        )


class LLMResultWithStructuredOutput(LLMResult):
    structured_output: dict | None = None

    def to_llm_result_chunk_with_structured_output(
        self,
    ) -> LLMResultChunkWithStructuredOutput:
        return LLMResultChunkWithStructuredOutput(
            model=self.model,
            system_fingerprint=self.system_fingerprint,
            delta=Delta(index=0, message=self.message, usage=self.usage),
            structured_output=self.structured_output,
        )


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


class AIModel(ABC):
    model_type: ClassVar[ModelType]
    started_at: float = 0
    _declarations: Mapping[str, ModelSchema | dict] | None = None
    _ordered_declarations: Sequence[ModelSchema | dict] | None = None

    @property
    def _invoke_error_mapping(
        self,
    ) -> Mapping[type[InvokeError], Sequence[type[Exception]]]:
        return {}

    @contextmanager
    def invoke_errors(self, *, multimodal: bool = False) -> Generator[None, None, None]:
        started = self.started_at
        self.started_at = started or perf_counter()
        try:
            yield
        except InvokeError:
            raise
        except Exception as exc:
            if multimodal and isinstance(exc, NotImplementedError):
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
        finally:
            self.started_at = started

    @classmethod
    def from_declarations(
        cls,
        declarations: Mapping[str, ModelSchema | dict] | Sequence[ModelSchema | dict],
        *,
        ordered: Sequence[ModelSchema | dict] | None = None,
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

    async def get_model_schema(
        self, model: str, credentials: dict | None = None
    ) -> ModelSchema | None:
        # Most providers use the declared catalog. Copy only the requested entry.
        if type(self).predefined_models is AIModel.predefined_models:
            if self._declarations is not None and model in self._declarations:
                return ModelSchema.model_validate(self._declarations[model]).model_copy(
                    deep=True
                )
        else:
            for entry in reversed(self.predefined_models()):
                if entry.model == model:
                    return entry
        if credentials:
            return await self.get_customizable_model_schema_from_credentials(
                model, credentials
            )
        return None

    async def get_customizable_model_schema_from_credentials(
        self, model: str, credentials: dict
    ) -> ModelSchema | None:
        schema = await self.get_customizable_model_schema(model, credentials)
        return (
            ModelSchema.model_validate(schema).customizable_schema()
            if schema is not None
            else None
        )

    async def get_price(
        self, model: str, credentials: dict, price_type: PriceType, tokens: int
    ) -> PriceInfo:
        schema = await self.get_model_schema(model, credentials)
        return PriceInfo.from_pricing(
            schema.pricing if schema else None, price_type, tokens
        )

    async def _model_properties(self, model: str, credentials: dict | None) -> dict:
        schema = await self.get_model_schema(model, credentials)
        return schema.model_properties if schema else {}

    async def _get_num_tokens_by_gpt2(self, text: str) -> int:
        return await run_blocking(lambda: count_text_tokens(text))

    async def validate_credentials(self, model: str, credentials: dict) -> None:
        raise NotImplementedError

    async def get_customizable_model_schema(
        self, model: str, credentials: dict
    ) -> ModelSchema | dict | None:
        del model, credentials
        return None


def implements_hook(cls: type[AIModel], base: type[AIModel], name: str) -> bool:
    return any(
        getattr(cls, hook) is not getattr(base, hook) for hook in (name, f"_{name}")
    )


class LargeLanguageModel(AIModel):
    model_type = ModelType.LLM

    @staticmethod
    def enforce_stop_tokens(text: str, stop: list[str]) -> str:
        boundaries = (text.find(marker) for marker in stop)
        return text[: min((end for end in boundaries if end >= 0), default=len(text))]

    async def get_model_mode(
        self, model: str, credentials: dict | None = None
    ) -> LLMMode:
        properties = await self._model_properties(model, credentials)
        return LLMMode(properties.get("mode") or LLMMode.CHAT)

    async def get_parameter_rules(
        self, model: str, credentials: dict
    ) -> list[ParameterRule]:
        schema = await self.get_model_schema(model, credentials)
        return schema.parameter_rules if schema is not None else []

    async def _parameters(
        self, model: str, credentials: dict, supplied: dict
    ) -> tuple[dict, str | None]:
        rules = await self.get_parameter_rules(model, credentials)
        declared = {rule.name for rule in rules}
        aliases = {rule.use_template for rule in rules if rule.use_template} - declared
        parameters = {k: v for k, v in supplied.items() if k not in aliases}
        for rule in rules:
            if supplied.get(rule.name) is None:
                if rule.use_template and rule.use_template in supplied:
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
        self, model: str, credentials: dict, prompt_tokens: int, completion_tokens: int
    ) -> Usage:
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
        return Usage.from_prices(
            prompt_tokens,
            completion_tokens,
            prompt,
            completion,
            perf_counter() - self.started_at,
        )

    async def get_num_tokens(
        self,
        model: str,
        credentials: dict,
        prompt_messages: list[PromptMessage],
        tools: list[PromptMessageTool] | None,
    ) -> int:
        raise NotImplementedError

    async def supports_polling(self, model: str, credentials: dict) -> bool:
        schema = await self.get_model_schema(model, credentials)
        return (
            schema is not None
            and "polling" in (schema.features or [])
            and implements_hook(type(self), LargeLanguageModel, "start_polling")
            and implements_hook(type(self), LargeLanguageModel, "check_polling")
        )

    async def require_polling(self, model: str, credentials: dict) -> None:
        if not await self.supports_polling(model, credentials):
            msg = f"Model `{model}` does not support polling."
            raise NotImplementedError(msg)

    async def start_polling(
        self,
        *,
        model: str,
        credentials: dict,
        prompt_messages: list[dict],
        model_parameters: dict,
        tools: list[dict] | None,
        stop: list[str] | None,
        stream: Literal[False],
        user_id: str,
        json_schema: dict[str, JsonValue] | None,
    ) -> LLMPollingResult:
        await self.require_polling(model, credentials)
        parameters, _ = await self._parameters(model, credentials, model_parameters)
        with self.invoke_errors():
            return await self._start_polling(
                model=model,
                credentials=credentials,
                prompt_messages=[
                    parse_prompt_message(message) for message in prompt_messages
                ],
                model_parameters=parameters,
                tools=[PromptMessageTool.model_validate(tool) for tool in tools]
                if tools is not None
                else None,
                stop=stop,
                stream=stream,
                user=user_id,
                json_schema=json_schema,
            )

    async def _start_polling(
        self,
        model: str,
        credentials: dict,
        prompt_messages: list[PromptMessage],
        model_parameters: dict,
        tools: list[PromptMessageTool] | None = None,
        stop: list[str] | None = None,
        stream: Literal[False] = False,
        user: str | None = None,
        json_schema: dict[str, JsonValue] | None = None,
    ) -> LLMPollingResult:
        raise NotImplementedError

    async def check_polling(
        self,
        *,
        model: str,
        credentials: dict,
        plugin_state: dict[str, JsonValue],
        user_id: str,
    ) -> LLMPollingResult:
        await self.require_polling(model, credentials)
        with self.invoke_errors():
            return await self._check_polling(
                model=model,
                credentials=credentials,
                plugin_state=plugin_state,
                user=user_id,
            )

    async def _check_polling(
        self,
        model: str,
        credentials: dict,
        plugin_state: dict[str, JsonValue],
        user: str | None = None,
    ) -> LLMPollingResult:
        raise NotImplementedError

    def _invoke(
        self,
        model: str,
        credentials: dict,
        prompt_messages: list[PromptMessage],
        model_parameters: dict,
        tools: list[PromptMessageTool] | None = None,
        stop: list[str] | None = None,
        stream: bool = True,
        user: str | None = None,
    ) -> (
        AsyncGenerator[LLMResultChunk, None]
        | Awaitable[LLMResult | AsyncGenerator[LLMResultChunk, None]]
    ):
        raise NotImplementedError

    async def invoke(
        self,
        *,
        model: str,
        credentials: dict,
        prompt_messages: list[dict],
        model_parameters: dict,
        tools: list[dict] | None,
        stop: list[str] | None,
        stream: bool,
        user_id: str,
    ) -> AsyncGenerator[LLMResultChunk, None]:
        parameters, language = await self._parameters(
            model, credentials, model_parameters
        )
        messages = [parse_prompt_message(message) for message in prompt_messages]
        if language is not None:
            del parameters["response_format"]
            messages = code_block_prompt(messages, language)
            stop = [*(stop or []), "\n```", "```\n"]
        with self.invoke_errors():
            output = self._invoke(
                model=model,
                credentials=credentials,
                prompt_messages=messages,
                model_parameters=parameters,
                tools=[PromptMessageTool.model_validate(tool) for tool in tools]
                if tools is not None
                else None,
                stop=stop,
                stream=stream,
                user=user_id,
            )
            while isawaitable(output):
                output = await output
            if isinstance(output, LLMResultWithStructuredOutput):
                yield output.to_llm_result_chunk_with_structured_output()
            elif isinstance(output, LLMResult):
                yield output.to_llm_result_chunk()
            else:
                stream_output = (
                    _code_block_chunks(model, output)
                    if language is not None
                    else output
                )
                async with aclosing(stream_output) as chunks:
                    async for chunk in chunks:
                        yield chunk


class ModelProvider(ABC):
    def __init__(
        self,
        schema: ModelProviderSchema,
        model_factories: Mapping[ModelType, Callable[[], AIModel]],
    ) -> None:
        self._schema = schema
        self._model_factories = model_factories

    def get_model_instance(self, model_type: str | ModelType) -> AIModel:
        return self._model_factories[ModelType(model_type)]()

    @property
    def provider_schema(self) -> ModelProviderSchema:
        return self._schema.model_copy(deep=True)

    def get_provider_schema(self) -> ModelProviderSchema:
        return self.provider_schema

    def models(self, model_type: ModelType) -> list[ModelSchema]:
        if model_type not in self._schema.supported_model_types:
            return []
        return self.get_model_instance(model_type).predefined_models()

    @abstractmethod
    async def validate_provider_credentials(self, credentials: dict) -> None: ...


class _LLMRequest(LLMModelConfig):
    model_config = ConfigDict(hide_input_in_errors=True)
    prompt_messages: list[dict]
    tools: list[PromptMessageTool] | None
    stop: list[str] | None
    stream: bool


class LLMInvocation:
    def __init__(self, session: Session) -> None:
        self._session = session

    @overload
    async def invoke(
        self,
        model_config: dict | LLMModelConfig,
        prompt_messages: Sequence[dict | PromptMessage],
        tools: Sequence[dict | PromptMessageTool] | None = None,
        stop: list[str] | None = None,
        *,
        stream: Literal[True] = True,
        structured_output_schema: dict,
    ) -> AsyncGenerator[LLMResultChunkWithStructuredOutput, None]: ...

    @overload
    async def invoke(
        self,
        model_config: dict | LLMModelConfig,
        prompt_messages: Sequence[dict | PromptMessage],
        tools: Sequence[dict | PromptMessageTool] | None = None,
        stop: list[str] | None = None,
        *,
        stream: Literal[False],
        structured_output_schema: dict,
    ) -> LLMResultWithStructuredOutput: ...

    @overload
    async def invoke(
        self,
        model_config: dict | LLMModelConfig,
        prompt_messages: Sequence[dict | PromptMessage],
        tools: Sequence[dict | PromptMessageTool] | None = None,
        stop: list[str] | None = None,
        *,
        stream: Literal[True] = True,
        structured_output_schema: dict | None = None,
    ) -> AsyncGenerator[LLMResultChunk, None]: ...

    @overload
    async def invoke(
        self,
        model_config: dict | LLMModelConfig,
        prompt_messages: Sequence[dict | PromptMessage],
        tools: Sequence[dict | PromptMessageTool] | None = None,
        stop: list[str] | None = None,
        *,
        stream: Literal[False],
        structured_output_schema: dict | None = None,
    ) -> LLMResult: ...

    async def invoke(
        self,
        model_config: dict | LLMModelConfig,
        prompt_messages: Sequence[dict | PromptMessage],
        tools: Sequence[dict | PromptMessageTool] | None = None,
        stop: list[str] | None = None,
        *,
        stream: bool = True,
        structured_output_schema: dict | None = None,
    ) -> AsyncGenerator[LLMResultChunk, None] | LLMResult:
        config = (
            model_config.model_dump(mode="json")
            if isinstance(model_config, LLMModelConfig)
            else model_config
        )
        request = _LLMRequest.model_validate({
            **config,
            "prompt_messages": [prompt_message(message) for message in prompt_messages],
            "tools": tools or None,
            "stop": stop,
            "stream": stream,
        })
        payload = request.model_dump(mode="json")
        if isinstance(model_config, LLMModelConfig):
            payload = {**config, **payload}
        kind = "llm"
        result_type = LLMResult
        if structured_output_schema is not None:
            kind = "llm_structured_output"
            result_type = LLMResultWithStructuredOutput
            payload["structured_output_schema"] = structured_output_schema
        chunks = self._chunks(kind, payload)
        if stream:
            return chunks
        result = result_type(model=request.model, message=AssistantMessage(content=""))
        seen: set[str] = set()
        async with aclosing(chunks):
            async for chunk in chunks:
                if chunk.system_fingerprint:
                    result.system_fingerprint = chunk.system_fingerprint
                item = chunk.delta.message
                result.message.content = _append_content(
                    result.message.content, item.content
                )
                for call in item.tool_calls:
                    call_id = call.id
                    if not call_id:
                        msg = "Complete tool calls must have a nonempty ID."
                        raise ValueError(msg)
                    if call_id in seen:
                        msg = f"Duplicate tool call ID: {call_id}"
                        raise ValueError(msg)
                    seen.add(call_id)
                    result.message.tool_calls.append(call)
                if item.opaque_body is not None:
                    result.message.opaque_body = item.opaque_body
                if chunk.delta.usage is not None:
                    result.usage = chunk.delta.usage
                if (
                    isinstance(result, LLMResultWithStructuredOutput)
                    and isinstance(chunk, LLMResultChunkWithStructuredOutput)
                    and chunk.structured_output
                ):
                    result.structured_output = chunk.structured_output
        return result

    async def _chunks(
        self, kind: str, payload: dict
    ) -> AsyncGenerator[LLMResultChunk, None]:
        chunk_type = (
            LLMResultChunkWithStructuredOutput
            if kind == "llm_structured_output"
            else LLMResultChunk
        )
        async with aclosing(self._session.invoke(kind, payload)) as replies:
            async for reply in replies:
                try:
                    chunk = chunk_type.model_validate(reply)
                except ValidationError as exc:
                    msg = f"Failed to parse response: {exc}"
                    raise Exception(msg) from exc
                yield chunk


def _append_content(
    previous: str | list[ContentPart] | None, current: str | list[ContentPart] | None
) -> str | list[ContentPart] | None:
    if not current:
        return previous
    if isinstance(previous, str | None) and isinstance(current, str):
        return (previous or "") + current
    blocks = previous if isinstance(previous, list) else []
    if isinstance(previous, str) and previous:
        blocks.append(TextPromptMessageContent(data=previous))
    blocks.extend(
        current
        if isinstance(current, list)
        else [TextPromptMessageContent(data=current)]
    )
    return blocks


class ModelInvocations:
    def __init__(self, session: Session) -> None:
        self.llm = LLMInvocation(session)

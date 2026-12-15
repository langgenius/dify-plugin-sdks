"""Reverse model calls made by a plugin through the daemon."""

from __future__ import annotations

from binascii import unhexlify
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import aclosing
from io import StringIO
from threading import Event
from typing import IO, TYPE_CHECKING, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from .errors import frame_limit_error
from .invoke_message import validated_replies
from .messages import (
    AssistantMessage,
    ContentPart,
    ParsedPromptMessage,
    TextPromptMessageContent,
)
from .model import (
    LLMResult,
    LLMResultChunk,
    LLMResultChunkWithStructuredOutput,
    LLMResultWithStructuredOutput,
)
from .model_modal import (
    EmbeddingInputType,
    MultiModalContent,
    MultiModalEmbeddingResult,
    MultiModalRerankResult,
    RerankResult,
    TextEmbeddingResult,
)
from .model_schema import LLMModelConfig, ModelType
from .tool_schema import PromptMessageTool, ToolChoice
from .workers import run_blocking

if TYPE_CHECKING:
    from .session import Session


class LLMInvocation(BaseModel):
    """Input to a reverse LLM call. The operation decides whether to stream."""

    model_config = ConfigDict(hide_input_in_errors=True, extra="forbid")
    config: LLMModelConfig
    prompt_messages: list[ParsedPromptMessage]
    tools: list[PromptMessageTool] | None = None
    stop: list[str] | None = None
    tool_choice: ToolChoice | None = Field(
        default=None, exclude_if=lambda choice: choice is None
    )
    structured_output_schema: dict[str, JsonValue] | None = Field(
        default=None, exclude_if=lambda schema: schema is None
    )

    @field_validator("tools")
    @classmethod
    def empty_tools_as_null(
        cls, tools: list[PromptMessageTool] | None
    ) -> list[PromptMessageTool] | None:
        return tools or None

    def to_payload(self, *, stream: bool) -> dict[str, Any]:
        # AgentModelConfig carries entity and history beyond LLMModelConfig.
        payload = self.config.model_dump(mode="json")
        fields = self.model_dump(mode="json", exclude={"config"})
        return {**payload, **fields, "stream": stream}


class _StructuredReply(LLMResultChunkWithStructuredOutput):
    @model_validator(mode="before")
    @classmethod
    def normalize_trailer(cls, value: object) -> object:
        # The daemon can send a final structured object with a zero-value Go
        # PromptMessage. Keep normal role validation for all content deltas.
        match value:
            case {
                "structured_output": dict(),
                "delta": {
                    "message": {"role": "", "content": None, "tool_calls": None}
                } as delta,
            }:
                return {**value, "delta": {**delta, "message": AssistantMessage()}}
            case _:
                return value


class LLMClient:
    def __init__(self, session: Session) -> None:
        self._session = session

    def _chunks(
        self, request: LLMInvocation, *, stream: bool
    ) -> AsyncGenerator[LLMResultChunk, None]:
        payload = request.to_payload(stream=stream)
        if request.structured_output_schema is None:
            return validated_replies(self._session, "llm", payload, LLMResultChunk)
        return validated_replies(
            self._session,
            "llm_structured_output",
            payload,
            _StructuredReply,
        )

    def stream(
        self, request: LLMInvocation
    ) -> aclosing[AsyncGenerator[LLMResultChunk, None]]:
        """Send on first iteration and release unread replies on context exit."""
        return aclosing(self._chunks(request, stream=True))

    async def complete(self, request: LLMInvocation) -> LLMResult:
        result_type = (
            LLMResult
            if request.structured_output_schema is None
            else LLMResultWithStructuredOutput
        )
        result = result_type(
            model=request.config.model, message=AssistantMessage(content="")
        )
        chunks = self._chunks(request, stream=False)
        del request
        return await _collect_result(result, chunks)


def _merge_delta(result: LLMResult, chunk: LLMResultChunk, seen: set[str]) -> None:
    message = chunk.delta.message
    for call in message.tool_calls:
        if not call.id:
            msg = "Complete tool calls must have a nonempty ID."
            raise ValueError(msg)
        if call.id in seen:
            msg = f"Duplicate tool call ID: {call.id}"
            raise ValueError(msg)
        seen.add(call.id)
        result.message.tool_calls.append(call)
    if message.opaque_body is not None:
        result.message.opaque_body = message.opaque_body
    if chunk.system_fingerprint:
        result.system_fingerprint = chunk.system_fingerprint
    if chunk.delta.usage is not None:
        result.usage = chunk.delta.usage
    if (
        isinstance(result, LLMResultWithStructuredOutput)
        and isinstance(chunk, LLMResultChunkWithStructuredOutput)
        and chunk.structured_output is not None
        and (chunk.structured_output or result.structured_output is None)
    ):
        result.structured_output = chunk.structured_output


async def _collect_result(
    result: LLMResult, chunks: AsyncGenerator[LLMResultChunk, None]
) -> LLMResult:
    seen: set[str] = set()
    text = StringIO()
    blocks: list[ContentPart] = []
    async with aclosing(chunks):
        async for chunk in chunks:
            _merge_delta(result, chunk, seen)
            content = chunk.delta.message.content
            # Plain text coalesces only up to the first multimodal block.
            if isinstance(content, list) and content:
                if text.tell():
                    blocks.append(TextPromptMessageContent(data=text.getvalue()))
                    text = StringIO()
                blocks.extend(content)
            elif isinstance(content, str) and content:
                if blocks:
                    blocks.append(TextPromptMessageContent(data=content))
                else:
                    text.write(content)
            del chunk, content
    result.message.content = blocks or text.getvalue()
    return result


class _ModelConfig(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    provider: str
    model: str

    @field_validator("model_type", mode="before", check_fields=False)
    @classmethod
    def parse_model_type(cls, value: object) -> ModelType:
        return ModelType(value)


class TextEmbeddingModelConfig(_ModelConfig):
    model_type: Literal[ModelType.TEXT_EMBEDDING] = ModelType.TEXT_EMBEDDING


class MultiModalEmbeddingModelConfig(TextEmbeddingModelConfig):
    tenant_id: str


class RerankModelConfig(_ModelConfig):
    model_type: Literal[ModelType.RERANK] = ModelType.RERANK
    score_threshold: float
    top_n: int


class MultiModalRerankModelConfig(_ModelConfig):
    model_type: Literal[ModelType.RERANK] = ModelType.RERANK
    score_threshold: float | None = None
    top_n: int | None = None


class TTSModelConfig(_ModelConfig):
    model_type: Literal[ModelType.TTS] = ModelType.TTS
    voice: str


class Speech2TextModelConfig(_ModelConfig):
    model_type: Literal[ModelType.SPEECH2TEXT] = ModelType.SPEECH2TEXT


class ModerationModelConfig(_ModelConfig):
    model_type: Literal[ModelType.MODERATION] = ModelType.MODERATION


class _SummaryResult(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    summary: str


class _Result[T](BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    result: T


class _TTSResult(_Result[str]):
    mime_type: str | None = None


type _Content = MultiModalContent | Mapping[str, object]


def _content(value: _Content) -> dict[str, object]:
    return MultiModalContent.model_validate(value).model_dump(mode="json")


async def _read_audio(file: IO[bytes], limit: int) -> str:
    stopped = Event()

    def encode() -> str:
        # The daemon requires the entire recording as hex in one request.
        audio = bytearray()
        while not stopped.is_set() and (chunk := file.read(limit + 1 - len(audio))):
            audio.extend(chunk)
            if len(audio) > limit:
                raise frame_limit_error()
        return audio.hex()

    return await run_blocking(encode, stop_on_cancel=stopped.set)


async def _audio_chunks(
    replies: AsyncGenerator[_TTSResult, None],
) -> AsyncGenerator[bytes, None]:
    async with aclosing(replies):
        async for reply in replies:
            yield unhexlify(reply.result)  # ruff: ignore[yield-in-context-manager-in-async-generator]
            del reply


class ModelInvocations:
    def __init__(self, session: Session) -> None:
        self._session = session
        self.llm = LLMClient(session)

    async def _first[T: BaseModel](
        self, kind: str, payload: Mapping[str, object], model: type[T]
    ) -> T:
        async with aclosing(
            validated_replies(self._session, kind, payload, model)
        ) as replies:
            del payload
            result = await anext(replies, None)
        if result is None:
            name = kind.removeprefix("system_").replace("_", " ")
            msg = f"No response from {name}"
            raise Exception(msg)
        return result

    async def system_summary(
        self, text: str, instruction: str, min_summarize_length: int = 1024
    ) -> str:
        if len(text) < min_summarize_length:
            return text
        result = await self._first(
            "system_summary", {"text": text, "instruction": instruction}, _SummaryResult
        )
        return result.summary

    async def text_embedding(
        self,
        model_config: TextEmbeddingModelConfig,
        texts: list[str],
        input_type: EmbeddingInputType = EmbeddingInputType.QUERY,
    ) -> TextEmbeddingResult:
        return await self._first(
            "text_embedding",
            {
                **model_config.model_dump(mode="json"),
                "texts": texts,
                "input_type": input_type.value,
            },
            TextEmbeddingResult,
        )

    async def multimodal_embedding(
        self,
        model_config: MultiModalEmbeddingModelConfig,
        documents: Sequence[_Content],
        input_type: EmbeddingInputType = EmbeddingInputType.QUERY,
    ) -> MultiModalEmbeddingResult:
        return await self._first(
            "multimodal_embedding",
            {
                **model_config.model_dump(mode="json"),
                "documents": [_content(doc) for doc in documents],
                "input_type": input_type.value,
            },
            MultiModalEmbeddingResult,
        )

    async def rerank(
        self, model_config: RerankModelConfig, docs: list[str], query: str
    ) -> RerankResult:
        return await self._first(
            "rerank",
            {**model_config.model_dump(mode="json"), "docs": docs, "query": query},
            RerankResult,
        )

    async def multimodal_rerank(
        self,
        model_config: MultiModalRerankModelConfig,
        query: _Content,
        docs: Sequence[_Content],
    ) -> MultiModalRerankResult:
        return await self._first(
            "multimodal_rerank",
            {
                **model_config.model_dump(mode="json"),
                "query": _content(query),
                "docs": [_content(doc) for doc in docs],
            },
            MultiModalRerankResult,
        )

    def tts(
        self, model_config: TTSModelConfig, content_text: str
    ) -> aclosing[AsyncGenerator[bytes, None]]:
        payload = {**model_config.model_dump(mode="json"), "content_text": content_text}
        replies = validated_replies(self._session, "tts", payload, _TTSResult)
        return aclosing(_audio_chunks(replies))

    async def speech2text(
        self, model_config: Speech2TextModelConfig, file: IO[bytes]
    ) -> str:
        self._session.require_open()
        result = await self._first(
            "speech2text",
            {
                **model_config.model_dump(mode="json"),
                "file": await _read_audio(file, self._session.frames.limit // 2),
            },
            _Result[str],
        )
        return result.result

    async def moderation(self, model_config: ModerationModelConfig, text: str) -> bool:
        result = await self._first(
            "moderation",
            {**model_config.model_dump(mode="json"), "text": text},
            _Result[bool],
        )
        return result.result

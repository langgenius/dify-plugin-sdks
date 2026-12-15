import hashlib
import re
import uuid
from collections.abc import AsyncGenerator, Awaitable, Iterator, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum, StrEnum
from pathlib import Path
from typing import IO, Any, final

import tiktoken
from pydantic import BaseModel, ConfigDict

from . import workers
from .model import AIModel, stream_model_errors
from .model_schema import ModelPropertyKey, ModelType
from .usage import count_text_tokens


class EmbeddingInputType(Enum):
    DOCUMENT = "document"
    QUERY = "query"


class MultiModalContentType(StrEnum):
    TEXT = "text"
    IMAGE = "image"


class MultiModalContent(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    content: str
    content_type: MultiModalContentType


@dataclass(slots=True, repr=False)
class EmbeddingRequest:
    model: str
    credentials: dict[str, Any]
    texts: list[str]
    user_id: str | None = None
    input_type: EmbeddingInputType = EmbeddingInputType.DOCUMENT


@dataclass(slots=True, repr=False)
class MultimodalEmbeddingRequest:
    model: str
    credentials: dict[str, Any]
    documents: list[MultiModalContent]
    user_id: str | None = None
    input_type: EmbeddingInputType = EmbeddingInputType.DOCUMENT


@dataclass(slots=True, repr=False)
class RerankRequest:
    model: str
    credentials: dict[str, Any]
    query: str
    docs: list[str]
    score_threshold: float | None = None
    top_n: int | None = None
    user_id: str | None = None


@dataclass(slots=True, repr=False)
class MultimodalRerankRequest:
    model: str
    credentials: dict[str, Any]
    query: MultiModalContent
    docs: Sequence[MultiModalContent]
    score_threshold: float | None = None
    top_n: int | None = None
    user_id: str | None = None


@dataclass(slots=True, repr=False)
class TTSRequest:
    model: str
    tenant_id: str
    credentials: dict[str, Any]
    content_text: str
    voice: str
    user_id: str | None = None


@dataclass(slots=True, repr=False)
class SpeechRequest:
    model: str
    credentials: dict[str, Any]
    file: IO[bytes]
    user_id: str | None = None


@dataclass(slots=True, repr=False)
class ModerationRequest:
    model: str
    credentials: dict[str, Any]
    text: str
    user_id: str | None = None


class EmbeddingUsage(BaseModel):
    tokens: int
    total_tokens: int
    unit_price: Decimal
    price_unit: Decimal
    total_price: Decimal
    currency: str
    latency: float


class TextEmbeddingResult(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    model: str
    embeddings: list[list[float]]
    usage: EmbeddingUsage


class MultiModalEmbeddingResult(TextEmbeddingResult):
    """Embedding vectors in the order of the supplied multimodal documents."""


class TextEmbeddingModel(AIModel):
    model_type = ModelType.TEXT_EMBEDDING

    async def _get_context_size(self, model: str, credentials: dict[str, Any]) -> int:
        properties = await self._model_properties(model, credentials)
        return properties.get(ModelPropertyKey.CONTEXT_SIZE, 1000)

    async def _get_max_chunks(self, model: str, credentials: dict[str, Any]) -> int:
        properties = await self._model_properties(model, credentials)
        return properties.get(ModelPropertyKey.MAX_CHUNKS, 1)

    @final
    async def invoke(
        self,
        *,
        model: str,
        credentials: dict[str, Any],
        texts: list[str],
        input_type: EmbeddingInputType = EmbeddingInputType.DOCUMENT,
        user_id: str | None = None,
    ) -> TextEmbeddingResult:
        with self.invoke_errors():
            return await self._invoke(
                EmbeddingRequest(model, credentials, texts, user_id, input_type)
            )

    async def _invoke(self, request: EmbeddingRequest) -> TextEmbeddingResult:
        raise NotImplementedError

    @final
    async def invoke_multimodal(
        self,
        *,
        model: str,
        credentials: dict[str, Any],
        documents: list[MultiModalContent],
        input_type: EmbeddingInputType = EmbeddingInputType.DOCUMENT,
        user_id: str | None = None,
    ) -> MultiModalEmbeddingResult:
        with self.invoke_errors(multimodal=True):
            return await self._invoke_multimodal(
                MultimodalEmbeddingRequest(
                    model, credentials, documents, user_id, input_type
                )
            )

    async def _invoke_multimodal(
        self, request: MultimodalEmbeddingRequest
    ) -> MultiModalEmbeddingResult:
        msg = (
            f"{type(self).__name__} does not implement `_invoke_multimodal`. "
            "Implement this method to support multimodal embeddings."
        )
        raise NotImplementedError(msg)

    async def get_num_tokens(
        self, model: str, credentials: dict[str, Any], texts: list[str]
    ) -> list[int]:
        del model, credentials
        if not texts:
            return []
        if not self._uses_default_gpt2_tokens():
            return [await self._get_num_tokens_by_gpt2(text) for text in texts]

        def count_all() -> list[int]:
            encoding = tiktoken.get_encoding("gpt2")
            return [count_text_tokens(text, encoding=encoding) for text in texts]

        return await workers.run_blocking(count_all)


class RerankDocument(BaseModel):
    index: int
    text: str
    score: float


class RerankResult(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    model: str
    docs: list[RerankDocument]


class MultiModalRerankResult(RerankResult):
    """Ranked documents with indexes into the original multimodal input."""


class RerankModel(AIModel):
    model_type = ModelType.RERANK

    @final
    async def invoke(
        self,
        *,
        model: str,
        credentials: dict[str, Any],
        query: str,
        docs: list[str],
        score_threshold: float | None = None,
        top_n: int | None = None,
        user_id: str | None = None,
    ) -> RerankResult:
        with self.invoke_errors():
            return await self._invoke(
                RerankRequest(
                    model, credentials, query, docs, score_threshold, top_n, user_id
                )
            )

    async def _invoke(self, request: RerankRequest) -> RerankResult:
        raise NotImplementedError

    @final
    async def invoke_multimodal(
        self,
        *,
        model: str,
        credentials: dict[str, Any],
        query: MultiModalContent,
        docs: Sequence[MultiModalContent],
        score_threshold: float | None = None,
        top_n: int | None = None,
        user_id: str | None = None,
    ) -> MultiModalRerankResult:
        with self.invoke_errors(multimodal=True):
            return await self._invoke_multimodal(
                MultimodalRerankRequest(
                    model, credentials, query, docs, score_threshold, top_n, user_id
                )
            )

    async def _invoke_multimodal(
        self, request: MultimodalRerankRequest
    ) -> MultiModalRerankResult:
        msg = (
            f"{type(self).__name__} does not implement `_invoke_multimodal`. "
            "Implement this method to support multimodal rerank invocations."
        )
        raise NotImplementedError(msg)


type AudioChunk = bytes | bytearray | memoryview

_AUDIO_MIME_TYPES = {
    "aac": "audio/aac",
    "mp3": "audio/mpeg",
    "mp4": "audio/mp4",
    "ogg": "audio/ogg",
    "wav": "audio/wav",
}


class TTSModel(AIModel):
    model_type = ModelType.TTS

    async def _get_model_default_voice(
        self, model: str, credentials: dict[str, Any]
    ) -> object | None:
        return (await self._model_properties(model, credentials)).get(
            ModelPropertyKey.DEFAULT_VOICE
        )

    async def _get_model_word_limit(
        self, model: str, credentials: dict[str, Any]
    ) -> int | None:
        return (await self._model_properties(model, credentials)).get(
            ModelPropertyKey.WORD_LIMIT
        )

    async def _get_model_audio_type(
        self, model: str, credentials: dict[str, Any]
    ) -> str | None:
        return (await self._model_properties(model, credentials)).get(
            ModelPropertyKey.AUDIO_TYPE
        )

    async def _get_model_workers_limit(
        self, model: str, credentials: dict[str, Any]
    ) -> int | None:
        return (await self._model_properties(model, credentials)).get(
            ModelPropertyKey.MAX_WORKERS
        )

    @staticmethod
    def _split_text_into_sentences(
        org_text: str, max_length: int = 2000, pattern: str = r"[。.!?]"
    ) -> Iterator[str]:
        if max_length <= 0:
            msg = "max_length must be greater than 0"
            raise ValueError(msg)
        punctuation = re.compile(pattern)
        start = 0
        while start < len(org_text):
            end = min(start + max_length, len(org_text))
            if end < len(org_text):
                boundaries = (
                    m.end() for m in punctuation.finditer(org_text, start, end)
                )
                end = max((p for p in boundaries if p > start), default=end)
            yield org_text[start:end]
            start = end

    @staticmethod
    def _get_file_name(file_content: str) -> str:
        namespace = uuid.UUID("a5da6ef9-b303-596f-8e88-bf8fa40f4b31")
        return str(
            uuid.uuid5(namespace, hashlib.sha256(file_content.encode()).hexdigest())
        )

    @final
    def invoke(
        self,
        *,
        model: str,
        credentials: dict[str, Any],
        content_text: str,
        voice: str,
        tenant_id: str,
        user_id: str | None = None,
    ) -> AsyncGenerator[AudioChunk, None]:
        request = TTSRequest(
            model, tenant_id, credentials, content_text, voice, user_id
        )
        return stream_model_errors(
            self,
            lambda: self._invoke(request),
            state=self._active_invocation(),
        )

    def _invoke(
        self, request: TTSRequest
    ) -> AsyncGenerator[AudioChunk, None] | Awaitable[AudioChunk]:
        raise NotImplementedError

    async def get_tts_model_mime_type(
        self, model: str, credentials: dict[str, Any]
    ) -> str | None:
        audio_type = await self._get_model_audio_type(model, credentials)
        return _AUDIO_MIME_TYPES.get(audio_type) if audio_type else None

    async def get_tts_model_voices(
        self, model: str, credentials: dict[str, Any], language: str | None = None
    ) -> list[dict[str, str]] | None:
        properties = await self._model_properties(model, credentials)
        if ModelPropertyKey.VOICES not in properties:
            return None
        return [
            {"name": voice["name"], "value": voice["mode"]}
            for voice in properties[ModelPropertyKey.VOICES]
            if not language or language in (voice.get("language") or ())
        ]


class Speech2TextModel(AIModel):
    model_type = ModelType.SPEECH2TEXT

    def _get_demo_file_path(self) -> str:
        return str(Path(__file__).with_name("audio.mp3"))

    @final
    async def invoke(
        self,
        *,
        model: str,
        credentials: dict[str, Any],
        file: IO[bytes],
        user_id: str | None = None,
    ) -> str:
        with self.invoke_errors():
            return await self._invoke(SpeechRequest(model, credentials, file, user_id))

    async def _invoke(self, request: SpeechRequest) -> str:
        raise NotImplementedError


class ModerationModel(AIModel):
    model_type = ModelType.MODERATION

    @final
    async def invoke(
        self,
        *,
        model: str,
        credentials: dict[str, Any],
        text: str,
        user_id: str | None = None,
    ) -> bool:
        with self.invoke_errors():
            return await self._invoke(
                ModerationRequest(model, credentials, text, user_id)
            )

    async def _invoke(self, request: ModerationRequest) -> bool:
        raise NotImplementedError

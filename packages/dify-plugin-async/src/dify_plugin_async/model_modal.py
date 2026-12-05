import hashlib
import re
import uuid
from abc import abstractmethod
from collections.abc import AsyncGenerator, Awaitable, Sequence
from contextlib import aclosing
from decimal import Decimal
from enum import Enum, StrEnum
from inspect import isawaitable
from pathlib import Path
from typing import IO, ClassVar

from pydantic import BaseModel

from .model import AIModel
from .model_schema import ModelType


class EmbeddingInputType(Enum):
    DOCUMENT = "document"
    QUERY = "query"


class MultiModalContentType(StrEnum):
    TEXT = "text"
    IMAGE = "image"


class MultiModalContent(BaseModel):
    content: str
    content_type: MultiModalContentType


class EmbeddingUsage(BaseModel):
    tokens: int
    total_tokens: int
    unit_price: Decimal
    price_unit: Decimal
    total_price: Decimal
    currency: str
    latency: float


class TextEmbeddingResult(BaseModel):
    model: str
    embeddings: list[list[float]]
    usage: EmbeddingUsage


class MultiModalEmbeddingResult(TextEmbeddingResult):
    """Embedding vectors in the order of the supplied multimodal documents."""


class TextEmbeddingModel(AIModel):
    model_type: ClassVar[ModelType] = ModelType.TEXT_EMBEDDING

    async def _get_context_size(self, model: str, credentials: dict) -> int:
        properties = await self._model_properties(model, credentials)
        return properties.get("context_size", 1000)

    async def _get_max_chunks(self, model: str, credentials: dict) -> int:
        properties = await self._model_properties(model, credentials)
        return properties.get("max_chunks", 1)

    async def invoke(
        self,
        *,
        model: str,
        credentials: dict,
        texts: list[str],
        input_type: EmbeddingInputType = EmbeddingInputType.DOCUMENT,
        user_id: str | None = None,
    ) -> TextEmbeddingResult:
        with self.invoke_errors():
            return await self._invoke(model, credentials, texts, user_id, input_type)

    async def _invoke(
        self,
        model: str,
        credentials: dict,
        texts: list[str],
        user: str | None = None,
        input_type: EmbeddingInputType = EmbeddingInputType.DOCUMENT,
    ) -> TextEmbeddingResult:
        raise NotImplementedError

    async def invoke_multimodal(
        self,
        *,
        model: str,
        credentials: dict,
        documents: list[MultiModalContent],
        input_type: EmbeddingInputType = EmbeddingInputType.DOCUMENT,
        user_id: str | None = None,
    ) -> MultiModalEmbeddingResult:
        with self.invoke_errors(multimodal=True):
            return await self._invoke_multimodal(
                model, credentials, documents, user_id, input_type
            )

    async def _invoke_multimodal(
        self,
        model: str,
        credentials: dict,
        documents: list[MultiModalContent],
        user: str | None = None,
        input_type: EmbeddingInputType = EmbeddingInputType.DOCUMENT,
    ) -> MultiModalEmbeddingResult:
        msg = (
            f"{type(self).__name__} does not implement `_invoke_multimodal`. "
            "Implement this method to support multimodal embeddings."
        )
        raise NotImplementedError(msg)

    @abstractmethod
    async def get_num_tokens(
        self, model: str, credentials: dict, texts: list[str]
    ) -> list[int]: ...


class RerankDocument(BaseModel):
    index: int
    text: str
    score: float


class RerankResult(BaseModel):
    model: str
    docs: list[RerankDocument]


class MultiModalRerankResult(RerankResult):
    """Ranked documents with indexes into the original multimodal input."""


class RerankModel(AIModel):
    model_type: ClassVar[ModelType] = ModelType.RERANK

    async def invoke(
        self,
        *,
        model: str,
        credentials: dict,
        query: str,
        docs: list[str],
        score_threshold: float | None = None,
        top_n: int | None = None,
        user_id: str | None = None,
    ) -> RerankResult:
        with self.invoke_errors():
            return await self._invoke(
                model, credentials, query, docs, score_threshold, top_n, user_id
            )

    async def _invoke(
        self,
        model: str,
        credentials: dict,
        query: str,
        docs: list[str],
        score_threshold: float | None = None,
        top_n: int | None = None,
        user: str | None = None,
    ) -> RerankResult:
        raise NotImplementedError

    async def invoke_multimodal(
        self,
        *,
        model: str,
        credentials: dict,
        query: MultiModalContent,
        docs: list[MultiModalContent],
        score_threshold: float | None = None,
        top_n: int | None = None,
        user_id: str | None = None,
    ) -> MultiModalRerankResult:
        with self.invoke_errors(multimodal=True):
            return await self._invoke_multimodal(
                model, credentials, query, docs, score_threshold, top_n, user_id
            )

    async def _invoke_multimodal(
        self,
        model: str,
        credentials: dict,
        query: MultiModalContent,
        docs: Sequence[MultiModalContent],
        score_threshold: float | None = None,
        top_n: int | None = None,
        user: str | None = None,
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
    model_type: ClassVar[ModelType] = ModelType.TTS

    async def _get_model_default_voice(
        self, model: str, credentials: dict
    ) -> object | None:
        return (await self._model_properties(model, credentials)).get("default_voice")

    async def _get_model_word_limit(self, model: str, credentials: dict) -> int | None:
        return (await self._model_properties(model, credentials)).get("word_limit")

    async def _get_model_audio_type(self, model: str, credentials: dict) -> str | None:
        return (await self._model_properties(model, credentials)).get("audio_type")

    async def _get_model_workers_limit(
        self, model: str, credentials: dict
    ) -> int | None:
        return (await self._model_properties(model, credentials)).get("max_workers")

    @staticmethod
    def _split_text_into_sentences(
        org_text: str, max_length: int = 2000, pattern: str = r"[。.!?]"
    ) -> list[str]:
        if max_length <= 0:
            msg = "max_length must be greater than 0"
            raise ValueError(msg)
        punctuation = re.compile(pattern)
        parts = []
        start = 0
        while start < len(org_text):
            end = min(start + max_length, len(org_text))
            if end < len(org_text):
                boundaries = (
                    m.end() for m in punctuation.finditer(org_text, start, end)
                )
                end = max((p for p in boundaries if p > start), default=end)
            parts.append(org_text[start:end])
            start = end
        return parts

    @staticmethod
    def _get_file_name(file_content: str) -> str:
        namespace = uuid.UUID("a5da6ef9-b303-596f-8e88-bf8fa40f4b31")
        return str(
            uuid.uuid5(namespace, hashlib.sha256(file_content.encode()).hexdigest())
        )

    def invoke(
        self,
        *,
        model: str,
        credentials: dict,
        content_text: str,
        voice: str,
        tenant_id: str,
        user_id: str | None = None,
    ) -> AsyncGenerator[AudioChunk, None] | Awaitable[AudioChunk]:
        async def stream() -> AsyncGenerator[AudioChunk, None]:
            with self.invoke_errors():
                audio = self._invoke(
                    model=model,
                    tenant_id=tenant_id,
                    credentials=credentials,
                    user=user_id,
                    content_text=content_text,
                    voice=voice,
                )
                if isawaitable(audio):
                    yield await audio
                else:
                    async with aclosing(audio) as chunks:
                        async for chunk in chunks:
                            yield chunk

        return stream()

    def _invoke(
        self,
        model: str,
        tenant_id: str,
        credentials: dict,
        content_text: str,
        voice: str,
        user: str | None = None,
    ) -> AsyncGenerator[AudioChunk, None] | Awaitable[AudioChunk]:
        raise NotImplementedError

    async def get_tts_model_mime_type(
        self, model: str, credentials: dict
    ) -> str | None:
        audio_type = await self._get_model_audio_type(model, credentials)
        return _AUDIO_MIME_TYPES.get(audio_type) if audio_type else None

    async def get_tts_model_voices(
        self, model: str, credentials: dict, language: str | None = None
    ) -> list[dict] | None:
        properties = await self._model_properties(model, credentials)
        if "voices" not in properties:
            return None
        return [
            {"name": voice["name"], "value": voice["mode"]}
            for voice in properties["voices"]
            if not language or language in voice.get("language")
        ]


class Speech2TextModel(AIModel):
    model_type: ClassVar[ModelType] = ModelType.SPEECH2TEXT

    def _get_demo_file_path(self) -> str:
        return str(Path(__file__).with_name("audio.mp3"))

    async def invoke(
        self,
        *,
        model: str,
        credentials: dict,
        file: IO[bytes],
        user_id: str | None = None,
    ) -> str:
        with self.invoke_errors():
            return await self._invoke(model, credentials, file, user_id)

    async def _invoke(
        self, model: str, credentials: dict, file: IO[bytes], user: str | None = None
    ) -> str:
        raise NotImplementedError


class ModerationModel(AIModel):
    model_type: ClassVar[ModelType] = ModelType.MODERATION

    async def invoke(
        self, *, model: str, credentials: dict, text: str, user_id: str | None = None
    ) -> bool:
        with self.invoke_errors():
            return await self._invoke(model, credentials, text, user_id)

    async def _invoke(
        self, model: str, credentials: dict, text: str, user: str | None = None
    ) -> bool:
        raise NotImplementedError

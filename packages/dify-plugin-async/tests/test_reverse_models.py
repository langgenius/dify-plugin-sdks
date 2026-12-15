import asyncio
from binascii import Error as HexError
from io import BytesIO
from threading import Event, get_ident

import pytest
from pydantic import ValidationError

from dify_plugin_async import (
    EmbeddingInputType,
    ModerationModelConfig,
    MultiModalContent,
    MultiModalEmbeddingModelConfig,
    MultiModalEmbeddingResult,
    MultiModalRerankModelConfig,
    MultiModalRerankResult,
    RerankModelConfig,
    RerankResult,
    Speech2TextModelConfig,
    TextEmbeddingModelConfig,
    TextEmbeddingResult,
    TTSModelConfig,
)

from .sessions import daemon

pytestmark = pytest.mark.anyio
MODEL = {"provider": "provider", "model": "requested"}
VOICE = TTSModelConfig(**MODEL, voice="voice")
TEXT = {"content": "你好", "content_type": "text"}
IMAGE = {"content": "data:image/png;base64,AA==", "content_type": "image"}


def test_reverse_config_checks_the_selected_action_and_hides_invalid_content() -> None:
    config = TextEmbeddingModelConfig.model_validate({
        **MODEL,
        "model_type": "text-embedding",
    })
    assert config == TextEmbeddingModelConfig(**MODEL)
    with pytest.raises(ValidationError, match="model_type"):
        TextEmbeddingModelConfig.model_validate({**MODEL, "model_type": "tts"})
    with pytest.raises(ValidationError) as caught:
        MultiModalContent.model_validate({"content": "private"})
    assert "private" not in str(caught.value)


async def test_summary_counts_characters_and_accepts_an_empty_reply() -> None:
    with daemon({"summary": ""}, "unread") as (session, calls):
        text = "文" * 1023
        assert await session.model.system_summary(text, "") == text
        assert not calls
        summary = await session.model.system_summary(text + "字", "short")
        assert isinstance(summary, str)
        assert not summary
        assert calls == [
            ("system_summary", {"text": text + "字", "instruction": "short"})
        ]


async def test_embeddings_preserve_usage_and_serialize_documents() -> None:
    response = {
        "model": "resolved",
        "embeddings": [[0.5, -1.0], [0.2, 0.0]],
        "usage": {
            "tokens": 5,
            "total_tokens": 5,
            "unit_price": "0.1",
            "price_unit": "0.001",
            "total_price": "0.0005",
            "currency": "USD",
            "latency": 0.25,
        },
    }
    texts = ["one", "你好"]
    model = {**MODEL, "model_type": "text-embedding"}
    with daemon(response, "unread") as (session, calls):
        result = await session.model.text_embedding(
            TextEmbeddingModelConfig(**MODEL), texts
        )
        assert result == TextEmbeddingResult.model_validate(response)
        multimodal = await session.model.multimodal_embedding(
            MultiModalEmbeddingModelConfig(**MODEL, tenant_id="tenant"),
            [MultiModalContent.model_validate(TEXT), IMAGE],
            EmbeddingInputType.DOCUMENT,
        )
        assert multimodal == MultiModalEmbeddingResult.model_validate(response)
        assert calls == [
            ("text_embedding", {**model, "texts": texts, "input_type": "query"}),
            (
                "multimodal_embedding",
                {
                    **model,
                    "tenant_id": "tenant",
                    "documents": [TEXT, IMAGE],
                    "input_type": "document",
                },
            ),
        ]


async def test_rerank_preserves_indexes_zero_and_null_options() -> None:
    response = {
        "model": "resolved",
        "docs": [{"index": 1, "text": "second", "score": 0.99}],
    }
    model = {**MODEL, "model_type": "rerank"}
    with daemon(response) as (session, calls):
        result = await session.model.rerank(
            RerankModelConfig(**MODEL, score_threshold=0, top_n=1),
            ["first", "second"],
            "query",
        )
        assert result == RerankResult.model_validate(response)
        multimodal = await session.model.multimodal_rerank(
            MultiModalRerankModelConfig(**MODEL),
            TEXT,
            [TEXT, MultiModalContent.model_validate(IMAGE)],
        )
        assert multimodal == MultiModalRerankResult.model_validate(response)
        assert calls == [
            (
                "rerank",
                {
                    **model,
                    "score_threshold": 0,
                    "top_n": 1,
                    "query": "query",
                    "docs": ["first", "second"],
                },
            ),
            (
                "multimodal_rerank",
                {
                    **model,
                    "score_threshold": None,
                    "top_n": None,
                    "query": TEXT,
                    "docs": [TEXT, IMAGE],
                },
            ),
        ]


async def test_moderation_returns_the_first_boolean() -> None:
    with daemon({"result": False}, {"result": True}) as (session, calls):
        assert (
            await session.model.moderation(ModerationModelConfig(**MODEL), "文")
            is False
        )
        assert calls == [
            ("moderation", {**MODEL, "model_type": "moderation", "text": "文"})
        ]


async def test_speech_reads_from_the_cursor_in_a_worker() -> None:
    owner = get_ident()

    class Audio(BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            assert get_ident() != owner
            assert size is not None
            assert size > 0
            return super().read(min(size, 2))

    audio = Audio(b"prefix\x00\xff\x80")
    audio.seek(6)
    with daemon({"result": ""}) as (session, calls):
        text = await session.model.speech2text(Speech2TextModelConfig(**MODEL), audio)
        assert isinstance(text, str)
        assert not text
        assert not audio.closed
        assert calls == [
            ("speech2text", {**MODEL, "model_type": "speech2text", "file": "00ff80"})
        ]


async def test_speech_rejects_oversized_audio_without_reading_it_all() -> None:
    audio = BytesIO(b"a" * 8192)
    with daemon() as (session, calls):
        with pytest.raises(ValueError, match="frame limit"):
            await session.model.speech2text(Speech2TextModelConfig(**MODEL), audio)
        assert audio.tell() < 8192
        assert not calls


async def test_cancelling_speech_waits_for_only_the_current_read() -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = Event()

    class Paused(BytesIO):
        def read(self, _size: int | None = -1, /) -> bytes:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(timeout=5)
            return super().read(1)

    with daemon() as (session, calls), Paused(b"ab") as audio:
        task = asyncio.create_task(
            session.model.speech2text(Speech2TextModelConfig(**MODEL), audio)
        )
        try:
            await started.wait()
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert audio.tell() == 1
        assert not calls


async def test_tts_starts_on_iteration_and_releases_unread_audio() -> None:
    with daemon({"result": "00ff", "mime_type": "audio/mpeg"}, {"result": ""}) as (
        session,
        calls,
    ):
        async with session.model.tts(VOICE, "unused"):
            pass
        async with session.model.tts(VOICE, "你好") as chunks:
            assert not calls
            assert await anext(chunks) == b"\x00\xff"
        assert calls == [
            (
                "tts",
                {
                    **MODEL,
                    "model_type": "tts",
                    "voice": "voice",
                    "content_text": "你好",
                },
            )
        ]
        async with session.model.tts(VOICE, "again") as chunks:
            assert [part async for part in chunks] == [b"\x00\xff", b""]
    with daemon() as (session, _):
        async with session.model.tts(VOICE, "empty") as chunks:
            assert [part async for part in chunks] == []


async def test_tts_closes_on_cancellation_during_the_next_read() -> None:
    reading = asyncio.Event()
    with daemon({"result": "01"}, end=False) as (session, _):

        async def listen() -> None:
            async with session.model.tts(VOICE, "text") as chunks:
                assert await anext(chunks) == b"\x01"
                reading.set()
                await anext(chunks)

        task = asyncio.create_task(listen())
        await reading.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_model_failures_close_pending_requests() -> None:
    with daemon() as (session, _):
        with pytest.raises(Exception, match=r"^No response from summary$"):
            await session.model.system_summary("x", "", min_summarize_length=1)
        with pytest.raises(Exception, match=r"^No response from text embedding$"):
            await session.model.text_embedding(TextEmbeddingModelConfig(**MODEL), ["x"])
    with daemon({"result": "private value"}) as (session, _):
        with pytest.raises(Exception, match=r"^Failed to parse response:") as error:
            await session.model.moderation(ModerationModelConfig(**MODEL), "text")
        assert "private value" not in str(error.value)
    with (
        daemon("unavailable") as (session, _),
        pytest.raises(Exception, match=r"^unavailable$"),
    ):
        await session.model.moderation(ModerationModelConfig(**MODEL), "text")
    with daemon({"result": "invalid"}) as (session, _):
        async with session.model.tts(VOICE, "text") as chunks:
            with pytest.raises(HexError):
                await anext(chunks)

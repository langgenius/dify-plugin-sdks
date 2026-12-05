import asyncio
import binascii
import pathlib
import threading
from collections.abc import AsyncGenerator
from contextlib import aclosing
from inspect import isawaitable
from typing import IO
from unittest.mock import Mock

import pytest
from anyio import Path

from dify_plugin_async import audio
from dify_plugin_async.errors import InvokeError
from dify_plugin_async.model import ModelProvider
from dify_plugin_async.model_actions import Models
from dify_plugin_async.model_modal import AudioChunk, TTSModel
from dify_plugin_async.session import Session

from .plugin.contract.models.modal import ContractRerank, ContractTTS

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("content", "suffix"),
    [
        (b"", ".mp3"),
        (b"RIFF\xff\x00\xfe\x00WAVE\x80", ".wav"),
        (b"RIFF\xff\x00\xfe\x00AVI ", ".mp3"),
        (b"OggS\0", ".ogg"),
        (b"OggSftypmp42", ".ogg"),
        (b"fLaC\xff", ".flac"),
        (b"\0\0\0\x18ftypM4A ", ".m4a"),
        (b"\0\0\0\x18ftypmp42", ".mp4"),
        (b"\0\0\0\x18ftypavif", ".mp3"),
        (bytes.fromhex("1a45dfa389ec804282847765626d"), ".webm"),
        (bytes.fromhex("1a45dfa387428284776562"), ".mp3"),
        (bytes.fromhex("1a45dfa389ec874282847765626d"), ".mp3"),
    ],
)
async def test_speech_file_exists_only_during_invocation(
    content: bytes, suffix: str
) -> None:
    async with audio.speech_file(content.hex().upper()) as file:
        path = Path(file.name)
        assert path.suffix == suffix
        assert file.tell() == 0
        assert file.read() == content
        assert await path.read_bytes() == content
    assert file.closed
    assert not await path.exists()


@pytest.mark.parametrize(
    "encoded",
    [
        "0",
        "ff 00",
        "gg",
        pytest.param("00" * (audio._HEX_CHUNK_CHARS // 2) + "gg", id="invalid-tail"),
    ],
)
async def test_speech_file_preserves_invalid_hex_error(
    encoded: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    with pytest.raises(binascii.Error):
        async with audio.speech_file(encoded):
            pytest.fail("Invalid audio reached the speech hook")
    assert [path async for path in Path(tmp_path).iterdir()] == []


async def test_cancelling_speech_preparation_closes_file_after_worker_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    writing = asyncio.Event()
    finish_write = threading.Event()
    files: list[IO[bytes]] = []
    write_hex = audio._write_hex

    def slow_write(file: IO[bytes], encoded: str) -> None:
        files.append(file)
        loop.call_soon_threadsafe(writing.set)
        if not finish_write.wait(timeout=5):
            raise TimeoutError
        write_hex(file, encoded)

    monkeypatch.setattr(audio, "_write_hex", slow_write)
    monkeypatch.setattr(audio, "_HEX_CHUNK_CHARS", 2)

    async def invoke() -> None:
        async with audio.speech_file("ff00ff"):
            pytest.fail("Cancelled request reached the speech hook")

    request = asyncio.create_task(invoke())
    try:
        await writing.wait()
        request.cancel()
        await asyncio.sleep(0)
        assert not files[0].closed
        assert await Path(files[0].name).is_file()
        request.cancel()
    finally:
        finish_write.set()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert len(files) == 1
    assert files[0].closed
    assert not await Path(files[0].name).exists()


async def test_declared_voices_preserve_order_empty_and_absent() -> None:
    properties = {
        "list": {
            "voices": [
                {"name": "Two", "mode": "v2", "language": ["fr", "en"]},
                {"name": "One", "mode": "v1", "language": ["fr"]},
            ]
        },
        "empty": {"voices": []},
        "unknown": {"audio_type": "raw"},
    }
    model = ContractTTS.from_declarations([
        {"model": name, "model_type": "tts", "model_properties": values}
        for name, values in properties.items()
    ])
    assert await model.get_tts_model_voices("list", {}, "fr") == [
        {"name": "Two", "value": "v2"},
        {"name": "One", "value": "v1"},
    ]
    assert await model.get_tts_model_voices("list", {}, "en") == [
        {"name": "Two", "value": "v2"}
    ]
    assert await model.get_tts_model_voices("list", {}, "de") == []
    assert await model.get_tts_model_voices("empty", {}) == []
    assert await model.get_tts_model_voices("unknown", {}) is None
    assert await model.get_tts_model_mime_type("unknown", {}) is None


def invoke_tts(model: TTSModel) -> AsyncGenerator[dict, None]:
    provider = Mock(spec=ModelProvider)
    provider.get_model_instance.return_value = model
    registry = Models()
    registry.providers["probe"] = provider
    return registry.dispatch(
        Mock(spec=Session),
        {
            "type": "model",
            "action": "invoke_tts",
            "model_type": "tts",
            "provider": "probe",
            "model": "say",
            "credentials": {},
            "voice": "V",
            "user_id": "user",
            "tenant_id": "tenant",
            "content_text": "",
        },
    )


@pytest.mark.parametrize("constructor", [bytes, bytearray, memoryview])
async def test_empty_audio_is_one_frame_without_unknown_mime(
    constructor: type[bytes] | type[bytearray] | type[memoryview],
) -> None:
    class Single(TTSModel):
        async def invoke(self, **_kwargs: object) -> AudioChunk:
            return constructor(b"")

    frames = [frame async for frame in invoke_tts(Single())]
    assert frames == [{"result": ""}]


async def test_audio_stream_closes_after_early_exit_and_preserves_chunk_order() -> None:
    closed = asyncio.Event()

    class Stream(TTSModel):
        async def invoke(self, **_kwargs: object) -> AsyncGenerator[AudioChunk, None]:
            try:
                yield memoryview(b"\x00\xff")
                yield bytearray()
                yield b"\x80"
            finally:
                closed.set()

    model = Stream.from_declarations([
        {"model": "say", "model_type": "tts", "model_properties": {"audio_type": "wav"}}
    ])
    async with aclosing(invoke_tts(model)) as frames:
        assert await anext(frames) == {"result": "00ff", "mime_type": "audio/wav"}
    assert closed.is_set()
    assert [frame async for frame in invoke_tts(model)] == [
        {"result": "00ff", "mime_type": "audio/wav"},
        {"result": "", "mime_type": "audio/wav"},
        {"result": "80", "mime_type": "audio/wav"},
    ]


async def test_direct_model_invocation_translates_provider_errors() -> None:
    with pytest.raises(InvokeError, match="list index out of range"):
        await ContractRerank().invoke(model="rank", credentials={}, query="Q", docs=[])


async def test_published_tts_hook_is_lazy_and_maps_errors_after_first_chunk() -> None:
    calls = []
    closed = asyncio.Event()

    class Speech(TTSModel):
        def _invoke(
            self, *args: object, **kwargs: object
        ) -> AsyncGenerator[AudioChunk, None]:
            calls.append((args, kwargs))

            async def chunks() -> AsyncGenerator[AudioChunk, None]:
                try:
                    yield b"a"
                    await asyncio.sleep(0)
                    msg = "speech interrupted"
                    raise ValueError(msg)
                finally:
                    closed.set()

            return chunks()

    params = {
        "model": "say",
        "credentials": {},
        "content_text": "Hi",
        "voice": "V",
        "tenant_id": "tenant",
        "user_id": "alice",
    }
    model = Speech()
    untouched = model.invoke(**params)
    assert not isawaitable(untouched)
    await untouched.aclose()
    assert calls == []

    stream = model.invoke(**params)
    assert not isawaitable(stream)
    async with aclosing(stream) as chunks:
        assert await anext(chunks) == b"a"
        with pytest.raises(InvokeError, match="speech interrupted"):
            await anext(chunks)
    assert closed.is_set()
    assert calls == [
        (
            (),
            {
                "model": "say",
                "credentials": {},
                "content_text": "Hi",
                "voice": "V",
                "tenant_id": "tenant",
                "user": "alice",
            },
        )
    ]

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncGenerator, AsyncIterator
from unittest.mock import Mock

import httpx2
import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from pydantic import ValidationError

from dify_plugin_async import (
    CredentialType,
    DifyPluginEnv,
    Session,
    Tool,
    ToolMessage,
    ToolRuntime,
    audio,
)
from dify_plugin_async import openai_compatible as oai
from dify_plugin_async.errors import StorageInvocationError
from dify_plugin_async.file import FileType, FileUpload, InputFile, file_parameter
from dify_plugin_async.frames import (
    Frame,
    FrameBudget,
    SessionMessage,
    encode_frame,
    session_message,
)
from dify_plugin_async.session import BufferBudget, use_session

pytestmark = pytest.mark.anyio


def _session(
    config: DifyPluginEnv, sent: asyncio.Queue[SessionMessage] | None = None
) -> Session:
    return Session(
        Frame(event="request", session_id="s", data={}),
        sent.put if sent is not None else asyncio.Queue().put,
        config,
        BufferBudget(1024),
    )


async def test_model_response_byte_limit() -> None:
    session = _session(DifyPluginEnv(MAX_MODEL_RESPONSE_BYTES=10))
    response = httpx2.Response(200, content=b"x" * 100)
    with use_session(session), pytest.raises(ValueError, match="byte limit"):
        await anext(oai.iter_body(response))


async def test_pending_reverse_limit_prevents_a_second_send() -> None:
    sent: asyncio.Queue[SessionMessage] = asyncio.Queue()
    session = _session(DifyPluginEnv(MAX_PENDING_INVOCATIONS=1), sent)
    first = asyncio.create_task(session.storage.get("a"))
    try:
        await sent.get()
        with pytest.raises(BufferError, match="Too many pending reverse invocations"):
            await session.storage.get("b")
        assert sent.empty()
    finally:
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first


async def test_reverse_reply_timeout_identifies_the_operation() -> None:
    session = _session(DifyPluginEnv(MAX_INVOCATION_TIMEOUT=0.02))
    with pytest.raises(TimeoutError, match="Timed out waiting for a storage response"):
        await session.storage.get("a")


def _file_response(
    monkeypatch: pytest.MonkeyPatch, status: int, *chunks: bytes
) -> list[bytes]:
    read = []

    class Stream(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for chunk in chunks:
                read.append(chunk)
                yield chunk

    transport = httpx2.MockTransport(
        lambda _req: httpx2.Response(status, stream=Stream())
    )
    monkeypatch.setattr(
        "dify_plugin_async.file.request_client",
        lambda **_kw: httpx2.AsyncClient(transport=transport),
    )
    return read


async def test_input_file_stops_reading_at_the_byte_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = _file_response(monkeypatch, 200, b"12345", b"67890", b"excess")
    session = _session(DifyPluginEnv(MAX_INPUT_FRAME_BYTES=8))
    file = InputFile(type=FileType.DOCUMENT, url="https://files.example/a.txt")
    with use_session(session), pytest.raises(ValueError, match="byte limit"):
        await file.read()
    assert read == [b"12345", b"67890"]


async def test_direct_tool_file_uses_its_own_session_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Reader(Tool):
        async def _invoke(
            self, tool_parameters: dict
        ) -> AsyncGenerator[ToolMessage, None]:
            yield self.create_blob_message(await tool_parameters["file"].read())

    read = _file_response(monkeypatch, 200, b"123456789", b"excess")
    session = _session(DifyPluginEnv(MAX_INPUT_FRAME_BYTES=8))
    tool = Reader(ToolRuntime({}, CredentialType.API_KEY, None, None), session)
    file = InputFile(type=FileType.DOCUMENT, url="https://files.example/a.txt")
    with (
        use_session(_session(DifyPluginEnv())),
        pytest.raises(ValueError, match="byte limit"),
    ):
        await anext(tool.invoke({"file": file.model_dump()}))
    assert read == [b"123456789"]


@pytest.mark.parametrize("status", [200, 500])
async def test_upload_skips_body_unless_file_was_created(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    read = _file_response(monkeypatch, status, b"x" * 100_000)
    session = Mock(spec=Session)
    session.config = DifyPluginEnv(MAX_INPUT_FRAME_BYTES=8)
    session.first.return_value = {"url": "https://files.example/upload"}
    with pytest.raises(ValueError, match=f"File upload returned HTTP {status}"):
        await FileUpload(session).upload("a.txt", b"hi", "text/plain")
    assert read == []


def test_file_parameter_errors_hide_the_url() -> None:
    with pytest.raises(ValidationError) as error:
        file_parameter({"type": "bad-type", "url": "https://secret.example"}, None)
    assert "secret.example" not in str(error.value)


@pytest.mark.parametrize(
    "header",
    [
        b"\x1a\x45\xdf\xa3\x00",
        b"\x1a\x45\xdf\xa3\x40",
        bytes.fromhex("1a45dfa386080000000100"),
        b"\x1a\x45\xdf\xa3\xff",
        bytes.fromhex("1a45dfa38b428288") + b"matroska",
    ],
)
def test_invalid_webm_header_uses_default_audio_suffix(header: bytes) -> None:
    assert audio._audio_suffix(header) == ".mp3"


@given(
    pattern=st.binary(min_size=1, max_size=256),
    size=st.integers(0, 16_384),
    sequence=st.integers(0, 999),
    limit=st.integers(256, 4096),
)
@example(pattern=bytes(range(256)), size=12_800, sequence=9, limit=512)
@example(pattern=b"x", size=8193, sequence=99, limit=256)
@example(pattern=b"x", size=0, sequence=0, limit=256)
def test_agent_preserves_data_in_a_forwarded_tool_end_chunk(
    pattern: bytes, size: int, sequence: int, limit: int
) -> None:
    content = (pattern * (size // len(pattern) + 1))[:size]
    final = ToolMessage.BlobChunkMessage(
        id="call",
        blob=content,
        sequence=sequence,
        end=True,
        total_length=len(content) + sequence,
    )
    message = ToolMessage(type="blob_chunk", message=final, meta={"name": "f"})
    budget = FrameBudget("agent", limit)
    frames = list(budget.agent_frames(message, {}))
    assert all(
        len(encode_frame(session_message("agent", "stream", frame))) <= limit
        and frame["meta"] == message.meta
        for frame in frames
    )
    payloads = [frame["message"] for frame in frames]
    assert [chunk["sequence"] for chunk in payloads] == list(
        range(sequence, sequence + len(payloads))
    )
    assert all(
        chunk["id"] == final.id and chunk["total_length"] == final.total_length
        for chunk in payloads
    )
    *parts, end = payloads
    assert end["end"]
    assert not end["blob"]
    assert all(not part["end"] for part in parts)
    assert (
        b"".join(base64.b64decode(part["blob"], validate=True) for part in parts)
        == content
    )
    assert final.blob == content
    assert final.end


async def test_storage_rejects_a_string_that_would_make_a_missing_key_truthy() -> None:
    async def send(message: SessionMessage) -> None:
        await asyncio.sleep(0)
        call = message["data"]["data"]
        session.deliver(
            {
                "event": "response",
                "message": "",
                "data": {"data": "false"},
                "backwards_request_id": call["backwards_request_id"],
            },
            100,
        )

    budget = BufferBudget(1000)
    session = Session(
        Frame(event="request", session_id="s", data={}), send, DifyPluginEnv(), budget
    )
    with pytest.raises(StorageInvocationError, match="expected bool"):
        await session.storage.exist("absent")
    assert not budget.used


@pytest.mark.parametrize("limit", [4096, 64 * 1024])
def test_reframing_interleaved_tool_files_keeps_sequences_per_file(limit: int) -> None:
    budget = FrameBudget("s", limit)
    offsets: dict[str, int] = {}

    def parts(file_id: str, sequence: int, data: bytes, *, end: bool) -> list[dict]:
        chunk = ToolMessage.BlobChunkMessage(
            id=file_id,
            sequence=sequence,
            blob=data,
            end=end,
            total_length=8194,
        )
        message = ToolMessage(type="blob_chunk", message=chunk)
        frames = list(budget.agent_frames(message, offsets))
        assert all(
            len(encode_frame(session_message("s", "stream", frame))) <= limit
            for frame in frames
        )
        return [frame["message"] for frame in frames]

    start = b"a" * 8193
    first = parts("one", 0, start, end=False)
    second = parts("two", 0, start, end=False)
    for name, frames in (("one", first), ("two", second)):
        frames.extend(parts(name, 1, b"b", end=True))
        assert [f["sequence"] for f in frames] == list(range(len(frames)))
        assert frames[-1]["end"]
        assert not frames[-1]["blob"]
        data = [base64.b64decode(f["blob"]) for f in frames if not f["end"]]
        assert all(len(block) <= 8192 for block in data)
        assert b"".join(data) == start + b"b"
    assert not offsets

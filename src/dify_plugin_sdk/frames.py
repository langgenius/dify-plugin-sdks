"""Daemon envelopes and wire size calculations for the stdio protocol."""

import json
import traceback
from collections.abc import Generator, Iterator, Mapping
from dataclasses import dataclass
from io import StringIO
from typing import Any, Literal, TypedDict
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from .errors import InvokeError, frame_limit_error
from .invoke_message import InvokeMessage, ToolInvokeMessage

type SessionEvent = Literal["stream", "invoke", "error", "end"]


class _SessionData(TypedDict):
    type: SessionEvent
    data: Mapping[str, object]


class SessionMessage(TypedDict):
    event: Literal["session"]
    session_id: str
    data: _SessionData


class ReverseCall(TypedDict):
    type: str
    backwards_request_id: str
    request: Mapping[str, object]


class _ErrorArgs(TypedDict, total=False):
    traceback: str
    description: str | None


class _ErrorDetails(TypedDict):
    error_type: str
    message: str
    args: _ErrorArgs


_PROTOCOL_JSON = TypeAdapter(Mapping[str, Any])
_BLOB_CHUNK_BYTES = 8192


class Frame(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    event: Literal["request", "backwards_response"]
    session_id: str = Field(min_length=1)
    data: dict[str, Any]
    conversation_id: str | None = None
    message_id: str | None = None
    app_id: str | None = None
    endpoint_id: str | None = None
    context: dict[str, Any] | None = None


def session_message(
    session_id: str, kind: SessionEvent, data: Mapping[str, object]
) -> SessionMessage:
    return {
        "event": "session",
        "session_id": session_id,
        "data": {"type": kind, "data": data},
    }


def encode_frame(message: Mapping[str, object]) -> bytes:
    if message.get("event") == "log":
        # The published stdio logger writes a single NDJSON line.
        return json.dumps(message, allow_nan=False).encode() + b"\n"
    return _PROTOCOL_JSON.dump_json(message) + b"\n\n"


def max_base64_raw(remaining: int) -> int:
    if remaining < 0:
        return -1
    return 3 * (remaining // 4)


def hex_chunks(
    chunk: bytes | bytearray | memoryview, max_raw: int
) -> Generator[str, None, None]:
    with memoryview(chunk).cast("B") as view:
        if not view:
            if max_raw < 0:
                raise frame_limit_error()
            yield ""
            return
        if max_raw < 1:
            raise frame_limit_error()
        if len(view) <= max_raw:
            yield view.hex()
            return
        for start in range(0, len(view), max_raw):
            yield view[start : start + max_raw].hex()


@dataclass(frozen=True, slots=True)
class FrameBudget:
    session_id: str
    limit: int

    def remaining(self, payload: Mapping[str, object]) -> int:
        empty = session_message(self.session_id, "stream", payload)
        return self.limit - len(encode_frame(empty))

    def hex_capacity(self, payload: Mapping[str, object]) -> int:
        return self.remaining(payload) // 2

    def _blob_chunk_size(
        self, total_length: int, template: Mapping[str, object], start: int
    ) -> int:
        limit = self.limit
        remaining = self.remaining(template)
        if total_length == 0:
            if remaining < 0:
                raise frame_limit_error(limit - remaining, limit)
            return _BLOB_CHUNK_BYTES
        digits = len(str(start))
        while True:
            max_raw = min(_BLOB_CHUNK_BYTES, max_base64_raw(remaining))
            if max_raw < 1:
                raise frame_limit_error(limit - remaining + 4, limit)
            # A wider sequence can shrink the payload enough to require more chunks.
            last_sequence = start + (total_length - 1) // max_raw
            needed_digits = len(str(last_sequence))
            if needed_digits <= digits:
                return max_raw
            remaining -= needed_digits - digits
            digits = needed_digits

    def message_frames(
        self, message: InvokeMessage, *, chunked: bool | None = None
    ) -> Iterator[dict[str, Any]]:
        use_chunks = (
            isinstance(message, ToolInvokeMessage) if chunked is None else chunked
        )
        if not use_chunks or not isinstance(message.message, InvokeMessage.BlobMessage):
            yield message.model_dump(mode="json")
            return
        blob = message.message.blob
        chunk = InvokeMessage.BlobChunkMessage(
            id=uuid4().hex, sequence=0, total_length=len(blob), blob=blob, end=True
        )
        yield from self._blob_frames(message, chunk)

    def agent_frames(
        self, message: InvokeMessage, offsets: dict[str, int]
    ) -> Iterator[dict[str, Any]]:
        """Reframe forwarded tool chunks to fit this connection's smaller limit."""
        chunk = message.message
        if not isinstance(chunk, InvokeMessage.BlobChunkMessage):
            yield from self.message_frames(message)
            return

        # Files may be interleaved. Track only the extra pieces of unfinished
        # files. The daemon reads no bytes from a chunk with end=True.
        extra = offsets.pop(chunk.id, 0)
        if extra:
            chunk = chunk.model_copy(update={"sequence": chunk.sequence + extra})
        emitted = 0
        for frame in self._blob_frames(message, chunk):
            yield frame
            emitted += 1
        if not chunk.end and extra + emitted > 1:
            offsets[chunk.id] = extra + emitted - 1

    def _blob_frames(
        self, message: InvokeMessage, chunk: InvokeMessage.BlobChunkMessage
    ) -> Iterator[dict[str, Any]]:
        meta = message.model_dump(mode="json", include={"meta"})["meta"]
        blob, start = chunk.blob, chunk.sequence

        def frame(sequence: int, part: bytes, *, end: bool) -> dict[str, Any]:
            piece = chunk.model_copy(
                update={"sequence": sequence, "blob": part, "end": end}
            )
            return {
                "type": "blob_chunk",
                "message": piece.model_dump(mode="json"),
                "meta": meta,
            }

        size = self._blob_chunk_size(
            len(blob), frame(start, b"", end=chunk.end and not blob), start
        )
        if not blob:
            yield frame(start, b"", end=chunk.end)
            return
        sequence = start
        for offset in range(0, len(blob), size):
            yield frame(sequence, blob[offset : offset + size], end=False)
            sequence += 1
        if chunk.end:
            yield frame(sequence, b"", end=True)


def _sanitize_utf8(text: str) -> str:
    return text.encode("utf-8", errors="replace").decode("utf-8")


def _error_traceback(error: BaseException, message: str, frame_limit: int) -> str:
    trace = StringIO()
    trace.write("Traceback (most recent call last):\n")
    groups = [iter((error,))]
    while groups:
        exc = next(groups[-1], None)
        if exc is None:
            groups.pop()
            continue
        indent = "  " * (len(groups) - 1)
        # Source lines, locals, and chained HTTP exceptions can contain credentials.
        stack = traceback.StackSummary.from_list([
            traceback.FrameSummary(
                frame.f_code.co_filename, line, frame.f_code.co_name, line=""
            )
            for frame, line in traceback.walk_tb(exc.__traceback__)
        ])
        for line in stack.format():
            trace.write(indent + line)
        name = type(exc).__name__
        trace.write(f"{indent}{name}\n" if indent else f"{name}: {message}\n")
        if trace.tell() > frame_limit:
            # The encoded frame will also exceed its byte limit.
            break
        if isinstance(exc, BaseExceptionGroup):
            groups.append(iter(exc.exceptions))
    return trace.getvalue()


def minimal_error_frame(session_id: str) -> SessionMessage:
    return session_message(
        session_id,
        "error",
        {"error_type": "Error", "message": "", "args": {}},
    )


def encode_checked(message: Mapping[str, object], limit: int) -> bytes:
    frame = encode_frame(message)
    if (size := len(frame)) > limit:
        del frame
        raise frame_limit_error(size, limit)
    return frame


def encode_error_and_end(session_id: str, error: BaseException, limit: int) -> bytes:
    """Bound each frame separately and commit both with one write."""
    summary = "Exception details exceed the configured frame limit"
    name = _sanitize_utf8(type(error).__name__)
    try:
        raw_message = str(error)
    except Exception:
        message = name
    else:
        message = summary if len(raw_message) > limit else _sanitize_utf8(raw_message)
    args: _ErrorArgs = {}
    if error.__traceback__ is not None or isinstance(error, BaseExceptionGroup):
        args["traceback"] = _sanitize_utf8(_error_traceback(error, message, limit))
    if isinstance(error, InvokeError):
        description = error.description
        if isinstance(description, str):
            args["description"] = (
                summary if len(description) > limit else _sanitize_utf8(description)
            )
        else:
            # A plugin can accidentally pass an exception instead of text.
            args["description"] = None if description is None else name
    details: _ErrorDetails = {"error_type": name, "message": message, "args": args}
    frame = session_message(session_id, "error", details)
    end = encode_checked(session_message(session_id, "end", {}), limit)
    encoded = encode_frame(frame)
    if len(encoded) > limit and "traceback" in args:
        args["traceback"] = f"{name}: traceback exceeds the configured frame limit"
        encoded = encode_frame(frame)
    if len(encoded) > limit:
        details["message"] = summary
        if args.get("description") is not None:
            args["description"] = summary
        encoded = encode_frame(frame)
    if len(encoded) > limit:
        encoded = encode_checked(minimal_error_frame(session_id), limit)
    return encoded + end

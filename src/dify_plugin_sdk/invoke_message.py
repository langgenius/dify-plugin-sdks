from __future__ import annotations

import base64
from collections.abc import AsyncGenerator, Mapping
from contextlib import aclosing
from enum import Enum, StrEnum
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, Self
from uuid import uuid4

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

if TYPE_CHECKING:
    from .session import Session


async def validated_replies[T: BaseModel](
    session: Session, kind: str, payload: Mapping[str, object], model: type[T]
) -> AsyncGenerator[T, None]:
    """Start on first iteration and release each frame before waiting for the next."""
    async with aclosing(session.invoke(kind, payload)) as replies:
        del payload
        async for reply in replies:
            try:
                message = model.model_validate(reply)
            except ValidationError as exc:
                msg = f"Failed to parse response: {exc}"
                raise Exception(msg) from exc
            del reply
            yield message  # ruff: ignore[yield-in-context-manager-in-async-generator]
            del message


def _decode_blob(value: object) -> object:
    if isinstance(value, str):
        return base64.b64decode("".join(value.split()), validate=True)
    return value


def _encode_blob(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


_BlobBytes = Annotated[
    bytes,
    BeforeValidator(_decode_blob),
    PlainSerializer(_encode_blob, return_type=str, when_used="json"),
]


class LogMetadata(StrEnum):
    STARTED_AT = "started_at"
    FINISHED_AT = "finished_at"
    ELAPSED_TIME = "elapsed_time"
    TOTAL_PRICE = "total_price"
    TOTAL_TOKENS = "total_tokens"
    PROVIDER = "provider"
    CURRENCY = "currency"


type _LogKey = Annotated[LogMetadata | str, Field(union_mode="left_to_right")]


class _Payload(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)


class InvokeMessage(_Payload):
    class MessageType(Enum):
        TEXT = "text"
        FILE = "file"
        BLOB = "blob"
        JSON = "json"
        LINK = "link"
        IMAGE = "image"
        IMAGE_LINK = "image_link"
        BINARY_LINK = "binary_link"
        VARIABLE = "variable"
        BLOB_CHUNK = "blob_chunk"
        LOG = "log"
        RETRIEVER_RESOURCES = "retriever_resources"

    class TextMessage(_Payload):
        text: str

        def to_dict(self) -> dict[str, str]:
            return {"text": self.text}

    class JsonMessage(_Payload):
        model_config = ConfigDict(extra="allow")
        json_object: Mapping[str, object] | list[Any]

        def to_dict(self) -> dict[str, object]:
            return self.model_dump()

    class BlobMessage(_Payload):
        blob: _BlobBytes

    class FileMessage(_Payload):
        model_config = ConfigDict(extra="forbid")
        file_marker: Literal["file_marker"]

    class BlobChunkMessage(_Payload):
        id: str
        sequence: int
        total_length: int
        blob: _BlobBytes
        end: bool

    class VariableMessage(_Payload):
        variable_name: str
        variable_value: object
        stream: bool = False

        @model_validator(mode="after")
        def _check_stream(self) -> Self:
            if self.stream and not isinstance(self.variable_value, str):
                msg = "A streamed variable must contain text"
                raise ValueError(msg)
            return self

    class LogMessage(_Payload):
        model_config = ConfigDict(extra="allow")

        class LogStatus(Enum):
            START = "start"
            ERROR = "error"
            SUCCESS = "success"

        id: str = Field(default_factory=lambda: str(uuid4()))
        label: str
        parent_id: str | None = None
        error: str | None = None
        status: LogStatus
        data: Mapping[str, object]
        metadata: Mapping[_LogKey, object] | None = None

    class RetrieverResourceMessage(_Payload):
        class RetrieverResource(_Payload):
            model_config = ConfigDict(extra="allow")
            position: int | None = None
            dataset_id: str | None = None
            dataset_name: str | None = None
            document_id: str | None = None
            document_name: str | None = None
            data_source_type: str | None = None
            segment_id: str | None = None
            retriever_from: str | None = None
            score: float | None = None
            hit_count: int | None = None
            word_count: int | None = None
            segment_position: int | None = None
            index_node_hash: str | None = None
            content: str | None = None
            page: int | None = None
            doc_metadata: dict[str, object] | None = None

        retriever_resources: list[RetrieverResource]
        context: str

    _payloads: ClassVar[dict[MessageType, type[_Payload]]] = {
        MessageType.TEXT: TextMessage,
        MessageType.LINK: TextMessage,
        MessageType.IMAGE: TextMessage,
        MessageType.IMAGE_LINK: TextMessage,
        MessageType.BINARY_LINK: TextMessage,
        MessageType.JSON: JsonMessage,
        MessageType.BLOB: BlobMessage,
        MessageType.BLOB_CHUNK: BlobChunkMessage,
        MessageType.VARIABLE: VariableMessage,
        MessageType.LOG: LogMessage,
        MessageType.RETRIEVER_RESOURCES: RetrieverResourceMessage,
    }

    type: MessageType
    message: (
        TextMessage
        | JsonMessage
        | VariableMessage
        | BlobChunkMessage
        | BlobMessage
        | FileMessage
        | LogMessage
        | RetrieverResourceMessage
        | None
    )
    meta: dict[str, object] | None = None

    def __init__(self, *args: object, **fields: object) -> None:
        # Native plugins also construct messages positionally as (type, message, meta).
        names = ("type", "message", "meta")
        if len(args) > len(names):
            msg = "Expected at most three positional arguments"
            raise TypeError(msg)
        BaseModel.__init__(self, **dict(zip(names, args, strict=False)), **fields)

    @field_validator("message", mode="before")
    @classmethod
    def _read_payload(cls, value: object, info: ValidationInfo) -> _Payload | None:
        kind = info.data.get("type")
        if value is None or kind is None:
            return None
        if isinstance(value, Mapping) and "file_marker" in value:
            return cls.FileMessage.model_validate(value)
        if kind is cls.MessageType.FILE:
            if isinstance(value, cls.FileMessage):
                return value
            # Legacy file references carry only text on the wire.
            return cls.TextMessage.model_validate(value)
        if kind is cls.MessageType.BLOB and isinstance(value, bytes):
            return cls.BlobMessage(blob=value)
        return cls._payloads[kind].model_validate(value)

    @model_validator(mode="after")
    def _check_file(self) -> Self:
        if isinstance(self.message, self.FileMessage):
            file = (self.meta or {}).get("file")
            if (
                self.type is not self.MessageType.FILE
                or not isinstance(file, dict)
                or not file
            ):
                msg = "A file marker requires type=file and a nonempty meta.file object"
                raise ValueError(msg)
        return self


class ToolInvokeMessage(InvokeMessage):
    """Tool output whose BlobMessage payloads are chunked on the wire."""


ToolMessage = ToolInvokeMessage

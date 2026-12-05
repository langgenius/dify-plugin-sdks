from __future__ import annotations

import base64
from collections.abc import Iterator
from enum import Enum, StrEnum
from typing import Annotated, Any, ClassVar, Self
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    field_validator,
    model_validator,
)

_CHUNK_SIZE = 8192


def _encode_blob(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


_BlobBytes = Annotated[
    bytes, PlainSerializer(_encode_blob, return_type=str, when_used="json")
]


class LogMetadata(StrEnum):
    STARTED_AT = "started_at"
    FINISHED_AT = "finished_at"
    ELAPSED_TIME = "elapsed_time"
    TOTAL_PRICE = "total_price"
    TOTAL_TOKENS = "total_tokens"
    PROVIDER = "provider"
    CURRENCY = "currency"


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
        json_object: dict | list

        def to_dict(self) -> dict:
            return {"json_object": self.json_object}

    class BlobMessage(_Payload):
        blob: _BlobBytes

    class BlobChunkMessage(_Payload):
        id: str
        sequence: int
        total_length: int
        blob: _BlobBytes
        end: bool

    class VariableMessage(_Payload):
        variable_name: str
        variable_value: Any
        stream: bool = False

        @model_validator(mode="after")
        def _check_stream(self) -> Self:
            if self.stream and not isinstance(self.variable_value, str):
                msg = "A streamed variable must contain text"
                raise ValueError(msg)
            return self

    class LogMessage(_Payload):
        class LogStatus(Enum):
            START = "start"
            ERROR = "error"
            SUCCESS = "success"

        id: str = Field(default_factory=lambda: str(uuid4()))
        label: str
        parent_id: str | None = None
        error: str | None = None
        status: LogStatus
        data: dict[str, Any]
        metadata: dict[LogMetadata, Any] | None = None

    class RetrieverResourceMessage(_Payload):
        class RetrieverResource(_Payload):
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
            doc_metadata: dict | None = None

        retriever_resources: list[RetrieverResource]
        context: str

    type: MessageType
    message: (
        TextMessage
        | JsonMessage
        | VariableMessage
        | BlobMessage
        | BlobChunkMessage
        | LogMessage
        | RetrieverResourceMessage
        | None
    )
    meta: dict | None = None
    _chunk_blobs: ClassVar[bool] = False

    def __init__(self, *args: object, **fields: object) -> None:
        # Native plugins also construct messages positionally as (type, message, meta).
        names = ("type", "message", "meta")
        if len(args) > len(names):
            msg = "Expected at most three positional arguments"
            raise TypeError(msg)
        BaseModel.__init__(self, **dict(zip(names, args, strict=False)), **fields)

    @field_validator("message", mode="before")
    @classmethod
    def _read_payload(cls, value: object) -> object:
        if isinstance(value, bytes):
            return cls.BlobMessage(blob=value)
        if isinstance(value, dict) and isinstance(value.get("blob"), str | bytes):
            try:
                return {**value, "blob": base64.b64decode(value["blob"])}
            except ValueError:
                pass
        return value

    def frames(self, *, chunked: bool | None = None) -> Iterator[dict]:
        if chunked is None:
            chunked = self._chunk_blobs
        if not chunked or not isinstance(self.message, self.BlobMessage):
            yield self.model_dump(mode="json")
            return
        blob = self.message.blob
        file_id = uuid4().hex
        chunk_count = (len(blob) + _CHUNK_SIZE - 1) // _CHUNK_SIZE
        meta = self.model_dump(mode="json", include={"meta"})["meta"]
        for sequence in range(chunk_count + 1):
            offset = sequence * _CHUNK_SIZE
            part = blob[offset : offset + _CHUNK_SIZE]
            yield {
                "type": "blob_chunk",
                "message": {
                    "id": file_id,
                    "sequence": sequence,
                    "total_length": len(blob),
                    "blob": _encode_blob(part),
                    "end": sequence == chunk_count,
                },
                "meta": meta,
            }


class ToolInvokeMessage(InvokeMessage):
    _chunk_blobs = True


ToolMessage = ToolInvokeMessage

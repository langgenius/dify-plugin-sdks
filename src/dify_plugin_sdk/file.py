from __future__ import annotations

import asyncio
import json
from enum import StrEnum
from http import HTTPStatus
from typing import TYPE_CHECKING, Literal, Self, TypedDict

import httpx2
from pydantic import BaseModel, ConfigDict, PrivateAttr, model_validator

from .config import DifyPluginEnv
from .http import decode_requests_content, read_response, request_client

if TYPE_CHECKING:
    from .session import Session


async def _file_request(
    url: str,
    io_timeout: float,
    max_bytes: int,
    files: dict[str, tuple[str, bytes, str]] | None = None,
) -> tuple[httpx2.Response, bytes]:
    upload = files is not None
    method = "POST" if upload else "GET"
    operation = "upload" if upload else "download"
    try:
        async with (
            request_client(requests_defaults=upload, target_url=url) as client,
            client.stream(method, url, timeout=io_timeout, files=files) as response,
        ):
            success = (
                response.status_code == HTTPStatus.CREATED
                if upload
                else response.is_success
            )
            if success:
                msg = "File response exceeds the configured byte limit"
                return response, await read_response(response, max_bytes, msg)
    except (httpx2.UnsupportedProtocol, httpx2.InvalidURL):
        failure = ValueError(
            f"File {operation} requires an HTTP(S) URL. Check FILES_URL."
        )
    except httpx2.RequestError as exc:
        failure = type(exc)(
            f"File {operation} failed ({type(exc).__name__})",
            request=httpx2.Request(method, ""),
        )
    else:
        msg = f"File {operation} returned HTTP {response.status_code}"
        if upload:
            raise ValueError(msg)
        # Location and response bodies can contain a second signed URL.
        request = httpx2.Request("GET", "")
        raise httpx2.HTTPStatusError(
            msg,
            request=request,
            response=httpx2.Response(response.status_code, request=request),
        )
    # Leave the handler before raising so its signed URL is absent from __context__.
    raise failure


class FileType(StrEnum):
    IMAGE = "image"
    DOCUMENT = "document"
    AUDIO = "audio"
    VIDEO = "video"
    CUSTOM = "custom"


type MediaType = Literal["image", "audio", "video", "document"]


class FileParameter(TypedDict):
    tool_file_id: str
    transfer_method: Literal["tool_file"]
    type: MediaType


class InputFileMetadata(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    dify_model_identity: Literal["__dify__file__"] = "__dify__file__"
    type: FileType
    url: str
    mime_type: str | None = None
    filename: str | None = None
    extension: str | None = None
    size: int | None = None


class InputFile(InputFileMetadata):
    _content: bytes | None = PrivateAttr(default=None)
    _lock: asyncio.Lock = PrivateAttr(default_factory=asyncio.Lock)
    _config: DifyPluginEnv | None = PrivateAttr(default=None)

    async def read(self) -> bytes:
        return await self._read(self.url)

    async def _read(self, url: str) -> bytes:
        from .session import active_config  # ruff: ignore[import-outside-top-level]

        async with self._lock:
            if self._content is None:
                config = self._config or active_config()
                _, self._content = await _file_request(
                    url, config.HTTPX_TIMEOUT, config.MAX_INPUT_FRAME_BYTES
                )
            return self._content


def file_parameter(value: dict[str, object], config: DifyPluginEnv | None) -> InputFile:
    file = InputFile.model_validate(value)
    file._config = config  # ruff: ignore[private-member-access]
    return file


class UploadedFile(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    id: str
    name: str
    size: int
    extension: str
    mime_type: str
    type: Literal["image", "audio", "video", "document"] | None = None
    preview_url: str | None = None

    @model_validator(mode="after")
    def infer_type(self) -> Self:
        if self.type is None:
            self.type = self._media_type()
        return self

    def _media_type(self) -> MediaType:
        match self.mime_type.partition("/")[0]:
            case "image":
                return "image"
            case "audio":
                return "audio"
            case "video":
                return "video"
            case _:
                return "document"

    def to_app_parameter(self) -> FileParameter:
        return {
            "tool_file_id": self.id,
            "transfer_method": "tool_file",
            "type": self._media_type(),
        }


class FileUpload:
    def __init__(self, session: Session) -> None:
        self._session = session

    async def upload(
        self, filename: str, content: bytes, mimetype: str
    ) -> UploadedFile:
        reply = await self._session.first(
            "upload_file", {"filename": filename, "mimetype": mimetype}
        )
        if reply is None:
            msg = "upload file failed, empty response from server"
            raise Exception(msg)
        url = reply.get("url")
        if not isinstance(url, str) or not url:
            msg = "upload file failed, could not get signed url"
            raise Exception(msg)
        response, data = await _file_request(
            url,
            10,
            self._session.config.MAX_INPUT_FRAME_BYTES,
            {"file": (filename, content, mimetype)},
        )
        return UploadedFile.model_validate(
            json.loads(decode_requests_content(response, data))
        )

from __future__ import annotations

import asyncio
import json
from enum import StrEnum
from http import HTTPStatus
from typing import TYPE_CHECKING, Literal, Self

import httpx2
from pydantic import BaseModel, ConfigDict, PrivateAttr, model_validator

from .http import request_client
from .http_content import decode_requests_content

if TYPE_CHECKING:
    from .session import Session


async def _file_request(
    method: Literal["GET", "POST"],
    url: str,
    io_timeout: float,
    files: dict[str, tuple[str, bytes, str]] | None = None,
) -> httpx2.Response:
    operation = "download" if method == "GET" else "upload"
    try:
        async with request_client(
            requests_defaults=method == "POST", target_url=url
        ) as client:
            return await client.request(method, url, timeout=io_timeout, files=files)
    except (httpx2.UnsupportedProtocol, httpx2.InvalidURL):
        failure = ValueError(
            f"File {operation} requires an HTTP(S) URL. Check FILES_URL."
        )
    except httpx2.RequestError as exc:
        failure = type(exc)(
            f"File {operation} failed ({type(exc).__name__})",
            request=httpx2.Request(method, ""),
        )
    # Leave the handler before raising so its signed URL is absent from __context__.
    raise failure


class FileType(StrEnum):
    IMAGE = "image"
    DOCUMENT = "document"
    AUDIO = "audio"
    VIDEO = "video"
    CUSTOM = "custom"


class InputFile(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    dify_model_identity: Literal["__dify__file__"] = "__dify__file__"
    type: FileType
    url: str
    mime_type: str | None = None
    filename: str | None = None
    extension: str | None = None
    size: int | None = None
    _content: bytes | None = PrivateAttr(default=None)
    _lock: asyncio.Lock = PrivateAttr(default_factory=asyncio.Lock)
    _timeout: float = PrivateAttr(default=5)

    async def read(self) -> bytes:
        async with self._lock:
            if self._content is None:
                response = await _file_request("GET", self.url, self._timeout)
                if not response.is_success:
                    # Location and response bodies can contain a second signed URL.
                    request = httpx2.Request("GET", "")
                    msg = f"File download returned HTTP {response.status_code}"
                    raise httpx2.HTTPStatusError(
                        msg,
                        request=request,
                        response=httpx2.Response(response.status_code, request=request),
                    )
                self._content = response.content
            return self._content


def file_parameter(value: dict, timeout: float | None) -> InputFile:
    file = InputFile(
        url=value["url"],
        type=FileType(value.get("type")),
        filename=value.get("filename"),
        extension=value.get("extension"),
        mime_type=value.get("mime_type"),
        size=value.get("size"),
    )
    if timeout is not None:
        file._timeout = timeout  # ruff: ignore[private-member-access]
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

    def _media_type(self) -> Literal["image", "audio", "video", "document"]:
        match self.mime_type.partition("/")[0]:
            case "image":
                return "image"
            case "audio":
                return "audio"
            case "video":
                return "video"
            case _:
                return "document"

    def to_app_parameter(self) -> dict:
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
        response = await _file_request(
            "POST", url, 10, {"file": (filename, content, mimetype)}
        )
        if response.status_code != HTTPStatus.CREATED:
            msg = f"File upload returned HTTP {response.status_code}"
            raise ValueError(msg)
        return UploadedFile.model_validate(
            json.loads(decode_requests_content(response, response.content))
        )

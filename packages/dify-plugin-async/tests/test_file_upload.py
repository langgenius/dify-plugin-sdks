import asyncio
import json
from unittest.mock import create_autospec

import pytest

from dify_plugin_async import DifyPluginEnv, File, Session, UploadedFile

from .vendor import respond, vendor

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("mime", "media"),
    [
        ("image/png", "image"),
        ("audio/ogg", "audio"),
        ("video/mp4", "video"),
        ("application/pdf", "document"),
    ],
)
def test_app_file_type_comes_from_mime_even_if_the_receipt_specifies_a_type(
    mime: str, media: str
) -> None:
    receipt = {"id": "f", "name": "file", "size": 1, "extension": "", "mime_type": mime}
    inferred = UploadedFile.model_validate(receipt)
    explicit = UploadedFile.model_validate({**receipt, "type": "document"})
    assert inferred.type == media
    assert explicit.type == "document"
    assert (
        inferred.to_app_parameter()
        == explicit.to_app_parameter()
        == {
            "tool_file_id": "f",
            "transfer_method": "tool_file",
            "type": media,
        }
    )


@pytest.mark.parametrize(
    ("content_type", "encoding"),
    [
        ("application/json; charset=ISO-8859-1", "latin-1"),
        ("application/json; charset=UTF-16", "utf-16"),
        ("application/octet-stream", "utf-32"),
        ("", "utf-16"),
        ("text/plain", "latin-1"),
    ],
)
async def test_decode_created_file_receipt(content_type: str, encoding: str) -> None:
    saved = []
    receipt = {
        "id": "file-id",
        "name": "café.txt",
        "size": 3,
        "extension": "txt",
        "mime_type": "text/plain",
    }

    async def store(
        _path: str, _headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        saved.append(body)
        await respond(
            writer,
            json.dumps(receipt, ensure_ascii=False).encode(encoding),
            content_type,
            201,
        )

    async with vendor(store) as url:
        session = create_autospec(Session, instance=True)
        session.config = DifyPluginEnv()
        session.first.return_value = {"url": url}
        uploaded = await File(session).upload("café.txt", b"abc", "text/plain")

    assert len(saved) == 1
    assert b"\r\nabc\r\n" in saved[0]
    assert uploaded.name == "café.txt"
    assert uploaded.to_app_parameter()["tool_file_id"] == "file-id"

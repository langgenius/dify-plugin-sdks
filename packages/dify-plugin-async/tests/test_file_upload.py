import asyncio
import json
from unittest.mock import create_autospec

import pytest

from dify_plugin_async import File, Session

from .test_http_calls import respond, vendor

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("_isolated_http_env")]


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
        session.first.return_value = {"url": url}
        uploaded = await File(session).upload("café.txt", b"abc", "text/plain")

    assert len(saved) == 1
    assert b"\r\nabc\r\n" in saved[0]
    assert uploaded.name == "café.txt"
    assert uploaded.to_app_parameter()["tool_file_id"] == "file-id"

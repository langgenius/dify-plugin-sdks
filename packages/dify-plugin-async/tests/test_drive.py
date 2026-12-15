import asyncio
import base64
import shutil
from enum import Enum
from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import RootModel, ValidationError

from dify_plugin_async import (
    DatasourceMessage,
    OnlineDriveDatasource,
    datasource_actions,
)
from dify_plugin_async.frames import encode_frame, session_message

from .conftest import PLUGIN, _run_plugin
from .sessions import action_session
from .wire import receive, results, send

pytestmark = pytest.mark.anyio
_MIB = 1024 * 1024


async def test_browse_scopes_files_to_each_user(
    drive_process: asyncio.subprocess.Process,
) -> None:
    users = {"first": "alice", "second": "bob"}
    for session_id, user_id in users.items():
        await send(
            drive_process,
            {
                "event": "request",
                "session_id": session_id,
                "data": {
                    "type": "datasource",
                    "action": "invoke_online_drive_browse_files",
                    "provider": "drive",
                    "datasource": "files",
                    "user_id": user_id,
                    "credentials": {},
                    "request": {"prefix": "", "max_keys": 10},
                },
            },
        )
    responses = await results(drive_process, *users)
    for session_id, owner in users.items():
        item, end = responses[session_id]
        assert item == {
            "type": "stream",
            "data": {"result": [{"bucket": owner, "files": [], "is_truncated": False}]},
        }
        assert end["type"] == "end"

    for session_id, bucket in users.items():
        frame = download(1)
        frame["session_id"] = session_id
        frame["data"]["user_id"] = "alice"
        frame["data"]["request"]["bucket"] = bucket
        await send(drive_process, frame)
    downloads = await results(drive_process, *users)
    allowed, done = downloads["first"]
    assert allowed["data"]["message"] == {"blob": "AA=="}
    assert done["type"] == "end"
    denied, done = downloads["second"]
    assert denied["data"]["error_type"] == "PermissionError"
    assert done["type"] == "end"


def download(size: int, *, chunks: bool = False) -> dict:
    return {
        "event": "request",
        "session_id": "file",
        "data": {
            "type": "datasource",
            "action": "invoke_online_drive_download_file",
            "provider": "drive",
            "datasource": "files",
            "user_id": "user",
            "credentials": {"chunks": chunks},
            "request": {"id": str(size)},
        },
    }


async def test_legacy_files_use_single_frame_or_fail_before_sending(
    drive_process: asyncio.subprocess.Process,
) -> None:
    size = 3 * _MIB + 1
    await send(drive_process, download(size))
    one, end = (await results(drive_process, "file"))["file"]
    assert end["type"] == "end"
    assert one["data"]["type"] == "blob"
    assert (
        base64.b64decode(one["data"]["message"]["blob"])
        == (bytes(range(256)) * (size // 256 + 1))[:size]
    )
    await send(drive_process, download(7 * _MIB))
    error, end = (await results(drive_process, "file"))["file"]
    assert error["type"] == "error"
    assert "consumer has not enabled chunks" in error["data"]["message"]
    assert end["type"] == "end"


@pytest.mark.parametrize(
    "drive_process", [{"MAX_OUTPUT_FRAME_BYTES": "65536"}], indirect=True
)
async def test_custom_frame_limit_chunks_when_enabled_and_rejects_inline(
    drive_process: asyncio.subprocess.Process,
) -> None:
    await send(drive_process, download(60_000, chunks=False))
    error, end = (await results(drive_process, "file"))["file"]
    assert error["type"] == "error"
    assert error["data"]["message"] == (
        "Download content requires 80000 bytes in base64, "
        "exceeding the 65536-byte output frame limit"
    )
    assert end["type"] == "end"

    # Base64 size fits within 65536, but envelope + meta pushes the frame over 65536.
    await send(drive_process, download(49_140, chunks=False))
    overhead_err, end = (await results(drive_process, "file"))["file"]
    assert overhead_err["type"] == "error"
    assert (
        "Output exceeds the configured frame limit" in overhead_err["data"]["message"]
    )
    assert "bytes in base64" not in overhead_err["data"]["message"]
    assert end["type"] == "end"

    await send(drive_process, download(60_000, chunks=True))
    *parts, end = (await results(drive_process, "file"))["file"]
    assert end["type"] == "end"
    assert all(frame["data"]["type"] == "blob_chunk" for frame in parts)
    assert parts[-1]["data"]["message"]["end"] is True
    content = b"".join(base64.b64decode(f["data"]["message"]["blob"]) for f in parts)
    assert content == (bytes(range(256)) * (60_000 // 256 + 1))[:60_000]


@pytest.mark.parametrize(
    "drive_process", [{"MAX_OUTPUT_FRAME_BYTES": "4096"}], indirect=True
)
async def test_drive_dictionary_blobs_obey_download_limits(
    drive_process: asyncio.subprocess.Process,
) -> None:
    async def invoke(record: dict, *, chunks: bool = True) -> list[dict]:
        frame = download(1, chunks=chunks)
        frame["data"]["credentials"]["record"] = record
        await send(drive_process, frame)
        *messages, end = (await results(drive_process, "file"))["file"]
        assert end["type"] == "end"
        return messages

    for record in (
        {"type": "blob", "message": {"blob": "AP8="}},
        {"type": "custom", "message": {"blob": "not a file"}},
        {"type": {"custom": "event"}, "message": {"blob": "not a file"}},
        {"result": {"blob": "not a file"}},
    ):
        assert await invoke(record) == [{"type": "stream", "data": record}]
    payload = {
        "id": "file",
        "sequence": 0,
        "total_length": 2,
        "blob": "AP8=",
        "end": False,
        "checksum": "custom",
    }
    chunk = {"type": "blob_chunk", "message": payload, "source": "drive"}
    (error,) = await invoke(chunk, chunks=False)
    assert error["type"] == "error"
    assert "consumer has not enabled chunks" in error["data"]["message"]
    assert await invoke(chunk) == [{"type": "stream", "data": chunk}]
    for invalid in (
        {"message": None},
        {"message": {"blob": "AP8="}},
        {"message": {**payload, "blob": "!"}},
        {"meta": []},
    ):
        (error,) = await invoke({**chunk, **invalid})
        assert error["data"]["error_type"] == "ValidationError"
    for invalid in (
        {},
        {"message": None},
        {"message": {"text": "wrong payload"}},
        {"message": {"blob": 1}},
        {"message": {"blob": "!"}},
        {"message": {"blob": "AP8="}, "meta": []},
    ):
        (error,) = await invoke({"type": "blob", **invalid})
        assert error["type"] == "error"
        assert error["data"]["error_type"] == "ValidationError"
    content = bytes(range(256)) * 20
    record = {
        "type": "blob",
        "message": {"blob": base64.b64encode(content).decode()},
        "meta": {"file_name": "资料.bin"},
    }
    (error,) = await invoke(record, chunks=False)
    assert error["type"] == "error"
    parts = [frame["data"] for frame in await invoke(record)]
    assert all(
        part["type"] == "blob_chunk" and part["meta"] == record["meta"]
        for part in parts
    )
    assert parts[-1]["message"]["end"] is True
    assert parts[-1]["message"]["total_length"] == len(content)
    assert (
        b"".join(base64.b64decode(part["message"]["blob"]) for part in parts) == content
    )


def test_drive_models_cannot_pass_text_off_as_a_blob() -> None:
    drive = Mock(spec=OnlineDriveDatasource)
    record = {"type": "blob", "message": {"text": "not a blob"}}
    with pytest.raises(ValidationError, match=r"message\.blob"):
        DatasourceMessage.model_validate(record)
    with pytest.raises(ValidationError, match="BlobMessage"):
        next(datasource_actions._download(drive, RootModel[dict](record)))


def test_download_checks_the_chunk_type_as_encoded_on_the_wire() -> None:
    class Key(Enum):
        TYPE = "type"

    drive = Mock(spec=OnlineDriveDatasource)
    chunk = DatasourceMessage.BlobChunkMessage(
        id="file", sequence=1, total_length=2, blob=b"\x00\xff", end=False
    )
    model = DatasourceMessage(
        type="blob_chunk", message=chunk, meta={"file_name": "data.bin"}
    )
    expected = model.model_dump(mode="json")
    for record in (
        model,
        RootModel[dict](expected),
        {Key.TYPE: model.type, "message": chunk, "meta": model.meta},
        {b"type": b"blob_chunk", "message": chunk.model_dump(), "meta": model.meta},
    ):
        drive.accepts_download_chunks = False
        with pytest.raises(ValueError, match="consumer has not enabled chunks"):
            next(datasource_actions._download(drive, record))
        drive.accepts_download_chunks = True
        assert list(datasource_actions._download(drive, record)) == [expected]


async def test_confirmed_consumer_gets_complete_chunks(
    drive_process: asyncio.subprocess.Process,
) -> None:
    size = 7 * _MIB
    await send(drive_process, download(size, chunks=True))
    content = bytearray()
    seq = 0
    file_id = None
    while True:
        event = (await receive(drive_process))["data"]
        assert event["type"] == "stream"
        data = event["data"]
        assert data["type"] == "blob_chunk"
        assert data["meta"] == {
            "file_name": "data.bin",
            "mime_type": "application/octet-stream",
        }
        part = data["message"]
        file_id = file_id or part["id"]
        assert part["id"] == file_id
        assert part["sequence"] == seq
        assert part["total_length"] == size
        if part["end"]:
            assert isinstance(part["blob"], str)
            assert not part["blob"]
            break
        content.extend(base64.b64decode(part["blob"]))
        seq += 1
    assert (await receive(drive_process))["data"]["type"] == "end"
    assert bytes(content) == bytes(range(256)) * (size // 256)


async def test_drive_request_and_pagination_wire_contract(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    fixture = tmp_path / "drive"
    shutil.copytree(
        PLUGIN / "drive", fixture, ignore=shutil.ignore_patterns("__pycache__")
    )
    shutil.copyfile(
        Path(__file__).with_name("drive_page_plugin.py"), fixture / "drive.py"
    )
    browse = "invoke_online_drive_browse_files"
    get = "invoke_online_drive_download_file"
    cases = {
        "first": (browse, {"prefix": None}, {}),
        "next": (
            browse,
            {
                "bucket": "files",
                "prefix": "folder",
                "max_keys": "12",
                "next_page_parameters": {"offset": 3},
                "other": True,
            },
            {},
        ),
        "model": (browse, {"prefix": "model"}, {}),
        "empty": (browse, {"prefix": "empty"}, {}),
        "file": (get, {"id": "abc", "other": 1}, {}),
        "missing-prefix": (browse, {}, {}),
        "bad-prefix": (browse, {"prefix": 1}, {}),
        "bad-id": (get, {"id": None}, {"provider": "unknown"}),
        "bad-user": (get, {"id": "abc"}, {"user_id": 1}),
        "wrong-provider": (get, {"id": "abc"}, {"provider": "other"}),
        "wrong-drive": (browse, {"prefix": None}, {"datasource": "other"}),
    }
    async with _run_plugin("drive", request, root=tmp_path) as child:
        for session, (action, args, override) in cases.items():
            frame = download(1)
            frame["session_id"] = session
            frame["data"].update(action=action, request=args, **override)
            await send(child, frame)
        frames = await results(child, *cases)
    for message, end in frames.values():
        assert message["type"] in {"stream", "error"}
        assert end == {"type": "end", "data": {}}
    assert frames["first"][0]["data"] == {
        "result": [
            {
                "files": [],
                "next_page_parameters": {
                    "prefix": None,
                    "bucket": None,
                    "max_keys": 20,
                    "next_page_parameters": None,
                },
            }
        ]
    }
    assert frames["next"][0]["data"] == {
        "result": [
            {
                "files": [],
                "next_page_parameters": {
                    "bucket": "files",
                    "prefix": "folder",
                    "max_keys": 12,
                    "next_page_parameters": {"offset": 3},
                },
            }
        ]
    }
    assert frames["model"][0]["data"] == {"files": [], "next_page_parameters": None}
    assert frames["file"][0]["data"]["message"] == {
        "json_object": {"bucket": None, "id": "abc"}
    }
    for session, field in (
        ("missing-prefix", "request.prefix"),
        ("bad-prefix", "request.prefix"),
        ("bad-id", "request.id"),
        ("bad-user", "user_id"),
        ("empty", "dictionary"),
    ):
        error = frames[session][0]
        assert error["type"] == "error"
        assert error["data"]["error_type"] == "ValidationError"
        assert field in error["data"]["message"]
    for session, provider, datasource in (
        ("wrong-provider", "other", "files"),
        ("wrong-drive", "drive", "other"),
    ):
        error = frames[session][0]["data"]
        assert error["error_type"] == "ValueError"
        assert (
            error["message"]
            == f"Online drive datasource {datasource} not found for provider {provider}"
        )


def test_inline_download_counts_blob_extensions_before_encoding() -> None:
    drive = Mock(spec=OnlineDriveDatasource)
    drive.session = action_session("drive", 4096)
    content = b"x" * 2900

    class NamedBlob(DatasourceMessage.BlobMessage):
        filename: str

    message = DatasourceMessage(
        type="blob", message=NamedBlob(blob=content, filename="文" * 60 + ".txt")
    )
    drive.accepts_download_chunks = False
    with pytest.raises(ValueError, match="Output exceeds the configured frame limit"):
        next(datasource_actions._download(drive, message))
    drive.accepts_download_chunks = True
    frames = list(datasource_actions._download(drive, message))
    assert all(
        frame["type"] == "blob_chunk"
        and len(encode_frame(session_message("drive", "stream", frame))) <= 4096
        for frame in frames
    )
    assert b"".join(base64.b64decode(f["message"]["blob"]) for f in frames) == content

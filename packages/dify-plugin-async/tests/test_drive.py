import asyncio
import base64
import shutil
from pathlib import Path

import pytest

from .conftest import PLUGIN, _run_plugin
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
async def test_inline_download_reports_configured_frame_limit(
    drive_process: asyncio.subprocess.Process,
) -> None:
    await send(drive_process, download(60_000, chunks=True))
    error, end = (await results(drive_process, "file"))["file"]
    assert error["type"] == "error"
    assert error["data"]["message"] == (
        "Download content requires 80000 bytes in base64, "
        "exceeding the 65536-byte output frame limit"
    )
    assert end["type"] == "end"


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

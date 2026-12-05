import asyncio
import base64
import json
from pathlib import Path

import pytest
import yaml

from dify_plugin_async import Usage
from dify_plugin_async.registration import Manifest

from .wire import call, receive, reply, results, send

pytestmark = pytest.mark.anyio


def test_stdio_manifest_preserves_daemon_version_suffix() -> None:
    path = Path(__file__).parent / "plugin" / "tool" / "manifest.yaml"
    manifest = yaml.safe_load(path.read_text())
    manifest["version"] = "0.3.7-fix1"
    assert (
        Manifest.model_validate(manifest).model_dump(mode="json")["version"]
        == "0.3.7-fix1"
    )


async def test_unregistered_actions_end_the_session(
    process: asyncio.subprocess.Process,
) -> None:
    kinds = (
        "tool",
        "model",
        "agent_strategy",
        "endpoint",
        "trigger",
        "oauth",
        "dynamic_parameter",
        "datasource",
        "future_family",
    )
    for kind in kinds:
        request = call(kind)
        request["data"].update(type=kind, action="future_action")
        await send(process, request)
    replies = await results(process, *kinds)
    assert all(frames == [{"type": "end", "data": {}}] for frames in replies.values())
    await send(process, call("next", echo="ready"))
    success, end = (await results(process, "next"))["next"]
    assert success["data"]["message"] == {"text": "ready"}
    assert end == {"type": "end", "data": {}}


@pytest.mark.parametrize(
    "process", [{"MAX_SESSION_BUFFER_BYTES": "512"}], indirect=True
)
async def test_reverse_overflow_releases_its_session_and_peer_finishes(
    process: asyncio.subprocess.Process,
) -> None:
    await send(process, call("over", key="a"), call("fits", key="b"))
    invokes = [await receive(process) for _ in range(2)]
    ids = {f["session_id"]: f["data"]["data"]["backwards_request_id"] for f in invokes}
    await send(
        process,
        reply("over", ids["over"], {"data": "00" * 512}),
        reply("fits", ids["fits"], {"data": "6f6b"}),
    )
    events = await results(process, "over", "fits")
    assert [f["type"] for f in events["over"]] == ["error", "end"]
    assert "buffer is full" in events["over"][0]["data"]["message"]
    assert events["fits"][0]["data"]["message"] == {"text": "ok"}
    await send(process, call("over", echo="recovered"))
    assert (await results(process, "over"))["over"][0]["data"]["message"][
        "text"
    ] == "recovered"


async def test_concurrent_storage_replies_arrive_in_reverse_order(
    process: asyncio.subprocess.Process,
) -> None:
    await send(process, call("left", key="l"), call("right", key="r"))
    invokes = [await receive(process) for _ in range(2)]
    for frame in reversed(invokes):
        key = frame["session_id"]
        await send(
            process,
            reply(
                key,
                frame["data"]["data"]["backwards_request_id"],
                {"data": key.encode().hex()},
            ),
        )
    completed = await results(process, "left", "right")
    for key, events in completed.items():
        stream, end = events
        assert stream["data"]["message"]["text"] == key
        assert end["type"] == "end"


async def test_concurrent_reverse_calls_and_local_cancellation(
    process: asyncio.subprocess.Process,
) -> None:
    await send(process, call("one", key="a"), call("two", key="b"))
    invokes = [await receive(process) for _ in range(2)]
    ids = {}
    for frame in invokes:
        key = frame["session_id"]
        assert frame["data"]["type"] == "invoke"
        data = frame["data"]["data"]
        assert data["type"] == "storage"
        assert data["request"] == {
            "opt": "get",
            "key": {"one": "a", "two": "b"}[key],
        }
        ids[key] = data["backwards_request_id"]
    assert ids["one"] != ids["two"]
    await send(
        process, reply("one", ids["two"], {"data": "00"}), call("stop", cancel="one")
    )
    stopped = await results(process, "one", "stop")
    assert [event["type"] for event in stopped["one"]] == ["error", "end"]
    assert stopped["one"][0]["data"]["error_type"] == "CancelledError"
    assert stopped["stop"][0]["data"]["message"] == {"json_object": {"cancelled": True}}
    await send(
        process,
        reply("one", ids["one"], {"data": "00"}),
        reply("two", ids["two"], {"data": "6f6b"}),
    )
    completed = (await results(process, "two"))["two"]
    assert [event["type"] for event in completed] == ["stream", "end"]
    assert completed[0]["data"]["message"] == {"text": "ok"}
    # Reuse the session ID after cleanup and inject a late response from its first call.
    await send(process, call("one", key="c"))
    new_id = (await receive(process))["data"]["data"]["backwards_request_id"]
    await send(
        process,
        reply("one", ids["one"], {"data": "00"}),
        reply("one", new_id, {"data": "6e6577"}),
    )
    assert (await results(process, "one"))["one"][0]["data"]["message"] == {
        "text": "new"
    }


async def test_fragmented_large_frame_and_blob_terminator(
    process: asyncio.subprocess.Process,
) -> None:
    message = "🌊" * 24_000
    raw = json.dumps(call("large", echo=message), ensure_ascii=False).encode() + b"\n"
    split = raw.index("🌊".encode()) + 1
    assert process.stdin
    process.stdin.write(b"!invalid\n" + raw[:split])
    await process.stdin.drain()
    assert (await receive(process))["event"] == "error"
    process.stdin.write(raw[split:])
    await process.stdin.drain()
    assert (await results(process, "large"))["large"][0]["data"]["message"][
        "text"
    ] == message
    await send(process, call("binary", blob=8193))
    events = (await results(process, "binary"))["binary"]
    chunks = [e["data"]["message"] for e in events[:-1]]
    assert [c["sequence"] for c in chunks] == [0, 1, 2]
    assert [c["end"] for c in chunks] == [False, False, True]
    assert len({c["id"] for c in chunks}) == 1
    assert b"".join(base64.b64decode(c["blob"]) for c in chunks) == bytes(8193)


async def test_reverse_llm_preserves_multimodal_output_calls_and_usage(
    process: asyncio.subprocess.Process,
) -> None:
    await send(process, call("ask", model=True))
    invocation = (await receive(process))["data"]["data"]
    assert invocation["type"] == "llm"
    assert invocation["request"]["stream"] is False
    request_id = invocation["backwards_request_id"]
    tool = {
        "id": "a",
        "type": "function",
        "function": {"name": "run", "arguments": "{}"},
    }
    image = {
        "type": "image",
        "url": "https://example.org/image.png",
        "format": "png",
        "mime_type": "image/png",
    }
    first = {
        "model": "chat",
        "delta": {
            "index": 0,
            "message": {"content": "hello", "tool_calls": [tool]},
        },
    }
    last = {
        "model": "chat",
        "delta": {
            "index": 1,
            "message": {"content": [image], "opaque_body": {"state": "saved"}},
            "usage": {**Usage.empty().model_dump(mode="json"), "total_tokens": 9},
        },
    }
    await send(
        process,
        reply("ask", request_id, first),
        reply("ask", request_id, last),
        reply("ask", request_id),
    )
    stream, end = (await results(process, "ask"))["ask"]
    assert end["type"] == "end"
    result = stream["data"]["message"]["json_object"]
    assert result["message"]["content"] == [
        {"type": "text", "data": "hello", "opaque_body": None},
        {
            **image,
            "filename": "",
            "base64_data": "",
            "detail": "low",
            "opaque_body": None,
        },
    ]
    assert result["message"]["tool_calls"] == [tool]
    assert result["message"]["opaque_body"] == {"state": "saved"}
    assert result["usage"]["total_tokens"] == 9

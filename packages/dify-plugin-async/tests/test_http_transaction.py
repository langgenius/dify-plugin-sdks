import asyncio
import json
from contextlib import aclosing, closing
from unittest.mock import AsyncMock

import httpx2
import pytest

from dify_plugin_async import AppInvocation, DifyPluginEnv, Session, SessionClosedError
from dify_plugin_async.frames import Frame, ReverseCall
from dify_plugin_async.http_transaction import transaction
from dify_plugin_async.session import BufferBudget

from .vendor import respond, vendor
from .wire import reply

pytestmark = pytest.mark.anyio

CALL: ReverseCall = {
    "type": "llm",
    "backwards_request_id": "r",
    "request": {"seed": 9007199254740993},
}


async def test_transaction_streams_across_heartbeats_and_split_utf8() -> None:
    first = reply("s", "r", {"text": "你好"})
    line = json.dumps(first, ensure_ascii=False).encode()
    split = line.index("你".encode()) + 1
    last = reply("s", "r")
    received = asyncio.Event()

    async def handler(
        path: str, headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        assert path == "/p%2Fq/backwards-invocation/transaction?route=a%2Fb"
        assert headers["dify-plugin-session-id"] == "s"
        assert body.endswith(b"\n\n")
        assert json.loads(body) == {
            "event": "session",
            "session_id": "s",
            "data": {"type": "invoke", "data": CALL},
        }
        await respond(writer, b"\n\n", "text/event-stream")
        # The first reply arrives after the read timeout, with bytes in between.
        for _ in range(4):
            await asyncio.sleep(0.1)
            writer.write(b"\n\n")
        writer.write(line[:split])
        await asyncio.sleep(0.01)
        writer.write(line[split:] + b"\n\n")
        await received.wait()
        writer.write(line + b"\n\n" + json.dumps(last).encode() + b"\n\n")

    async with vendor(handler) as url:
        config = DifyPluginEnv(
            INSTALL_METHOD="serverless",
            DIFY_PLUGIN_DAEMON_URL=url + "/p%2Fq/?route=a%2Fb",
            MAX_INVOCATION_TIMEOUT=0.3,
            MAX_INPUT_FRAME_BYTES=len(line),
        )
        async with aclosing(
            transaction(config, "s", CALL, BufferBudget(4096))
        ) as replies:
            assert await anext(replies) == first["data"]
            received.set()
            assert [item async for item in replies] == [first["data"], last["data"]]


async def test_session_reuses_http_capacity_after_leaving_an_app_stream() -> None:
    async def handler(
        _path: str, headers: dict[str, str], body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        sid = headers["dify-plugin-session-id"]
        call = json.loads(body)["data"]["data"]
        assert (sid, call["type"], call["request"]["response_mode"]) == (
            "s",
            "app",
            "streaming",
        )
        rid = call["backwards_request_id"]
        message = {"event": "message", "answer": call["request"]["query"]}
        frames = [
            reply(sid, rid, message),
            reply(sid, rid, {"event": "message_end"}),
            reply(sid, rid),
        ]
        payload = b"".join(
            json.dumps(frame, ensure_ascii=False).encode() + b"\n\n" for frame in frames
        )
        await respond(writer, payload, "text/event-stream")

    async with vendor(handler) as url:
        config = DifyPluginEnv(
            INSTALL_METHOD="serverless",
            DIFY_PLUGIN_DAEMON_URL=url,
            MAX_PENDING_INVOCATIONS=1,
        )
        budget = BufferBudget(4096)
        session = Session(
            Frame(event="request", session_id="s", data={}), AsyncMock(), config, budget
        )
        request = AppInvocation(app_id="chat", inputs={}, query="第一条")
        following = AppInvocation(app_id="chat", inputs={}, query="第二条")
        with closing(session):
            async with session.app.stream(request) as stream:
                assert await anext(stream) == {"event": "message", "answer": "第一条"}
                with pytest.raises(BufferError, match="Too many pending"):
                    await session.app.fetch_app("chat")
            assert budget.used == 0
            async with session.app.stream(following) as stream:
                assert [event async for event in stream] == [
                    {"event": "message", "answer": "第二条"},
                    {"event": "message_end"},
                ]
            assert budget.used == 0


@pytest.mark.parametrize(
    ("payload", "status", "error", "message"),
    [
        (b"private details", 400, ConnectionError, "HTTP 400$"),
        (b"\n\n", 200, ConnectionError, "without an end"),
        (b'{"event":', 200, ConnectionError, "without an end"),
        ("你".encode() * 200, 200, ValueError, "frame limit"),
        (
            json.dumps({**reply("s", "r"), "event": "request"}).encode() + b"\n",
            200,
            ValueError,
            "Mismatched",
        ),
        (
            json.dumps(reply("s", "other")).encode() + b"\n",
            200,
            ValueError,
            "Mismatched",
        ),
        (
            json.dumps(reply("other", "r")).encode() + b"\n",
            200,
            ValueError,
            "Mismatched",
        ),
    ],
)
async def test_transaction_rejects_invalid_replies(
    payload: bytes, status: int, error: type[Exception], message: str
) -> None:
    async def handler(
        _path: str, _headers: dict, _body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        await respond(writer, payload, "text/event-stream", status)

    async with vendor(handler) as url:
        config = DifyPluginEnv(
            INSTALL_METHOD="serverless",
            DIFY_PLUGIN_DAEMON_URL=url,
            MAX_INPUT_FRAME_BYTES=512,
        )
        budget = BufferBudget(4096)
        with pytest.raises(error, match=message):
            await anext(transaction(config, "s", CALL, budget))
        assert budget.used == 0


async def test_oversized_transaction_fails_before_sending() -> None:
    config = DifyPluginEnv(INSTALL_METHOD="serverless", MAX_OUTPUT_FRAME_BYTES=64)
    with pytest.raises(ValueError, match="Output exceeds"):
        await anext(transaction(config, "s", CALL, BufferBudget(4096)))


@pytest.mark.parametrize("stop", ["close", "cancel", "timeout", "eof", "truncated"])
async def test_stopping_transaction_closes_the_socket(stop: str) -> None:
    async def handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            assert headers.startswith(b"POST /backwards-invocation/transaction ")
            length = headers.lower().partition(b"content-length:")[2].splitlines()[0]
            await reader.readexactly(int(length))
            line = json.dumps(reply("s", "r", {"text": "first"})).encode() + b"\n\n"
            if stop == "truncated":
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 512\r\n\r\n" + line)
                return
            await respond(writer, line, "text/event-stream")
            if stop == "eof":
                return
            async with asyncio.timeout(3):
                assert await reader.read() == b""
        finally:
            writer.close()
            await writer.wait_closed()

    async with asyncio.TaskGroup() as tasks:
        server = await asyncio.start_server(
            lambda r, w: tasks.create_task(handler(r, w)), "127.0.0.1", 0
        )
        async with server:
            config = DifyPluginEnv(
                INSTALL_METHOD="serverless",
                DIFY_PLUGIN_DAEMON_URL=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}",
                MAX_INVOCATION_TIMEOUT=0.2,
            )
            async with aclosing(
                transaction(config, "s", CALL, BufferBudget(4096))
            ) as replies:
                assert (await anext(replies))["data"] == {"text": "first"}
                if stop == "timeout":
                    with pytest.raises(httpx2.ReadTimeout):
                        await anext(replies)
                elif stop == "eof":
                    with pytest.raises(ConnectionError, match="without an end"):
                        await anext(replies)
                elif stop == "truncated":
                    with pytest.raises(httpx2.RemoteProtocolError):
                        await anext(replies)
                elif stop == "cancel":
                    pending = tasks.create_task(anext(replies))
                    await asyncio.sleep(0)
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending


@pytest.mark.parametrize("shared", [True, False])
async def test_close_wakes_http_reads_and_returns_the_partial_frame_budget(
    shared: bool,
) -> None:
    buffered = asyncio.Event()

    class ObservedBudget(BufferBudget):
        def reserve(self, size: int) -> None:
            super().reserve(size)
            buffered.set()

    budget = ObservedBudget(512 if shared else 1024)

    async def handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            length = headers.lower().partition(b"content-length:")[2].splitlines()[0]
            await reader.readexactly(int(length))
            await respond(writer, b"x" * 400, "text/event-stream")
            async with asyncio.timeout(3):
                assert await reader.read() == b""
        finally:
            writer.close()
            await writer.wait_closed()

    async with asyncio.TaskGroup() as tasks:
        server = await asyncio.start_server(
            lambda r, w: tasks.create_task(handler(r, w)), "127.0.0.1", 0
        )
        async with server:
            config = DifyPluginEnv(
                INSTALL_METHOD="serverless",
                DIFY_PLUGIN_DAEMON_URL=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}",
                MAX_SESSION_BUFFER_BYTES=512,
            )
            frame = Frame(event="request", session_id="s", data={})
            session = Session(frame, AsyncMock(), config, budget)
            pending = asyncio.create_task(session.first("call", {}))
            try:
                async with asyncio.timeout(2):
                    await buffered.wait()
                assert budget.used == 400
                peer = (
                    Session(frame, AsyncMock(), config, budget) if shared else session
                )
                with pytest.raises(BufferError, match="response buffer"):
                    await peer.first("call", {})
                assert budget.used == 400
            finally:
                session.close()
                with pytest.raises(SessionClosedError):
                    async with asyncio.timeout(2):
                        await pending
            assert budget.used == 0

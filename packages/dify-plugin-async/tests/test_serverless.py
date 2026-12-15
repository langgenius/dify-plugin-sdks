import asyncio
import json
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from typing import cast
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
import uvicorn._types

from dify_plugin_async import (
    DifyPluginEnv,
    Plugin,
    Session,
    get_current_session,
    serverless,
)
from dify_plugin_async import plugin as plugin_module
from dify_plugin_async.plugin import Connection

from .vendor import Fragments
from .wire import call, reply

pytestmark = pytest.mark.anyio

_INVOKE = "/invoke?action=invoke_tool"
_JSON = {"Content-Type": "application/json; charset=utf-8"}


def _frames(response: httpx2.Response) -> list[dict]:
    assert response.status_code == 200
    assert response.content.endswith(b"\n\n")
    return [json.loads(line) for line in response.content.split(b"\n\n") if line]


async def _ready(client: httpx2.AsyncClient) -> None:
    async with asyncio.timeout(3):
        while True:
            try:
                health = await client.get("/health")
            except httpx2.ConnectError:
                await asyncio.sleep(0.01)
            else:
                break
    assert health.status_code == 200
    assert health.content == b"OK"


async def test_server_failure_reaches_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve = AsyncMock(side_effect=OSError("cannot bind"))
    monkeypatch.setattr(uvicorn.Server, "serve", serve)
    connection = Connection(DifyPluginEnv(INSTALL_METHOD="serverless"), Mock())
    with pytest.raises(OSError, match="cannot bind"):
        await serverless.serve_serverless(connection)


async def test_loopback_stream_disconnect_and_shutdown(
    monkeypatch: pytest.MonkeyPatch, free_tcp_port: int
) -> None:
    disconnected, stopping = asyncio.Event(), asyncio.Event()

    async def dispatch(session: Session, data: dict) -> AsyncGenerator[dict, None]:
        assert session is get_current_session()
        try:
            yield {"text": data["tool_parameters"]["echo"], "app": session.app_id}
            if session.session_id == "stop":
                stopping.set()
            if session.session_id != "next":
                await asyncio.Future()
        finally:
            if session.session_id == "first" and session.is_closed:
                disconnected.set()

    monkeypatch.setattr(plugin_module, "Registration", lambda: Mock(dispatch=dispatch))
    plugin = Plugin(
        DifyPluginEnv(
            INSTALL_METHOD="serverless",
            SERVERLESS_HOST="127.0.0.1",
            SERVERLESS_PORT=free_tcp_port,
            MAX_WORKER=1,
        )
    )
    async with httpx2.AsyncClient(
        base_url=f"http://127.0.0.1:{free_tcp_port}"
    ) as client:
        serving = asyncio.create_task(plugin.serve())
        try:
            await _ready(client)
            async with (
                client.stream(
                    "POST",
                    _INVOKE,
                    json={**call("first", echo="你好"), "app_id": "app"},
                    headers={
                        "Accept": "text/event-stream",
                        "Dify-Plugin-Session-ID": "first",
                    },
                ) as response,
                aclosing(response.aiter_bytes()) as chunks,
            ):
                assert response.headers["content-type"] == "text/html; charset=utf-8"
                body = await anext(chunks)
                while not body.endswith(b"\n\n"):
                    body += await anext(chunks)
                assert json.loads(body) == {
                    "event": "session",
                    "session_id": "first",
                    "data": {"type": "stream", "data": {"text": "你好", "app": "app"}},
                }
                assert (
                    await client.post(_INVOKE, json=call("full"))
                ).status_code == 503
            async with asyncio.timeout(2):
                await disconnected.wait()
            next_response = await client.post("/invoke", json=call("next", echo="ok"))
            stream, end = _frames(next_response)
            assert stream["data"]["data"]["text"] == "ok"
            assert end == {
                "event": "session",
                "session_id": "next",
                "data": {"type": "end", "data": {}},
            }
            pending = asyncio.create_task(
                client.post(_INVOKE, json=call("stop", echo="bye"))
            )
            async with asyncio.timeout(2):
                await stopping.wait()
        finally:
            serving.cancel()
            with pytest.raises(asyncio.CancelledError):
                await serving
        stream, error, end = _frames(await pending)
        assert error["data"]["data"]["error_type"] == "CancelledError"
        assert end["data"]["type"] == "end"
        assert plugin._connection is None
        with pytest.raises(httpx2.ConnectError):
            await client.get("/health")


@pytest.mark.parametrize(("shutdown", "size"), [(False, 8192), (True, 1024 * 1024)])
async def test_nonreading_peer_releases_socket_and_buffer(
    monkeypatch: pytest.MonkeyPatch, free_tcp_port: int, shutdown: bool, size: int
) -> None:
    paused = asyncio.Event()
    stalled_bytes = 0
    closed = asyncio.Queue[serverless.H11Protocol]()

    class ObservedHTTP(serverless.H11Protocol):
        def pause_writing(self) -> None:
            nonlocal stalled_bytes
            stalled_bytes = self.transport.get_write_buffer_size()
            super().pause_writing()
            paused.set()

        def connection_lost(self, exc: Exception | None) -> None:
            super().connection_lost(exc)
            closed.put_nowait(self)

    async def dispatch(_session: Session, _data: dict) -> AsyncGenerator[dict, None]:
        await asyncio.sleep(0)
        while True:
            yield {"text": "x" * size}

    monkeypatch.setattr(serverless, "H11Protocol", ObservedHTTP)
    config = DifyPluginEnv(
        INSTALL_METHOD="serverless",
        SERVERLESS_HOST="127.0.0.1",
        SERVERLESS_PORT=free_tcp_port,
        SHUTDOWN_TIMEOUT=0.1,
    )
    connection = Connection(config, Mock(dispatch=dispatch))
    serving = asyncio.create_task(serverless.serve_serverless(connection))
    try:
        async with (
            asyncio.timeout(3),
            httpx2.AsyncClient(base_url=f"http://127.0.0.1:{free_tcp_port}") as client,
        ):
            await _ready(client)
            async with client.stream("POST", _INVOKE, json=call("stall")):
                await paused.wait()
                if shutdown:
                    serving.cancel()
                protocol = await closed.get()
                if size == 8192:
                    assert 0 < stalled_bytes < 64 * 1024
                await asyncio.gather(*protocol.tasks)
                assert protocol.transport.get_write_buffer_size() == 0
                assert not connection.requests
                assert connection.active_bytes == 0
    finally:
        if not serving.cancelling():
            serving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await serving


def _client(connection: Connection) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        base_url="http://plugin.test",
        transport=httpx2.ASGITransport(
            app=cast("Callable", serverless._Serverless(connection))
        ),
    )


async def test_invalid_input_and_output_limits(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def dispatch(_session: Session, _data: dict) -> AsyncGenerator[dict, None]:
        await asyncio.sleep(0)
        yield {"text": "x" * 2048}

    connection = Connection(
        DifyPluginEnv(
            INSTALL_METHOD="serverless",
            MAX_INPUT_FRAME_BYTES=1024,
            MAX_OUTPUT_FRAME_BYTES=512,
        ),
        Mock(dispatch=dispatch),
    )
    async with _client(connection) as client:
        assert (await client.get("/missing")).status_code == 404
        assert (await client.get("/invoke")).status_code == 405
        assert (await client.post("/health")).status_code == 405
        assert (await client.post(_INVOKE, content=b"text")).status_code == 415
        bad = await client.post(
            _INVOKE, headers=_JSON, content=b'{"secret":"private-value"'
        )
        assert bad.status_code == 400
        assert "private-value" not in bad.text + caplog.text
        assert (await client.post(_INVOKE, json=reply("s", "r"))).status_code == 400
        assert (await client.post(_INVOKE, json=call("x" * 500))).status_code == 400
        large = await client.post(
            _INVOKE, headers=_JSON, content=Fragments(b"x" * 1025)
        )
        assert large.status_code == 413
        response = await client.post(
            _INVOKE,
            headers={"Content-Type": "application/vnd.dify+json"},
            content=Fragments(json.dumps(call("small")).encode()),
        )
        error, end = _frames(response)
        assert error["data"]["data"]["error_type"] == "ValueError"
        assert end["data"]["type"] == "end"
        assert all(len(line) + 2 <= 512 for line in response.content.split(b"\n\n"))
    assert not connection.requests
    assert connection.active_bytes == 0


@pytest.mark.parametrize("reason", ["Plugin request cancelled", "self"])
async def test_self_cancellation_keeps_the_terminal_frames(reason: str) -> None:
    async def dispatch(session: Session, _data: dict) -> AsyncGenerator[dict, None]:
        yield {"first": True}
        await asyncio.sleep(0)
        if reason == "self":
            task = asyncio.current_task()
            assert task is not None
            task.cancel(reason)
            return
        assert connection.cancel(session.session_id)
        raise asyncio.CancelledError(reason)

    connection = Connection(
        DifyPluginEnv(INSTALL_METHOD="serverless"), Mock(dispatch=dispatch)
    )
    async with _client(connection) as client:
        response = await client.post(_INVOKE, json=call("self"))
    stream, error, end = (frame["data"] for frame in _frames(response))
    assert stream == {"type": "stream", "data": {"first": True}}
    assert error["type"] == "error"
    assert error["data"]["error_type"] == "CancelledError"
    assert error["data"]["message"] == reason
    assert end == {"type": "end", "data": {}}
    assert not connection.requests
    assert connection.active_bytes == 0


async def test_cancelling_the_http_task_still_cancels_the_handler() -> None:
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def dispatch(_session: Session, _data: dict) -> AsyncGenerator[dict, None]:
        try:
            yield {"first": True}
            started.set()
            await asyncio.Future()
        finally:
            stopped.set()

    connection = Connection(
        DifyPluginEnv(INSTALL_METHOD="serverless"), Mock(dispatch=dispatch)
    )
    async with _client(connection) as client:
        pending = asyncio.create_task(client.post(_INVOKE, json=call("stop")))
        await started.wait()
        pending.cancel("HTTP shutdown")
        with pytest.raises(asyncio.CancelledError, match="HTTP shutdown"):
            await pending
    assert stopped.is_set()
    assert not connection.requests
    assert connection.active_bytes == 0


async def test_idle_timeout_resets_per_frame_and_preserves_partial_results() -> None:
    closed = asyncio.Event()

    async def dispatch(_session: Session, _data: dict) -> AsyncGenerator[dict, None]:
        try:
            for index in range(4):
                await asyncio.sleep(0.06)
                yield {"index": index}
            await asyncio.Future()
        finally:
            closed.set()

    connection = Connection(
        DifyPluginEnv(INSTALL_METHOD="serverless", MAX_REQUEST_TIMEOUT=0.2),
        Mock(dispatch=dispatch),
    )
    async with _client(connection) as client:
        response = await client.post(_INVOKE, json=call("timed"))
    assert [frame["data"]["data"]["index"] for frame in _frames(response)] == list(
        range(4)
    )
    assert closed.is_set()
    assert not connection.requests
    assert connection.active_bytes == 0


async def test_partial_upload_charged_until_timeout() -> None:
    connection = Connection(
        DifyPluginEnv(
            INSTALL_METHOD="serverless",
            MAX_ACTIVE_REQUEST_BYTES=500,
            MAX_REQUEST_TIMEOUT=0.1,
        ),
        Mock(),
    )
    uploading = asyncio.Event()

    async def chunks() -> AsyncGenerator[bytes, None]:
        yield b"x" * 450
        uploading.set()
        await asyncio.Future()

    async with _client(connection) as client:
        pending = asyncio.create_task(
            client.post(_INVOKE, headers=_JSON, content=chunks())
        )
        await uploading.wait()
        assert (await client.post(_INVOKE, json=call("over"))).status_code == 503
        assert (await pending).status_code == 408
        assert connection.active_bytes == 0
        assert (await client.post(_INVOKE, json={})).status_code == 400


@pytest.mark.parametrize(
    ("stage", "expected"),
    [
        ("upload", []),
        ("headers", ["http.response.start"]),
        ("before_dispatch", ["http.response.start"]),
        ("write", ["http.response.start", "http.response.body"]),
    ],
)
async def test_disconnect_or_send_failure_releases_capacity(
    stage: str, expected: list[str]
) -> None:
    closed = asyncio.Event()
    writes = []

    async def dispatch(_session: Session, _data: dict) -> AsyncGenerator[dict, None]:
        try:
            await asyncio.sleep(0)
            yield {"first": True}
            pytest.fail("advanced past a failed HTTP write")
        finally:
            closed.set()

    async def send(event: uvicorn._types.ASGISendEvent) -> None:
        writes.append(event["type"])
        if stage == "headers" or event["type"] == "http.response.body":
            await asyncio.sleep(0)
            raise BrokenPipeError

    connection = Connection(
        DifyPluginEnv(INSTALL_METHOD="serverless"), Mock(dispatch=dispatch)
    )
    events = asyncio.Queue[uvicorn._types.ASGIReceiveEvent]()
    body = json.dumps(call("s")).encode()
    events.put_nowait({
        "type": "http.request",
        "body": body[:10] if stage == "upload" else body,
        "more_body": stage == "upload",
    })
    if stage in {"upload", "before_dispatch"}:
        events.put_nowait({"type": "http.disconnect"})
    scope = cast(
        "uvicorn._types.HTTPScope",
        {
            "path": "/invoke",
            "method": "POST",
            "headers": [(b"content-type", b"application/json")],
        },
    )
    app = serverless._Serverless(connection)
    await app(scope, events.get, send)
    assert writes == expected
    assert closed.is_set() is (stage == "write")
    assert app.reading == 0
    assert not connection.requests
    assert connection.active_bytes == 0

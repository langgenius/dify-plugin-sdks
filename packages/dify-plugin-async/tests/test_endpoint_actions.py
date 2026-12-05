import asyncio
import gzip
import json
import sqlite3
from collections.abc import AsyncGenerator, Iterator
from contextvars import ContextVar
from threading import Event, get_ident
from typing import Self

import pytest
from werkzeug import Response

from dify_plugin_async import call_on_close_in_worker
from dify_plugin_async.http_message import (
    decode_request,
    encode_response,
    response_chunks,
)
from dify_plugin_async.workers import run_blocking

from .conftest import _run_plugin
from .wire import receive, results, send

pytestmark = pytest.mark.anyio


@pytest.fixture
async def endpoint_process(
    request: pytest.FixtureRequest,
) -> AsyncGenerator[asyncio.subprocess.Process, None]:
    logs = ["Installed endpoint: ['/echo/<int:item>', '/streams/<mode>']"]
    async with _run_plugin("endpoint", request, logs=logs) as process:
        yield process


def endpoint_call(
    session_id: str,
    path: str,
    *,
    method: str = "GET",
    body: bytes = b"",
    headers: bytes = b"",
    settings: dict | None = None,
) -> dict:
    request = (
        f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n".encode()
        + headers
        + f"Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    return {
        "session_id": session_id,
        "event": "request",
        "data": {
            "type": "endpoint",
            "action": "invoke_endpoint",
            "raw_http_request": request.hex(),
            "settings": settings or {},
        },
    }


async def test_endpoint_routes_bodies_and_errors(
    endpoint_process: asyncio.subprocess.Process,
) -> None:
    binary = endpoint_call(
        "binary",
        "/echo/004",
        method="POST",
        body=b"\x00\xff",
        settings={"label": "configured"},
    )
    missing_settings = endpoint_call("schema", "/echo/4", method="POST")
    del missing_settings["data"]["settings"]
    unknown_action = endpoint_call(
        "action", "/echo/4", method="POST", settings={"label": "ok"}
    )
    unknown_action["data"]["action"] = "unknown"
    probes = [
        binary,
        endpoint_call("absent", "/missing"),
        endpoint_call("method", "/echo/4"),
        endpoint_call("converter", "/echo/text", method="POST"),
        endpoint_call("handler", "/echo/4", method="POST"),
        endpoint_call("stream", "/streams/ok"),
        endpoint_call("broken", "/streams/fail"),
        missing_settings,
        unknown_action,
    ]
    await send(endpoint_process, *probes)
    output = await results(endpoint_process, *(probe["session_id"] for probe in probes))
    for frames in output.values():
        assert frames.pop() == {"type": "end", "data": {}}
    assert output["binary"] == [
        {
            "type": "stream",
            "data": {
                "status": 201,
                "headers": {
                    "Content-Type": "application/octet-stream",
                    "Content-Length": "2",
                    "X-Route-Id": "4",
                    "Set-Cookie": "two=2",
                    "X-Setting": "configured",
                },
                "result": "00ff",
            },
        }
    ]
    for case in ("absent", "method", "converter", "handler"):
        (frame,) = output[case]
        assert frame["type"] == "stream"
        response = frame["data"]
        assert response["status"] == (500 if case == "handler" else 404)
        assert bytes.fromhex(response["result"]) == (
            b"Internal Server Error" if case == "handler" else b"Not Found"
        )
    assert output["action"] == []
    assert output["schema"][0]["data"]["error_type"] == "ValidationError"
    assert output["stream"] == [
        {
            "type": "stream",
            "data": {
                "status": 206,
                "headers": {"Content-Type": "application/octet-stream"},
            },
        },
        {"type": "stream", "data": {"result": "68c3a9"}},
        {"type": "stream", "data": {"result": "00ff"}},
    ]
    assert output["broken"][:-1] == output["stream"]
    error = output["broken"][-1]
    assert error["type"] == "error"
    assert error["data"]["error_type"] == "OSError"
    assert error["data"]["message"] == "upstream ended"


async def test_multipart_files_and_cancelled_stream_are_closed(
    endpoint_process: asyncio.subprocess.Process,
) -> None:
    await send(endpoint_process, endpoint_call("waiting", "/streams/wait"))
    head = await receive(endpoint_process)
    first = await receive(endpoint_process)
    assert head["data"]["data"]["status"] == 206
    assert first["data"]["data"] == {"result": "68c3a9"}

    body = (
        b"--files\r\n"
        b'Content-Disposition: form-data; name="file"; filename="data.bin"\r\n'
        b"Content-Type: application/octet-stream\r\n\r\n\x00\xff\r\n--files--\r\n"
    )
    await send(
        endpoint_process,
        endpoint_call(
            "upload",
            "/echo/1",
            method="POST",
            body=body,
            headers=b"Content-Type: multipart/form-data; boundary=files\r\n",
            settings={"label": "file"},
        ),
    )
    upload, end = (await results(endpoint_process, "upload"))["upload"]
    assert upload["data"]["result"] == "00ff"
    assert end["type"] == "end"
    await send(
        endpoint_process,
        endpoint_call("stop", "/echo/2", method="POST", settings={"cancel": "waiting"}),
    )
    done = await results(endpoint_process, "stop", "waiting")
    assert [frame["type"] for frame in done["waiting"]] == ["error", "end"]
    assert bytes.fromhex(done["stop"][0]["data"]["result"]) == b"True"
    await send(
        endpoint_process,
        endpoint_call("status", "/echo/3", method="POST", settings={"inspect": True}),
    )
    state = (await results(endpoint_process, "status"))["status"][0]["data"]["result"]
    assert json.loads(bytes.fromhex(state)) == {
        "closed": ["wait:body", "wait:response"],
        "uploads": [True],
    }


async def test_buffered_webhook_keeps_utf8_query_cookies_and_binary() -> None:
    raw = (
        b"POST /caf\xc3\xa9/a b%3Fc?tag=x&tag=y HTTP/1.1\r\nHost: example.com:8080\r\n"
        b"Accept: application/json\r\nAccept: text/plain\r\n"
        b"Transfer-Encoding: chunked\r\n\r\n\x00\xff"
    )
    with decode_request(raw.hex()) as request:
        assert request.path == "/café/a b?c"
        assert request.args.getlist("tag") == ["x", "y"]
        assert request.host == "example.com:8080"
        assert request.headers["Accept"] == "text/plain"
        assert [name for name, _ in request.headers] == [
            "Host",
            "Accept",
            "Content-Length",
        ]
        assert request.content_length == 2
        assert request.get_data() == b"\x00\xff"
    assert request.input_stream.closed

    closed = []

    async def body() -> AsyncGenerator[bytes, None]:
        try:
            yield b"\x00"
            await asyncio.sleep(0)
            yield b"\xff"
        finally:
            closed.append("body")

    response = Response(body(), status=207, content_type="application/octet-stream")
    response.headers.add("Set-Cookie", "one=1")
    response.headers.add("Set-Cookie", "two=2")
    response.headers["X-Title"] = "café"
    response.headers["Content-Length"] = "100"
    response.headers["Transfer-Encoding"] = "chunked"
    response.call_on_close(lambda: closed.append("response"))
    assert bytes.fromhex(await encode_response(response)) == (
        b"HTTP/1.1 207 \r\nContent-Type: application/octet-stream\r\n"
        b"Set-Cookie: one=1\r\nSet-Cookie: two=2\r\nX-Title: caf\xc3\xa9\r\n"
        b"Content-Length: 2\r\n\r\n\x00\xff"
    )
    assert closed == ["body", "response"]


async def test_cancelled_sync_iterator_closes_after_its_pending_read() -> None:
    reading, release = Event(), Event()
    closed = []

    def pieces() -> Iterator[bytes]:
        try:
            yield b"first"
            reading.set()
            assert release.wait(3)
            yield b"last"
        finally:
            closed.append("iterator")

    iterator = pieces()

    class Body:
        def __iter__(self) -> Iterator[bytes]:
            return iterator

        def close(self) -> None:
            closed.append("body")

    response = Response(Body())
    response.call_on_close(lambda: closed.append("response"))

    async def consume() -> None:
        async with response_chunks(response) as chunks:
            assert await anext(chunks) == b"first"
            await anext(chunks)

    task = asyncio.create_task(consume())
    try:
        assert await asyncio.to_thread(reading.wait, 3)
        task.cancel()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert closed == ["iterator", "body", "response"]


@pytest.mark.parametrize(
    "endpoint_process", [{"MAX_OUTPUT_FRAME_BYTES": "4096"}], indirect=True
)
async def test_oversize_endpoint_stops_reading_and_accepts_next_call(
    endpoint_process: asyncio.subprocess.Process,
) -> None:
    await send(endpoint_process, endpoint_call("batch", "/streams/batch"))
    error, end = (await results(endpoint_process, "batch"))["batch"]
    assert error["type"] == "error"
    assert error["data"]["message"] == "Output exceeds the configured frame limit"
    assert end["type"] == "end"
    await send(
        endpoint_process,
        endpoint_call("inspect", "/echo/1", method="POST", settings={"inspect": True}),
    )
    state = (await results(endpoint_process, "inspect"))["inspect"][0]["data"]["result"]
    assert json.loads(bytes.fromhex(state))["closed"] == ["read"] * 5 + [
        "iterator",
        "response",
    ]
    payload = bytes(1900)
    await send(
        endpoint_process,
        endpoint_call(
            "healthy", "/echo/2", method="POST", body=payload, settings={"label": "ok"}
        ),
    )
    healthy, end = (await results(endpoint_process, "healthy"))["healthy"]
    assert bytes.fromhex(healthy["data"]["result"]) == payload
    assert end["type"] == "end"


async def test_oversize_trigger_stops_and_closes_async_body() -> None:
    events = []

    async def body() -> AsyncGenerator[bytes, None]:
        try:
            for _ in range(16):
                await asyncio.sleep(0)
                events.append("read")
                yield bytes(512)
        finally:
            events.append("body")

    response = Response(body(), content_type="application/octet-stream")
    response.call_on_close(lambda: events.append("response"))
    with pytest.raises(ValueError, match="Output exceeds the configured frame limit"):
        await encode_response(response, max_frame_bytes=4096)
    assert events == ["read"] * 5 + ["body", "response"]


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_response_close_and_callbacks_run_in_the_request_context(
    asynchronous: bool,
) -> None:
    close_order = []
    current = ContextVar("endpoint_context")
    request_token = current.set("response")
    callback_token = current.set("callback")
    owner = asyncio.current_task()

    class Tracked(Response):
        def close(self) -> None:
            assert asyncio.current_task() is owner
            close_order.append("response")
            super().close()
            current.reset(request_token)

    async def body() -> AsyncGenerator[bytes, None]:
        try:
            await asyncio.sleep(0)
            yield b"ok"
        finally:
            close_order.append("body")

    # The async SDK extends Werkzeug's body contract to allow async iterables.
    response = Tracked(body() if asynchronous else b"ok")  # ty: ignore[invalid-argument-type]

    def callback() -> None:
        assert asyncio.current_task() is owner
        current.reset(callback_token)
        assert current.get() == "response"
        close_order.append("callback")

    response.call_on_close(callback)
    async with response_chunks(response) as chunks:
        assert await anext(chunks) == b"ok"
    assert current.get(None) is None
    assert close_order == (["body"] if asynchronous else []) + ["response", "callback"]


class Rows:
    connection: sqlite3.Connection | None = None
    cursor: sqlite3.Cursor | None = None
    closed: bool = False

    def __iter__(self) -> Self:
        return self

    def __next__(self) -> bytes:
        if self.cursor is None:
            self.connection = sqlite3.connect(":memory:")
            self.cursor = self.connection.execute("SELECT 'a' UNION ALL SELECT 'b'")
        return next(self.cursor)[0].encode()

    def close(self) -> None:
        assert not self.closed
        self.closed = True
        if self.connection is not None:
            self.connection.close()


async def test_concurrent_sync_bodies_keep_their_cursors_and_close_once() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    ready = []

    class DelegatingResponse(Response):
        def close(self) -> None:
            super().close()
            assert isinstance(self.response, Rows)

    async def consume(response_class: type[Response]) -> None:
        rows = Rows()
        response = response_class(rows)
        original_task = asyncio.current_task()
        observed = []

        def callback() -> None:
            assert asyncio.current_task() is original_task
            assert response.response is rows
            observed.append(rows.closed)

        response.call_on_close(callback)
        async with response_chunks(response) as chunks:
            assert await anext(chunks) == b"a"
            ready.append(rows)
            if len(ready) == 8:
                started.set()
            await release.wait()
            assert await anext(chunks) == b"b"
        assert observed == [True]

    async with asyncio.TaskGroup() as group:
        for i in range(8):
            group.create_task(consume(Response if i % 2 else DelegatingResponse))
        try:
            await started.wait()
            # Suspended sync bodies have their own threads and capacity.
            assert await run_blocking(lambda: "available") == "available"
            queued = Rows()
            queued_response = Response(queued)
            seen = []
            queued_response.call_on_close(lambda: seen.append(queued.closed))

            async def pending() -> None:
                async with response_chunks(queued_response) as chunks:
                    await anext(chunks)

            task = group.create_task(pending())
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert seen == [True]
            assert queued.connection is None

            observed = []
            fast = Response(b"independent")
            fast.call_on_close(lambda: observed.append("closed"))
            assert bytes.fromhex(await encode_response(fast)).endswith(b"independent")
            assert observed == ["closed"]
        finally:
            release.set()


@pytest.mark.parametrize("use_get_data", [True, False])
@pytest.mark.parametrize("use_cursor", [True, False])
async def test_trigger_honors_custom_werkzeug_encoding(
    monkeypatch: pytest.MonkeyPatch, use_get_data: bool, use_cursor: bool
) -> None:
    class Custom(Response):
        pass

    def iter_encoded(response: Response) -> Iterator[bytes]:
        yield gzip.compress(b"".join(Response.iter_encoded(response)), mtime=0)

    def get_data(response: Response, as_text: bool = False) -> bytes | str:
        body = gzip.compress(Response.get_data(response), mtime=0)
        return body.decode() if as_text else body

    if use_get_data:
        monkeypatch.setattr(Custom, "get_data", get_data)
    else:
        monkeypatch.setattr(Custom, "iter_encoded", iter_encoded)
    rows = Rows()
    response = Custom(
        rows if use_cursor else b"accepted", headers={"Content-Encoding": "gzip"}
    )
    headers, body = bytes.fromhex(await encode_response(response)).split(b"\r\n\r\n", 1)
    decoded = gzip.decompress(body)
    if use_cursor and not use_get_data:
        # Werkzeug runs iter_encoded to materialize a streamed response and once
        # more to build get_data's return value.
        decoded = gzip.decompress(decoded)
    assert decoded == (b"ab" if use_cursor else b"accepted")
    assert rows.closed is use_cursor
    assert b"Content-Encoding: gzip" in headers
    assert f"Content-Length: {len(body)}".encode() in headers


@pytest.mark.parametrize("read_first", [False, True])
async def test_worker_close_orders_body_and_original_response_callbacks(
    read_first: bool,
) -> None:
    events = []
    local = ContextVar("endpoint_request")
    token = local.set("request")
    request_thread = get_ident()
    task = asyncio.current_task()

    class Body:
        def __iter__(self) -> Iterator[bytes]:
            try:
                yield b"part"
            finally:
                events.append("iterator")

        def close(self) -> None:
            assert get_ident() == request_thread
            events.append("body")

    class Tracked(Response):
        def close(self) -> None:
            assert asyncio.current_task() is task
            events.append("response")
            super().close()

    body = Body()
    response = Tracked(body)

    def release() -> None:
        assert get_ident() != request_thread
        assert local.get() == "request"
        local.set("worker")
        events.append("release")

    def complete() -> None:
        assert response.response is body
        assert local.get() == "request"
        local.reset(token)
        events.append("complete")

    assert call_on_close_in_worker(response, release) is release
    call_on_close_in_worker(response, lambda: events.append(local.get()))
    response.call_on_close(complete)
    async with response_chunks(response) as chunks:
        if read_first:
            assert await anext(chunks) == b"part"
    assert events == (["iterator"] if read_first else []) + [
        "body",
        "release",
        "worker",
        "response",
        "complete",
    ]


async def test_queued_worker_close_survives_repeated_cancellation() -> None:
    loop = asyncio.get_running_loop()
    busy = asyncio.Queue()
    free_workers = Event()
    finish_release = Event()
    releasing = asyncio.Event()
    response_ready = asyncio.Event()
    events = []

    def occupy() -> None:
        loop.call_soon_threadsafe(busy.put_nowait, None)
        assert free_workers.wait(5)

    async def invoke() -> None:
        raw = b"POST / HTTP/1.1\r\nHost: local\r\nContent-Length: 4\r\n\r\ndata"
        with decode_request(raw.hex()) as request:
            response = Response(b"reply")

            def release() -> None:
                loop.call_soon_threadsafe(releasing.set)
                assert finish_release.wait(5)
                events.append(request.input_stream.read())

            call_on_close_in_worker(response, release)
            response.call_on_close(lambda: events.append(request.input_stream.closed))
            async with response_chunks(response) as chunks:
                assert await anext(chunks) == b"reply"
                response_ready.set()
        events.append("unexpected completion")

    workers = [asyncio.create_task(run_blocking(occupy)) for _ in range(8)]
    request = None
    try:
        for _ in workers:
            await busy.get()
        request = asyncio.create_task(invoke())
        await response_ready.wait()
        request.cancel("queued")
        await asyncio.sleep(0)
        assert not request.done()
        assert not releasing.is_set()
        free_workers.set()
        await releasing.wait()
        request.cancel("running")
        assert bytes.fromhex(await encode_response(Response(b"peer"))).endswith(b"peer")
        assert not request.done()
        finish_release.set()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert events == [b"data", False]
    finally:
        free_workers.set()
        finish_release.set()
        if request is not None:
            await asyncio.gather(request, return_exceptions=True)
        await asyncio.gather(*workers)


async def test_worker_close_reports_multiple_failures_and_unwinds_response() -> None:
    response = Response(b"ok")
    visits = []

    def fail_on(name: str) -> None:
        visits.append(name)
        if name == "first":
            call_on_close_in_worker(response, lambda: visits.append("nested"))
        raise ValueError(name)

    call_on_close_in_worker(response, lambda: fail_on("first"))
    call_on_close_in_worker(response, lambda: fail_on("second"))
    call_on_close_in_worker(response, lambda: visits.append("third"))
    response.call_on_close(lambda: fail_on("ordinary"))

    async def consume() -> None:
        async with response_chunks(response):
            msg = "body"
            raise LookupError(msg)

    with pytest.raises(ValueError, match="ordinary") as failure:
        await consume()
    assert visits == ["first", "second", "third", "nested", "ordinary"]
    worker_errors = failure.value.__context__
    assert isinstance(worker_errors, ExceptionGroup)
    assert [str(exc) for exc in worker_errors.exceptions] == ["first", "second"]
    assert isinstance(worker_errors.__context__, LookupError)


async def test_worker_close_is_claimed_once_and_preserves_single_failure() -> None:
    response = Response(b"ok")
    visits = []
    error = OSError("release failed")

    def release() -> None:
        visits.append("release")
        raise error

    call_on_close_in_worker(response, release)
    with pytest.raises(OSError, match="release failed") as failure:
        await encode_response(response)
    assert failure.value is error
    assert bytes.fromhex(await encode_response(response)).endswith(b"ok")
    assert visits == ["release"]


def test_loop_shutdown_runs_worker_close_while_all_slots_are_in_use() -> None:
    released = Event()
    visits = []

    async def main() -> None:
        loop = asyncio.get_running_loop()
        busy = asyncio.Queue()
        request_ready = asyncio.Event()

        def occupy() -> None:
            loop.call_soon_threadsafe(busy.put_nowait, None)
            assert released.wait(5)

        async def hold_slot() -> None:
            try:
                await run_blocking(occupy)
            finally:
                # asyncio.run cancels every outstanding task together on shutdown.
                released.set()

        async def request() -> None:
            response = Response(b"ok")
            call_on_close_in_worker(response, lambda: visits.append("worker"))
            response.call_on_close(lambda: visits.append("ordinary"))
            async with response_chunks(response):
                request_ready.set()

        tasks = [asyncio.create_task(hold_slot()) for _ in range(8)]
        for _ in tasks:
            await busy.get()
        tasks.append(asyncio.create_task(request()))
        await request_ready.wait()
        await asyncio.sleep(0)
        assert not any(task.done() for task in tasks)

    try:
        asyncio.run(main())
    finally:
        released.set()
    assert visits == ["worker", "ordinary"]


async def test_cancelled_worker_cleanup_retains_its_error_and_original_callback() -> (
    None
):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    finish = Event()
    events = []
    error = OSError("shutdown failed")

    def release() -> None:
        loop.call_soon_threadsafe(started.set)
        assert finish.wait(5)
        raise error

    async def request() -> None:
        response = Response(b"ok")
        call_on_close_in_worker(response, release)
        response.call_on_close(lambda: events.append("ordinary"))
        async with response_chunks(response):
            pass

    task = asyncio.create_task(request())
    try:
        await started.wait()
        task.cancel("request stopped")
        await asyncio.sleep(0)
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError, match="request stopped") as failure:
        await task
    assert failure.value.__cause__ is error
    assert events == ["ordinary"]

"""Serve the daemon's HTTP requests on the plugin's asyncio loop."""

import asyncio
import math
from collections.abc import Callable, Mapping
from contextlib import suppress
from http import HTTPStatus

import uvicorn
from pydantic import ValidationError
from uvicorn._types import ASGIReceiveCallable, ASGISendCallable, HTTPScope
from uvicorn.protocols.http.h11_impl import H11Protocol

from .errors import ChannelClosedError
from .frames import (
    Frame,
    SessionMessage,
    encode_checked,
    encode_error_and_end,
    session_message,
)
from .plugin import Connection, Request
from .session import BufferBudget
from .workers import wait_for_close

# The published Flask routes use this header, including for the JSON stream.
_CONTENT_TYPE = (b"content-type", b"text/html; charset=utf-8")
_IDLE = "Serverless response timed out"


def _route(scope: HTTPScope) -> HTTPStatus | None:
    path, method = scope["path"], scope["method"]
    if path == "/health" and method == "GET":
        return HTTPStatus.OK
    if path not in {"/health", "/invoke"}:
        return HTTPStatus.NOT_FOUND
    if path != "/invoke" or method != "POST":
        return HTTPStatus.METHOD_NOT_ALLOWED
    header = dict(scope["headers"]).get(b"content-type", b"")
    content_type = header.partition(b";")[0].strip().lower()
    if content_type != b"application/json" and not (
        content_type.startswith(b"application/") and content_type.endswith(b"+json")
    ):
        return HTTPStatus.UNSUPPORTED_MEDIA_TYPE
    return None


async def _reply(send: ASGISendCallable, status: HTTPStatus) -> None:
    body = status.phrase.encode()
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [_CONTENT_TYPE, (b"content-length", str(len(body)).encode())],
    })
    await send({"type": "http.response.body", "body": body})


async def _no_reverse(_message: SessionMessage) -> None:  # ruff: ignore[unused-async]
    msg = "Serverless reverse calls require an HTTP transaction"
    raise RuntimeError(msg)


async def _disconnect(receive: ASGIReceiveCallable, request: Request) -> None:
    # After the last request chunk, the only remaining event is http.disconnect.
    with suppress(OSError):
        await receive()
    request.cancel("HTTP client disconnected")


class _Output:
    def __init__(self, request: Request, write: ASGISendCallable) -> None:
        self.request = request
        self.write = write
        self.config = request.session.config
        self.idle = self._timer()

    def _timer(self) -> asyncio.TimerHandle:
        return asyncio.get_running_loop().call_later(
            self.config.MAX_REQUEST_TIMEOUT, self.request.cancel, _IDLE
        )

    async def send(
        self, message: Mapping[str, object], *, guard: Callable[[], None] | None = None
    ) -> None:
        if guard is not None:
            guard()
        body = encode_checked(message, self.config.MAX_OUTPUT_FRAME_BYTES)
        try:
            await self.write({
                "type": "http.response.body",
                "body": body,
                "more_body": True,
            })
        except OSError as exc:
            msg = "HTTP client disconnected"
            raise ChannelClosedError(msg) from exc
        self.idle.cancel()
        self.idle = self._timer()
        # Uvicorn can accept an entire stream without suspending the producer.
        await asyncio.sleep(0)

    async def finish(self, failure: BaseException | None) -> None:
        sid = self.request.session.session_id
        limit = self.config.MAX_OUTPUT_FRAME_BYTES
        if self.request.cancellation == _IDLE:
            # As in the synchronous SDK, preserve partial output and close.
            terminal = b""
        elif failure is None:
            terminal = encode_checked(session_message(sid, "end", {}), limit)
        else:
            terminal = encode_error_and_end(sid, failure, limit)
        await self.write({"type": "http.response.body", "body": terminal})


class _Serverless:
    def __init__(self, connection: Connection) -> None:
        self.connection = connection
        self.budget = BufferBudget(connection.config.MAX_BUFFER_BYTES)
        self.reading = 0

    async def _read(
        self, receive: ASGIReceiveCallable
    ) -> bytearray | HTTPStatus | None:
        connection = self.connection
        config = connection.config
        if self.reading + len(connection.requests) >= config.MAX_WORKER:
            return HTTPStatus.SERVICE_UNAVAILABLE
        self.reading += 1
        body = bytearray()
        try:
            while True:
                event = await receive()
                if event["type"] != "http.request":
                    return None
                chunk = event.get("body", b"")
                if len(body) + len(chunk) > config.MAX_INPUT_FRAME_BYTES:
                    return HTTPStatus.REQUEST_ENTITY_TOO_LARGE
                if (
                    connection.active_bytes + len(chunk)
                    > config.MAX_ACTIVE_REQUEST_BYTES
                ):
                    return HTTPStatus.SERVICE_UNAVAILABLE
                body.extend(chunk)
                connection.active_bytes += len(chunk)
                if not event.get("more_body", False):
                    return body
        finally:
            # Transfer the reservation to Connection.admit without yielding.
            self.reading -= 1
            connection.active_bytes -= len(body)

    async def __call__(
        self, scope: HTTPScope, receive: ASGIReceiveCallable, send: ASGISendCallable
    ) -> None:
        try:
            status = _route(scope) or await self._invoke(receive, send)
            if status is not None:
                await _reply(send, status)
        except* OSError:
            pass

    async def _invoke(
        self, receive: ASGIReceiveCallable, send: ASGISendCallable
    ) -> HTTPStatus | None:
        try:
            async with asyncio.timeout(self.connection.config.MAX_REQUEST_TIMEOUT):
                body = await self._read(receive)
        except TimeoutError:
            return HTTPStatus.REQUEST_TIMEOUT
        if not isinstance(body, bytearray):
            return body
        try:
            frame = Frame.model_validate_json(body)
        except ValidationError:
            return HTTPStatus.BAD_REQUEST
        if frame.event != "request":
            return HTTPStatus.BAD_REQUEST
        request = self.connection.admit(frame, len(body), _no_reverse, self.budget)
        del body
        if not isinstance(request, Request):
            return HTTPStatus.BAD_REQUEST
        try:
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [_CONTENT_TYPE],
            })
            output = _Output(request, send)
            try:
                async with asyncio.TaskGroup() as tasks:
                    disconnect = tasks.create_task(_disconnect(receive, request))
                    # Keep the HTTP task alive if a plugin cancels itself.
                    worker = tasks.create_task(
                        request.run(self.connection.registration, frame.data, output)
                    )
                    del frame
                    await asyncio.wait({worker})
                    disconnect.cancel()
            finally:
                output.idle.cancel()
            if disconnect.cancelled():
                try:
                    failure = worker.result()
                except asyncio.CancelledError as exc:
                    failure = exc
                await output.finish(failure)
            return None
        finally:
            request.close()
            self.connection.release(request)


async def serve_serverless(connection: Connection) -> None:
    config = connection.config
    timeout = config.SHUTDOWN_TIMEOUT

    class _HTTP(H11Protocol):
        # Uvicorn can finish its ASGI task while a closing socket still has data.
        _drain: asyncio.TimerHandle | None = None
        _stop: asyncio.TimerHandle | None = None

        def connection_made(self, transport: asyncio.Transport) -> None:
            super().connection_made(transport)
            # A final partial write can stall below asyncio's default high watermark.
            transport.set_write_buffer_limits(high=0)

        def pause_writing(self) -> None:
            super().pause_writing()
            self._check_drain()

        def _check_drain(self, previous: int | None = None) -> None:
            pending = self.transport.get_write_buffer_size()
            if previous is not None and pending >= previous:
                self.transport.abort()
            elif pending:
                self._drain = self.loop.call_later(timeout, self._check_drain, pending)

        def resume_writing(self) -> None:
            super().resume_writing()
            if self._drain is not None:
                self._drain.cancel()
                self._drain = None

        def shutdown(self) -> None:
            super().shutdown()
            self._stop = self.loop.call_later(timeout, self.transport.abort)

        def connection_lost(self, exc: Exception | None) -> None:
            if self._drain is not None:
                self._drain.cancel()
            if self._stop is not None:
                self._stop.cancel()
            super().connection_lost(exc)

    server = uvicorn.Server(
        uvicorn.Config(
            _Serverless(connection),
            host=config.SERVERLESS_HOST,
            port=config.SERVERLESS_PORT,
            http=_HTTP,
            ws="none",
            lifespan="off",
            log_config=None,
            access_log=False,
            timeout_graceful_shutdown=math.ceil(timeout),
        )
    )
    serving = asyncio.create_task(server.serve())
    try:
        await asyncio.wait({serving})
    except asyncio.CancelledError as exc:
        server.should_exit = True
        for request in connection.requests.values():
            request.cancel("Plugin server cancelled")
        await wait_for_close(serving, exc)
    serving.result()

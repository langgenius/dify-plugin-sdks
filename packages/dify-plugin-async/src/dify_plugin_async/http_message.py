import asyncio
import binascii
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Callable,
    Generator,
    Iterable,
    Iterator,
)
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, ExitStack, aclosing, asynccontextmanager, closing
from contextvars import copy_context
from io import BytesIO
from types import GeneratorType
from urllib.parse import quote_from_bytes, unquote_to_bytes, urlsplit

import h11
from anyio import CapacityLimiter
from anyio.lowlevel import RunVar
from werkzeug import Request, Response

from .workers import close_in_worker, wait_for_close

_sync_bodies = RunVar[CapacityLimiter]("dify_http_sync_bodies")
_WORKER_CALLBACKS = "_dify_plugin_async_worker_close_callbacks"


def call_on_close_in_worker[F: Callable[[], object]](
    response: Response, callback: F
) -> F:
    """Register blocking cleanup for an SDK-managed Endpoint or Trigger response.

    Callbacks run in registration order after body cleanup and before Werkzeug's
    ordinary close callbacks. The worker receives a copy of the request context.

    Returns:
        The registered callback.
    """
    vars(response).setdefault(_WORKER_CALLBACKS, []).append(callback)
    return callback


class _BufferedRequest(Request):
    def close(self) -> None:
        try:
            super().close()
        finally:
            # Werkzeug closes uploaded files and leaves the WSGI input to its owner.
            self.input_stream.close()


def decode_request(raw_http_request: str) -> Request:
    """Decode the buffered request supplied by the daemon. The caller closes it."""
    raw = binascii.unhexlify(raw_http_request)
    if not raw:
        msg = "Empty HTTP request"
        raise ValueError(msg)
    head, separator, body = raw.partition(b"\r\n\r\n")
    if not separator:
        head, _, body = raw.partition(b"\n\n")
    line, *headers = head.split(b"\r\n" if b"\r\n" in head else b"\n")
    method, _, rest = line.partition(b" ")
    target, space, version = rest.rpartition(b" ")
    if not space:
        msg = "Invalid HTTP request line"
        raise ValueError(msg)
    if version not in {b"HTTP/1.0", b"HTTP/1.1"}:
        msg = "Invalid HTTP protocol"
        raise ValueError(msg)
    full_target = target.decode()
    if not full_target.isprintable():
        msg = "Invalid HTTP request target"
        raise ValueError(msg)
    path, _, query = full_target.partition("?")

    # The daemon can send a decoded path with spaces and UTF-8. h11 expects a URI.
    uri = quote_from_bytes(target, safe="/%:?#[]@!$&'()*+,;=").encode("ascii")
    request_line = b" ".join((method, uri, version))
    parser = h11.Connection(h11.SERVER)
    try:
        parser.receive_data(b"\r\n".join([request_line, *headers, b"", b""]))
        event = parser.next_event()
    except h11.ProtocolError as exc:
        raise ValueError(str(exc)) from exc
    if not isinstance(event, h11.Request):
        msg = "Invalid HTTP request"
        raise TypeError(msg)

    fields = dict(event.headers)
    length = fields.get(b"content-length")
    # The daemon has already removed transfer framing from the buffered body.
    if b"transfer-encoding" in fields and length is not None:
        msg = "Ambiguous HTTP body framing"
        raise ValueError(msg)
    if length is not None and int(length) != len(body):
        msg = "HTTP body does not match Content-Length"
        raise ValueError(msg)
    host = fields.get(b"host", b"localhost").decode()
    authority = urlsplit("//" + host)
    environ = {
        "REQUEST_METHOD": event.method.decode("ascii"),
        "SERVER_PROTOCOL": version.decode("ascii"),
        "SERVER_NAME": authority.hostname or host,
        "SERVER_PORT": str(80 if authority.port is None else authority.port),
        "PATH_INFO": unquote_to_bytes(path).decode("latin-1"),
        "QUERY_STRING": query,
        "wsgi.input": BytesIO(body),
        "wsgi.input_terminated": True,
        "wsgi.url_scheme": "http",
    }
    for name, value in event.headers:
        if b"_" in name:
            msg = "Invalid HTTP header"
            raise ValueError(msg)
        if name == b"transfer-encoding":
            continue
        key = name.decode("ascii").upper().replace("-", "_")
        if name not in {b"content-type", b"content-length"}:
            key = "HTTP_" + key
        elif key in environ:
            msg = f"Duplicate HTTP header: {name.decode('ascii')}"
            raise ValueError(msg)
        environ[key] = value.decode()
    if length is None and body:
        environ["CONTENT_LENGTH"] = str(len(body))
    return _BufferedRequest(environ)


def _chunk(value: object) -> bytes:
    if isinstance(value, str):
        return value.encode()
    if isinstance(value, bytes | bytearray | memoryview):
        return bytes(value)
    msg = "HTTP response chunks must be text or bytes"
    raise TypeError(msg)


class _ConsumedBody:
    """Let Werkzeug restore its already-closed body before running close callbacks."""

    def __init__(self, response: Response) -> None:
        self.response = response
        self.body = response.response

    def __iter__(self) -> Iterator[bytes]:
        return iter(())

    def close(self) -> None:
        self.response.response = self.body


async def _close_in_worker(response: Response) -> None:
    callbacks = vars(response).pop(_WORKER_CALLBACKS, None)
    if not callbacks:
        return

    def release() -> None:
        failures = []

        def close(callback: Callable[[], object]) -> None:
            try:
                callback()
            except Exception as exc:
                failures.append(exc)

        # Process-control exceptions also unwind through the remaining callbacks.
        batch = callbacks
        while batch:
            with ExitStack() as releases:
                for callback in reversed(batch):
                    releases.callback(close, callback)
            batch = vars(response).pop(_WORKER_CALLBACKS, None)
        if len(failures) == 1:
            raise failures[0]
        if failures:
            msg = "HTTP response worker cleanup failed"
            raise ExceptionGroup(msg, failures)

    context = copy_context()
    await close_in_worker(lambda: context.run(release))


def _owned_items(body: Iterable, mark_body_closed: Callable[[], None]) -> Generator:
    iterator = iter(body)
    try:
        # A 'yield from' would close the child a second time when this view is closed.
        for item in iterator:  # ruff: ignore[yield-in-for-loop]
            yield item
    finally:
        if close := getattr(iterator, "close", None):
            if iterator is body and not isinstance(iterator, GeneratorType):
                mark_body_closed()
            close()


def _custom_encoding(
    response: Response, mark_body_closed: Callable[[], None]
) -> Generator:
    body = response.response
    if not isinstance(body, Iterator) or not hasattr(body, "close"):
        yield response.get_data()
        return
    # Werkzeug.make_sequence registers the old body's close as a response callback.
    # Give it a generator whose finalization already occurs on the iterator's thread.
    with closing(_owned_items(body, mark_body_closed)) as source:
        response.response = source
        try:
            yield response.get_data()
        finally:
            if response.response is source:
                response.response = body


async def _sync_chunks(items: Generator) -> AsyncGenerator[bytes, None]:
    # A synchronous generator may open a cursor or set a ContextVar on its first read.
    # Keep its reads and finalization in one thread without prefetching another chunk.
    limiter = _sync_bodies.get(None)
    if limiter is None:
        limiter = CapacityLimiter(8)
        _sync_bodies.set(limiter)
    loop = asyncio.get_running_loop()
    context = copy_context()
    end = object()

    async with limiter:
        with ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="dify-http-body"
        ) as worker:
            try:
                while (
                    item := await loop.run_in_executor(
                        worker, context.run, next, items, end
                    )
                ) is not end:
                    yield _chunk(item)  # ruff: ignore[yield-in-context-manager-in-async-generator]
            finally:
                # Submit behind any read that was in progress when cancellation arrived.
                await wait_for_close(
                    loop.run_in_executor(worker, context.run, items.close)
                )


@asynccontextmanager
async def response_chunks(
    response: Response, *, encoded: bool = False
) -> AsyncGenerator[AsyncIterator[bytes], None]:
    """Own the Werkzeug response and release it in the request's original task."""
    body = response.response
    body_closed = False

    def mark_body_closed() -> None:
        nonlocal body_closed
        body_closed = True

    def close_response() -> None:
        if not body_closed or response.response is not body:
            response.close()
            return
        consumed = _ConsumedBody(response)
        response.response = consumed
        try:
            response.close()
        finally:
            # A subclass can omit super().close() or install its own replacement.
            if response.response is consumed:
                consumed.close()

    def close_body_before_worker() -> None:
        if (
            vars(response).get(_WORKER_CALLBACKS)
            and not body_closed
            and response.response is body
            and (stop := getattr(body, "close", None))
        ):
            if not isinstance(body, GeneratorType):
                mark_body_closed()
            stop()

    async with AsyncExitStack() as owners:
        owners.callback(close_response)
        owners.push_async_callback(_close_in_worker, response)
        owners.callback(close_body_before_worker)
        if isinstance(body, AsyncIterable):
            if stop := getattr(body, "aclose", None):
                owners.push_async_callback(stop)
            iterator = aiter(body)
            if iterator is not body and (stop := getattr(iterator, "aclose", None)):
                owners.push_async_callback(stop)

            async def chunks() -> AsyncGenerator[bytes, None]:
                async for item in iterator:
                    yield _chunk(item)

            parts = chunks()
        elif encoded and (
            type(response).get_data is not Response.get_data
            or type(response).iter_encoded is not Response.iter_encoded
            or response.direct_passthrough
            or not response.implicit_sequence_conversion
        ):
            # Trigger serializes the public, encoded Werkzeug body. A response
            # subclass may supply compression or its own complete representation.
            parts = _sync_chunks(_custom_encoding(response, mark_body_closed))
        elif isinstance(body, str | bytes | bytearray | memoryview | list | tuple):

            async def buffered() -> AsyncGenerator[bytes, None]:  # ruff: ignore[unused-async]
                values = body if isinstance(body, list | tuple) else (body,)
                for item in values:
                    yield _chunk(item)

            parts = buffered()
        else:
            parts = _sync_chunks(_owned_items(body, mark_body_closed))
        async with aclosing(parts):
            yield parts


def _check_hex_size(size: int, max_frame_bytes: int | None) -> None:
    # The outer JSON frame adds more bytes. Output checks its final encoded size.
    if max_frame_bytes is not None and size * 2 > max_frame_bytes:
        msg = "Output exceeds the configured frame limit"
        raise ValueError(msg)


async def collect_body(
    chunks: AsyncIterator[bytes], max_frame_bytes: int | None
) -> bytearray:
    body = bytearray()
    async for chunk in chunks:
        _check_hex_size(len(body) + len(chunk), max_frame_bytes)
        body.extend(chunk)
    return body


async def encode_response(
    response: Response, *, max_frame_bytes: int | None = None
) -> str:
    """Return the complete Trigger HTTP response as hex, closing its body afterward."""
    async with response_chunks(response, encoded=True) as chunks:
        body = await collect_body(chunks, max_frame_bytes)
        headers = [
            (name.encode("ascii"), value.encode())
            for name, value in response.headers
            if name.lower() not in {"content-length", "transfer-encoding"}
        ]
        headers.append((b"Content-Length", str(len(body)).encode("ascii")))
        writer = h11.Connection(h11.SERVER)
        try:
            head = writer.send(
                h11.Response(status_code=response.status_code, headers=headers)
            )
            data = writer.send(h11.Data(data=bytes(body)))
            end = writer.send(h11.EndOfMessage())
        except h11.ProtocolError as exc:
            raise ValueError(str(exc)) from exc
        parts = (head or b"", data or b"", end or b"")
        _check_hex_size(sum(map(len, parts)), max_frame_bytes)
        return b"".join(parts).hex()

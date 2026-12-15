import asyncio
import binascii
import sys
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Callable,
    Generator,
    Iterable,
    Iterator,
)
from contextlib import (
    AsyncExitStack,
    ExitStack,
    aclosing,
    asynccontextmanager,
    closing,
    nullcontext,
    suppress,
)
from contextvars import Context, copy_context
from http import HTTPStatus
from inspect import isawaitable
from io import BytesIO
from typing import TYPE_CHECKING, Protocol, cast
from urllib.parse import quote_from_bytes, unquote_to_bytes, urlsplit

import h11
from anyio import CancelScope, Semaphore
from anyio.lowlevel import RunVar, checkpoint_if_cancelled
from werkzeug import Request, Response

from .errors import frame_limit_error
from .http import read_limited
from .session import get_current_session
from .workers import close_in_worker

if TYPE_CHECKING:
    from .trigger import EventDispatch

_sync_bodies = RunVar[Semaphore]("dify_http_sync_bodies")
_SYNC_CONTEXT = "_dify_plugin_sdk_sync_context"
_WORKER_CALLBACKS = "_dify_plugin_sdk_worker_close_callbacks"
_ASCII_SPACE = 0x20
_ASCII_DEL = 0x7F
BODYLESS_STATUSES = frozenset({
    HTTPStatus.NO_CONTENT,
    HTTPStatus.RESET_CONTENT,
    HTTPStatus.NOT_MODIFIED,
})


class _RawHTTPRequest(Protocol):
    raw_http_request: str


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


def _parse_host(host: str) -> tuple[str, int]:
    if (
        not host
        or not host.isascii()
        or host.endswith(":")
        or any(
            ord(ch) <= _ASCII_SPACE or ord(ch) == _ASCII_DEL or ch in "@\\"
            for ch in host
        )
    ):
        msg = "Invalid HTTP Host header"
        raise ValueError(msg)
    try:
        authority = urlsplit("//" + host)
        port = authority.port
    except ValueError as exc:
        msg = "Invalid HTTP Host header"
        raise ValueError(msg) from exc
    if not authority.hostname or authority.netloc != host:
        msg = "Invalid HTTP Host header"
        raise ValueError(msg)
    return authority.hostname, 80 if port is None else port


def _header_value(raw: bytes) -> str:
    # Dify and the released SDK use UTF-8. The daemon can forward arbitrary HTTP bytes.
    try:
        return raw.decode()
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _decode_bytes(raw: bytes) -> Request:
    if not raw:
        msg = "Empty HTTP request"
        raise ValueError(msg)
    # Only the request line determines framing. The body can use either line ending.
    first_lf = raw.find(b"\n")
    eol = b"\r\n" if raw.endswith(b"\r", 0, first_lf) else b"\n"
    head, separator, body = raw.partition(eol * 2)
    del raw
    if not separator:
        msg = "Invalid HTTP header framing"
        raise ValueError(msg)
    raw_lines = head.split(eol)
    if any(b"\r" in part or b"\n" in part for part in raw_lines):
        msg = "Invalid HTTP header framing"
        raise ValueError(msg)
    line, *headers = raw_lines
    method, _, rest = line.partition(b" ")
    target, space, version = rest.rpartition(b" ")
    if not space:
        msg = "Invalid HTTP request line"
        raise ValueError(msg)
    if version not in {b"HTTP/1.0", b"HTTP/1.1"}:
        msg = "Invalid HTTP protocol"
        raise ValueError(msg)
    if (
        not target
        or target != target.strip(b" ")
        or b"#" in target
        or not target.decode().isprintable()
    ):
        msg = "Invalid HTTP request target"
        raise ValueError(msg)
    raw_path, _, raw_query = target.partition(b"?")
    decoded_path = unquote_to_bytes(raw_path)
    if any(byte < _ASCII_SPACE or byte == _ASCII_DEL for byte in decoded_path):
        msg = "Invalid HTTP request target"
        raise ValueError(msg)

    # The daemon can send a decoded path with spaces and UTF-8. h11 expects a URI.
    uri = quote_from_bytes(target, safe="/%:?[]@!$&'()*+,;=").encode("ascii")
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
    host = _header_value(fields.get(b"host", b"localhost"))
    server_name, server_port = _parse_host(host)
    environ = {
        "REQUEST_METHOD": event.method.decode("ascii"),
        "SERVER_PROTOCOL": version.decode("ascii"),
        "SERVER_NAME": server_name,
        "SERVER_PORT": str(server_port),
        "PATH_INFO": decoded_path.decode("latin-1"),
        "QUERY_STRING": raw_query.decode("latin-1"),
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
        decoded = _header_value(value)
        if name == b"cookie" and key in environ:
            environ[key] = f"{environ[key]}; {decoded}"
        else:
            environ[key] = decoded
    if length is None and body:
        environ["CONTENT_LENGTH"] = str(len(body))
    return _BufferedRequest(environ)


def decode_request(raw_http_request: str) -> Request:
    """Decode the buffered request supplied by the daemon. The caller closes it."""
    return _decode_bytes(binascii.unhexlify(raw_http_request))


def pop_request(call: _RawHTTPRequest) -> Request:
    """Decode call.raw_http_request and drop the hex string immediately."""
    try:
        raw = binascii.unhexlify(call.raw_http_request)
    finally:
        call.raw_http_request = ""
    return _decode_bytes(raw)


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


async def run_sync_response[T: (Response, EventDispatch)](hook: Callable[[], T]) -> T:
    """Keep ownership until the async dispatcher receives the response."""
    from .sync._bridge import run_sync  # ruff: ignore[import-outside-top-level]

    response: Response | None = None

    def invoke() -> T:
        nonlocal response
        # Tokens created by the hook can only be reset in this exact context.
        context = copy_context()
        result = context.run(hook)
        response = result if isinstance(result, Response) else result.response
        vars(response)[_SYNC_CONTEXT] = context
        return result

    try:
        return await run_sync(invoke)
    except asyncio.CancelledError as cancelled:
        # run_sync waits for an in-flight hook even when it discards the result.
        if response is not None:
            try:
                async with response_chunks(response):
                    pass
            except Exception as exc:
                raise cancelled from exc
        raise


async def _close_sync(context: Context, callback: Callable[[], None]) -> None:
    from .sync._bridge import close_sync  # ruff: ignore[import-outside-top-level]

    await close_sync(lambda: context.run(callback))


async def _close_in_worker(response: Response, context: Context | None) -> None:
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

    if context is None:
        await close_in_worker(release)
    else:
        await _close_sync(context.copy(), release)


def _owned_items(
    body: Iterable[str | bytes],
    close_body: Callable[[], None] | None = None,
    *,
    max_hex_bytes: int | None = None,
) -> Generator[str | bytes, None, None]:
    iterator = iter(body)
    try:
        # A 'yield from' would close the child a second time when this view is closed.
        for item in iterator:
            try:
                if max_hex_bytes is not None:
                    max_hex_bytes -= 2 * len(_chunk(item))
                    if max_hex_bytes < 0:
                        raise frame_limit_error()
                yield item
            finally:
                del item
    finally:
        if iterator is body and close_body is not None:
            close_body()
        elif callable(stop := getattr(iterator, "close", None)):
            stop()


def _encoded_items(response: Response) -> Generator[str | bytes, None, None]:
    # Werkzeug get_data() calls iter_encoded twice when materializing a stream.
    if (
        type(response).get_data is Response.get_data
        and response.implicit_sequence_conversion
        and not response.direct_passthrough
    ):
        yield from _owned_items(response.iter_encoded())
    else:
        yield response.get_data()


def _custom_encoding(
    response: Response, close_body: Callable[[], None], max_frame_bytes: int | None
) -> Generator[str | bytes, None, None]:
    body = response.response
    if isinstance(body, str | bytes | bytearray | memoryview | list | tuple):
        yield from _encoded_items(response)
        return
    # A get_data override can call super() and cache the entire stream before
    # returning. Incremental iter_encoded output is bounded after compression.
    custom_get_data = type(response).get_data is not Response.get_data
    source = _owned_items(
        body, close_body, max_hex_bytes=max_frame_bytes if custom_get_data else None
    )
    # Werkzeug.make_sequence registers the old body's close as a response callback.
    # Give it a generator whose finalization already occurs on the iterator's thread.
    response.response = cast("Iterable[str] | Iterable[bytes]", source)
    try:
        with closing(source):
            yield from _encoded_items(response)
    finally:
        if response.response is source:
            response.response = body
        close_body()


async def _aclose(stop: Callable[[], object], scope: CancelScope) -> None:
    session = get_current_session()
    shield = scope.shield
    scope.shield = True
    try:
        async with session.protect_cleanup() if session is not None else nullcontext():
            # A TaskGroup spanning a yield can wrap GeneratorExit in a group.
            with suppress(GeneratorExit):
                result = stop()
                if isawaitable(result):
                    await result
    finally:
        scope.shield = shield


async def _async_chunks(
    source: AsyncIterable, scope: CancelScope
) -> AsyncGenerator[bytes, None]:
    iterator = aiter(source)
    try:
        async for item in iterator:
            value = _chunk(item)
            del item
            yield value
    finally:
        if iterator is not source:
            stop = getattr(iterator, "aclose", None)
            if not callable(stop):
                stop = getattr(iterator, "close", None)
            if callable(stop):
                await _aclose(stop, scope)


async def _sync_chunks(
    items: Generator[str | bytes, None, None], context: Context | None
) -> AsyncGenerator[bytes, None]:
    from .sync._bridge import stream_sync  # ruff: ignore[import-outside-top-level]

    def iterate() -> Iterator[str | bytes]:
        if context is None:
            yield from items
            return
        try:
            while True:
                yield context.run(items.__next__)
        except StopIteration:
            return
        finally:
            context.run(items.close)

    async with aclosing(stream_sync(iterate, slots=_sync_bodies)) as stream:
        async for item in stream:
            value = _chunk(item)
            del item
            yield value  # ruff: ignore[yield-in-context-manager-in-async-generator]


@asynccontextmanager
async def response_chunks(
    response: Response, *, encoded: bool = False, max_frame_bytes: int | None = None
) -> AsyncGenerator[AsyncIterator[bytes], None]:
    """Own the Werkzeug response and release it in its hook's context."""
    context: Context | None = vars(response).pop(_SYNC_CONTEXT, None)
    body = response.response
    body_closed = False
    custom = encoded and (
        type(response).get_data is not Response.get_data
        or type(response).iter_encoded is not Response.iter_encoded
    )

    def close_body() -> None:
        nonlocal body_closed
        if body_closed or not callable(stop := getattr(body, "close", None)):
            return
        body_closed = True
        stop()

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

    async def close(callback: Callable[[], None]) -> None:
        if context is None:
            callback()
        else:
            await _close_sync(context, callback)

    async with AsyncExitStack() as owners:
        # Enter before any generator scopes, exit after all response callbacks.
        scope = owners.enter_context(CancelScope())
        # Keep the three cleanup steps independent. Werkzeug's Response.close()
        # skips its callbacks if it has to close a body that raises.
        owners.push_async_callback(close, close_response)
        owners.push_async_callback(_close_in_worker, response, context)
        owners.push_async_callback(close, close_body)
        if isinstance(body, AsyncIterable):
            if callable(stop := getattr(body, "aclose", None)):
                body_closed = True
                owners.push_async_callback(_aclose, stop, scope)
            parts = _async_chunks(body, scope)
            if custom:
                parts = _encode_async_body(response, parts, max_frame_bytes, context)
        elif encoded and (
            custom
            or response.direct_passthrough
            or not response.implicit_sequence_conversion
        ):
            # Trigger serializes the public, encoded Werkzeug body. A response
            # subclass may supply compression or its own complete representation.
            parts = _sync_chunks(
                _custom_encoding(response, close_body, max_frame_bytes), context
            )
        elif isinstance(body, str | bytes | bytearray | memoryview) or (
            isinstance(body, list | tuple)
            and (context is None or type(body) in {list, tuple})
        ):

            async def buffered() -> AsyncGenerator[bytes, None]:  # ruff: ignore[unused-async]
                values = body if isinstance(body, list | tuple) else (body,)
                for item in values:
                    yield _chunk(item)

            parts = buffered()
        else:
            parts = _sync_chunks(_owned_items(body, close_body), context)
        try:
            yield parts
        finally:
            # Cancellation during encoder cleanup must not mask a pending error.
            scope.shield = True
            await parts.aclose()
    await checkpoint_if_cancelled()


async def _collect_body(
    chunks: AsyncIterator[bytes], max_hex_bytes: int | None
) -> bytes:
    limit = sys.maxsize if max_hex_bytes is None else max_hex_bytes // 2
    return await read_limited(chunks, limit, str(frame_limit_error()))


async def _encode_async_body(
    response: Response,
    chunks: AsyncGenerator[bytes, None],
    limit: int | None,
    context: Context | None,
) -> AsyncGenerator[bytes, None]:
    # Werkzeug encoders are synchronous. Give them the bounded Trigger body once.
    async with aclosing(chunks):
        data = await _collect_body(chunks, limit)
    original = response.response
    response.response = [data]
    del data
    try:
        async with aclosing(_sync_chunks(_encoded_items(response), context)) as encoded:
            async for item in encoded:
                yield item  # ruff: ignore[yield-in-context-manager-in-async-generator]
    finally:
        response.response = original


async def encode_response(
    response: Response, *, method: str = "GET", max_frame_bytes: int | None = None
) -> str:
    """Return the complete Trigger HTTP response as hex, closing its body afterward."""
    async with response_chunks(
        response, encoded=True, max_frame_bytes=max_frame_bytes
    ) as chunks:
        bodyless = response.status_code in BODYLESS_STATUSES or method == "HEAD"
        body = b"" if bodyless else await _collect_body(chunks, max_frame_bytes)
        headers = [
            (name.encode("ascii"), value.encode())
            for name, value in response.headers
            if name.lower() not in {"content-length", "transfer-encoding"}
        ]
        if not bodyless or response.status_code == HTTPStatus.RESET_CONTENT:
            headers.append((b"Content-Length", str(len(body)).encode("ascii")))
        elif (
            method == "HEAD"
            and response.status_code not in BODYLESS_STATUSES
            and response.content_length is not None
        ):
            headers.append((
                b"Content-Length",
                str(response.content_length).encode("ascii"),
            ))
        writer = h11.Connection(h11.SERVER)
        if method == "HEAD":
            # h11 uses the request method to allow a length without a body.
            writer.receive_data(b"HEAD / HTTP/1.1\r\nHost: localhost\r\n\r\n")
            writer.next_event()
        try:
            head = writer.send(
                h11.Response(status_code=response.status_code, headers=headers)
            )
            data = b"" if bodyless else writer.send(h11.Data(data=body))
            end = writer.send(h11.EndOfMessage())
        except h11.ProtocolError as exc:
            raise ValueError(str(exc)) from exc
        parts = (head or b"", data or b"", end or b"")
        if max_frame_bytes is not None and 2 * sum(map(len, parts)) > max_frame_bytes:
            raise frame_limit_error()
        return b"".join(parts).hex()

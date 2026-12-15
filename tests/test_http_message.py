from __future__ import annotations

import asyncio
import gzip
import zlib
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from contextvars import ContextVar
from types import SimpleNamespace
from typing import Literal, overload
from unittest.mock import Mock

import pytest
from anyio import CancelScope
from werkzeug import Response

from dify_plugin_sdk import DifyPluginEnv, Plugin, Session
from dify_plugin_sdk.http_message import (
    call_on_close_in_worker,
    decode_request,
    encode_response,
    pop_request,
    response_chunks,
)
from dify_plugin_sdk.plugin import Connection, Output

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (b"", "Empty HTTP request"),
        (b"BADLINE\r\n\r\n", "Invalid HTTP request line"),
        (b"GET / HTTP/2.0\r\nHost: x\r\n\r\n", "Invalid HTTP protocol"),
        (b"GET /\x00 HTTP/1.1\r\nHost: x\r\n\r\n", "Invalid HTTP request target"),
        (
            (
                b"POST / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n"
                b"Content-Length: 2\r\n\r\nhi"
            ),
            "Ambiguous HTTP body framing",
        ),
        (
            b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 5\r\n\r\nhi",
            "does not match Content-Length",
        ),
        (
            b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\n\r\nhiEXTRA",
            "does not match Content-Length",
        ),
        (b"GET / HTTP/1.1\r\nHost: x\r\nBad_Hdr: 1\r\n\r\n", "Invalid HTTP header"),
        (
            b"POST / HTTP/1.1\r\nHost: x\r\nContent-Type: a\r\nContent-Type: b\r\n\r\n",
            "Duplicate HTTP header",
        ),
        (b"GET / HTTP/1.1\r\nBad Header: 1\r\n\r\n", "illegal header line"),
    ],
)
def test_malformed_requests_report_the_failure(raw: bytes, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        decode_request(raw.hex())


@pytest.mark.parametrize(
    "raw",
    [
        b"GET / HTTP/1.1\r\nHost: x\r\n\n",
        b"GET / HTTP/1.1\r\nHost: x\n\r\n",
        b"GET / HTTP/1.1\nHost: x\r\n\n",
        b"GET / HTTP/1.1\nHost: a\rb\n\n",
        b"GET / HTTP/1.1\r\nHost: x\r\n",
        b"POST /webhook HTTP/1.1\r\nHost: example.com",
        b"GET / HTTP/1.0",
    ],
)
def test_rejects_truncated_or_mixed_header_framing(raw: bytes) -> None:
    with pytest.raises(ValueError, match="Invalid HTTP header framing"):
        decode_request(raw.hex())


@pytest.mark.parametrize(
    "host",
    [
        b"",
        b"a b",
        b"example.com:",
        b"user@example.com",
        b"example.com:abc",
        b"example.com:99999",
        b"[bad",
        b"[::1]extra",
        b"example.com/a",
    ],
)
def test_invalid_host(host: bytes) -> None:
    with pytest.raises(ValueError, match="Invalid HTTP Host"):
        decode_request((b"GET / HTTP/1.1\r\nHost: " + host + b"\r\n\r\n").hex())


def test_ipv6_host_preserves_the_port() -> None:
    with decode_request(b"GET / HTTP/1.1\r\nHost: [::1]:8080\r\n\r\n".hex()) as request:
        assert request.host == "[::1]:8080"


@pytest.mark.parametrize(
    "raw",
    [
        b"GET /%00 HTTP/1.1\r\nHost: x\r\n\r\n",
        b"GET /%0a HTTP/1.1\r\nHost: x\r\n\r\n",
        b"GET /a#frag HTTP/1.1\r\nHost: x\r\n\r\n",
        b"GET  /leading HTTP/1.1\r\nHost: x\r\n\r\n",
        b"GET /trailing  HTTP/1.1\r\nHost: x\r\n\r\n",
    ],
)
def test_invalid_request_targets(raw: bytes) -> None:
    with pytest.raises(ValueError, match="Invalid HTTP request target"):
        decode_request(raw.hex())


@pytest.mark.parametrize("transfer", [b"", b"Transfer-Encoding: chunked\n"])
def test_lf_headers_end_before_crlf_in_the_body(transfer: bytes) -> None:
    raw = (
        b"POST /p?q=1 HTTP/1.1\nHost: example.com:8080\n"
        + transfer
        + b"\npart1\r\n\r\npart2"
    )
    with decode_request(raw.hex()) as request:
        assert request.method == "POST"
        assert request.path == "/p"
        assert request.query_string == b"q=1"
        assert request.get_data() == b"part1\r\n\r\npart2"


def test_utf8_request_target_and_latin1_headers() -> None:
    utf8_raw = (
        "GET /%E4%B8%AD%E6%96%87?q=你好 HTTP/1.1\r\n"
        "Host: example.com\r\n"
        "Cookie: a=1\r\n"
        "Cookie: b=2\r\n"
        "Accept: text/html\r\n"
        "Accept: text/plain\r\n"
    ).encode() + b"X-Latin: caf\xe9\r\n\r\n"
    with decode_request(utf8_raw.hex()) as req:
        assert req.path == "/中文"
        assert req.args["q"] == "你好"
        assert req.cookies["a"] == "1"
        assert req.cookies["b"] == "2"
        assert req.headers["Cookie"] == "a=1; b=2"
        assert req.headers["Accept"] == "text/plain"
        assert req.environ["HTTP_X_LATIN"] == "caf\xe9"


def test_pop_request_releases_hex_after_decoding() -> None:
    holder = SimpleNamespace(
        raw_http_request=b"GET /ok HTTP/1.1\r\nHost: localhost\r\n\r\n".hex()
    )
    with pop_request(holder) as decoded:
        assert not holder.raw_http_request
        assert decoded.path == "/ok"


def test_pop_request_releases_malformed_hex() -> None:
    bad_holder = SimpleNamespace(raw_http_request="0")
    with pytest.raises(ValueError, match="Odd-length"):
        pop_request(bad_holder)
    assert not bad_holder.raw_http_request


async def test_encoding_failure_closes_the_source_once() -> None:
    closes = 0

    class SelfIter:
        def __iter__(self) -> SelfIter:
            return self

        def __next__(self) -> bytes:
            return b"part"

        def close(self) -> None:
            nonlocal closes
            closes += 1

    class CustomEncResponse(Response):
        def iter_encoded(self) -> Iterator[bytes]:
            yield next(super().iter_encoded())
            msg = "encode boom"
            raise RuntimeError(msg)

    resp = CustomEncResponse(SelfIter())
    with pytest.raises(RuntimeError, match="encode boom"):
        await encode_response(resp)
    assert closes == 1


async def test_buffered_close_callback_sees_original_body() -> None:
    buffered = Response([b"hello"])
    seen_body: list[object] = []
    buffered.call_on_close(lambda: seen_body.append(buffered.response))
    async with response_chunks(buffered) as parts:
        chunks = [part async for part in parts]
    assert chunks == [b"hello"]
    assert seen_body == [[b"hello"]]


async def test_invalid_response_chunk_still_closes_the_response() -> None:
    response = Response([b"valid", None])  # ty: ignore[invalid-argument-type]
    closed = Mock()
    response.call_on_close(closed)
    with pytest.raises(TypeError, match="HTTP response chunks must be text or bytes"):
        await encode_response(response)
    closed.assert_called_once_with()


@pytest.mark.parametrize("worker", [False, True])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_body_close_failure_still_runs_response_callbacks(
    worker: bool, method: str
) -> None:
    events = []
    failure = OSError("body cleanup failed")

    class Body:
        def __iter__(self) -> Iterator[bytes]:
            try:
                yield b"x"
            finally:
                events.append("iterator")

        def close(self) -> None:
            events.append("body")
            raise failure

    body = Body()
    response = Response(body)

    def complete() -> None:
        assert response.response is body
        events.append("response")

    response.call_on_close(complete)
    if worker:
        call_on_close_in_worker(response, lambda: events.append("worker"))
    with pytest.raises(OSError, match="body cleanup failed") as error:
        await encode_response(response, method=method)
    assert error.value is failure
    assert events == [
        *(["iterator"] if method == "GET" else []),
        "body",
        *(["worker"] if worker else []),
        "response",
    ]


async def test_trigger_limits_stream_before_werkzeug_caches_it() -> None:
    reads = 0

    class Delegating(Response):
        @overload
        def get_data(self, as_text: Literal[False] = False) -> bytes: ...

        @overload
        def get_data(self, as_text: Literal[True]) -> str: ...

        def get_data(self, as_text: bool = False) -> bytes | str:
            return super().get_data(as_text)

    def stream() -> Iterator[str]:
        nonlocal reads
        for _ in range(40):
            reads += 1
            yield "é" * 256

    body = stream()
    response = Delegating(body)
    with pytest.raises(ValueError, match="frame limit"):
        await encode_response(response, max_frame_bytes=4096)
    assert reads == 5
    assert response.response is body
    assert next(body, None) is None


async def test_trigger_limits_output_of_incremental_compression() -> None:
    class Compressed(Response):
        def iter_encoded(self) -> Iterator[bytes]:
            encoder = zlib.compressobj(wbits=31)
            for chunk in super().iter_encoded():
                yield encoder.compress(chunk)
            yield encoder.flush()

    source = (bytes(512) for _ in range(40))
    response = Compressed(source, headers={"Content-Encoding": "gzip"})
    raw = bytes.fromhex(await encode_response(response, max_frame_bytes=4096))
    headers, body = raw.split(b"\r\n\r\n", 1)
    assert b"Content-Encoding: gzip" in headers
    assert gzip.decompress(body) == bytes(512 * 40)


async def test_closing_one_sync_stream_does_not_interrupt_the_other() -> None:
    def gen(tag: bytes) -> Iterator[bytes]:
        yield tag + b"1"
        yield tag + b"2"

    async with (
        response_chunks(Response(gen(b"a"))) as s1,
        response_chunks(Response(gen(b"b"))) as s2,
    ):
        assert await anext(s1) == b"a1"
        assert await anext(s2) == b"b1"
        assert isinstance(s1, AsyncGenerator)
        await asyncio.create_task(s1.aclose())
        assert await anext(s2) == b"b2"


async def test_async_response_closes_iterator_before_body_and_prefers_aclose() -> None:
    events: list[str] = []

    class BothClose:
        def __aiter__(self) -> AsyncIterator[bytes]:
            return self

        async def __anext__(self) -> bytes:
            await asyncio.sleep(0)
            raise StopAsyncIteration

        async def aclose(self) -> None:
            await asyncio.sleep(0)
            events.append("both.aclose")

        def close(self) -> None:
            events.append("both.close")

    class SyncCloseOnly:
        def __aiter__(self) -> AsyncIterator[bytes]:
            return self

        async def __anext__(self) -> bytes:
            await asyncio.sleep(0)
            raise StopAsyncIteration

        def close(self) -> None:
            events.append("sync_only.close")

    class SplitBody:
        def __aiter__(self) -> AsyncIterator[bytes]:
            class Iter:
                def __aiter__(self) -> Iter:
                    return self

                async def __anext__(self) -> bytes:
                    await asyncio.sleep(0)
                    raise StopAsyncIteration

                async def aclose(self) -> None:
                    await asyncio.sleep(0)
                    events.append("split.iter.aclose")

            return Iter()

        def close(self) -> None:
            events.append("split.body.close")

    class SplitSyncBody(SplitBody):
        def __aiter__(self) -> AsyncIterator[bytes]:
            return SyncCloseOnly()

    for body in (BothClose(), SyncCloseOnly(), SplitBody(), SplitSyncBody()):
        async with response_chunks(Response(body)) as parts:  # ty: ignore[invalid-argument-type]
            assert [p async for p in parts] == []
    with CancelScope() as scope:
        async with response_chunks(Response(SplitBody())) as parts:  # ty: ignore[invalid-argument-type]
            scope.cancel()
            await anext(parts)
    assert scope.cancelled_caught
    assert events == [
        "both.aclose",
        "sync_only.close",
        "split.iter.aclose",
        "split.body.close",
        "sync_only.close",
        "split.body.close",
        "split.iter.aclose",
        "split.body.close",
    ]


async def test_pending_cancellation_skips_synchronous_iteration() -> None:
    gen_ran = False

    def should_not_iterate() -> Iterator[bytes]:
        nonlocal gen_ran
        gen_ran = True
        yield b"x"

    async def cancelled_sync_reader() -> None:
        task = asyncio.current_task()
        assert task is not None
        task.cancel("stop-sync")
        async with response_chunks(Response(should_not_iterate())) as parts:
            async for _ in parts:
                pass

    with pytest.raises(asyncio.CancelledError, match="stop-sync"):
        await asyncio.create_task(cancelled_sync_reader())
    assert gen_ran is False


class _Body:
    closed = False

    def __iter__(self) -> Iterator[bytes]:
        yield b"payload"

    def close(self) -> None:
        self.closed = True


async def test_custom_close_cannot_replay_the_consumed_body() -> None:
    observed = []

    class CustomResponse(Response):
        def close(self) -> None:
            observed.append(list(self.response))

    body = _Body()
    response = CustomResponse(body)
    assert bytes.fromhex(await encode_response(response)).endswith(b"\r\n\r\npayload")
    assert observed == [[]]
    assert body.closed
    assert response.response is body


async def test_trigger_frame_limit_includes_hex_encoded_headers() -> None:
    raw = await encode_response(Response(_Body()))
    assert await encode_response(Response(_Body()), max_frame_bytes=len(raw)) == raw
    body = _Body()
    with pytest.raises(ValueError, match="frame limit"):
        await encode_response(Response(body), max_frame_bytes=len(raw) - 1)
    assert body.closed


@pytest.mark.parametrize("status", [204, 205, 304])
async def test_bodyless_status_skips_payload_and_closes_body(status: int) -> None:
    body = _Body()
    raw = bytes.fromhex(await encode_response(Response(body, status=status)))
    assert raw.startswith(f"HTTP/1.1 {status} ".encode())
    if status == 205:
        assert b"Content-Length: 0\r\n" in raw
    else:
        assert b"Content-Length" not in raw
    assert b"payload" not in raw
    assert body.closed


async def test_head_retains_known_length_without_reading_body() -> None:
    class HeadBody(_Body):
        def __iter__(self) -> Iterator[bytes]:
            pytest.fail("unexpected HEAD body read")

    body = HeadBody()
    response = Response(body)
    response.content_length = 4321
    raw = bytes.fromhex(await encode_response(response, method="HEAD"))
    assert raw.endswith(b"Content-Length: 4321\r\n\r\n")
    assert body.closed


@pytest.mark.parametrize("fail_close", [False, True])
@pytest.mark.parametrize("worker", [False, True])
async def test_encoder_cleanup_cancellation_preserves_failure(
    fail_close: bool, worker: bool
) -> None:
    events = []
    loop = asyncio.get_running_loop()

    class Body:
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"x"

        async def aclose(self) -> None:
            await asyncio.sleep(0)
            events.append("body")

    class Encoder(Response):
        def iter_encoded(self) -> Iterator[bytes]:
            try:
                yield b"xx"
            finally:
                events.append("encoder")
                loop.call_soon_threadsafe(scope.cancel)
                if fail_close:
                    msg = "encoder failed"
                    raise OSError(msg)

    response = Encoder(Body())  # ty: ignore[invalid-argument-type]
    if worker:
        call_on_close_in_worker(response, lambda: events.append("worker"))
    response.call_on_close(lambda: events.append("response"))
    error = OSError if fail_close else ValueError
    reason = "encoder failed" if fail_close else "frame limit"
    with pytest.raises(error, match=reason), CancelScope() as scope:
        await encode_response(response, max_frame_bytes=2)
    assert events == ["encoder", "body", *(["worker"] if worker else []), "response"]


async def test_cancelled_response_finishes_async_cleanup_in_request_task() -> None:
    events = []
    owner = asyncio.current_task()

    async def body() -> AsyncGenerator[bytes, None]:
        with CancelScope():
            try:
                yield b"first"  # ruff: ignore[yield-in-context-manager-in-async-generator]
            finally:
                await asyncio.sleep(0)
                assert asyncio.current_task() is owner
                events.append("body")

    response = Response(body())  # ty: ignore[invalid-argument-type]
    response.call_on_close(lambda: events.append("response"))
    with CancelScope() as scope:
        async with response_chunks(response) as parts:
            assert await anext(parts) == b"first"
            scope.cancel()
            await asyncio.sleep(0)
    assert scope.cancelled_caught
    assert events == ["body", "response"]


@pytest.mark.parametrize("stalled", [False, True])
async def test_plugin_cancel_during_async_response_close(
    monkeypatch: pytest.MonkeyPatch, stalled: bool
) -> None:
    entered = asyncio.Event()
    resume = asyncio.Event()
    marker = ContextVar("marker", default="outside")
    events = []

    async def dispatch(session: Session, data: dict) -> AsyncGenerator[dict, None]:
        del data
        owner = asyncio.current_task()
        token = marker.set(session.session_id)

        class Body:
            async def __aiter__(self) -> AsyncGenerator[bytes, None]:
                async with asyncio.TaskGroup():
                    try:
                        yield b"x"  # ruff: ignore[yield-in-context-manager-in-async-generator]
                    finally:
                        events.append("iterator")

            async def aclose(self) -> None:
                entered.set()
                await resume.wait()
                assert asyncio.current_task() is owner
                marker.reset(token)
                events.append("body")

        response = Response(Body())  # ty: ignore[invalid-argument-type]
        response.call_on_close(lambda: events.append(marker.get()))
        async with response_chunks(response) as parts:
            yield {"result": (await anext(parts)).hex()}  # ruff: ignore[yield-in-context-manager-in-async-generator]

    monkeypatch.setattr(
        "dify_plugin_sdk.plugin.Registration",
        lambda: SimpleNamespace(dispatch=dispatch, startup_messages=list),
    )
    plugin = Plugin(DifyPluginEnv(SHUTDOWN_TIMEOUT=0.05))
    output = Mock(spec=Output)
    reader = asyncio.StreamReader()
    reader.feed_data(b'{"session_id":"s","event":"request","data":{}}\n')
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        plugin._connection = connection = Connection(plugin.config, plugin.registration)
        tasks.create_task(connection.serve_requests(reader, output, CancelScope()))
        await entered.wait()
        if stalled:
            # Ordinary close can take longer than the shutdown grace period.
            await asyncio.sleep(plugin.config.SHUTDOWN_TIMEOUT * 2)
        request = connection.requests["s"]
        assert plugin.cancel("s")
        assert request.session.is_closed
        reader.feed_eof()
        await asyncio.sleep(0)
        assert events == ["iterator"]
        if not stalled:
            resume.set()

    assert events == (["iterator", "s"] if stalled else ["iterator", "body", "outside"])
    output.error_and_end.assert_awaited_once()
    error = output.error_and_end.await_args.args[1]
    assert isinstance(error, asyncio.CancelledError)
    assert str(error) == "Plugin request cancelled"
    assert not connection.requests
    assert connection.active_bytes == 0


async def test_informational_status_is_not_a_final_response() -> None:
    with pytest.raises(ValueError, match="100"):
        await encode_response(Response(b"", status=100))


@pytest.mark.parametrize("reason", ["passthrough", "implicit"])
async def test_unsupported_werkzeug_conversion_still_closes_body(reason: str) -> None:
    body = _Body()
    response = Response(body, direct_passthrough=reason == "passthrough")
    response.implicit_sequence_conversion = reason != "implicit"
    with pytest.raises(RuntimeError, match=reason):
        await encode_response(response)
    assert body.closed


async def test_unconsumed_async_body_closes_without_starting_iteration() -> None:
    aiter_calls = 0
    body_closes = 0

    class LazyAsyncBody:
        def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal aiter_calls
            aiter_calls += 1

            async def gen() -> AsyncGenerator[bytes, None]:
                await asyncio.sleep(0)
                yield b"data"

            return gen()

        def close(self) -> None:
            nonlocal body_closes
            body_closes += 1

    await encode_response(Response(LazyAsyncBody(), status=204))  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="frame limit"):
        await encode_response(
            Response(LazyAsyncBody()),  # ty: ignore[invalid-argument-type]
            max_frame_bytes=-1,
        )
    async with response_chunks(Response(LazyAsyncBody()), encoded=True):  # ty: ignore[invalid-argument-type]
        pass
    assert aiter_calls == 0
    assert body_closes == 3


async def test_early_http_close_releases_borrowed_buffer() -> None:
    buffer = bytearray(b"data")

    def body() -> Iterator[memoryview]:
        try:
            yield memoryview(buffer)
        finally:
            buffer.clear()

    response = Response(body())  # ty: ignore[invalid-argument-type]
    async with response_chunks(response) as chunks:
        assert await anext(chunks) == b"data"
    assert not buffer

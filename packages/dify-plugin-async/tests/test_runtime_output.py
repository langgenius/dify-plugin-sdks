from __future__ import annotations

import asyncio
import errno
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import Mock

import anyio
import pytest
from werkzeug import Response

from dify_plugin_async import (
    ChannelClosedError,
    DifyPluginEnv,
    InvokeError,
    Plugin,
    Session,
    SessionClosedError,
)
from dify_plugin_async import plugin as plugin_module
from dify_plugin_async.errors import extract_channel_closed, is_session_closed
from dify_plugin_async.frames import (
    Frame,
    SessionMessage,
    encode_frame,
    session_message,
)
from dify_plugin_async.http_message import response_chunks
from dify_plugin_async.plugin import Output
from dify_plugin_async.session import BufferBudget

pytestmark = pytest.mark.anyio


@pytest.fixture
async def reader() -> asyncio.StreamReader:  # ruff: ignore[unused-async]
    # StreamReader binds to the running loop at construction.
    return asyncio.StreamReader(limit=128)


@pytest.fixture
def writer() -> Mock:
    writer = Mock(spec=asyncio.StreamWriter)
    writer.transport.get_write_buffer_size.return_value = 0
    writer.is_closing.return_value = False
    return writer


@pytest.fixture
def plugin(
    monkeypatch: pytest.MonkeyPatch, reader: asyncio.StreamReader, writer: Mock
) -> Plugin:
    @asynccontextmanager
    async def stdio(
        _config: DifyPluginEnv,
    ) -> AsyncGenerator[tuple[asyncio.StreamReader, Mock], None]:
        yield reader, writer

    registration = Mock()
    registration.startup_messages.return_value = []
    monkeypatch.setattr(plugin_module, "Registration", lambda: registration)
    monkeypatch.setattr(plugin_module, "_stdio", stdio)
    return Plugin(
        DifyPluginEnv(HEARTBEAT_INTERVAL=60, MAX_WORKER=1, MAX_INPUT_FRAME_BYTES=128)
    )


def _frames(writer: Mock) -> list[dict]:
    return [
        json.loads(line)
        for call in writer.write.call_args_list
        for line in call.args[0].splitlines()
        if line
    ]


def _request(session_id: str) -> bytes:
    return (
        json.dumps({"session_id": session_id, "event": "request", "data": {}}).encode()
        + b"\n"
    )


def test_channel_closure_preserves_cancellation_in_exception_groups() -> None:
    assert is_session_closed(SessionClosedError("s"))
    assert is_session_closed(ExceptionGroup("g", [SessionClosedError("s")]))
    assert not is_session_closed(
        ExceptionGroup("g", [SessionClosedError("s"), ValueError("v")])
    )

    bare = ChannelClosedError("down")
    assert extract_channel_closed(bare) is bare

    mixed = ExceptionGroup("mixed", [ChannelClosedError("down"), ValueError("boom")])
    extracted = extract_channel_closed(mixed)
    assert isinstance(extracted, ExceptionGroup)
    assert all(isinstance(err, ChannelClosedError) for err in extracted.exceptions)

    base_group = BaseExceptionGroup(
        "cancel", [ChannelClosedError("down"), asyncio.CancelledError()]
    )
    assert extract_channel_closed(base_group) is None
    assert extract_channel_closed(ValueError("ordinary")) is None


async def test_handler_channel_failure_stops_serving_without_error_frames(
    plugin: Plugin, reader: asyncio.StreamReader, writer: Mock
) -> None:
    async def fail(session: Session, data: dict) -> AsyncGenerator[dict, None]:
        del session, data
        await asyncio.sleep(0)
        msg = "mixed"
        raise ExceptionGroup(msg, [ChannelClosedError("down"), ValueError("boom")])
        yield {}

    plugin.registration.dispatch = fail
    reader.feed_data(_request("s"))
    await plugin.serve()
    assert all(frame["event"] == "heartbeat" for frame in _frames(writer))


async def test_error_frames_preserve_null_descriptions_and_replace_surrogates(
    writer: Mock,
) -> None:
    async with asyncio.TaskGroup() as writes:
        out = Output(writer, DifyPluginEnv(), writes)
        await out.error_and_end("s1", InvokeError(None))
        await out.error_and_end("s2", InvokeError("detail \ud800 ok"))
    frames = _frames(writer)
    assert [frame["data"]["type"] for frame in frames] == [
        "error",
        "end",
        "error",
        "end",
    ]
    first_err = frames[0]["data"]["data"]
    assert first_err["args"]["description"] is None

    second_err = frames[2]["data"]["data"]
    assert second_err["error_type"] == "InvokeError"
    assert "detail ? ok" in second_err["message"]
    assert "exceed the configured frame limit" not in second_err["message"]
    assert second_err["args"]["description"] == "detail ? ok"


async def test_oversized_error_keeps_the_traceback(writer: Mock) -> None:
    async with asyncio.TaskGroup() as writes:
        out = Output(writer, DifyPluginEnv(MAX_OUTPUT_FRAME_BYTES=2048), writes)
        try:
            giant_msg = "x" * 20_000
            raise InvokeError(giant_msg)
        except InvokeError as exc:
            await out.error_and_end("s-giant", exc)
    frames = _frames(writer)
    assert frames[0]["data"]["type"] == "error"
    assert frames[1]["data"]["type"] == "end"
    err_data = frames[0]["data"]["data"]
    assert err_data["message"] == (
        "Exception details exceed the configured frame limit"
    )
    assert err_data["args"]["description"] == (
        "Exception details exceed the configured frame limit"
    )
    assert "Traceback (most recent call last):" in err_data["args"]["traceback"]


async def test_buffered_output_translates_broken_pipe_to_channel_closed(
    writer: Mock,
) -> None:
    writer.transport.get_write_buffer_size.return_value = 10
    writer.drain.side_effect = OSError(errno.EPIPE, "broken")
    with pytest.RaisesGroup(ChannelClosedError):
        async with asyncio.TaskGroup() as writes:
            await Output(writer, DifyPluginEnv(), writes).send({"event": "heartbeat"})


async def test_broken_pipe_during_startup_stops_the_server(
    plugin: Plugin, writer: Mock
) -> None:
    plugin.registration.startup_messages = lambda: iter([{"event": "handshake"}])
    writer.write.side_effect = BrokenPipeError("gone")
    await plugin.serve()
    writer.write.assert_called_once()


@pytest.mark.parametrize("cancel_delivery", [False, True])
async def test_terminal_delivery_finishes_before_cancellation_propagates(
    cancel_delivery: bool,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    finished = False

    async def op() -> None:
        nonlocal finished
        started.set()
        await release.wait()
        finished = True
        if cancel_delivery:
            raise asyncio.CancelledError

    task = asyncio.create_task(plugin_module._deliver_terminal(op()))
    await started.wait()
    task.cancel("stop-terminal")
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError, match="stop-terminal"):
        await task
    assert finished is True


async def test_terminal_delivery_finishes_inside_a_cancelled_scope() -> None:
    finished = False

    async def op() -> None:
        nonlocal finished
        await asyncio.sleep(0)
        finished = True

    with anyio.CancelScope() as scope:
        scope.cancel()
        await plugin_module._deliver_terminal(op())
    assert finished is True
    assert scope.cancelled_caught is True


async def test_server_cancellation_finishes_cleanup_and_pending_rejection(
    plugin: Plugin, reader: asyncio.StreamReader, writer: Mock
) -> None:
    started, cleaning, cleaned = asyncio.Event(), asyncio.Event(), asyncio.Event()
    rejecting, resume = asyncio.Event(), asyncio.Event()

    async def dispatch(session: Session, data: dict) -> AsyncGenerator[dict, None]:
        del session, data
        started.set()
        try:
            await asyncio.Future()
            yield {}
        finally:
            cleaning.set()
            await resume.wait()
            cleaned.set()

    async def drain() -> None:
        if b'"busy"' in writer.write.call_args.args[0]:
            rejecting.set()
            await resume.wait()

    plugin.registration.dispatch = dispatch
    writer.drain.side_effect = drain
    serving = asyncio.create_task(plugin.serve())
    reader.feed_data(_request("active"))
    await started.wait()
    assert plugin.cancel("active")
    await cleaning.wait()
    reader.feed_data(_request("busy") + _request("queued"))
    await rejecting.wait()
    serving.cancel("shutdown")
    await asyncio.sleep(0)
    serving.cancel("again")
    resume.set()
    with pytest.raises(asyncio.CancelledError, match="shutdown"):
        await serving
    assert cleaned.is_set()
    frames = _frames(writer)
    for key, error in (
        ("active", "CancelledError"),
        ("busy", "BufferError"),
        ("queued", "BufferError"),
    ):
        result, end = [frame["data"] for frame in frames if frame["session_id"] == key]
        assert result["type"] == "error"
        assert result["data"]["error_type"] == error
        assert end["type"] == "end"


@pytest.mark.parametrize("shutdown", ["eof", "cancel"])
async def test_shutdown_cancels_active_request_before_flushing_a_full_control_queue(
    plugin: Plugin, reader: asyncio.StreamReader, writer: Mock, shutdown: str
) -> None:
    cancelled = asyncio.Event()
    blocked = asyncio.Event()
    release = asyncio.Event()

    async def dispatch(session: Session, data: dict) -> AsyncGenerator[dict, None]:
        del session, data
        try:
            await asyncio.Future()
            yield {}
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def drain() -> None:
        if b'"rejected-0"' in writer.write.call_args.args[0]:
            blocked.set()
            await release.wait()

    plugin.registration.dispatch = dispatch
    writer.drain.side_effect = drain
    # One rejection is being written, 64 fill the queue, and one can block the reader.
    rejected = [f"rejected-{i}" for i in range(66 if shutdown == "cancel" else 65)]
    reader.feed_data(_request("active") + _request(rejected[0]))
    async with asyncio.TaskGroup() as tasks:
        serving = tasks.create_task(plugin.serve())
        await blocked.wait()
        reader.feed_data(b"".join(_request(key) for key in rejected[1:]))
        if shutdown == "cancel":
            # This line must remain unread while the last rejection is pending.
            reader.feed_data(b"\n")
        reader.feed_eof()
        if shutdown == "cancel":
            await anyio.wait_all_tasks_blocked()
            serving.cancel("shutdown")
        try:
            async with asyncio.timeout(2):
                await cancelled.wait()
            assert reader.at_eof() is (shutdown == "eof")
        finally:
            release.set()
        if shutdown == "cancel":
            with pytest.raises(asyncio.CancelledError, match="shutdown"):
                await serving

    frames = [f for f in _frames(writer) if f["event"] == "session"]
    assert [
        f["session_id"]
        for f in frames
        if f["data"]["type"] == "end" and f["session_id"] != "active"
    ] == rejected
    errors = [f for f in frames if f["data"]["type"] == "error"]
    assert [
        f["session_id"]
        for f in errors
        if f["data"]["data"]["error_type"] == "BufferError"
    ] == rejected
    active = [f["data"] for f in frames if f["session_id"] == "active"]
    assert [f["type"] for f in active] == ["error", "end"]
    assert active[0]["data"]["message"] == (
        "Plugin server cancelled" if shutdown == "cancel" else "Plugin input closed"
    )


@pytest.mark.parametrize("use_scope", [False, True])
async def test_server_cancellation_survives_a_concurrent_channel_failure(
    plugin: Plugin, reader: asyncio.StreamReader, use_scope: bool
) -> None:
    started = asyncio.Event()

    async def dispatch(session: Session, data: dict) -> AsyncGenerator[dict, None]:
        del session, data
        started.set()
        try:
            await asyncio.Future()
            yield {}
        except asyncio.CancelledError:
            msg = "pipe closed during shutdown"
            raise ChannelClosedError(msg) from None

    plugin.registration.dispatch = dispatch
    reader.feed_data(_request("s"))
    if use_scope:
        with anyio.CancelScope() as scope:

            async def cancel_soon() -> None:
                await started.wait()
                scope.cancel()

            async with anyio.create_task_group() as tasks:
                tasks.start_soon(cancel_soon)
                await plugin.serve()
        assert scope.cancelled_caught
    else:

        async def serve() -> None:
            try:
                await plugin.serve()
            finally:
                # Shutdown can suspend while the stdio transport closes.
                await asyncio.sleep(0)

        serving = asyncio.create_task(serve())
        await started.wait()
        serving.cancel("shutdown-reason")
        with pytest.raises(asyncio.CancelledError, match="shutdown-reason"):
            await serving
        assert serving.cancelling() == 1


async def test_oversized_line_and_duplicate_session_each_report_one_error(
    plugin: Plugin, reader: asyncio.StreamReader, writer: Mock
) -> None:
    async def dispatch(session: Session, data: dict) -> AsyncGenerator[dict, None]:
        del session, data
        await asyncio.Future()
        yield {}

    plugin.registration.dispatch = dispatch
    reader.feed_data(b"x" * 200 + b"\n \t\n" + _request("same") * 2)
    reader.feed_eof()
    await plugin.serve()
    assert [
        frame["data"]["error"] for frame in _frames(writer) if frame["event"] == "error"
    ] == [
        "Input exceeds the configured frame limit",
        "Duplicate active session ID",
    ]


async def test_waiting_output_limits_each_session_and_connection(writer: Mock) -> None:
    def stream(sid: str) -> SessionMessage:
        return session_message(sid, "stream", {"text": "一" * 100})

    size = len(encode_frame(stream("a")))
    config = DifyPluginEnv(MAX_SESSION_BUFFER_BYTES=2 * size, MAX_BUFFER_BYTES=3 * size)
    async with asyncio.TaskGroup() as writes:
        output = Output(writer, config, writes)
        async with output._lock:
            first = writes.create_task(output.send(stream("a")))
            writes.create_task(output.send(stream("a")))
            await asyncio.sleep(0)
            with pytest.raises(BufferError, match="output queue"):
                await output.send(stream("a"))
            writes.create_task(output.send(stream("b")))
            await asyncio.sleep(0)
            with pytest.raises(BufferError, match="output queue"):
                await output.send(stream("c"))
            writes.create_task(output.send(session_message("d", "end", {})))
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            writes.create_task(output.send(stream("c")))
            await asyncio.sleep(0)
        # A waiting writer owns the next turn even before it resumes.
        with pytest.raises(BufferError, match="output queue"):
            await output.send(stream("a"))
    assert _frames(writer) == [
        stream("a"),
        stream("b"),
        session_message("d", "end", {}),
        stream("c"),
    ]


async def test_request_cancelled_while_waiting_for_output_skips_the_stream_frame(
    plugin: Plugin, writer: Mock
) -> None:
    ready = asyncio.Event()

    async def dispatch(session: Session, data: dict) -> AsyncGenerator[dict, None]:
        del session, data
        await asyncio.sleep(0)
        ready.set()
        yield {"result": "stale"}

    plugin.registration.dispatch = dispatch
    async with asyncio.TaskGroup() as writes:
        output = Output(writer, plugin.config, writes)
        session = Session(
            Frame(event="request", session_id="s", data={}),
            output.send,
            plugin.config,
            BufferBudget(1024),
        )
        request = plugin_module.Request(session, wire_bytes=1)
        async with output._lock:
            task = writes.create_task(request.dispatch(plugin.registration, {}, output))
            await ready.wait()
            request.cancel("stopped-in-queue")
        with pytest.raises(asyncio.CancelledError, match="stopped-in-queue"):
            await task
    writer.write.assert_not_called()


async def test_committed_terminal_frame_releases_session_and_capacity_before_drain(
    plugin: Plugin, reader: asyncio.StreamReader, writer: Mock
) -> None:
    active = _request("same")
    plugin.config = DifyPluginEnv(MAX_WORKER=1, MAX_ACTIVE_REQUEST_BYTES=len(active))
    second = asyncio.Event()
    calls = 0

    async def dispatch(session: Session, data: dict) -> AsyncGenerator[dict, None]:
        del session, data
        nonlocal calls
        await asyncio.sleep(0)
        calls += 1
        if calls == 1:
            msg = "E" * 90_000
            raise RuntimeError(msg)
        second.set()
        yield {"result": "ok"}

    def write(data: bytes) -> None:
        if len(data) > 64 * 1024:
            writer.transport.get_write_buffer_size.return_value = 1
            reader.feed_data(active)
        elif b'"end"' in data:
            reader.feed_eof()

    async def drain() -> None:
        if writer.transport.get_write_buffer_size.return_value:
            async with asyncio.timeout(2):
                await second.wait()
            writer.transport.get_write_buffer_size.return_value = 0

    plugin.registration.dispatch = dispatch
    writer.write.side_effect = write
    writer.drain.side_effect = drain
    reader.feed_data(active)
    await plugin.serve()
    frames = [frame["data"] for frame in _frames(writer) if frame["event"] == "session"]
    assert [f["type"] for f in frames] == ["error", "end", "stream", "end"]
    assert frames[2]["data"] == {"result": "ok"}
    assert calls == 2


async def test_concurrent_serve_is_rejected_until_shutdown(
    plugin: Plugin, reader: asyncio.StreamReader, writer: Mock
) -> None:
    started = asyncio.Event()
    writer.write.side_effect = lambda _data: started.set()
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(plugin.serve())
        await started.wait()
        with pytest.raises(RuntimeError, match="already serving"):
            await plugin.serve()
        reader.feed_eof()
    await plugin.serve()


async def test_cancel_during_startup_does_not_admit_queued_requests(
    plugin: Plugin, reader: asyncio.StreamReader, writer: Mock
) -> None:
    started = asyncio.Event()

    async def blocked() -> None:
        started.set()
        await asyncio.Future()

    writer.drain.side_effect = blocked
    registration = plugin.registration
    assert isinstance(registration, Mock)
    registration.startup_messages.return_value = [{"name": "probe"}]
    reader.feed_data(_request("too-early"))
    serving = asyncio.create_task(plugin.serve())
    await started.wait()
    serving.cancel("stop startup")
    with pytest.raises(asyncio.CancelledError, match="stop startup"):
        await serving
    registration.dispatch.assert_not_called()
    assert not plugin.cancel("too-early")
    assert _frames(writer) == [{"name": "probe"}]


async def test_invalid_error_description_still_terminates_the_session(
    writer: Mock,
) -> None:
    description: Any = ConnectionError("network down")
    async with asyncio.TaskGroup() as writes:
        await Output(writer, DifyPluginEnv(), writes).error_and_end(
            "s", InvokeError(description)
        )
    error, end = _frames(writer)
    assert error["data"]["type"] == "error"
    assert end["data"]["type"] == "end"
    assert "network down" not in json.dumps(error)


async def test_broken_output_deadlines_cleanup_before_joining_handlers(
    plugin: Plugin, reader: asyncio.StreamReader, writer: Mock
) -> None:
    waiting = asyncio.Event()
    finished = asyncio.Event()
    plugin.config = DifyPluginEnv(HEARTBEAT_INTERVAL=0.01, SHUTDOWN_TIMEOUT=0.02)

    async def handle(session: Session, _data: dict) -> AsyncGenerator[dict, None]:
        waiting.set()
        try:
            await asyncio.Future()
            yield {}
        finally:
            try:
                async with session.protect_cleanup():
                    await asyncio.Future()
            finally:
                if session.is_closed:
                    finished.set()

    registration = plugin.registration
    assert isinstance(registration, Mock)
    registration.dispatch = handle
    reader.feed_data(_request("s"))
    server = asyncio.create_task(plugin.serve())
    async with asyncio.timeout(1):
        await waiting.wait()
        writer.is_closing.return_value = True
        await server
    assert finished.is_set()


async def test_pipe_failure_allows_in_progress_response_cleanup_to_finish(
    plugin: Plugin,
    reader: asyncio.StreamReader,
    writer: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = asyncio.Event()
    closed = asyncio.Event()
    cleaned = asyncio.Event()
    plugin.config = DifyPluginEnv(HEARTBEAT_INTERVAL=0.01, SHUTDOWN_TIMEOUT=1)

    async def dispatch(session: Session, data: dict) -> AsyncGenerator[dict, None]:
        del data
        owner = asyncio.current_task()
        original = session.close

        def close() -> None:
            original()
            closed.set()

        monkeypatch.setattr(session, "close", close)

        class Body:
            def __aiter__(self) -> Body:
                return self

            async def __anext__(self) -> bytes:
                await asyncio.sleep(0)
                raise StopAsyncIteration

            async def aclose(self) -> None:
                async with session.protect_cleanup():
                    entered.set()
                    await closed.wait()
                assert owner is not None
                assert session.is_cleaning_up(owner)
                await asyncio.sleep(0)
                assert asyncio.current_task() is owner
                cleaned.set()

        response = Response(Body())  # ty: ignore[invalid-argument-type]
        async with response_chunks(response) as chunks:
            async for chunk in chunks:
                yield {"result": chunk.hex()}  # ruff: ignore[yield-in-context-manager-in-async-generator]

    monkeypatch.setattr(plugin.registration, "dispatch", dispatch)
    reader.feed_data(_request("s"))
    server = asyncio.create_task(plugin.serve())
    async with asyncio.timeout(2):
        await entered.wait()
        writer.is_closing.return_value = True
        await server
    assert cleaned.is_set()


@pytest.mark.parametrize("explicit", [False, True])
async def test_late_self_cancellation_is_local_to_one_request(
    plugin: Plugin,
    reader: asyncio.StreamReader,
    writer: Mock,
    monkeypatch: pytest.MonkeyPatch,
    explicit: bool,
) -> None:
    plugin.config = DifyPluginEnv(MAX_WORKER=3)
    terminal = asyncio.Event()
    delivered = asyncio.Event()

    def write(data: bytes) -> None:
        for line in data.splitlines():
            if not line:
                continue
            frame = json.loads(line)
            if frame["event"] == "session" and frame["data"]["type"] == "end":
                (terminal if frame["session_id"] == "self" else delivered).set()

    async def dispatch(session: Session, _data: dict) -> AsyncGenerator[dict, None]:
        if session.session_id == "peer":
            await terminal.wait()
            await asyncio.sleep(0)
            yield {"value": "alive"}
        elif explicit:
            assert plugin.cancel("self")
            reason = "Plugin request cancelled"
            raise asyncio.CancelledError(reason)
        else:
            task = asyncio.current_task()
            assert task is not None
            task.cancel("self")

    writer.write.side_effect = write
    monkeypatch.setattr(plugin.registration, "dispatch", dispatch)
    reader.feed_data(_request("peer") + _request("self"))
    server = asyncio.create_task(plugin.serve())
    async with asyncio.timeout(2):
        await delivered.wait()
        await asyncio.sleep(0)
        assert not server.done()
        reader.feed_eof()
        await server
    frames = _frames(writer)
    error, end = [frame["data"] for frame in frames if frame["session_id"] == "self"]
    assert error["type"] == "error"
    assert error["data"]["error_type"] == "CancelledError"
    assert error["data"]["message"] == (
        "Plugin request cancelled" if explicit else "self"
    )
    assert end == {"type": "end", "data": {}}
    peer = [frame["data"] for frame in frames if frame["session_id"] == "peer"]
    assert peer == [
        {"type": "stream", "data": {"value": "alive"}},
        {"type": "end", "data": {}},
    ]


async def test_request_can_be_cancelled_after_handling_a_taskgroup_failure(
    plugin: Plugin,
    reader: asyncio.StreamReader,
    writer: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waiting = asyncio.Event()
    interrupted = asyncio.Event()
    unblock = asyncio.Event()

    async def fail() -> None:
        await asyncio.sleep(0)
        msg = "child error"
        raise ValueError(msg)

    async def dispatch(_session: Session, _data: dict) -> AsyncGenerator[dict, None]:
        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(fail())
        except* ValueError:
            waiting.set()
        try:
            await unblock.wait()
            yield {}
        finally:
            interrupted.set()

    monkeypatch.setattr(plugin.registration, "dispatch", dispatch)
    reader.feed_data(_request("pending"))
    server = asyncio.create_task(plugin.serve())
    try:
        async with asyncio.timeout(2):
            await waiting.wait()
            assert plugin.cancel("pending")
            await interrupted.wait()
    finally:
        unblock.set()
        reader.feed_eof()
        await server
    error, end = [
        frame["data"] for frame in _frames(writer) if frame["session_id"] == "pending"
    ]
    assert error["data"]["message"] == "Plugin request cancelled"
    assert end["type"] == "end"

import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO

import pytest

from dify_plugin_async import (
    DifyPluginEnv,
    Plugin,
    Session,
    SessionClosedError,
)
from dify_plugin_async import plugin as plugin_module
from dify_plugin_async.frames import Frame, SessionMessage
from dify_plugin_async.plugin import ChannelClosedError, Output, Request
from dify_plugin_async.session import BufferBudget

from .wire import call, receive, reply, results, send, startup

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("process", [{"MAX_WORKER": "1"}], indirect=True)
async def test_overload_returns_every_rejection_and_routes_reverse_reply(
    process: asyncio.subprocess.Process,
) -> None:
    await send(process, call("active", key="value"))
    request_id = (await receive(process))["data"]["data"]["backwards_request_id"]
    rejected = [f"rejected-{index}" for index in range(400)]
    async with asyncio.TaskGroup() as tasks:
        responses = tasks.create_task(results(process, "active", *rejected))
        await send(
            process,
            *(call(key, echo=key) for key in rejected),
            reply("active", request_id, {"data": "6f6b"}),
        )
    events = responses.result()
    for key in rejected:
        error, end = events[key]
        assert error["type"] == "error"
        assert error["data"]["message"] == "Plugin request capacity reached"
        assert end["type"] == "end"
    stream, end = events["active"]
    assert stream["data"]["message"] == {"text": "ok"}
    assert end["type"] == "end"
    await send(process, call("active", echo="reused"))
    assert (await results(process, "active"))["active"][0]["data"]["message"] == {
        "text": "reused"
    }


async def _send_sized_request(
    process: asyncio.subprocess.Process, size: int, session_id: str, **params: object
) -> None:
    message = json.dumps(call(session_id, **params), ensure_ascii=False).encode()
    assert len(message) < size
    assert process.stdin
    process.stdin.write(message.ljust(size - 1) + b"\n")
    await process.stdin.drain()


@pytest.mark.parametrize(
    "process", [{"MAX_ACTIVE_REQUEST_BYTES": "1024"}], indirect=True
)
async def test_active_request_bytes_count_wire_lines_and_admit_reverse_replies(
    process: asyncio.subprocess.Process,
) -> None:
    await _send_sized_request(process, 700, "large", key="录音")
    first = (await receive(process))["data"]["data"]["backwards_request_id"]

    # The second request exceeds the cumulative budget by its final LF.
    await _send_sized_request(process, 325, "small", echo="over")
    error, end = (await results(process, "small"))["small"]
    assert error == {
        "type": "error",
        "data": {
            "error_type": "BufferError",
            "message": "Plugin active request byte limit reached",
            "args": {},
        },
    }
    assert end == {"type": "end", "data": {}}

    await _send_sized_request(process, 324, "small", key="文本")
    second = (await receive(process))["data"]["data"]["backwards_request_id"]
    await send(
        process,
        reply("small", second, {"data": "62"}),
        reply("large", first, {"data": "61"}),
    )
    events = await results(process, "large", "small")
    for sid, expected in (("large", "a"), ("small", "b")):
        stream, end = events[sid]
        assert stream["data"]["message"] == {"text": expected}
        assert end == {"type": "end", "data": {}}

    await _send_sized_request(process, 1024, "large", echo="reused")
    stream, end = (await results(process, "large"))["large"]
    assert stream["data"]["message"] == {"text": "reused"}
    assert end == {"type": "end", "data": {}}


@pytest.mark.parametrize(
    "process", [{"MAX_ACTIVE_REQUEST_BYTES": "1024"}], indirect=True
)
async def test_active_request_bytes_released_after_error_and_cancellation(
    process: asyncio.subprocess.Process,
) -> None:
    await _send_sized_request(process, 1024, "same")
    error, end = (await results(process, "same"))["same"]
    assert error["data"]["error_type"] == "ValueError"
    assert end == {"type": "end", "data": {}}

    await _send_sized_request(process, 768, "same", key="wait")
    assert (await receive(process))["data"]["type"] == "invoke"
    await send(process, call("stop", cancel="same"))
    stopped = await results(process, "same", "stop")
    error, end = stopped["same"]
    assert error["data"]["error_type"] == "CancelledError"
    assert end == {"type": "end", "data": {}}
    assert stopped["stop"][0]["data"]["message"] == {"json_object": {"cancelled": True}}

    await _send_sized_request(process, 1024, "same", echo="healthy")
    stream, end = (await results(process, "same"))["same"]
    assert stream["data"]["message"] == {"text": "healthy"}
    assert end == {"type": "end", "data": {}}


@asynccontextmanager
async def _run_plugin(program: str) -> AsyncGenerator[asyncio.subprocess.Process, None]:
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        program,
        cwd=Path(__file__).parent / "plugin" / "tool",
        env={
            **os.environ,
            "MAX_WORKER": "1",
            "MAX_INVOCATION_TIMEOUT": "60",
            "HEARTBEAT_INTERVAL": "60",
        },
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=1024 * 1024,
    )
    try:
        await startup(child, "Installed tool: store")
        yield child
        async with asyncio.timeout(3):
            assert await child.wait() == 0
        assert child.stderr
        assert await child.stderr.read() == b""
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


async def test_business_errors_preserve_type_description_and_terminal_order() -> None:
    program = """
from dify_plugin_async import DifyPluginEnv, InvokeError, Plugin

async def dispatch(session, data):
    message = data["tool_parameters"].get("message")
    if message is not None:
        try:
            raise ValueError("private URL from upstream")
        except ValueError:
            error = InvokeError("private URL from upstream")
            error.description = message
            raise error from None
    yield {"ok": True}

plugin = Plugin(DifyPluginEnv(MAX_OUTPUT_FRAME_BYTES=32 * 1024))
plugin.registration.dispatch = dispatch
plugin.run()
"""
    async with _run_plugin(program) as child:
        message = "正常调用错误" * 400
        for detail in (message, message * 2, message * 10):
            await send(child, call("same-id", message=detail))
            error, end = (await results(child, "same-id"))["same-id"]
            assert error["type"] == "error"
            payload = error["data"]
            assert payload["error_type"] == "InvokeError"
            assert set(payload["args"]) == {"description", "traceback"}
            if detail == message:
                assert payload["message"] == message
                assert payload["args"]["description"] == message
                trace = payload["args"]["traceback"]
                assert "in dispatch" in trace
                assert trace.endswith(f"InvokeError: {message}\n")
                assert "private URL" not in trace
            elif detail == message * 2:
                assert payload["message"] == detail
                assert payload["args"]["description"] == detail
                assert "frame limit" in payload["args"]["traceback"]
            else:
                assert "frame limit" in payload["message"]
            assert end == {"type": "end", "data": {}}
        await send(child, call("same-id"))
        stream, end = (await results(child, "same-id"))["same-id"]
        assert stream == {"type": "stream", "data": {"ok": True}}
        assert end["type"] == "end"
        assert child.stdin
        child.stdin.close()


async def test_task_group_errors_report_child_types_and_locations(
    tmp_path: Path,
) -> None:
    source = tmp_path / "inventory.py"
    source.write_text("""
import asyncio
from dify_plugin_async import DifyPluginEnv, Plugin, SessionClosedError

formatted = []

class StockUnavailable(Exception):
    def __str__(self):
        formatted.append(True)
        return "private-probe-child"

async def read_partition():
    account = "private-probe-local"
    try:
        raise PermissionError("private-probe-context")
    except PermissionError:
        failure = StockUnavailable(account)
        failure.add_note("private-probe-note")
        raise failure from LookupError("private-probe-cause")

async def read_price():
    raise ValueError("private-probe-price")  # private-probe-source

async def load_inventory():
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(read_partition())
        tasks.create_task(read_price())

async def dispatch(session, data):
    mode = data["tool_parameters"]["mode"]
    if mode == "nested":
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(load_inventory())
    if mode == "large":
        raise ExceptionGroup("batch failed", [StockUnavailable()] * 2000)
    yield {"formatted": len(formatted)}

plugin = Plugin(DifyPluginEnv(MAX_OUTPUT_FRAME_BYTES=8192))
plugin.registration.dispatch = dispatch
plugin.run()
""")
    async with _run_plugin(f"import runpy\nrunpy.run_path({str(source)!r})") as child:
        for mode in ("nested", "large"):
            await send(child, call("inventory", mode=mode))
            error, end = (await results(child, "inventory"))["inventory"]
            assert error["type"] == "error"
            payload = error["data"]
            assert payload["error_type"] == "ExceptionGroup"
            trace = payload["args"]["traceback"]
            if mode == "nested":
                assert (
                    payload["message"]
                    == "unhandled errors in a TaskGroup (1 sub-exception)"
                )
                assert "StockUnavailable" in trace
                assert "ValueError" in trace
                for location in (
                    "dispatch",
                    "load_inventory",
                    "read_partition",
                    "read_price",
                ):
                    assert f"in {location}\n" in trace
                assert f'File "{source}", line ' in trace
            else:
                assert payload["message"] == "batch failed (2000 sub-exceptions)"
                assert "frame limit" in trace
            assert "private-probe-" not in trace
            assert "PermissionError" not in trace
            assert "LookupError" not in trace
            assert end == {"type": "end", "data": {}}
        await send(child, call("inventory", mode="healthy"))
        stream, end = (await results(child, "inventory"))["inventory"]
        assert stream == {"type": "stream", "data": {"formatted": 0}}
        assert end == {"type": "end", "data": {}}
        assert child.stdin
        child.stdin.close()


async def test_reverse_calls_from_a_finished_request_cannot_follow_end() -> None:
    program = """
import asyncio
from dify_plugin_async import Plugin, SessionClosedError

background = set()

async def late(session):
    try:
        await session.storage.set("late", b"finished")
    except SessionClosedError:
        pass

async def dispatch(session, data):
    parameters = data["tool_parameters"]
    if "late" in parameters:
        task = asyncio.create_task(late(session))
        background.add(task)
        task.add_done_callback(background.discard)
        if parameters["late"] == "error":
            raise ValueError("tool error")
        return
    yield {"text": "healthy"}

plugin = Plugin()
plugin.registration.dispatch = dispatch
plugin.run()
"""
    async with _run_plugin(program) as child:
        for mode in ("success", "error"):
            await send(child, call("finished", late=mode))
            frames = (await results(child, "finished"))["finished"]
            assert [frame["type"] for frame in frames] == (
                ["end"] if mode == "success" else ["error", "end"]
            )
            await send(child, call("peer"))
            stream, end = (await results(child, "peer"))["peer"]
            assert stream == {"type": "stream", "data": {"text": "healthy"}}
            assert end["type"] == "end"
        assert child.stdin
        child.stdin.close()


@pytest.mark.parametrize("mode", ["cleanup", "return", "yield"])
async def test_local_cancellation_preserves_the_first_chunk_and_terminal_error(
    mode: str,
) -> None:
    program = """
import asyncio
from dify_plugin_async import DifyPluginEnv, Plugin, SessionClosedError

plugin = Plugin(DifyPluginEnv(MAX_WORKER=2, MAX_INVOCATION_TIMEOUT=0.5))
ready = asyncio.Event()
assert not plugin.cancel("target-session")

async def dispatch(session, data):
    params = data["tool_parameters"]
    if target := params.get("cancel"):
        await ready.wait()
        accepted = plugin.cancel(target)
        plugin.cancel(target)
        yield {"accepted": accepted}
        return

    yield {"text": "first"}
    try:
        ready.set()
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        if params["mode"] == "yield":
            yield {"text": "after cancellation"}
        if params["mode"] != "cleanup":
            return
        raise
    finally:
        if params["mode"] == "cleanup":
            try:
                await session.storage.delete("temporary")
            except SessionClosedError as exc:
                raise LookupError("private cleanup detail") from exc

plugin.registration.dispatch = dispatch
plugin.run()
"""
    async with _run_plugin(program) as child:
        await send(child, call("target-session", mode=mode))
        first = await receive(child)
        assert first["session_id"] == "target-session"
        assert first["data"] == {"type": "stream", "data": {"text": "first"}}
        await send(child, call("stop", cancel="target-session"))
        frames = await results(child, "stop", "target-session")
        assert frames["stop"][0] == {"type": "stream", "data": {"accepted": True}}
        error, end = frames["target-session"]
        assert error["type"] == "error"
        assert error["data"]["error_type"] == "CancelledError"
        assert error["data"]["message"] == "Plugin request cancelled"
        assert "private cleanup detail" not in json.dumps(error)
        assert end == {"type": "end", "data": {}}
        if mode == "cleanup":
            assert child.stderr
            async with asyncio.timeout(3):
                warning = await child.stderr.readline()
            assert b"target-session" in warning
            assert b"LookupError" in warning
            assert b"private cleanup detail" not in warning
        await send(child, call("probe", cancel="target-session"))
        probe, end = (await results(child, "probe"))["probe"]
        assert probe == {"type": "stream", "data": {"accepted": False}}
        assert end == {"type": "end", "data": {}}
        assert child.stdin
        child.stdin.close()


async def test_eof_flushes_rejections_and_closes_reverse_calls() -> None:
    program = """
from dify_plugin_async import Plugin, SessionClosedError

async def dispatch(session, data):
    try:
        yield {"value": (await session.storage.get("start")).hex()}
    finally:
        try:
            await session.storage.get("cleanup")
        except SessionClosedError:
            pass

plugin = Plugin()
plugin.registration.dispatch = dispatch
plugin.run()
"""
    async with _run_plugin(program) as child:
        await send(child, call("active", key="start"))
        assert (await receive(child))["data"]["data"]["request"]["key"] == "start"
        rejected = [f"rejected-{index}" for index in range(8)]
        await send(child, *(call(key, echo=key) for key in rejected))
        assert child.stdin
        child.stdin.close()
        events = await results(child, "active", *rejected)
        for frames in events.values():
            assert [frame["type"] for frame in frames] == ["error", "end"]
        assert events["active"][0]["data"]["error_type"] == "CancelledError"
        assert events["active"][0]["data"]["message"] == "Plugin input closed"
        assert all(
            events[key][0]["data"]["error_type"] == "BufferError" for key in rejected
        )


async def test_closed_output_releases_admitted_requests_that_never_started() -> None:
    program = """
from dify_plugin_async import Plugin

async def dispatch(session, data):
    yield {"ok": True}

plugin = Plugin()
plugin.registration.dispatch = dispatch
plugin.run()
assert not any(plugin.cancel(key) for key in ("one", "two", "three"))
"""
    async with _run_plugin(program) as child:
        # Close the daemon's read end while keeping its input pipe writable.
        child._transport.get_pipe_transport(1).close()
        await send(child, *(call(key) for key in ("one", "two", "three")))


async def test_restarted_connection_releases_bytes_for_an_unstarted_request() -> None:
    program = """
from dify_plugin_async import DifyPluginEnv, Plugin, SessionClosedError

plugin = Plugin(DifyPluginEnv(MAX_ACTIVE_REQUEST_BYTES=1024))
from dify_plugin_async.plugin import Connection
route = Connection._route

def break_connection(*args):
    assert route(*args) is None
    raise ConnectionResetError("connection lost after admission")

Connection._route = break_connection
try:
    plugin.run()
except* ConnectionResetError:
    pass
Connection._route = route
plugin.run()
"""
    async with _run_plugin(program) as child:
        await _send_sized_request(child, 1024, "same", echo="interrupted")
        await startup(child, "Installed tool: store")
        await _send_sized_request(child, 1024, "same", echo="after restart")
        stream, end = (await results(child, "same"))["same"]
        assert stream["data"]["message"] == {"text": "after restart"}
        assert end == {"type": "end", "data": {}}
        assert child.stdin
        child.stdin.close()


async def test_cancelling_serve_can_drain_large_terminal_frames() -> None:
    program = """
import asyncio
from dify_plugin_async import Plugin

async def main():
    started = asyncio.Event()
    async def dispatch(session, data):
        started.set()
        await asyncio.Event().wait()
        yield {}
    plugin = Plugin()
    plugin.registration.dispatch = dispatch
    serving = asyncio.create_task(plugin.serve())
    await started.wait()
    serving.cancel()
    try:
        await serving
    except asyncio.CancelledError:
        return
    raise AssertionError("serve did not propagate cancellation")

asyncio.run(main())
"""
    async with _run_plugin(program) as child:
        key = "s" * (256 * 1024)
        await send(child, call(key))
        error, end = (await results(child, key))[key]
        assert error["type"] == "error"
        assert error["data"]["error_type"] == "CancelledError"
        assert error["data"]["message"] == "Plugin server cancelled"
        assert end["type"] == "end"


@asynccontextmanager
async def _pipe() -> AsyncGenerator[
    tuple[BinaryIO, asyncio.StreamWriter, asyncio.Event], None
]:
    loop = asyncio.get_running_loop()
    read_fd, write_fd = os.pipe()
    paused = asyncio.Event()

    class Protocol(asyncio.StreamReaderProtocol):
        def pause_writing(self) -> None:
            super().pause_writing()
            paused.set()

    with (
        os.fdopen(read_fd, "rb") as sink,
        os.fdopen(write_fd, "wb", buffering=0) as source,
    ):
        protocol = Protocol(asyncio.StreamReader())
        transport, _ = await loop.connect_write_pipe(lambda: protocol, source)
        writer = asyncio.StreamWriter(transport, protocol, None, loop)
        try:
            yield sink, writer, paused
        finally:
            if not transport.is_closing():
                transport.abort()
            await writer.wait_closed()


@pytest.mark.parametrize("mode", ["yield", "return", "taskgroup"])
async def test_self_cancel_while_a_peer_holds_the_writer(mode: str) -> None:
    program = """
import asyncio
import sys
from dify_plugin_async import DifyPluginEnv, Plugin, SessionClosedError

async def dispatch(session, data):
    if session.session_id == "peer":
        yield {"text": "x" * (256 * 1024)}
        return
    assert plugin.cancel(session.session_id)
    mode = data["tool_parameters"]["mode"]
    try:
        if mode == "taskgroup":
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(asyncio.Event().wait())
                yield {"late": True}
        if mode == "yield":
            yield {"late": True}
    finally:
        if mode == "yield":
            await asyncio.sleep(0)
        print("cleanup finished", file=sys.stderr, flush=True)

plugin = Plugin(DifyPluginEnv(MAX_WORKER=2))
plugin.registration.dispatch = dispatch
plugin.run()
"""
    async with _run_plugin(program) as child:
        assert child.stdout
        assert child.stderr
        assert child.stdin
        child.stdout._transport.pause_reading()
        try:
            await send(child, call("peer"), call("self", mode=mode))
            async with asyncio.timeout(3):
                assert await child.stderr.readline() == b"cleanup finished\n"
        finally:
            child.stdout._transport.resume_reading()
        events = await results(child, "self", "peer")
        error, end = events["self"]
        assert error["type"] == "error"
        assert error["data"]["error_type"] == "CancelledError"
        assert error["data"]["message"] == "Plugin request cancelled"
        assert end == {"type": "end", "data": {}}
        stream, end = events["peer"]
        assert stream == {"type": "stream", "data": {"text": "x" * (256 * 1024)}}
        assert end["type"] == "end"
        child.stdin.close()


async def test_cancelled_writes_resume_without_growing_the_buffer() -> None:
    payload = {"value": "x" * (512 * 1024)}
    async with _pipe() as (sink, writer, paused), asyncio.TaskGroup() as tasks:
        output = Output(writer, DifyPluginEnv(), tasks)
        first = tasks.create_task(output.send(payload))
        await paused.wait()
        buffered = writer.transport.get_write_buffer_size()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        for _ in range(4):
            waiting = tasks.create_task(output.send(payload))
            await asyncio.sleep(0)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            assert writer.transport.get_write_buffer_size() == buffered

        tasks.create_task(output.send({"value": "resumed"}))
        assert json.loads(await asyncio.to_thread(sink.readline)) == payload
        assert await asyncio.to_thread(sink.readline) == b"\n"
        assert json.loads(await asyncio.to_thread(sink.readline)) == {
            "value": "resumed"
        }


async def test_stalled_pipe_closes_after_sender_is_cancelled() -> None:
    async with _pipe() as (_, writer, paused), asyncio.timeout(3):
        with pytest.RaisesGroup(ChannelClosedError):
            async with asyncio.TaskGroup() as tasks:
                output = Output(writer, DifyPluginEnv(SHUTDOWN_TIMEOUT=0.1), tasks)
                sender = tasks.create_task(output.send({"value": "x" * (512 * 1024)}))
                await paused.wait()
                sender.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await sender
        assert writer.is_closing()


async def test_slow_pipe_keeps_delivering_while_progress_continues() -> None:
    async with _pipe() as (sink, writer, _), asyncio.TaskGroup() as tasks:
        output = Output(writer, DifyPluginEnv(SHUTDOWN_TIMEOUT=0.2), tasks)
        value = "x" * (512 * 1024)
        tasks.create_task(output.send({"value": value}))
        received = bytearray()
        size = len(value) + len(b'{"value":""}\n\n')
        while len(received) < size:
            await asyncio.sleep(0.01)
            received.extend(
                await asyncio.to_thread(sink.read, min(size - len(received), 8192))
            )
        assert json.loads(received) == {"value": value}


@pytest.mark.parametrize("release_first", [False, True])
async def test_closed_session_never_writes_queued_reverse_invoke_in_taskgroup(
    release_first: bool,
) -> None:
    async with _pipe() as (sink, writer, _):
        config = DifyPluginEnv()
        async with asyncio.TaskGroup() as connection:
            output = Output(writer, config, connection)
            frame = Frame(event="request", session_id="loopback", data={})
            session: Session

            async def send_reverse(message: SessionMessage) -> None:
                await output.send(message, guard=session.require_open)

            session = Session(frame, send_reverse, config, BufferBudget(65536))
            request = Request(session, 0)
            child_started = asyncio.Event()

            async def child() -> None:
                child_started.set()
                await session.storage.set("test", b"1")

            async def handler() -> None:
                async with asyncio.TaskGroup() as children:
                    children.create_task(child())
                    await asyncio.Future()

            await output._lock.acquire()
            request.task = asyncio.create_task(handler())
            await child_started.wait()
            if release_first:
                output._lock.release()
                request.cancel("local cancellation")
            else:
                request.cancel("local cancellation")
                output._lock.release()
            assert session.is_closed
            if release_first:
                with pytest.RaisesGroup(SessionClosedError):
                    await request.task
            else:
                with pytest.raises(asyncio.CancelledError):
                    await request.task
        writer.close()
        await writer.wait_closed()
        assert await asyncio.to_thread(sink.read) == b""


async def test_gather_sibling_failure_blocks_queued_reverse_write() -> None:
    program = """
import asyncio
import sys
from dify_plugin_async import DifyPluginEnv, Plugin, SessionClosedError

peer_started = asyncio.Event()
writer_session = None

async def dispatch(session, data):
    global writer_session
    if session.session_id == "peer":
        peer_started.set()
        yield {"text": "x" * (256 * 1024)}
        return
    writer_session = session
    await peer_started.wait()
    async def write():
        await session.storage.set("k", b"v")
    async def fail():
        while not session._pending:
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        raise ValueError("sibling boom")
    await asyncio.gather(write(), fail())
    yield {}

async def main():
    plugin = Plugin(DifyPluginEnv(MAX_WORKER=2))
    plugin.registration.dispatch = dispatch
    serving = asyncio.create_task(plugin.serve())
    while writer_session is None or not writer_session.is_closed:
        await asyncio.sleep(0)
    sys.stderr.write("closed\\n")
    sys.stderr.flush()
    await serving

asyncio.run(main())
"""
    async with _run_plugin(program) as child:
        assert child.stdout
        assert child.stdin
        assert child.stderr
        child.stdout._transport.pause_reading()
        try:
            await send(child, call("peer"), call("writer"))
            assert await child.stderr.readline() == b"closed\n"
        finally:
            child.stdout._transport.resume_reading()
        events = await results(child, "peer", "writer")
        assert [frame["type"] for frame in events["writer"]] == ["error", "end"]
        assert events["writer"][0]["data"]["message"] == "sibling boom"
        assert [frame["type"] for frame in events["peer"]] == ["stream", "end"]
        child.stdin.close()


async def test_taskgroup_cancel_does_not_log_spurious_session_closed_warning() -> None:
    program = """
import asyncio
from dify_plugin_async import DifyPluginEnv, Plugin, SessionClosedError

plugin = Plugin(DifyPluginEnv(MAX_WORKER=2))
ready = asyncio.Event()

async def dispatch(session, data):
    if session.session_id == "stopper":
        await ready.wait()
        plugin.cancel("worker")
        yield {"stopped": True}
        return
    async with asyncio.TaskGroup() as children:
        async def wait_storage():
            ready.set()
            await session.storage.get("never")
        children.create_task(wait_storage())
        await asyncio.Future()
    yield {}

plugin.registration.dispatch = dispatch
plugin.run()
"""
    async with _run_plugin(program) as child:
        assert child.stdin
        assert child.stderr
        await send(child, call("worker"))
        assert (await receive(child))["data"]["type"] == "invoke"
        await send(child, call("stopper"))
        events = await results(child, "worker", "stopper")
        assert events["worker"][0]["data"]["error_type"] == "CancelledError"
        child.stdin.close()
        assert await child.stderr.read() == b""


async def test_oversize_session_id_and_tiny_error_limit_keep_connection_alive() -> None:
    program = """
from dify_plugin_async import DifyPluginEnv, Plugin, SessionClosedError

async def dispatch(session, data):
    if session.session_id.startswith("boom"):
        raise ValueError("x" * 4000)
    yield {"ok": 1}

plugin = Plugin(DifyPluginEnv(MAX_OUTPUT_FRAME_BYTES=2048))
plugin.registration.dispatch = dispatch
plugin.run()
"""
    async with _run_plugin(program) as child:
        assert child.stdin
        await send(child, call("s" * 2100))
        rejected = await receive(child)
        assert rejected["event"] == "error"
        assert rejected["session_id"] is None
        assert "Session ID exceeds" in rejected["data"]["error"]
        # Session ID fits in minimal error+end, leaving too little room for summary.
        tight_id = "boom-" + ("a" * 1900)
        await send(child, call(tight_id))
        error, end = (await results(child, tight_id))[tight_id]
        assert error == {
            "type": "error",
            "data": {"error_type": "Error", "message": "", "args": {}},
        }
        assert end == {"type": "end", "data": {}}
        await send(child, call("ok"))
        stream, end = (await results(child, "ok"))["ok"]
        assert stream == {"type": "stream", "data": {"ok": 1}}
        assert end == {"type": "end", "data": {}}
        child.stdin.close()


async def test_cancelling_serve_delivers_queued_end_for_finishing_request() -> None:
    program = """
import asyncio
import sys
from dify_plugin_async import DifyPluginEnv, Plugin, SessionClosedError

async def main():
    peer_started = asyncio.Event()

    async def dispatch(session, data):
        if session.session_id == "peer":
            peer_started.set()
            yield {"text": "x" * (256 * 1024)}
            return
        await peer_started.wait()
        return
        yield {}

    plugin = Plugin(DifyPluginEnv(MAX_WORKER=2))
    plugin.registration.dispatch = dispatch
    serving = asyncio.create_task(plugin.serve())
    while (
        plugin._connection is None
        or "finisher" not in plugin._connection.requests
        or not plugin._connection.requests["finisher"].finishing
    ):
        await asyncio.sleep(0)
    await asyncio.sleep(0)
    serving.cancel()
    await asyncio.sleep(0)
    sys.stderr.write("cancelled\\n")
    sys.stderr.flush()
    try:
        await serving
    except asyncio.CancelledError:
        return
    raise AssertionError("serve did not propagate cancellation")

asyncio.run(main())
"""
    async with _run_plugin(program) as child:
        assert child.stdout
        assert child.stderr
        child.stdout._transport.pause_reading()
        try:
            await send(child, call("peer"), call("finisher"))
            assert await child.stderr.readline() == b"cancelled\n"
        finally:
            child.stdout._transport.resume_reading()
        events = await results(child, "peer", "finisher")
        assert events["finisher"] == [{"type": "end", "data": {}}]
        assert events["peer"][-1] == {"type": "end", "data": {}}


def test_session_closed_error_is_not_channel_closed_error() -> None:
    assert issubclass(SessionClosedError, ConnectionError)
    assert not issubclass(SessionClosedError, ChannelClosedError)


async def test_serve_cancel_with_concurrent_channel_closed_propagates_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()

    @asynccontextmanager
    async def fake_stdio(
        _config: DifyPluginEnv,
    ) -> AsyncGenerator[tuple[asyncio.StreamReader, asyncio.StreamWriter], None]:
        async with _pipe() as (_, writer, _):
            yield asyncio.StreamReader(), writer

    monkeypatch.setattr(
        plugin_module, "Registration", lambda: SimpleNamespace(startup_messages=list)
    )
    plugin = Plugin(DifyPluginEnv())

    async def failing_heartbeat(
        _connection: plugin_module.Connection, _output: Output
    ) -> None:
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            msg = "broken pipe"
            raise ChannelClosedError(msg) from None

    monkeypatch.setattr(plugin_module, "_stdio", fake_stdio)
    monkeypatch.setattr(plugin_module.Connection, "_heartbeat", failing_heartbeat)
    serving = asyncio.create_task(plugin.serve())
    await started.wait()
    serving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await serving


async def test_error_and_end_handles_surrogate_and_broken_str_over_stdio() -> None:
    program = """
from dify_plugin_async import DifyPluginEnv, Plugin, SessionClosedError

class BrokenStrError(Exception):
    def __str__(self):
        raise RuntimeError("str failed")

async def dispatch(session, data):
    if session.session_id == "surrogate":
        raise ValueError("bad \\udc80 surrogate")
    if session.session_id == "broken-str":
        raise BrokenStrError("raw")
    if session.session_id == "oversize":
        yield {"blob": "x" * 2048}
        return
    yield {"ok": True}

plugin = Plugin(DifyPluginEnv(MAX_OUTPUT_FRAME_BYTES=1024, MAX_WORKER=4))
plugin.registration.dispatch = dispatch
plugin.run()
"""
    async with _run_plugin(program) as child:
        assert child.stdin
        await send(
            child,
            call("surrogate"),
            call("broken-str"),
            call("oversize"),
            call("healthy"),
        )
        events = await results(child, "surrogate", "broken-str", "oversize", "healthy")
        assert [f["type"] for f in events["surrogate"]] == ["error", "end"]
        assert events["surrogate"][0]["data"]["error_type"] == "ValueError"
        assert [f["type"] for f in events["broken-str"]] == ["error", "end"]
        assert events["broken-str"][0]["data"]["error_type"] == "BrokenStrError"
        assert events["broken-str"][0]["data"]["message"] == "BrokenStrError"
        assert [f["type"] for f in events["oversize"]] == ["error", "end"]
        assert (
            "Output exceeds the configured frame limit"
            in events["oversize"][0]["data"]["message"]
        )
        assert events["healthy"] == [
            {"type": "stream", "data": {"ok": True}},
            {"type": "end", "data": {}},
        ]
        child.stdin.close()


async def test_reverse_timeout_on_real_output_lock_keeps_output_healthy() -> None:
    async with _pipe() as (sink, writer, _):
        async with asyncio.TaskGroup() as writes:
            config = DifyPluginEnv(
                MAX_INVOCATION_TIMEOUT=0.05,
                MAX_OUTPUT_FRAME_BYTES=512,
                MAX_SESSION_BUFFER_BYTES=512,
            )
            output = Output(writer, config, writes)
            session = Session(
                Frame(event="request", session_id="s", data={}),
                output.send,
                config,
                BufferBudget(1024),
            )
            async with output._lock:
                with pytest.raises(ValueError, match="frame limit"):
                    await session.storage.set("k", bytes(257))
                blocked = writes.create_task(session.storage.set("k", bytes(128)))
                await asyncio.sleep(0)
                with pytest.raises(BufferError, match="output queue"):
                    await session.storage.set("k", bytes(128))
                blocked.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await blocked
                with pytest.raises(
                    TimeoutError, match="Timed out sending a storage request"
                ):
                    await session.storage.set("k", bytes(128))
                assert not output._queued
            await output.send({"event": "heartbeat"})
        writer.close()
        await writer.wait_closed()
        raw = await asyncio.to_thread(sink.read)
    assert [json.loads(line) for line in raw.splitlines() if line] == [
        {"event": "heartbeat"}
    ]

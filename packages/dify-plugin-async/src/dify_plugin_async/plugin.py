import asyncio
import logging
import os
import sys
import traceback
from collections.abc import AsyncGenerator, Callable, Coroutine, Mapping
from contextlib import ExitStack, aclosing, asynccontextmanager, closing, suppress
from dataclasses import dataclass, field
from typing import IO, Any, Literal, Protocol

from anyio import CancelScope, create_task_group
from anyio.abc import TaskGroup
from anyio.lowlevel import checkpoint_if_cancelled
from pydantic import ValidationError

from .config import DifyPluginEnv
from .errors import ChannelClosedError, extract_channel_closed, is_session_closed
from .frames import (
    Frame,
    SessionMessage,
    encode_checked,
    encode_error_and_end,
    encode_frame,
    minimal_error_frame,
    session_message,
)
from .registration import Registration
from .session import BufferBudget, Send, Session, use_session
from .workers import (
    checkpoint,
    closing_stream,
    run_blocking,
    wait_for_close,
    wait_shielded,
)

logger = logging.getLogger(__name__)
_DISCARD_CHUNK_BYTES = 64 * 1024


class StreamOutput(Protocol):
    async def send(
        self, message: Mapping[str, object], *, guard: Callable[[], None] | None = None
    ) -> None: ...


class Output:
    def __init__(
        self,
        writer: asyncio.StreamWriter,
        config: DifyPluginEnv,
        tasks: asyncio.TaskGroup,
    ) -> None:
        self._writer = writer
        # Pause as soon as any bytes have to wait for the daemon to read.
        writer.transport.set_write_buffer_limits(high=0)
        self._config = config
        self._tasks = tasks
        # A semaphore stays unavailable while handing the permit to a queued writer.
        self._lock = asyncio.BoundedSemaphore(1)
        self._draining: asyncio.Task[None] | None = None
        self._queued: dict[str, int] = {}
        self._queued_bytes = 0

    async def send(
        self,
        message: Mapping[str, object],
        *,
        guard: Callable[[], None] | None = None,
        on_write: Callable[[], None] | None = None,
    ) -> None:
        limit = self._config.MAX_OUTPUT_FRAME_BYTES
        # Keep terminal and control frames deliverable even at capacity.
        match message:
            case {
                "event": "session",
                "session_id": str(sid),
                "data": {"type": "stream" | "invoke"},
            } if self._lock.locked() or self._draining is not None:
                await self._send_queued(
                    sid, encode_checked(message, limit), guard, on_write
                )
            case _:
                await self._write(
                    lambda: encode_checked(message, limit),
                    guard=guard,
                    on_write=on_write,
                )
        # A writable pipe can accept a whole stream without yielding.
        await asyncio.sleep(0)

    async def _send_queued(
        self,
        sid: str,
        frame: bytes,
        guard: Callable[[], None] | None,
        on_write: Callable[[], None] | None,
    ) -> None:
        size = len(frame)
        pending = self._queued.get(sid, 0) + size
        if (
            pending > self._config.MAX_SESSION_BUFFER_BYTES
            or self._queued_bytes + size > self._config.MAX_BUFFER_BYTES
        ):
            msg = "Plugin output queue byte limit reached"
            raise BufferError(msg)
        self._queued[sid] = pending
        self._queued_bytes += size
        try:
            await self._write(lambda: frame, guard=guard, on_write=on_write)
        finally:
            self._queued_bytes -= size
            self._queued[sid] -= size
            if not self._queued[sid]:
                del self._queued[sid]

    async def error_and_end(
        self,
        session_id: str,
        error: BaseException,
        *,
        on_write: Callable[[], None] | None = None,
    ) -> None:
        _release_locals(error)
        try:
            await self._write(
                lambda: encode_error_and_end(
                    session_id, error, self._config.MAX_OUTPUT_FRAME_BYTES
                ),
                on_write=on_write,
            )
        except ValueError:
            logger.warning(
                "Terminal error frame for session %r exceeds MAX_OUTPUT_FRAME_BYTES",
                session_id,
            )

    async def _write(
        self,
        encode: Callable[[], bytes],
        *,
        guard: Callable[[], None] | None = None,
        on_write: Callable[[], None] | None = None,
    ) -> None:
        async with self._lock:
            # A cancelled sender can leave a committed write draining.
            if self._draining is not None:
                await asyncio.shield(self._draining)
                self._draining = None
            if self._writer.is_closing():
                msg = "Plugin output closed"
                raise ChannelClosedError(msg)
            if guard is not None:
                guard()
            frame = encode()
            try:
                self._writer.write(frame)
                buffered = self._writer.transport.get_write_buffer_size()
                if not buffered:
                    await self._writer.drain()
            except OSError as exc:
                msg = "Plugin output closed"
                raise ChannelClosedError(msg) from exc
            if on_write is not None:
                on_write()
            if buffered:
                # The connection owns this wait even if the request is cancelled.
                self._draining = self._tasks.create_task(self._drain())
                await asyncio.shield(self._draining)
                self._draining = None

    async def _drain(self) -> None:
        transport = self._writer.transport
        buffered = transport.get_write_buffer_size()
        while True:
            try:
                async with asyncio.timeout(self._config.SHUTDOWN_TIMEOUT):
                    await self._writer.drain()
            except TimeoutError:
                remaining = transport.get_write_buffer_size()
                if remaining >= buffered:
                    transport.abort()
                    logger.warning(
                        "Plugin output stalled with %d bytes pending", remaining
                    )
                    msg = "Plugin output stopped draining"
                    raise ChannelClosedError(msg) from None
                buffered = remaining
            except OSError as exc:
                msg = "Plugin output closed"
                raise ChannelClosedError(msg) from exc
            else:
                return


async def _connect_pipe[T: asyncio.BaseTransport](
    loop: asyncio.AbstractEventLoop,
    connect: Callable[[IO[bytes]], Coroutine[object, object, tuple[T, object]]],
    fd: int,
    mode: Literal["rb", "wb"],
) -> T:
    # Check cancellation before duplicating or constructing a pipe transport.
    await checkpoint_if_cancelled()
    await asyncio.sleep(0)
    dup_fd = os.dup(fd)
    try:
        pipe = os.fdopen(dup_fd, mode, buffering=0)
    except BaseException:
        with suppress(OSError):
            os.close(dup_fd)
        raise
    with ExitStack() as pending:
        pending.callback(pipe.close)
        operation = connect(pipe)
        pending.callback(operation.close)
        task = loop.create_task(operation)
        pending.pop_all()

    def release(done: asyncio.Task[tuple[T, object]]) -> None:
        if not done.cancelled() and done.exception() is None:
            done.result()[0].close()
        else:
            pipe.close()

    try:
        cancelled = await wait_shielded(task)
    except BaseException:
        task.cancel()
        task.add_done_callback(release)
        raise
    try:
        transport, _ = task.result()
    except BaseException as exc:
        pipe.close()
        if cancelled is not None and isinstance(
            exc, Exception | asyncio.CancelledError
        ):
            raise cancelled from exc
        raise
    try:
        if cancelled is not None:
            raise cancelled
        await checkpoint_if_cancelled()
    except BaseException:
        transport.close()
        await wait_shielded(_flush_loop_callbacks(loop))
        raise
    return transport


async def _close_writer(
    writer: asyncio.StreamWriter,
    transport: asyncio.WriteTransport,
    shutdown_timeout: float,
) -> None:
    writer.close()
    closed = False
    try:
        with CancelScope(shield=True):
            async with asyncio.timeout(shutdown_timeout):
                await writer.wait_closed()
        closed = True
    except TimeoutError:
        pass
    except OSError:
        closed = True
    finally:
        if (
            not closed
            and transport.get_protocol() is not None
            and transport.get_write_buffer_size() > 0
        ):
            transport.abort()


def _flush_loop_callbacks(loop: asyncio.AbstractEventLoop) -> asyncio.Future[None]:
    # Pipe transports unregister their descriptors in scheduled close callbacks.
    done: asyncio.Future[None] = loop.create_future()

    def finish() -> None:
        if not done.cancelled():
            done.set_result(None)

    loop.call_soon(finish)
    return done


@asynccontextmanager
async def _stdio(
    config: DifyPluginEnv,
) -> AsyncGenerator[tuple[asyncio.StreamReader, asyncio.StreamWriter], None]:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=config.MAX_INPUT_FRAME_BYTES)
    read = write = None
    try:
        read = await _connect_pipe(
            loop,
            lambda pipe: loop.connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(reader), pipe
            ),
            sys.stdin.fileno(),
            "rb",
        )
        protocol = asyncio.StreamReaderProtocol(asyncio.StreamReader())
        write = await _connect_pipe(
            loop,
            lambda pipe: loop.connect_write_pipe(lambda: protocol, pipe),
            sys.stdout.fileno(),
            "wb",
        )
        writer = asyncio.StreamWriter(write, protocol, None, loop)
        try:
            yield reader, writer
        finally:
            read.close()
            await _close_writer(writer, write, config.SHUTDOWN_TIMEOUT)
    finally:
        for transport in (read, write):
            if transport is not None and not transport.is_closing():
                transport.close()
        if any(t is None or t.get_protocol() is not None for t in (read, write)):
            await wait_for_close(_flush_loop_callbacks(loop))


def _release_locals(error: BaseException) -> None:
    # A blocked terminal write needs the traceback locations, not the payloads.
    pending = [error]
    seen: set[int] = set()
    while pending:
        exc = pending.pop()
        if id(exc) in seen:
            continue
        seen.add(id(exc))
        if exc.__traceback__:
            traceback.clear_frames(exc.__traceback__)
        if isinstance(exc, BaseExceptionGroup):
            pending.extend(exc.exceptions)
        pending.extend(e for e in (exc.__context__, exc.__cause__) if e is not None)


@dataclass(slots=True)
class Request:
    session: Session
    wire_bytes: int
    task: asyncio.Task[None] | None = None
    finishing: bool = False
    cancellation: str | None = None

    def cancel(self, reason: str) -> None:
        if not self.finishing and self.cancellation is None:
            self.cancellation = reason
            self.session.close()
            if self.task is not None and not self.session.is_cleaning_up(self.task):
                self.task.cancel(reason)

    def close(self) -> None:
        self.finishing = True
        self.task = None
        self.session.close()

    async def raise_if_cancelled(self) -> None:
        if self.cancellation is None:
            return
        raise await self._cancel_error(self.cancellation)

    @staticmethod
    async def _cancel_error(reason: str) -> asyncio.CancelledError:
        # Deliver a pending self-cancellation before cleanup or the terminal write.
        with suppress(asyncio.CancelledError):
            await asyncio.sleep(0)
        return asyncio.CancelledError(reason)

    def ensure_active(self) -> None:
        if self.cancellation is not None:
            raise asyncio.CancelledError(self.cancellation)

    async def run(
        self, registration: Registration, data: dict[str, Any], output: StreamOutput
    ) -> Exception | asyncio.CancelledError | None:
        with use_session(self.session), closing(self):
            # A connection can fail after admission but before this task starts.
            await checkpoint_if_cancelled()
            self.task = asyncio.current_task()
            try:
                dispatch = self.dispatch(registration, data, output)
                del data
                await dispatch
                # A handler can cancel its task and return without another await.
                await checkpoint()
            except (Exception, asyncio.CancelledError) as exc:
                return await self.failure(exc)
            return None

    async def dispatch(
        self, registration: Registration, data: dict[str, Any], output: StreamOutput
    ) -> None:
        await self.raise_if_cancelled()
        messages = registration.dispatch(self.session, data)
        del data
        if messages is None:
            return
        async with closing_stream(messages):
            async for message in messages:
                await self.raise_if_cancelled()
                await output.send(
                    session_message(self.session.session_id, "stream", message),
                    guard=self.ensure_active,
                )
                del message
        # A handler may have suppressed cancellation and returned normally.
        await self.raise_if_cancelled()

    async def failure(
        self, exc: Exception | asyncio.CancelledError
    ) -> Exception | asyncio.CancelledError:
        if (closed := extract_channel_closed(exc)) is not None:
            raise closed from None
        if self.cancellation is None:
            return exc
        if isinstance(exc, asyncio.CancelledError):
            if exc.args == (self.cancellation,):
                return exc
        elif not is_session_closed(exc):
            logger.warning(
                "Request %r raised %s during cancellation cleanup",
                self.session.session_id,
                type(exc).__name__,
            )
        return await self._cancel_error(self.cancellation)


@dataclass(frozen=True, slots=True)
class _Rejection:
    message: str
    session_id: str | None = None


class Plugin:
    def __init__(self, config: DifyPluginEnv | None = None) -> None:
        self.config = config or DifyPluginEnv()
        self.registration = Registration()
        self._connection: Connection | None = None

    def run(self) -> None:
        asyncio.run(self.serve())

    async def serve(self) -> None:
        if self._connection is not None:
            msg = "Plugin is already serving"
            raise RuntimeError(msg)
        connection = self._connection = Connection(self.config, self.registration)
        try:
            match self.config.INSTALL_METHOD:
                case "remote":
                    from .remote import serve_remote  # ruff: ignore[import-outside-top-level]

                    await serve_remote(self.config, connection.run)
                case "serverless":
                    from .serverless import serve_serverless  # ruff: ignore[import-outside-top-level]

                    await serve_serverless(connection)
                case "local":  # pragma: no branch - last valid install mode
                    async with _stdio(self.config) as (reader, writer):
                        await connection.run(reader, writer)
        finally:
            self._connection = None

    def cancel(self, session_id: str) -> bool:
        """Cancel an active request from the plugin's running event loop."""
        if self._connection is None:
            return False
        return self._connection.cancel(session_id)


@dataclass(slots=True)
class Connection:
    """One transport lifetime, including the work admitted on that connection."""

    config: DifyPluginEnv
    registration: Registration
    requests: dict[str, Request] = field(default_factory=dict, init=False)
    active_bytes: int = field(default=0, init=False)

    def cancel(self, session_id: str) -> bool:
        request = self.requests.get(session_id)
        if request is None or request.finishing:
            return False
        request.cancel("Plugin request cancelled")
        return True

    async def run(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        # Keep TaskGroup's internal cancellation separate from the caller's.
        reading = CancelScope()
        serving = asyncio.create_task(self._serve(reader, writer, reading))
        try:
            await asyncio.wait({serving})
        except asyncio.CancelledError as exc:
            reading.cancel()
            await wait_for_close(serving, exc)
        serving.result()

    async def _serve(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        reading: CancelScope,
    ) -> None:
        try:
            async with asyncio.TaskGroup() as writes:
                output = Output(writer, self.config, writes)
                await self.serve_requests(reader, output, reading)
        except* ChannelClosedError:
            pass

    async def serve_requests(
        self, reader: asyncio.StreamReader, output: Output, reading: CancelScope
    ) -> None:
        budget = BufferBudget(self.config.MAX_BUFFER_BYTES)
        # The reader can route reverse replies while a rejection waits for stdout.
        control: asyncio.Queue[_Rejection | None] = asyncio.Queue(maxsize=64)
        # Group cancellation respects the shield around a response already
        # closing in its request task. Session.close() sets the cleanup deadline.
        async with create_task_group() as tasks, aclosing(_lines(reader)) as lines:
            pending = None
            heartbeat = None
            try:
                with reading:
                    await self._start(output)
                    heartbeat = tasks.start_soon(self._heartbeat, output)
                    tasks.start_soon(self._control, control, output)
                    async for line in lines:
                        # Let consumers drain their queues during a buffered burst.
                        await asyncio.sleep(0)
                        pending = self._route(line, tasks, output, budget)
                        del line
                        if pending is not None:
                            await control.put(pending)
                            pending = None
            finally:
                # TaskGroup cancels its siblings on pipe failure. Close sessions
                # before joining those tasks so protected cleanup has a deadline.
                if heartbeat is not None:
                    heartbeat.cancel()
                reason = (
                    "Plugin server cancelled"
                    if reading.cancel_called
                    else "Plugin input closed"
                )
                for request in self.requests.values():
                    request.cancel(reason)

            if heartbeat is None:
                return
            # A full queue can suspend the reader after routing a rejection.
            if pending is not None:
                await control.put(pending)
            await control.put(None)

    async def _start(self, output: Output) -> None:
        if self.config.INSTALL_METHOD == "remote":
            key = self.config.REMOTE_INSTALL_KEY or ""
            with closing(self.registration.remote_messages(key)) as messages:
                while (
                    message := await run_blocking(
                        lambda: next(messages, None), wait_on_cancel=True
                    )
                ) is not None:
                    await output.send(message)
        else:
            for message in self.registration.startup_messages():
                await output.send(message)

    def _route(
        self,
        line: bytes | None,
        tasks: TaskGroup,
        output: Output,
        budget: BufferBudget,
    ) -> _Rejection | None:
        if line is None:
            return _Rejection("Input exceeds the configured frame limit")
        if line.isspace():
            return None
        try:
            frame = Frame.model_validate_json(line)
        except ValidationError:
            return _Rejection("Invalid plugin input frame")
        wire_bytes = len(line)  # Includes the stdio line terminator.
        if frame.event == "backwards_response":
            if active := self.requests.get(frame.session_id):
                try:
                    active.session.deliver(frame.data, wire_bytes)
                except BufferError as exc:
                    active.cancel(str(exc))
            return None

        async def send_reverse(message: SessionMessage) -> None:
            await output.send(message, guard=session.require_open)

        request = self.admit(frame, wire_bytes, send_reverse, budget)
        if isinstance(request, _Rejection):
            return request
        session = request.session
        tasks.start_soon(self._execute, request, frame.data, output)
        return None

    def admit(
        self,
        frame: Frame,
        wire_bytes: int,
        send: Send,
        budget: BufferBudget,
    ) -> Request | _Rejection:
        sid = frame.session_id
        if sid in self.requests:
            return _Rejection("Duplicate active session ID")
        if (
            len(encode_frame(minimal_error_frame(sid)))
            > self.config.MAX_OUTPUT_FRAME_BYTES
        ):
            return _Rejection("Session ID exceeds the configured output frame limit")
        if len(self.requests) >= self.config.MAX_WORKER:
            return _Rejection("Plugin request capacity reached", sid)
        if self.active_bytes + wire_bytes > self.config.MAX_ACTIVE_REQUEST_BYTES:
            return _Rejection("Plugin active request byte limit reached", sid)

        session = Session(frame, send, self.config, budget)
        request = Request(session, wire_bytes)
        self.requests[sid] = request
        self.active_bytes += wire_bytes
        return request

    def release(self, request: Request) -> None:
        sid = request.session.session_id
        if self.requests.get(sid) is request:
            del self.requests[sid]
            self.active_bytes -= request.wire_bytes

    async def _execute(
        self, request: Request, data: dict[str, Any], output: Output
    ) -> None:
        session = request.session
        session_id = session.session_id

        def release() -> None:
            self.release(request)

        try:
            work = request.run(self.registration, data, output)
            del data
            failure = await work
            terminal = (
                output.send(session_message(session_id, "end", {}), on_write=release)
                if failure is None
                else output.error_and_end(session_id, failure, on_write=release)
            )
            await _deliver_terminal(terminal)
        except asyncio.CancelledError:
            # Even a late self-cancellation during terminal delivery belongs to
            # this session. Letting it escape would cancel AnyIO's sibling tasks.
            return
        finally:
            release()

    async def _heartbeat(self, output: Output) -> None:
        while True:
            await output.send({"event": "heartbeat", "session_id": None, "data": {}})
            await asyncio.sleep(self.config.HEARTBEAT_INTERVAL)

    async def _control(
        self, queue: asyncio.Queue[_Rejection | None], output: Output
    ) -> None:
        while item := await queue.get():
            session_id, message = item.session_id, item.message
            if session_id is None:
                await output.send({
                    "event": "error",
                    "session_id": None,
                    "data": {"error": message},
                })
            else:
                await output.error_and_end(session_id, BufferError(message))


async def _deliver_terminal(operation: Coroutine[object, object, None]) -> None:
    delivery = asyncio.create_task(operation)
    try:
        cancelled = await wait_shielded(delivery)
    finally:
        if not delivery.done():
            delivery.cancel()
    if delivery.cancelled() and cancelled is not None:
        raise cancelled
    delivery.result()
    if cancelled is not None:
        raise cancelled
    await checkpoint_if_cancelled()


async def _lines(reader: asyncio.StreamReader) -> AsyncGenerator[bytes | None, None]:
    discarding = False
    while True:
        try:
            line = await reader.readuntil(b"\n")
        except asyncio.LimitOverrunError as exc:
            remaining = exc.consumed
            try:
                while remaining > 0:
                    skipped = await reader.read(min(remaining, _DISCARD_CHUNK_BYTES))
                    if not skipped:
                        return
                    remaining -= len(skipped)
            except OSError:
                return
            if not discarding:
                yield None
            discarding = True
        except (asyncio.IncompleteReadError, OSError):
            return
        else:
            if not discarding:
                yield line
            del line
            discarding = False

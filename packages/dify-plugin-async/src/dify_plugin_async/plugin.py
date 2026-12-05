import asyncio
import json
import logging
import os
import sys
import traceback
from collections.abc import AsyncGenerator
from contextlib import aclosing, asynccontextmanager, closing, suppress
from dataclasses import dataclass
from io import StringIO

from pydantic import TypeAdapter, ValidationError

from .config import DifyPluginEnv
from .errors import InvokeError
from .registration import Registration
from .session import BufferBudget, Frame, Session, session_message, use_session

logger = logging.getLogger(__name__)
_PROTOCOL_JSON = TypeAdapter(dict)


class ChannelClosedError(ConnectionError):
    """The transport can no longer deliver output."""


def _error_traceback(error: BaseException, message: str, frame_limit: int) -> str:
    trace = StringIO()
    trace.write("Traceback (most recent call last):\n")
    groups = [iter((error,))]
    while groups:
        exc = next(groups[-1], None)
        if exc is None:
            groups.pop()
            continue
        indent = "  " * (len(groups) - 1)
        # Source lines, locals, and chained HTTP exceptions can contain credentials.
        stack = traceback.StackSummary.from_list([
            traceback.FrameSummary(
                frame.f_code.co_filename, line, frame.f_code.co_name, line=""
            )
            for frame, line in traceback.walk_tb(exc.__traceback__)
        ])
        for line in stack.format():
            trace.write(indent + line)
        name = type(exc).__name__
        trace.write(f"{indent}{name}\n" if indent else f"{name}: {message}\n")
        if trace.tell() > frame_limit:
            # The encoded frame will also exceed its byte limit.
            break
        if isinstance(exc, BaseExceptionGroup):
            groups.append(iter(exc.exceptions))
    return trace.getvalue()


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
        self._lock = asyncio.Lock()
        self._draining: asyncio.Task[None] | None = None

    def _encode(self, message: dict) -> bytes:
        if message.get("event") == "log":
            # The published stdio logger writes a single NDJSON line.
            frame = json.dumps(message, allow_nan=False).encode() + b"\n"
        else:
            frame = _PROTOCOL_JSON.dump_json(message) + b"\n\n"
        if len(frame) > self._config.MAX_OUTPUT_FRAME_BYTES:
            msg = "Output exceeds the configured frame limit"
            raise ValueError(msg)
        return frame

    async def send(self, message: dict, following: dict | None = None) -> None:
        async with self._lock:
            # A cancelled sender can leave a committed write draining.
            if self._draining is not None:
                await asyncio.shield(self._draining)
                self._draining = None
            if self._writer.is_closing():
                msg = "Plugin output closed"
                raise ChannelClosedError(msg)
            frame = self._encode(message)
            if following is not None:
                frame += self._encode(following)
            try:
                self._writer.write(frame)
                buffered = self._writer.transport.get_write_buffer_size()
                if not buffered:
                    await self._writer.drain()
            except OSError as exc:
                msg = "Plugin output closed"
                raise ChannelClosedError(msg) from exc
            if buffered:
                # The connection owns this wait even if the request is cancelled.
                self._draining = self._tasks.create_task(self._drain())
                await asyncio.shield(self._draining)
                self._draining = None
        # A writable pipe can accept a whole stream without yielding.
        await asyncio.sleep(0)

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
                    msg = "Plugin output stopped draining"
                    raise ChannelClosedError(msg) from None
                buffered = remaining
            except OSError as exc:
                msg = "Plugin output closed"
                raise ChannelClosedError(msg) from exc
            else:
                return

    async def error_and_end(self, session_id: str, error: BaseException) -> None:
        name = type(error).__name__
        message = str(error)
        args = {}
        if error.__traceback__ is not None or isinstance(error, BaseExceptionGroup):
            args["traceback"] = _error_traceback(
                error, message, self._config.MAX_OUTPUT_FRAME_BYTES
            )
        if isinstance(error, InvokeError):
            args["description"] = error.description
        details = {"error_type": name, "message": message, "args": args}
        frame = session_message(session_id, "error", details)
        try:
            self._encode(frame)
        except ValueError:
            if "traceback" in args:
                args["traceback"] = (
                    f"{name}: traceback exceeds the configured frame limit"
                )
            try:
                self._encode(frame)
            except ValueError:
                summary = "Exception details exceed the configured frame limit"
                details["message"] = summary
                if args.get("description") is not None:
                    args["description"] = summary
        await self.send(frame, session_message(session_id, "end", {}))


@asynccontextmanager
async def _stdio(
    config: DifyPluginEnv,
) -> AsyncGenerator[tuple[asyncio.StreamReader, asyncio.StreamWriter], None]:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=config.MAX_INPUT_FRAME_BYTES)
    # asyncio owns the duplicate descriptors, including on partial setup failure.
    with (
        os.fdopen(os.dup(sys.stdin.fileno()), "rb", buffering=0) as stdin,
        os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0) as stdout,
    ):
        read_transport, _ = await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), stdin
        )
        try:
            write_protocol = asyncio.StreamReaderProtocol(asyncio.StreamReader())
            transport, _ = await loop.connect_write_pipe(lambda: write_protocol, stdout)
            writer = asyncio.StreamWriter(transport, write_protocol, None, loop)
            try:
                yield reader, writer
            finally:
                writer.close()
                try:
                    async with asyncio.timeout(config.SHUTDOWN_TIMEOUT):
                        await writer.wait_closed()
                except (TimeoutError, ConnectionError):
                    if transport.get_write_buffer_size():
                        transport.abort()
        finally:
            read_transport.close()


@dataclass(slots=True)
class Request:
    session: Session
    wire_bytes: int
    task: asyncio.Task[None] | None = None
    started: bool = False
    finishing: bool = False
    cancellation: str | None = None

    def cancel(self, reason: str) -> None:
        if not self.finishing and self.cancellation is None:
            self.cancellation = reason
            self.session.close()
            if self.started and self.task is not None:
                self.task.cancel(reason)

    async def raise_if_cancelled(
        self, caught: asyncio.CancelledError | None = None
    ) -> None:
        if self.cancellation is None:
            return
        # Deliver a pending self-cancellation before cleanup or the terminal write.
        with suppress(asyncio.CancelledError):
            await asyncio.sleep(0)
        if caught is not None and caught.args == (self.cancellation,):
            raise caught
        raise asyncio.CancelledError(self.cancellation)


class Plugin:
    def __init__(self, config: DifyPluginEnv | None = None) -> None:
        self.config = config or DifyPluginEnv()
        self.registration = Registration()
        self._requests: dict[str, Request] = {}
        self._active_request_bytes = 0
        self._running = False

    def run(self) -> None:
        asyncio.run(self.serve())

    async def serve(self) -> None:
        if self._running:
            msg = "Plugin is already serving"
            raise RuntimeError(msg)
        self._running = True
        try:
            async with _stdio(self.config) as (reader, writer):
                with suppress(ChannelClosedError):
                    async with asyncio.TaskGroup() as writes:
                        output = Output(writer, self.config, writes)
                        for message in self.registration.startup_messages():
                            await output.send(message)
                        await self._connection(reader, output)
        finally:
            # A failed connection can cancel an admitted task before _execute starts.
            self._requests.clear()
            self._active_request_bytes = 0
            self._running = False

    def cancel(self, session_id: str) -> bool:
        """Cancel an active request from the plugin's running event loop."""
        request = self._requests.get(session_id)
        if request is None or request.finishing:
            return False
        request.cancel("Plugin request cancelled")
        return True

    async def _connection(self, reader: asyncio.StreamReader, output: Output) -> None:
        budget = BufferBudget(self.config.MAX_BUFFER_BYTES)
        # The reader can route reverse replies while a rejection waits for stdout.
        control: asyncio.Queue[tuple[str | None, str] | None] = asyncio.Queue(
            maxsize=64
        )
        async with asyncio.TaskGroup() as tasks:
            heartbeat = tasks.create_task(self._heartbeat(output))
            tasks.create_task(self._control(control, output))
            try:
                async for line in _lines(reader):
                    # A buffered burst must also let consumers drain their queues.
                    await asyncio.sleep(0)
                    rejection = self._route(line, tasks, output, budget)
                    del line  # The connection can stay idle after a large upload.
                    if rejection is not None:
                        await control.put(rejection)
            finally:
                heartbeat.cancel()
                for request in self._requests.values():
                    request.cancel("Plugin input closed")
            # EOF leaves stdout usable. Finish every rejection already accepted.
            await control.put(None)

    def _route(
        self,
        line: bytes | None,
        tasks: asyncio.TaskGroup,
        output: Output,
        budget: BufferBudget,
    ) -> tuple[str | None, str] | None:
        if line is None:
            return None, "Input exceeds the configured frame limit"
        if line.isspace():
            return None
        try:
            frame = Frame.model_validate_json(line)
        except ValidationError:
            return None, "Invalid plugin input frame"
        wire_bytes = len(line)  # Includes the stdio line terminator.
        active = self._requests.get(frame.session_id)
        rejection = None
        if frame.event == "backwards_response":
            if active is not None:
                try:
                    active.session.deliver(frame.data, wire_bytes)
                except BufferError as exc:
                    active.cancel(str(exc))
        elif active is not None:
            rejection = None, "Duplicate active session ID"
        elif len(self._requests) >= self.config.MAX_WORKER:
            rejection = frame.session_id, "Plugin request capacity reached"
        elif (
            self._active_request_bytes + wire_bytes
            > self.config.MAX_ACTIVE_REQUEST_BYTES
        ):
            rejection = frame.session_id, "Plugin active request byte limit reached"
        else:
            request = Request(
                Session(frame, output.send, self.config, budget), wire_bytes
            )
            self._requests[frame.session_id] = request
            self._active_request_bytes += wire_bytes
            request.task = tasks.create_task(self._execute(request, frame.data, output))
        return rejection

    async def _execute(self, request: Request, data: dict, output: Output) -> None:
        session = request.session
        session_id = session.session_id
        request.started = True
        try:
            with use_session(session), closing(session):
                dispatch = self._dispatch(request, data, output)
                # The handler can release the input frame before the provider returns.
                del data
                await dispatch
        except ChannelClosedError:
            raise
        except asyncio.CancelledError as exc:
            await output.error_and_end(session_id, exc)
            raise
        except Exception as exc:
            await output.error_and_end(session_id, exc)
        else:
            await output.send(session_message(session_id, "end", {}))
        finally:
            self._requests.pop(session_id, None)
            self._active_request_bytes -= request.wire_bytes

    async def _dispatch(self, request: Request, data: dict, output: Output) -> None:
        session = request.session
        cancelled = None
        try:
            await request.raise_if_cancelled()
            async with aclosing(self.registration.dispatch(session, data)) as messages:
                del data
                async for message in messages:
                    await request.raise_if_cancelled()
                    await output.send(
                        session_message(session.session_id, "stream", message)
                    )
        except ChannelClosedError:
            raise
        except (Exception, asyncio.CancelledError) as exc:
            if request.cancellation is None:
                raise
            if isinstance(exc, asyncio.CancelledError):
                cancelled = exc
            else:
                logger.warning(
                    "Request %r raised %s during cancellation cleanup",
                    session.session_id,
                    type(exc).__name__,
                )
        finally:
            request.finishing = True

        await request.raise_if_cancelled(cancelled)

    async def _heartbeat(self, output: Output) -> None:
        while True:
            await output.send({"event": "heartbeat", "session_id": None, "data": {}})
            await asyncio.sleep(self.config.HEARTBEAT_INTERVAL)

    async def _control(
        self, queue: asyncio.Queue[tuple[str | None, str] | None], output: Output
    ) -> None:
        while item := await queue.get():
            session_id, message = item
            if session_id is None:
                await output.send({
                    "event": "error",
                    "session_id": None,
                    "data": {"error": message},
                })
            else:
                await output.error_and_end(session_id, BufferError(message))


async def _lines(reader: asyncio.StreamReader) -> AsyncGenerator[bytes | None, None]:
    discarding = False
    while True:
        try:
            line = await reader.readuntil(b"\n")
        except asyncio.LimitOverrunError as exc:
            await reader.readexactly(exc.consumed)
            if not discarding:
                yield None
            discarding = True
        except asyncio.IncompleteReadError:
            return
        else:
            if not discarding:
                yield line
            del line
            discarding = False

from __future__ import annotations

import asyncio
from binascii import unhexlify
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Mapping
from contextlib import aclosing, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal, NotRequired, TypedDict
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, RootModel

from .app_invocations import AppInvocations, WorkflowNodeInvocations
from .config import DifyPluginEnv
from .errors import SessionClosedError, StorageInvocationError, frame_limit_error
from .file import FileUpload
from .frames import Frame, FrameBudget, ReverseCall, SessionMessage, session_message
from .http_transaction import transaction
from .model_invocations import ModelInvocations
from .tool_invocations import ToolClient

type Send = Callable[[SessionMessage], Awaitable[None]]


class _ReverseReply(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    event: Literal["response", "error", "end"]
    message: str
    data: dict[str, Any] | None


@dataclass(slots=True)
class BufferBudget:
    """Unconsumed reverse replies held by a session or its transport."""

    limit: int
    connection: BufferBudget | None = None
    used: int = field(init=False, default=0)

    def reserve(self, size: int) -> None:
        if self.used + size > self.limit:
            msg = "Reverse invocation response buffer is full"
            raise BufferError(msg)
        if self.connection is not None:
            self.connection.reserve(size)
        self.used += size

    def release(self, size: int) -> None:
        self.used -= size
        if self.connection is not None:
            self.connection.release(size)


@dataclass(frozen=True, slots=True)
class _BufferedReply:
    payload: dict[str, Any]
    wire_bytes: int


type _Inbox = asyncio.Queue[_BufferedReply | None]


class _PendingCalls:
    """Route replies without blocking the shared reader. Charge only queued bytes."""

    def __init__(self, config: DifyPluginEnv, connection: BufferBudget) -> None:
        self._config = config
        self.budget = BufferBudget(config.MAX_SESSION_BUFFER_BYTES, connection)
        self._inboxes: dict[str, _Inbox] = {}

    def __len__(self) -> int:
        return len(self._inboxes)

    @contextmanager
    def register(self, request_id: str) -> Generator[_Inbox, None, None]:
        if len(self) >= self._config.MAX_PENDING_INVOCATIONS:
            msg = "Too many pending reverse invocations"
            raise BufferError(msg)
        inbox: _Inbox = asyncio.Queue()
        self._inboxes[request_id] = inbox
        try:
            yield inbox
        finally:
            if self._inboxes.pop(request_id, None) is not None:
                self._discard(inbox)

    def deliver(self, payload: dict[str, Any], size: int) -> None:
        if size <= 0:
            msg = "Frame size must be positive"
            raise ValueError(msg)
        key = payload.get("backwards_request_id")
        inbox = self._inboxes.get(key) if isinstance(key, str) else None
        if inbox is None:
            return
        self.budget.reserve(size)
        inbox.put_nowait(_BufferedReply(payload, size))

    async def receive(
        self, inbox: _Inbox, kind: str
    ) -> AsyncGenerator[dict[str, Any], None]:
        while True:
            try:
                async with asyncio.timeout(self._config.MAX_INVOCATION_TIMEOUT):
                    item = await inbox.get()
            except TimeoutError as exc:
                msg = f"Timed out waiting for a {kind} response"
                raise TimeoutError(msg) from exc
            if item is None:
                msg = "Session ended during reverse invocation"
                raise SessionClosedError(msg)
            self.budget.release(item.wire_bytes)
            yield item.payload
            del item

    def _discard(self, inbox: _Inbox) -> None:
        while not inbox.empty():
            if (reply := inbox.get_nowait()) is not None:
                self.budget.release(reply.wire_bytes)

    def close(self) -> None:
        for inbox in self._inboxes.values():
            self._discard(inbox)
            inbox.put_nowait(None)
        self._inboxes.clear()


class Session:
    def __init__(
        self, request: Frame, send: Send, config: DifyPluginEnv, budget: BufferBudget
    ) -> None:
        self.session_id = request.session_id
        user_id = request.data.get("user_id")
        self.user_id = user_id if isinstance(user_id, str) else None
        self.conversation_id = request.conversation_id
        self.message_id = request.message_id
        self.app_id = request.app_id
        self.endpoint_id = request.endpoint_id
        self.context = request.context or {}
        self._send = send
        self.config = config
        self.frames = FrameBudget(request.session_id, config.MAX_OUTPUT_FRAME_BYTES)
        self._pending = _PendingCalls(config, budget)
        self._http_reads: set[asyncio.Timeout] = set()
        self._closed = False
        self._cleanup: dict[asyncio.Task[Any], asyncio.Timeout] = {}
        self._cleanup_deadline: float | None = None
        self.app = AppInvocations(self)
        self.workflow_node = WorkflowNodeInvocations(self)
        self.storage = Storage(self)
        self.model = ModelInvocations(self)
        self.tool = ToolClient(self)
        self.file = FileUpload(self)

    @property
    def is_closed(self) -> bool:
        return self._closed

    def _deadline(self) -> float | None:
        if self._closed and self._cleanup_deadline is None:
            self._cleanup_deadline = (
                asyncio.get_running_loop().time() + self.config.SHUTDOWN_TIMEOUT
            )
        return self._cleanup_deadline

    def is_cleaning_up(self, task: asyncio.Task[Any]) -> bool:
        return task in self._cleanup

    @asynccontextmanager
    async def protect_cleanup(self) -> AsyncGenerator[None, None]:
        # A child task inherits the session but cannot shield its parent.
        task = asyncio.current_task()
        if task is None or task in self._cleanup:
            yield
            return
        async with asyncio.timeout_at(self._deadline()) as timeout:
            self._cleanup[task] = timeout
            try:
                yield
            finally:
                del self._cleanup[task]

    def require_open(self) -> None:
        if self._closed:
            msg = "Session ended before reverse invocation was sent"
            raise SessionClosedError(msg)

    def deliver(self, reply: dict[str, Any], size: int) -> None:
        self._pending.deliver(reply, size)

    async def _send_call(self, call: ReverseCall) -> None:
        try:
            async with asyncio.timeout(self.config.MAX_INVOCATION_TIMEOUT):
                await self._send(session_message(self.session_id, "invoke", call))
        except TimeoutError as exc:
            msg = f"Timed out sending a {call['type']} request"
            raise TimeoutError(msg) from exc

    async def _http_replies(
        self, call: ReverseCall
    ) -> AsyncGenerator[dict[str, Any], None]:
        stream = transaction(self.config, self.session_id, call, self._pending.budget)
        del call
        async with aclosing(stream):
            while True:
                self.require_open()
                # Only interrupt socket reads. The consumer may be in another task.
                timeout = asyncio.timeout(None)
                self._http_reads.add(timeout)
                try:
                    async with timeout:
                        reply = await anext(stream, None)
                except TimeoutError:
                    if not timeout.expired():
                        raise
                    msg = "Session ended during reverse invocation"
                    raise SessionClosedError(msg) from None
                finally:
                    self._http_reads.remove(timeout)
                self.require_open()
                if reply is None:
                    return
                yield reply
                del reply

    async def invoke(
        self, kind: str, request: Mapping[str, object]
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Start the reverse call on first iteration. The caller owns the stream."""
        self.require_open()
        call = ReverseCall(type=kind, backwards_request_id=uuid4().hex, request=request)
        del request
        with self._pending.register(call["backwards_request_id"]) as inbox:
            if self.config.INSTALL_METHOD == "serverless":
                replies = self._http_replies(call)
            else:
                await self._send_call(call)
                replies = self._pending.receive(inbox, kind)
            del call
            async with aclosing(replies):
                async for reply in replies:
                    event = _ReverseReply.model_validate(reply)
                    del reply
                    if event.event == "error":
                        raise Exception(event.message)
                    if event.event == "end" or event.data is None:
                        return
                    yield event.data
                    del event

    async def first(
        self, kind: str, payload: Mapping[str, object]
    ) -> dict[str, Any] | None:
        async with aclosing(self.invoke(kind, payload)) as replies:
            return await anext(replies, None)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for timeout in self._cleanup.values():
            timeout.reschedule(self._deadline())
        self._pending.close()
        for read in self._http_reads:
            read.reschedule(0)


class _StorageValue(RootModel[bytes]):
    # Serialize to hex in the wire frame without retaining a separate hex string.
    model_config = ConfigDict(ser_json_bytes="hex")


class _StorageCommand(TypedDict):
    opt: Literal["get", "exist", "del", "set"]
    key: str
    value: NotRequired[_StorageValue]


class Storage:
    def __init__(self, session: Session) -> None:
        self._session = session

    async def get(self, key: str) -> bytes:
        response = await self._request({"opt": "get", "key": key})
        return unhexlify(self._data(response, str))

    async def set(self, key: str, val: bytes) -> None:
        if 2 * len(val) > self._session.config.MAX_OUTPUT_FRAME_BYTES:
            self._session.require_open()
            raise frame_limit_error()
        response = await self._request({
            "opt": "set",
            "key": key,
            "value": _StorageValue(val),
        })
        # The daemon may acknowledge a write with only an end event.
        if response is not None:
            self._expect_ok(response)

    async def delete(self, key: str) -> None:
        self._expect_ok(await self._request({"opt": "del", "key": key}))

    async def exist(self, key: str) -> bool:
        response = await self._request({"opt": "exist", "key": key})
        return self._data(response, bool)

    async def _request(self, command: _StorageCommand) -> dict[str, Any] | None:
        return await self._session.first("storage", command)

    @staticmethod
    def _data[T](response: Mapping[str, object] | None, expected: type[T]) -> T:
        if response is None:
            msg = "no data found"
            raise StorageInvocationError(msg)
        value = response.get("data")
        if not isinstance(value, expected):
            msg = f"Invalid storage response, expected {expected.__name__}"
            raise StorageInvocationError(msg)
        return value

    @classmethod
    def _expect_ok(cls, response: Mapping[str, object] | None) -> None:
        value = cls._data(response, str)
        if value != "ok":
            msg = f"unexpected data: {value}"
            raise StorageInvocationError(msg)


_current: ContextVar[Session | None] = ContextVar(
    "dify_plugin_async_session", default=None
)


def get_current_session() -> Session | None:
    return _current.get()


def active_config() -> DifyPluginEnv:
    session = get_current_session()
    return session.config if session is not None else DifyPluginEnv()


@contextmanager
def use_session(session: Session) -> Generator[None, None, None]:
    token = _current.set(session)
    try:
        yield
    finally:
        _current.reset(token)

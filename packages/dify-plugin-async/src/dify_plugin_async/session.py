import asyncio
from binascii import unhexlify
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from .config import DifyPluginEnv
from .file import FileUpload
from .model import ModelInvocations
from .tool_invocations import ToolInvocation

type Send = Callable[[dict], Awaitable[None]]


class Frame(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    event: Literal["request", "backwards_response"]
    session_id: str = Field(min_length=1)
    data: dict[str, Any]
    conversation_id: str | None = None
    message_id: str | None = None
    app_id: str | None = None
    endpoint_id: str | None = None
    context: dict | None = None


class _ReverseReply(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    event: Literal["response", "error", "end"]
    message: str
    data: dict | None


def session_message(session_id: str, kind: str, data: dict) -> dict:
    return {
        "event": "session",
        "session_id": session_id,
        "data": {"type": kind, "data": data},
    }


class BufferBudget:
    """Bytes of reverse replies retained by one transport connection."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.used = 0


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
        self._budget = budget
        self._waiting: dict[str, asyncio.Queue[tuple[dict | None, int]]] = {}
        self._buffered = 0
        self._closed = False
        self.storage = Storage(self)
        self.model = ModelInvocations(self)
        self.tool = ToolInvocation(self)
        self.file = FileUpload(self)

    def deliver(self, reply: dict, size: int) -> None:
        request_id = reply.get("backwards_request_id")
        queue = self._waiting.get(request_id) if isinstance(request_id, str) else None
        if queue is None or self._closed:
            return
        if (
            queue.full()
            or self._buffered + size > self.config.MAX_SESSION_BUFFER_BYTES
            or self._budget.used + size > self._budget.limit
        ):
            msg = "Reverse invocation response buffer is full"
            raise BufferError(msg)
        queue.put_nowait((reply, size))
        self._buffered += size
        self._budget.used += size

    async def invoke(self, kind: str, request: dict) -> AsyncGenerator[dict, None]:
        """Start the reverse call on first iteration. The caller owns the stream."""
        if self._closed:
            msg = "Session has ended"
            raise RuntimeError(msg)
        if len(self._waiting) >= self.config.MAX_PENDING_INVOCATIONS:
            msg = "Too many pending reverse invocations"
            raise BufferError(msg)
        request_id = uuid4().hex
        queue: asyncio.Queue[tuple[dict | None, int]] = asyncio.Queue(maxsize=64)
        self._waiting[request_id] = queue
        try:
            await self._send(
                session_message(
                    self.session_id,
                    "invoke",
                    {
                        "type": kind,
                        "backwards_request_id": request_id,
                        "request": request,
                    },
                )
            )
            while True:
                try:
                    async with asyncio.timeout(self.config.MAX_INVOCATION_TIMEOUT):
                        reply, size = await queue.get()
                except TimeoutError as exc:
                    msg = f"Timed out waiting for a {kind} response"
                    raise TimeoutError(msg) from exc
                self._release(size)
                if reply is None:
                    msg = "Session ended during reverse invocation"
                    raise ConnectionError(msg)
                event = _ReverseReply.model_validate(reply)
                if event.event == "error":
                    raise Exception(event.message)
                if event.event == "end" or event.data is None:
                    return
                yield event.data
        finally:
            self._waiting.pop(request_id, None)
            self._discard(queue)

    async def first(self, kind: str, payload: dict) -> dict | None:
        async with aclosing(self.invoke(kind, payload)) as replies:
            return await anext(replies, None)

    def _release(self, size: int) -> None:
        self._buffered -= size
        self._budget.used -= size

    def _discard(self, queue: asyncio.Queue[tuple[dict | None, int]]) -> None:
        while not queue.empty():
            _, size = queue.get_nowait()
            self._release(size)

    def close(self) -> None:
        self._closed = True
        for queue in self._waiting.values():
            self._discard(queue)
            queue.put_nowait((None, 0))
        self._waiting.clear()


class StorageInvocationError(Exception):
    """The daemon returned an unexpected storage result."""


class Storage:
    def __init__(self, session: Session) -> None:
        self._session = session

    async def get(self, key: str) -> bytes:
        data = await self._session.first("storage", {"opt": "get", "key": key})
        return unhexlify(self._require_response(data)["data"])

    async def set(self, key: str, val: bytes) -> None:
        await self._change({"opt": "set", "key": key, "value": val.hex()})

    async def delete(self, key: str) -> None:
        await self._change({"opt": "del", "key": key})

    async def _change(self, payload: dict) -> None:
        response = await self._session.first("storage", payload)
        if response is None and payload["opt"] == "set":
            return
        value = self._require_response(response)["data"]
        if value != "ok":
            msg = f"unexpected data: {value}"
            raise StorageInvocationError(msg)

    async def exist(self, key: str) -> bool:
        data = await self._session.first("storage", {"opt": "exist", "key": key})
        return self._require_response(data)["data"]

    @staticmethod
    def _require_response(response: dict | None) -> dict:
        if response is None:
            msg = "no data found"
            raise StorageInvocationError(msg)
        return response


_current: ContextVar[Session | None] = ContextVar(
    "dify_plugin_async_session", default=None
)


def get_current_session() -> Session | None:
    return _current.get()


@contextmanager
def use_session(session: Session) -> Generator[None, None, None]:
    token = _current.set(session)
    try:
        yield
    finally:
        _current.reset(token)

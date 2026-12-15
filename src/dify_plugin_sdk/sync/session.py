"""Blocking access to the current request's session and reverse calls."""

from __future__ import annotations

import sys
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Mapping
from contextlib import aclosing, closing
from functools import partial, wraps
from typing import Any, Self

from pydantic import PrivateAttr

from ..app_invocations import AppInvocation, AppInvocations, WorkflowNodeInvocations
from ..file import InputFile as AsyncInputFile
from ..file import InputFileMetadata, UploadedFile
from ..invoke_message import ToolMessage
from ..model import LLMResultChunk
from ..model_invocations import (
    LLMClient,
    LLMInvocation,
    ModelInvocations,
    TTSModelConfig,
)
from ..session import Session as AsyncSession
from ..session import Storage
from ..session import get_current_session as current_async_session
from ..tool_invocations import ToolClient, ToolInvocation
from ._bridge import call_async, submit_async

type _AsyncStream[T] = aclosing[AsyncGenerator[T, None]]
type _Stream[T] = closing[Generator[T, None, None]]


def _sync[**P, T](method: Callable[P, Awaitable[T]]) -> Callable[P, T]:
    @wraps(method)
    def invoke(*args: P.args, **kwargs: P.kwargs) -> T:
        return call_async(method, *args, **kwargs)

    return invoke


def _iterate[T](source: _AsyncStream[T]) -> Generator[T, None, None]:
    replies = call_async(source.__aenter__)
    try:
        while True:
            try:
                item = call_async(replies.__anext__)
            except StopAsyncIteration:
                return
            yield item
            del item
    finally:
        submit_async(partial(source.__aexit__, *sys.exc_info()), cleanup=True)


def _stream[T](source: _AsyncStream[T]) -> _Stream[T]:
    return closing(_iterate(source))


class _App:
    def __init__(self, app: AppInvocations) -> None:
        self._app = app
        self.complete = _sync(app.complete)
        self.fetch_app = _sync(app.fetch_app)

    def stream(self, request: AppInvocation) -> _Stream[dict[str, Any]]:
        return _stream(self._app.stream(request))


class _WorkflowNode:
    def __init__(self, node: WorkflowNodeInvocations) -> None:
        self.parameter_extractor = _sync(node.parameter_extractor)
        self.question_classifier = _sync(node.question_classifier)


class _LLM:
    def __init__(self, llm: LLMClient) -> None:
        self._llm = llm
        self.complete = _sync(llm.complete)

    def stream(self, request: LLMInvocation) -> _Stream[LLMResultChunk]:
        return _stream(self._llm.stream(request))


class _Model:
    def __init__(self, model: ModelInvocations) -> None:
        self._model = model
        self.llm = _LLM(model.llm)
        self.system_summary = _sync(model.system_summary)
        self.text_embedding = _sync(model.text_embedding)
        self.multimodal_embedding = _sync(model.multimodal_embedding)
        self.rerank = _sync(model.rerank)
        self.multimodal_rerank = _sync(model.multimodal_rerank)
        self.speech2text = _sync(model.speech2text)
        self.moderation = _sync(model.moderation)

    def tts(self, model_config: TTSModelConfig, content_text: str) -> _Stream[bytes]:
        return _stream(self._model.tts(model_config, content_text))


class _Tool:
    def __init__(self, tool: ToolClient) -> None:
        self._tool = tool

    def stream(self, request: ToolInvocation) -> _Stream[ToolMessage]:
        return _stream(self._tool.stream(request))


class _Storage:
    def __init__(self, storage: Storage) -> None:
        self.get = _sync(storage.get)
        self.set = _sync(storage.set)
        self.delete = _sync(storage.delete)
        self.exist = _sync(storage.exist)


class File:
    def __init__(self, session: Session) -> None:
        self._file = session._session.file  # ruff: ignore[private-member-access]

    def upload(self, filename: str, content: bytes, mimetype: str) -> UploadedFile:
        return call_async(self._file.upload, filename, content, mimetype)


class Session:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self.session_id = session.session_id
        self.user_id = session.user_id
        self.conversation_id = session.conversation_id
        self.message_id = session.message_id
        self.app_id = session.app_id
        self.endpoint_id = session.endpoint_id
        self.context = session.context
        self.config = session.config
        self.frames = session.frames
        self.app = _App(session.app)
        self.workflow_node = _WorkflowNode(session.workflow_node)
        self.storage = _Storage(session.storage)
        self.model = _Model(session.model)
        self.tool = _Tool(session.tool)
        self.file = File(self)

    @property
    def is_closed(self) -> bool:
        return self._session.is_closed

    def require_open(self) -> None:
        self._session.require_open()

    def first(self, kind: str, payload: Mapping[str, object]) -> dict[str, Any] | None:
        return call_async(self._session.first, kind, payload)

    def invoke(
        self, kind: str, request: Mapping[str, object]
    ) -> Generator[dict[str, Any], None, None]:
        return _iterate(aclosing(self._session.invoke(kind, request)))


def sync_session(session: AsyncSession) -> Session:
    # Keep the view on its request so a global cache cannot retain closed sessions.
    if (view := vars(session).get("_sync_session")) is None:
        view = vars(session).setdefault("_sync_session", Session(session))
    return view


def get_current_session() -> Session | None:
    session = current_async_session()
    return sync_session(session) if session is not None else None


class InputFile(InputFileMetadata):
    _source: AsyncInputFile | None = PrivateAttr(default=None)

    @classmethod
    def from_async(cls, source: AsyncInputFile) -> Self:
        return cls.model_construct(
            _fields_set=source.model_fields_set.copy(),
            _source=source,
            **source.model_dump(),
        )

    def read(self) -> bytes:
        if self._source is None:
            self._source = AsyncInputFile.model_construct(**self.model_dump())
        return call_async(self._source._read, self.url)  # ruff: ignore[private-member-access]


def sync_parameters(params: dict[str, Any]) -> dict[str, Any]:
    def convert(value: object) -> object:
        return (
            InputFile.from_async(value) if isinstance(value, AsyncInputFile) else value
        )

    return {
        key: [convert(item) for item in value]
        if isinstance(value, list)
        else convert(value)
        for key, value in params.items()
    }

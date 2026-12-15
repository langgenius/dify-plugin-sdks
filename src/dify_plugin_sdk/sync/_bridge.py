"""Run sync hooks in workers while keeping async resources in the caller's task."""

import asyncio
import inspect
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import aclosing, asynccontextmanager, nullcontext
from contextvars import copy_context
from dataclasses import dataclass
from functools import partial
from threading import local
from typing import Any

from anyio import CancelScope, Semaphore
from anyio.lowlevel import RunVar

from ..workers import acquire_for_close, checkpoint, loop_semaphore, wait_for_close

# Blocking SDK work (TLS, files, tokenization) has its own budget. It must still
# progress when every plugin worker is waiting for a reverse invocation.
_workers = RunVar[Semaphore]("dify_sync_plugins")
_cleanup = RunVar[Semaphore]("dify_sync_cleanup")


@dataclass(slots=True)
class _Call:
    operation: Callable[[], Awaitable[Any]]
    reply: Future[Any]
    cleanup: bool


@dataclass(slots=True)
class _Item[T]:
    value: T
    resume: Future[bool]

    def release(self, *, more: bool) -> None:
        # A plugin may recycle a borrowed buffer as soon as it resumes.
        del self.value
        self.resume.set_result(more)


class _Worker(local):
    submit: Callable[[_Call | _Item], None] | None = None


_worker = _Worker()


def call_async[**P, T](
    fn: Callable[P, Awaitable[T]], /, *args: P.args, **kwargs: P.kwargs
) -> T:
    """Submit a reverse call to the owning task, including stream enter/next/exit."""
    return submit_async(partial(fn, *args, **kwargs))


def submit_async[T](
    operation: Callable[[], Awaitable[T]], *, cleanup: bool = False
) -> T:
    if _worker.submit is None:
        msg = "Synchronous SDK calls require a plugin worker"
        raise RuntimeError(msg)
    reply: Future[T] = Future()
    _worker.submit(_Call(operation, reply, cleanup))
    return reply.result()


def _produce[T](
    factory: Callable[[], Iterator[T]], submit: Callable[[_Call | _Item[T]], None]
) -> None:
    _worker.submit = submit
    try:
        items = factory()
        try:
            for value in items:
                resume: Future[bool] = Future()
                submit(_Item(value, resume))
                del value
                if not resume.result():
                    break
        finally:
            close = getattr(items, "close", None)
            if callable(close):
                close()
    finally:
        _worker.submit = None


@asynccontextmanager
async def _parked(slots: Semaphore) -> AsyncGenerator[None, None]:
    # A reverse call can start a nested stream or return to this plugin as a
    # new request. Only runnable threads should hold an execution slot.
    slots.release()
    try:
        yield
    finally:
        if cancelled := await acquire_for_close(slots):
            raise cancelled


async def _answer(call: _Call, slots: Semaphore, *, cancelled: bool = False) -> None:
    if cancelled and not call.cleanup:
        call.reply.set_exception(asyncio.CancelledError())
        return
    try:
        async with _parked(slots):
            result = await call.operation()
    except BaseException as exc:
        call.reply.set_exception(exc)
        if not isinstance(exc, Exception):
            raise
    else:
        call.reply.set_result(result)


type _Inbox[T] = asyncio.Queue[_Call | _Item[T] | None]


def _start[T](
    factory: Callable[[], Iterator[T]], inbox: _Inbox[T]
) -> asyncio.Future[None]:
    loop = asyncio.get_running_loop()

    def submit(message: _Call | _Item[T]) -> None:
        loop.call_soon_threadsafe(inbox.put_nowait, message)

    # Track the actual thread completion. asyncio.run() can cancel a wrapper
    # task at shutdown while the worker is still waiting for a reply.
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dify-sync")
    try:
        work = loop.run_in_executor(
            executor, copy_context().run, _produce, factory, submit
        )
    finally:
        executor.shutdown(wait=False)
    work.add_done_callback(lambda _: inbox.put_nowait(None))
    return work


@asynccontextmanager
async def _messages[T](
    factory: Callable[[], Iterator[T]], slots: Semaphore
) -> AsyncGenerator[_Inbox[T], None]:
    await checkpoint()
    inbox: _Inbox[T] = asyncio.Queue()
    async with slots:
        work = _start(factory, inbox)
        cancelled = None
        try:
            yield inbox
        except asyncio.CancelledError as exc:
            cancelled = exc
        finally:
            await _finish(work, inbox, slots, cancelled)


async def _finish[T](
    work: asyncio.Future[None],
    inbox: _Inbox[T],
    slots: Semaphore,
    cancelled: asyncio.CancelledError | None,
) -> None:
    while not work.done():
        try:
            # Leave the shield before exiting a reverse stream's own cancel scope.
            with CancelScope(shield=True):
                pending = await inbox.get()
            if isinstance(pending, _Call):
                await _answer(pending, slots, cancelled=cancelled is not None)
        except asyncio.CancelledError as exc:
            cancelled = cancelled or exc
        else:
            if isinstance(pending, _Item):
                pending.release(more=False)
    await wait_for_close(work, cancelled)


async def close_sync(callback: Callable[[], None]) -> None:
    """Run mandatory cleanup with access to the request's reverse streams."""

    def release() -> Iterator[None]:
        callback()
        return iter(())

    slots = loop_semaphore(_cleanup)
    inbox: _Inbox[None] = asyncio.Queue()
    cancelled = await acquire_for_close(slots)
    try:
        await _finish(_start(release, inbox), inbox, slots, cancelled)
    finally:
        slots.release()


async def stream_sync[T](
    factory: Callable[[], Iterator[T]], *, slots: RunVar[Semaphore] = _workers
) -> AsyncGenerator[T, None]:
    """One thread and one context per stream, with no read ahead."""
    capacity = loop_semaphore(slots)
    async with _messages(factory, capacity) as inbox:
        while (message := await inbox.get()) is not None:
            if isinstance(message, _Call):
                await _answer(message, capacity)
            else:
                resume = False
                try:
                    # HTTP body slots bound open iterators, including paused ones.
                    async with (
                        _parked(capacity) if slots is _workers else nullcontext()
                    ):
                        yield message.value  # ruff: ignore[yield-in-context-manager-in-async-generator]
                    await checkpoint()
                    resume = True
                finally:
                    message.release(more=resume)
            del message


async def run_sync[**P, T](
    fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
) -> T:
    def invoke() -> Iterator[T]:
        result = fn(*args, **kwargs)
        if inspect.isawaitable(result):
            if inspect.iscoroutine(result):
                result.close()
            msg = "A synchronous plugin hook returned an awaitable"
            raise TypeError(msg)
        if inspect.isgenerator(result) or inspect.isasyncgen(result):
            msg = "A single-value plugin hook returned a generator"
            raise TypeError(msg)
        yield result

    async with aclosing(stream_sync(invoke)) as items:
        return await anext(items)

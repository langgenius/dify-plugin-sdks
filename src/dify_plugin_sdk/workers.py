import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress
from contextvars import copy_context
from typing import NoReturn

from anyio import CancelScope, Semaphore
from anyio.lowlevel import RunVar, checkpoint_if_cancelled

_slots = RunVar[Semaphore]("dify_blocking_workers")


@asynccontextmanager
async def closing_stream[T: AsyncGenerator](stream: T) -> AsyncGenerator[T, None]:
    try:
        yield stream
    finally:
        # A TaskGroup spanning a yield can include GeneratorExit in its error group.
        with suppress(GeneratorExit):
            await stream.aclose()


def loop_semaphore(var: RunVar[Semaphore]) -> Semaphore:
    if (slots := var.get(None)) is None:
        slots = Semaphore(8, fast_acquire=True)
        var.set(slots)
    return slots


def _submit[T](slots: Semaphore, operation: Callable[[], T]) -> asyncio.Future[T]:
    try:
        work = asyncio.get_running_loop().run_in_executor(
            None, copy_context().run, operation
        )
    except BaseException:
        slots.release()
        raise

    def finished(result: asyncio.Future[T]) -> None:
        slots.release()
        if not result.cancelled():
            result.exception()

    work.add_done_callback(finished)
    return work


async def wait_shielded(
    finished: asyncio.Future,
    cancelled: asyncio.CancelledError | None = None,
) -> asyncio.CancelledError | None:
    with CancelScope(shield=True):
        while not finished.done():
            try:
                await asyncio.wait({finished})
            except asyncio.CancelledError as exc:
                cancelled = cancelled or exc
    return cancelled


def _reraise_cancelled(
    finished: asyncio.Future, cancelled: asyncio.CancelledError
) -> NoReturn:
    if not finished.cancelled() and (cause := finished.exception()) is not None:
        raise cancelled from cause
    raise cancelled


async def checkpoint() -> None:
    await checkpoint_if_cancelled()
    if (task := asyncio.current_task()) is not None and task.cancelling():
        await asyncio.sleep(0)


async def wait_for_close(
    finished: asyncio.Future, cancelled: asyncio.CancelledError | None = None
) -> None:
    """Finish required cleanup before propagating cancellation to its owner."""
    cancelled = await wait_shielded(finished, cancelled)
    if cancelled is None:
        try:
            await checkpoint_if_cancelled()
        except asyncio.CancelledError as exc:
            cancelled = exc
    if cancelled is not None:
        _reraise_cancelled(finished, cancelled)
    finished.result()


async def acquire_for_close(slots: Semaphore) -> asyncio.CancelledError | None:
    """Defer cancellation until the worker can finish its cleanup."""
    cancelled = None
    with CancelScope(shield=True):
        while True:
            try:
                await slots.acquire()
            except asyncio.CancelledError as exc:
                cancelled = cancelled or exc
            else:
                return cancelled


async def close_in_worker(operation: Callable[[], object]) -> None:
    """Run required blocking cleanup on a worker, even if cancelled while queued."""
    slots = loop_semaphore(_slots)
    cancelled = await acquire_for_close(slots)
    try:
        work = _submit(slots, operation)
    except Exception as exc:
        if cancelled is not None:
            raise cancelled from exc
        raise
    await wait_for_close(work, cancelled)


async def run_blocking[T](
    operation: Callable[[], T],
    *,
    wait_on_cancel: bool = False,
    stop_on_cancel: Callable[[], None] | None = None,
) -> T:
    """Hold capacity until the worker finishes. A stop callback signals it and waits."""
    await checkpoint()
    slots = loop_semaphore(_slots)
    await slots.acquire()
    work = _submit(slots, operation)
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError as exc:
        if stop_on_cancel is not None or wait_on_cancel:
            try:
                if stop_on_cancel is not None:
                    stop_on_cancel()
            finally:
                # The caller owns a resource the worker still uses.
                await wait_shielded(work)
            _reraise_cancelled(work, exc)
        raise

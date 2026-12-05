import asyncio
from collections.abc import Callable
from weakref import ReferenceType, ref

from anyio import CancelScope
from anyio.lowlevel import RunVar

_slots = RunVar[ReferenceType[asyncio.Semaphore]]("dify_blocking_workers")


async def wait_for_close(finished: asyncio.Future) -> None:
    """Finish required cleanup before propagating cancellation to its owner."""
    cancelled = None
    with CancelScope(shield=True):
        while not finished.done():
            try:
                await asyncio.wait({finished})
            except asyncio.CancelledError as exc:
                cancelled = exc
    if cancelled is not None:
        raise cancelled from finished.exception()
    finished.result()


async def close_in_worker(operation: Callable[[], object]) -> None:
    started = False

    def close() -> None:
        nonlocal started
        started = True
        operation()

    cancelled = None
    while not started:
        submitted = asyncio.create_task(run_blocking(close, wait_on_cancel=True))
        try:
            await wait_for_close(submitted)
        except asyncio.CancelledError as exc:
            # Loop shutdown can cancel the submission before a worker becomes free.
            if started or not submitted.cancelled():
                raise
            cancelled = exc
    if cancelled is not None:
        raise cancelled


async def run_blocking[T](
    operation: Callable[[], T],
    *,
    wait_on_cancel: bool = False,
    stop_on_cancel: Callable[[], None] | None = None,
) -> T:
    """Hold capacity until the worker finishes. A stop callback signals it and waits."""
    # A contended asyncio semaphore retains its loop. In-flight work owns it.
    saved = _slots.get(None)
    slots = saved() if saved is not None else None
    if slots is None:
        slots = asyncio.Semaphore(8)
        _slots.set(ref(slots))
    await slots.acquire()
    try:
        work = asyncio.get_running_loop().run_in_executor(None, operation)
    except RuntimeError:
        slots.release()
        raise

    def finished(result: asyncio.Future[T]) -> None:
        slots.release()
        if not result.cancelled():
            result.exception()

    work.add_done_callback(finished)
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        if stop_on_cancel is not None:
            stop_on_cancel()
        if wait_on_cancel or stop_on_cancel is not None:
            # The caller owns a resource the worker still uses.
            with CancelScope(shield=True):
                while not work.done():
                    try:
                        await asyncio.wait({work})
                    except asyncio.CancelledError:
                        continue
        raise

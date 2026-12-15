from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from unittest.mock import Mock

import anyio
import pytest

from dify_plugin_async import workers

pytestmark = pytest.mark.anyio


async def test_cancelled_scope_skips_worker_submission() -> None:
    work = Mock()
    with anyio.CancelScope() as scope:
        scope.cancel()
        await workers.run_blocking(work)
    assert scope.cancelled_caught
    work.assert_not_called()


async def test_pending_task_cancellation_skips_worker_submission() -> None:
    work = Mock()

    async def cancelled_child() -> str:
        task = asyncio.current_task()
        assert task is not None
        task.cancel("native-cancel")
        return await workers.run_blocking(work)

    with pytest.raises(asyncio.CancelledError, match="native-cancel"):
        await asyncio.create_task(cancelled_child())
    work.assert_not_called()


async def test_timeout_during_worker_handoff_returns_the_slot() -> None:
    work = Mock()
    slots = anyio.Semaphore(0, max_value=1)
    with workers._slots.set(slots):
        # Grant the slot before the timeout fires, but resume the waiter afterward.
        asyncio.get_running_loop().call_soon(slots.release)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0):
                await workers.run_blocking(work)
        work.assert_not_called()
        assert slots.value == 1


async def test_failed_submission_releases_the_only_worker_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slots = anyio.Semaphore(1, max_value=1)
    loop = asyncio.get_running_loop()
    with workers._slots.set(slots), monkeypatch.context() as mp:
        mp.setattr(loop, "run_in_executor", Mock(side_effect=RuntimeError("exec-down")))
        with pytest.raises(RuntimeError, match="exec-down"):
            await workers.run_blocking(lambda: 1)
        with pytest.raises(RuntimeError, match="exec-down"):
            await workers.close_in_worker(lambda: None)
    assert slots.value == 1
    assert await workers.run_blocking(lambda: 2) == 2


async def test_cancelled_cleanup_keeps_the_worker_submission_error_as_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slots = anyio.Semaphore(0, max_value=1)
    failure = RuntimeError("executor stopped")
    with workers._slots.set(slots), monkeypatch.context() as mp:
        mp.setattr(
            asyncio.get_running_loop(), "run_in_executor", Mock(side_effect=failure)
        )
        task = asyncio.create_task(workers.close_in_worker(lambda: None))
        await anyio.wait_all_tasks_blocked()
        task.cancel("disconnect")
        slots.release()
        with pytest.raises(asyncio.CancelledError, match="disconnect") as cancelled:
            await task
    assert cancelled.value.__cause__ is failure
    assert slots.value == 1


async def test_cancelled_scope_runs_worker_cleanup_before_propagating() -> None:
    close = Mock()
    with anyio.CancelScope() as scope:
        scope.cancel()
        await workers.close_in_worker(close)
    close.assert_called_once_with()
    assert scope.cancelled_caught


async def test_completed_cleanup_propagates_scope_cancellation() -> None:
    fut = asyncio.get_running_loop().create_future()
    fut.set_result(None)
    with anyio.CancelScope() as scope:
        scope.cancel()
        await workers.wait_for_close(fut)
    assert scope.cancelled_caught is True


def test_reused_thread_isolates_each_callers_context() -> None:
    owner = ContextVar[str]("request_owner", default="unset")

    def read_and_change() -> str:
        current = owner.get()
        owner.set("worker-local")
        return current

    async def run() -> None:
        asyncio.get_running_loop().set_default_executor(
            ThreadPoolExecutor(max_workers=1)
        )
        owner.set("first")
        assert await workers.run_blocking(read_and_change) == "first"
        assert owner.get() == "first"
        owner.set("second")
        assert await workers.run_blocking(owner.get) == "second"

    asyncio.run(run())

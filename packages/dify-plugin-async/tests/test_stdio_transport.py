from __future__ import annotations

import asyncio
import errno
import inspect
import os
import sys
from collections.abc import Callable, Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import IO
from unittest.mock import AsyncMock, Mock

import anyio
import anyio.lowlevel
import pytest

from dify_plugin_async import DifyPluginEnv
from dify_plugin_async import plugin as plugin_module

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("blocked", [False, True])
async def test_cancel_during_close_aborts_only_buffered_output(
    monkeypatch: pytest.MonkeyPatch,
    blocked: bool,
) -> None:
    in_r, in_w = os.pipe()
    out_r, out_w = os.pipe()
    waiting = asyncio.Event()
    abort = Mock()

    async def wait_closed() -> None:
        waiting.set()
        await asyncio.Future()

    async def run() -> None:
        async with plugin_module._stdio(DifyPluginEnv()) as (_, writer):
            monkeypatch.setattr(writer, "wait_closed", wait_closed)
            abort.side_effect = writer.transport.abort
            monkeypatch.setattr(writer.transport, "abort", abort)
            if blocked:
                writer.write(b"x" * (2 * 1024 * 1024))
                assert writer.transport.get_write_buffer_size() > 0

    with (
        os.fdopen(in_r, "rb") as fake_in,
        os.fdopen(in_w, "wb", buffering=0) as source,
        os.fdopen(out_w, "wb") as fake_out,
        os.fdopen(out_r, "rb"),
        monkeypatch.context() as mp,
    ):
        mp.setattr(sys, "stdin", fake_in)
        mp.setattr(sys, "stdout", fake_out)
        task = asyncio.create_task(run())
        await waiting.wait()
        fake_in.close()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert abort.call_count == int(blocked)
        with pytest.raises(BrokenPipeError):
            source.write(b"x")


async def test_close_tolerates_an_io_error() -> None:
    writer = Mock(spec=asyncio.StreamWriter)
    writer.wait_closed.side_effect = OSError(errno.EIO, "io error")
    transport = Mock(spec=asyncio.WriteTransport)
    transport.get_write_buffer_size.return_value = 10
    await plugin_module._close_writer(writer, transport, 1)
    writer.close.assert_called_once_with()
    transport.abort.assert_not_called()


@pytest.mark.parametrize("stalled", [True, False])
async def test_cancelled_scope_allows_flush_until_shutdown_timeout(
    stalled: bool,
) -> None:
    flushed = False

    async def wait_closed() -> None:
        nonlocal flushed
        if stalled:
            await asyncio.Future()
        await anyio.lowlevel.checkpoint()
        flushed = True

    writer = Mock(spec=asyncio.StreamWriter)
    writer.wait_closed.side_effect = wait_closed
    transport = Mock(spec=asyncio.WriteTransport)
    transport.get_write_buffer_size.return_value = 10
    with anyio.CancelScope() as scope:
        scope.cancel()
        await plugin_module._close_writer(writer, transport, 0.05)
    assert flushed is not stalled
    assert transport.abort.called is stalled


async def test_fdopen_failure_closes_duplicate_descriptor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    loop = asyncio.get_running_loop()
    captured: list[int] = []

    def fail(fd: int, *_args: object, **_kwargs: object) -> None:
        captured.append(fd)
        raise OSError(errno.EMFILE, "fdopen boom")

    with (tmp_path / "pipe").open("wb") as handle, monkeypatch.context() as mp:
        mp.setattr(os, "fdopen", fail)
        with pytest.raises(OSError, match="fdopen boom"):
            await plugin_module._connect_pipe(loop, Mock(), handle.fileno(), "wb")
        with pytest.raises(OSError, check=lambda error: error.errno == errno.EBADF):
            os.fstat(captured[0])


async def test_task_rejection_closes_connect_and_its_pipe(tmp_path: Path) -> None:
    loop = Mock(spec=asyncio.AbstractEventLoop)
    loop.create_task.side_effect = RuntimeError("task rejected")
    connect = AsyncMock()
    with (tmp_path / "pipe").open("wb") as handle:
        with pytest.raises(RuntimeError, match="task rejected"):
            await plugin_module._connect_pipe(loop, connect, handle.fileno(), "wb")
        assert not handle.closed
    assert connect.call_args.args[0].closed
    operation = loop.create_task.call_args.args[0]
    assert inspect.getcoroutinestate(operation) == inspect.CORO_CLOSED


async def test_failed_connect_closes_the_pipe(tmp_path: Path) -> None:
    connect = AsyncMock(side_effect=OSError(errno.EPERM, "not a pipe"))
    with (
        (tmp_path / "pipe").open("wb") as handle,
        pytest.raises(OSError, match="not a pipe"),
    ):
        await plugin_module._connect_pipe(
            asyncio.get_running_loop(), connect, handle.fileno(), "wb"
        )
    assert connect.call_args.args[0].closed


async def test_pipe_connect_failure_preserves_concurrent_cancellation(
    tmp_path: Path,
) -> None:
    loop = asyncio.get_running_loop()
    failure = OSError(errno.EPIPE, "pipe closed")

    def fail(_pipe: IO[bytes]) -> None:
        owner.cancel("shutdown")
        raise failure

    connect = AsyncMock(side_effect=fail)
    with (tmp_path / "pipe").open("wb") as handle:
        owner = asyncio.create_task(
            plugin_module._connect_pipe(loop, connect, handle.fileno(), "wb")
        )
        with pytest.raises(asyncio.CancelledError, match="shutdown") as cancelled:
            await owner
        assert cancelled.value.__cause__ is failure
        assert connect.call_args.args[0].closed
        os.fstat(handle.fileno())


async def test_cancelled_scope_skips_pipe_connection(tmp_path: Path) -> None:
    connect = AsyncMock()
    with (tmp_path / "pipe").open("wb") as handle, anyio.CancelScope() as scope:
        scope.cancel()
        await plugin_module._connect_pipe(
            asyncio.get_running_loop(), connect, handle.fileno(), "wb"
        )
    assert scope.cancelled_caught
    connect.assert_not_called()


@pytest.mark.parametrize("use_scope", [True, False])
async def test_cancel_during_connect_allows_immediate_descriptor_reuse(
    use_scope: bool,
) -> None:
    loop = asyncio.get_running_loop()
    read_fd, write_fd = os.pipe()
    duplicate: list[int] = []

    def protocol() -> asyncio.StreamReaderProtocol:
        return asyncio.StreamReaderProtocol(asyncio.StreamReader())

    with os.fdopen(read_fd, "rb"), os.fdopen(write_fd, "wb") as source:
        task: asyncio.Task | None = None

        async def connect(pipe: IO[bytes]) -> tuple[asyncio.WriteTransport, object]:
            duplicate.append(pipe.fileno())
            if use_scope:
                scope.cancel()
            else:
                assert task is not None
                task.cancel("cancel-during-connect")
            return await loop.connect_write_pipe(protocol, pipe)

        if use_scope:
            with anyio.CancelScope() as scope:
                await plugin_module._connect_pipe(loop, connect, source.fileno(), "wb")
            assert scope.cancelled_caught
        else:
            task = asyncio.create_task(
                plugin_module._connect_pipe(loop, connect, source.fileno(), "wb")
            )
            with pytest.raises(asyncio.CancelledError, match="cancel-during-connect"):
                await task

        with pytest.raises(OSError, check=lambda error: error.errno == errno.EBADF):
            os.fstat(duplicate[0])
        if (selector := getattr(loop, "_selector", None)) is not None:
            assert duplicate[0] not in selector.get_map()
        transport = await plugin_module._connect_pipe(
            loop,
            lambda pipe: loop.connect_write_pipe(protocol, pipe),
            source.fileno(),
            "wb",
        )
        transport.close()
        await plugin_module._flush_loop_callbacks(loop)


async def test_stdout_connection_failure_closes_stdin_and_flushes_callbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    in_r, in_w = os.pipe()
    captured_read: list[asyncio.BaseTransport] = []
    real_connect = plugin_module._connect_pipe

    async def fail_stdout(
        lp: asyncio.AbstractEventLoop,
        connect: Callable[
            [IO[bytes]], Coroutine[object, object, tuple[asyncio.BaseTransport, object]]
        ],
        _fd: int,
        mode: str,
    ) -> object:
        if mode == "rb":
            tr = await real_connect(lp, connect, in_r, mode)
            captured_read.append(tr)
            return tr
        raise OSError(errno.EPIPE, "stdout-connect-failed")

    try:
        with monkeypatch.context() as mp:
            mp.setattr(sys, "stdin", SimpleNamespace(fileno=lambda: in_r))
            mp.setattr(sys, "stdout", SimpleNamespace(fileno=lambda: in_w))
            mp.setattr(plugin_module, "_connect_pipe", fail_stdout)
            with pytest.raises(OSError, match="stdout-connect-failed"):
                async with plugin_module._stdio(DifyPluginEnv()):
                    pass
        assert len(captured_read) == 1
        assert captured_read[0].is_closing() is True
        assert captured_read[0].get_protocol() is None
    finally:
        os.close(in_r)
        os.close(in_w)

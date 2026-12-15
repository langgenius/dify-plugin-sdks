from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator
from unittest.mock import Mock

import httpx2
import pytest

from dify_plugin_async import ChannelClosedError, InvokeError
from dify_plugin_async.model import AIModel, stream_model_errors
from dify_plugin_async.model_schema import ModelType

from .vendor import CHAT, USAGE, complete

pytestmark = pytest.mark.anyio


class ProbeModel(AIModel):
    model_type = ModelType.LLM


async def test_late_stop_cannot_release_a_truncated_tool_call(
    model_endpoint: Mock,
) -> None:
    call = {"id": "c", "type": "function", "function": {"name": "f", "arguments": "{}"}}
    records = [
        {"choices": [{"delta": {"content": "partial", "tool_calls": [call]}}]},
        {"choices": [{"finish_reason": "length"}]},
        {"choices": [{"finish_reason": "stop"}], "usage": USAGE},
    ]
    model_endpoint.return_value = httpx2.Response(
        200, text="\n\n".join([*map(json.dumps, records), "[DONE]"])
    )
    first, final = await complete(
        credentials={**CHAT, "function_calling_type": "tool_call"}, stream=True
    )
    assert first.message.content == "partial"
    assert final.finish_reason == "length"
    assert not final.message.tool_calls
    assert final.usage is not None
    assert final.usage.total_tokens == 2


async def test_model_propagates_channel_closure_inside_an_exception_group() -> None:
    m = ProbeModel()
    mixed = ExceptionGroup("mixed", [ChannelClosedError("down"), ValueError("boom")])
    with pytest.RaisesGroup(ChannelClosedError), m.invoke_errors():
        raise mixed

    async def fail_stream() -> AsyncGenerator[int, None]:
        await asyncio.sleep(0)
        raise mixed
        yield 0

    with pytest.RaisesGroup(ChannelClosedError):
        async for _ in stream_model_errors(m, fail_stream):
            pass


class _Stream:
    def __init__(
        self,
        *,
        step_exc: BaseException | None = None,
        iter_close_exc: BaseException | None = None,
        outer_close_exc: BaseException | None = None,
        aiter_exc: BaseException | None = None,
    ) -> None:
        self.step_exc = step_exc
        self.iter_close_exc = iter_close_exc
        self.outer_close_exc = outer_close_exc
        self.aiter_exc = aiter_exc
        self.closed: list[str] = []

    def __aiter__(self) -> AsyncIterator[int]:
        if self.aiter_exc is not None:
            raise self.aiter_exc
        outer = self

        class It:
            def __aiter__(self) -> It:
                return self

            async def __anext__(self) -> int:
                await asyncio.sleep(0)
                if outer.step_exc is not None:
                    raise outer.step_exc
                return 1

            async def aclose(self) -> None:
                await asyncio.sleep(0)
                outer.closed.append("iterator")
                if outer.iter_close_exc is not None:
                    raise outer.iter_close_exc

        return It()

    async def aclose(self) -> None:
        await asyncio.sleep(0)
        self.closed.append("iterable")
        if self.outer_close_exc is not None:
            raise self.outer_close_exc


@pytest.mark.parametrize(
    ("step", "iterator_close", "outer_close", "expected", "reason"),
    [
        (
            asyncio.CancelledError("keep-cancel"),
            ValueError("noise"),
            ChannelClosedError("lower"),
            asyncio.CancelledError,
            "keep-cancel",
        ),
        (
            ChannelClosedError("keep-closed"),
            ValueError("noise"),
            None,
            ChannelClosedError,
            "keep-closed",
        ),
        (
            ChannelClosedError("drop-closed"),
            None,
            asyncio.CancelledError("cleanup-cancel"),
            asyncio.CancelledError,
            "cleanup-cancel",
        ),
        (
            ValueError("provider error"),
            GeneratorExit(),
            None,
            InvokeError,
            "provider error",
        ),
    ],
)
async def test_stream_reports_the_highest_priority_failure(
    step: BaseException,
    iterator_close: BaseException | None,
    outer_close: BaseException | None,
    expected: type[BaseException],
    reason: str,
) -> None:
    source = _Stream(
        step_exc=step, iter_close_exc=iterator_close, outer_close_exc=outer_close
    )
    with pytest.raises(expected, match=reason):
        await anext(stream_model_errors(ProbeModel(), lambda: source))
    assert source.closed == ["iterator", "iterable"]


@pytest.mark.parametrize(
    ("iterator_close", "outer_close", "expected"),
    [
        (ChannelClosedError("close-failed"), None, ChannelClosedError),
        (None, ValueError("close-failed"), InvokeError),
    ],
)
async def test_early_close_reports_cleanup_errors(
    iterator_close: BaseException | None,
    outer_close: BaseException | None,
    expected: type[BaseException],
) -> None:
    source = _Stream(iter_close_exc=iterator_close, outer_close_exc=outer_close)
    stream = stream_model_errors(ProbeModel(), lambda: source)
    assert await anext(stream) == 1
    with pytest.raises(expected, match="close-failed"):
        await stream.aclose()
    assert source.closed == ["iterator", "iterable"]


@pytest.mark.parametrize("fail", [False, True])
async def test_early_close_stops_provider_tasks_and_preserves_failures(
    fail: bool,
) -> None:
    stopped = asyncio.Event()

    async def child() -> None:
        try:
            await asyncio.Future()
        except asyncio.CancelledError as exc:
            stopped.set()
            if fail:
                msg = "channel closed during cleanup"
                raise ChannelClosedError(msg) from exc
            raise

    async def chunks() -> AsyncGenerator[int, None]:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(child())
            await asyncio.sleep(0)
            yield 1  # ruff: ignore[yield-in-context-manager-in-async-generator]

    stream = stream_model_errors(ProbeModel(), chunks)
    assert await anext(stream) == 1
    if fail:
        with pytest.RaisesGroup(ChannelClosedError):
            await stream.aclose()
    else:
        await stream.aclose()
    assert stopped.is_set()


async def test_failed_iterator_creation_still_closes_the_iterable() -> None:
    source = _Stream(aiter_exc=RuntimeError("bad aiter"))
    with pytest.raises(InvokeError, match="bad aiter"):
        await anext(stream_model_errors(ProbeModel(), lambda: source))
    assert source.closed == ["iterable"]


@pytest.mark.parametrize("early_close", [False, True])
async def test_stream_releases_a_borrowed_view_before_provider_cleanup(
    early_close: bool,
) -> None:
    buffer = bytearray(b"audio")

    async def chunks() -> AsyncGenerator[memoryview, None]:
        await asyncio.sleep(0)
        try:
            yield memoryview(buffer)
        finally:
            buffer.clear()

    stream = stream_model_errors(ProbeModel(), chunks)
    assert bytes(await anext(stream)) == b"audio"
    if early_close:
        await stream.aclose()
    else:
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
    assert not buffer

import asyncio
import gc
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing

import anyio
import pytest

from dify_plugin_sdk import (
    DifyPluginEnv,
    LLMInvocation,
    LLMModelConfig,
    OpenAICompatibleLLM,
    Session,
    ToolInvocation,
    ToolProviderType,
    plugin,
    workers,
)
from dify_plugin_sdk.frames import Frame, SessionMessage
from dify_plugin_sdk.session import BufferBudget
from dify_plugin_sdk.usage import response_tokens
from dify_plugin_sdk.workers import close_in_worker, run_blocking, wait_for_close

pytestmark = pytest.mark.anyio


@pytest.mark.usefixtures("offline_tokens")
async def test_estimate_only_missing_counts_and_treat_special_text_as_input() -> None:
    marker = "<|endoftext|>"
    model = OpenAICompatibleLLM()
    assert await model.get_num_tokens(
        "chat", {"mode": "completion"}, [{"role": "user", "content": marker}], None
    ) == len(marker)
    prompt, completion = await response_tokens(
        {"prompt": marker}, {"prompt_tokens": 0}, marker, []
    )
    assert prompt == 0
    assert completion == len(marker)


async def test_reverse_stream_is_lazy_and_releases_unread_replies() -> None:
    sent = asyncio.Queue()
    budget = BufferBudget(60)
    session = Session(
        Frame(event="request", session_id="s", data={}),
        sent.put,
        DifyPluginEnv(MAX_PENDING_INVOCATIONS=1),
        budget,
    )
    request = LLMInvocation(
        config=LLMModelConfig(model="chat", provider="local", mode="chat"),
        prompt_messages=[],
    )
    async with session.model.llm.stream(request):
        pass
    assert sent.empty()
    async with session.model.llm.stream(request) as stream:
        first = asyncio.create_task(anext(stream))
        invocation = (await sent.get())["data"]["data"]
        request_id = invocation["backwards_request_id"]
        data = {"model": "chat", "delta": {"index": 0, "message": {"content": "one"}}}
        reply = {
            "event": "response",
            "backwards_request_id": request_id,
            "data": data,
            "message": "",
        }
        session.deliver(reply, 30)
        session.deliver(reply, 30)
        with pytest.raises(BufferError):
            session.deliver(reply, 1)
        assert (await first).delta.message.content == "one"
        assert budget.used == 30
    assert budget.used == 0
    session.deliver(reply, 10)
    assert budget.used == 0
    # Released capacity is available for a later call in the same session.
    waiting = asyncio.create_task(session.storage.get("later"))
    new = (await sent.get())["data"]["data"]
    assert new["backwards_request_id"] != request_id
    session.close()
    with pytest.raises(ConnectionError, match="Session ended"):
        await waiting


@pytest.mark.parametrize("kind", ["tool", "llm"])
async def test_waiting_for_next_reply_releases_the_consumed_frame(kind: str) -> None:
    class Payload(dict):  # ruff: ignore[subclass-builtin]  # A weak reference to the wire dictionary.
        pass

    budget = BufferBudget(1024)
    references: list[weakref.ReferenceType] = []
    request_id = ""

    async def send(message: SessionMessage) -> None:
        nonlocal request_id
        await asyncio.sleep(0)
        rid = message["data"]["data"]["backwards_request_id"]
        assert isinstance(rid, str)
        request_id = rid
        value = Payload(text="body")
        if kind == "tool":
            data = {
                "type": "variable",
                "message": {"variable_name": "x", "variable_value": value},
            }
        else:
            data = {
                "model": "chat",
                "delta": {"index": 0, "message": {"opaque_body": value}},
            }
        frame = Payload(
            event="response", backwards_request_id=request_id, message="", data=data
        )
        references.extend([weakref.ref(frame), weakref.ref(value)])
        session.deliver(frame, 512)

    session = Session(
        Frame(event="request", session_id="s", data={}), send, DifyPluginEnv(), budget
    )
    if kind == "tool":
        call = session.tool.stream(
            ToolInvocation(
                provider_type=ToolProviderType.BUILT_IN,
                provider="store",
                tool_name="read",
                parameters={},
            )
        )
    else:
        call = session.model.llm.stream(
            LLMInvocation(
                config=LLMModelConfig(provider="local", model="chat", mode="chat"),
                prompt_messages=[],
            )
        )

    async with call as stream, asyncio.TaskGroup() as tasks:
        first = await anext(stream)
        references.append(weakref.ref(first))
        del first
        waiting = tasks.create_task(anext(stream, None))
        await asyncio.sleep(0)
        assert not waiting.done()
        assert budget.used == 0
        assert all(ref() is None for ref in references)
        session.deliver(
            {
                "event": "end",
                "backwards_request_id": request_id,
                "message": "",
                "data": None,
            },
            40,
        )
    assert waiting.result() is None


async def test_reverse_stream_burst_follows_byte_budget_beyond_64_frames() -> None:
    sent = asyncio.Queue()
    budget = BufferBudget(32 * 1024)
    session = Session(
        Frame(event="request", session_id="s", data={}),
        sent.put,
        DifyPluginEnv(MAX_SESSION_BUFFER_BYTES=16 * 1024),
        budget,
    )
    request = LLMInvocation(
        config=LLMModelConfig(model="chat", provider="local", mode="chat"),
        prompt_messages=[],
    )
    async with session.model.llm.stream(request) as stream:
        first = asyncio.create_task(anext(stream))
        request_id = (await sent.get())["data"]["data"]["backwards_request_id"]
        for index in range(128):
            session.deliver(
                {
                    "event": "response",
                    "backwards_request_id": request_id,
                    "message": "",
                    "data": {
                        "model": "chat",
                        "delta": {
                            "index": index,
                            "message": {"content": str(index)},
                        },
                    },
                },
                120,
            )
        assert budget.used == 128 * 120
        with pytest.raises(BufferError):
            session.deliver(
                {
                    "event": "response",
                    "backwards_request_id": request_id,
                    "message": "",
                    "data": {"model": "chat", "delta": {"index": 128, "message": {}}},
                },
                2000,
            )
        session.deliver(
            {
                "event": "end",
                "backwards_request_id": request_id,
                "message": "",
                "data": None,
            },
            40,
        )
        received = [(await first).delta.message.content]
        received.extend([chunk.delta.message.content async for chunk in stream])
    assert received == [str(index) for index in range(128)]
    assert budget.used == 0


async def test_reader_resumes_after_overlong_record_and_split_utf8() -> None:
    reader = asyncio.StreamReader(limit=8)
    async with aclosing(plugin._lines(reader)) as records:
        reader.feed_data(b"x" * 10)
        assert await anext(records) is None
        reader.feed_data(b"x" * 15 + b"\n" + "啊".encode()[:1])
        reader.feed_data("啊".encode()[1:] + b"\n")
        assert await anext(records) == "啊\n".encode()
        reader.feed_eof()
        assert await anext(records, None) is None


async def test_cancelled_workers_keep_their_slots_until_they_exit() -> None:
    loop = asyncio.get_running_loop()
    # Leave a thread free so only the SDK's eight slots can block the ninth job.
    loop.set_default_executor(ThreadPoolExecutor(max_workers=9))
    started = asyncio.Queue()
    release = threading.Event()

    def block() -> None:
        loop.call_soon_threadsafe(started.put_nowait, True)
        release.wait(timeout=5)

    workers = [asyncio.create_task(run_blocking(block)) for _ in range(8)]
    try:
        for _ in workers:
            await started.get()
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        ninth = asyncio.create_task(run_blocking(block))
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await started.get()
    finally:
        release.set()
    await ninth
    assert await started.get()


def test_saturated_worker_pool_releases_its_closed_event_loop() -> None:
    async def burst() -> weakref.ReferenceType[asyncio.AbstractEventLoop]:
        loop = asyncio.get_running_loop()
        release = threading.Event()
        async with asyncio.TaskGroup() as tasks:
            for _ in range(9):
                tasks.create_task(run_blocking(release.wait))
            loop.call_soon(release.set)
        return weakref.ref(loop)

    closed = asyncio.run(burst())
    gc.collect()
    assert closed() is None


async def test_wait_for_close_keeps_caller_cancellation_when_target_is_cancelled() -> (
    None
):
    gate = asyncio.Event()

    async def child() -> None:
        await gate.wait()

    target = asyncio.create_task(child())

    async def owner() -> None:
        await wait_for_close(target)

    caller = asyncio.create_task(owner())
    await asyncio.sleep(0)
    caller.cancel("caller reason")
    target.cancel("child reason")
    with pytest.raises(asyncio.CancelledError, match="caller reason") as failure:
        await caller
    assert failure.value.__cause__ is None


async def test_run_blocking_wait_on_cancel_chains_worker_failure() -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    error = OSError("cleanup failed")

    def work() -> None:
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=5)
        raise error

    task = asyncio.create_task(run_blocking(work, wait_on_cancel=True))
    try:
        await started.wait()
        task.cancel("stopped")
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError, match="stopped") as failure:
        await task
    assert failure.value.__cause__ is error


async def test_queued_close_in_worker_preserves_first_cancel_and_failure() -> None:
    loop = asyncio.get_running_loop()
    busy = asyncio.Event()
    free_worker = threading.Event()
    error = OSError("close failed")

    def occupy() -> None:
        loop.call_soon_threadsafe(busy.set)
        assert free_worker.wait(timeout=5)

    def failing_close() -> None:
        raise error

    with workers._slots.set(anyio.Semaphore(1)):
        occupier = asyncio.create_task(run_blocking(occupy))
        closer = None
        try:
            await busy.wait()
            closer = asyncio.create_task(close_in_worker(failing_close))
            await asyncio.sleep(0)
            closer.cancel("first cancel")
            await asyncio.sleep(0)
            closer.cancel("second cancel")
            await asyncio.sleep(0)
            assert not closer.done()
        finally:
            free_worker.set()
            if closer is not None:
                with pytest.raises(
                    asyncio.CancelledError, match="first cancel"
                ) as failure:
                    await closer
                assert failure.value.__cause__ is error
            await occupier


async def test_wait_for_close_preserves_exception_context_when_cleanup_succeeds() -> (
    None
):
    finished = asyncio.get_running_loop().create_future()
    original = RuntimeError("operation failed")

    async def cleanup_during_error() -> None:
        try:
            raise original
        finally:
            await wait_for_close(finished)

    task = asyncio.create_task(cleanup_during_error())
    await asyncio.sleep(0)
    task.cancel("cancelled during close")
    await asyncio.sleep(0)
    finished.set_result(None)
    with pytest.raises(
        asyncio.CancelledError, match="cancelled during close"
    ) as failure:
        await task
    assert failure.value.__cause__ is None
    assert failure.value.__context__ is original
    assert not failure.value.__suppress_context__


async def test_reverse_invoke_times_out_when_send_stalls_and_releases_slot() -> None:
    stalled = asyncio.Event()

    async def blocked_send(message: SessionMessage) -> None:
        del message
        await stalled.wait()

    session = Session(
        Frame(event="request", session_id="s", data={}),
        blocked_send,
        DifyPluginEnv(MAX_INVOCATION_TIMEOUT=0.02, MAX_PENDING_INVOCATIONS=1),
        BufferBudget(1024),
    )
    with pytest.raises(TimeoutError, match="Timed out sending a storage"):
        await session.storage.set("k", b"v")
    assert not session._pending

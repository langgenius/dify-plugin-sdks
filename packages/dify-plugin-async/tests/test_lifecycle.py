import asyncio
import gc
import threading
import weakref
from contextlib import aclosing

import pytest
import tiktoken

from dify_plugin_async import DifyPluginEnv, OpenAICompatibleLLM, Session, plugin
from dify_plugin_async.session import BufferBudget, Frame
from dify_plugin_async.usage import response_tokens
from dify_plugin_async.workers import run_blocking

pytestmark = pytest.mark.anyio


async def test_estimate_only_missing_counts_and_treat_special_text_as_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = "<|endoftext|>"
    encoding = tiktoken.Encoding(
        "offline-bytes",
        pat_str="(?s:.+)",
        mergeable_ranks={bytes([n]): n for n in range(256)},
        special_tokens={marker: 256},
    )
    monkeypatch.setattr(tiktoken, "get_encoding", lambda _: encoding)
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
    config = {"model": "chat", "provider": "local", "mode": "chat"}
    unused = await session.model.llm.invoke(config, [])
    await unused.aclose()
    assert sent.empty()
    stream = await session.model.llm.invoke(config, [])
    async with aclosing(stream):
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

import asyncio
import sys
from collections.abc import AsyncGenerator, Iterator
from contextlib import aclosing, closing
from threading import Barrier, Event, current_thread, main_thread

import anyio
import pytest

from dify_plugin_sdk import AppInvocation, TTSRequest, sync
from dify_plugin_sdk.frames import SessionMessage
from dify_plugin_sdk.sync._bridge import call_async, run_sync, stream_sync  # ruff: ignore[import-private-name]
from dify_plugin_sdk.sync.session import _iterate  # ruff: ignore[import-private-name]

from .sessions import daemon

pytestmark = pytest.mark.anyio


def _nested_schema_lookups() -> None:
    ready = Barrier(8)

    class Chat(sync.LargeLanguageModel):
        def validate_credentials(self, model: str, credentials: dict) -> None:
            ready.wait()
            schema = self.get_model_schema(model, credentials)
            assert schema is not None
            assert schema.model == model

        def get_customizable_model_schema(self, model: str, credentials: dict) -> dict:
            assert current_thread() is not main_thread()
            assert model == credentials["name"]
            return {"model": model, "model_type": "llm", "model_properties": {}}

    async def main() -> None:
        chat = Chat._as_async()()
        async with asyncio.TaskGroup() as tasks:
            for i in range(ready.parties):
                tasks.create_task(chat.validate_credentials(str(i), {"name": str(i)}))

    asyncio.run(main())


def _nested_tts_streams() -> None:
    ready = Barrier(8)

    class Speech(sync.TTSModel):
        def validate_credentials(self, model: str, credentials: dict) -> None:
            audio = self.invoke(
                model=model,
                credentials=credentials,
                content_text=model,
                voice="v",
                tenant_id="t",
            )
            assert list(audio) == [model.encode()]

        def _invoke(self, request: TTSRequest) -> Iterator[bytes]:
            ready.wait()
            yield request.content_text.encode()

    async def main() -> None:
        speech = Speech._as_async()()
        async with asyncio.TaskGroup() as tasks:
            for i in range(ready.parties):
                tasks.create_task(speech.validate_credentials(str(i), {}))

    asyncio.run(main())


def _shutdown_during_app_read() -> None:
    closed = Event()

    with daemon(end=False) as (native, _):
        app = sync.Session(native).app

        def read() -> None:
            try:
                with app.stream(AppInvocation(app_id="a", inputs={})) as replies:
                    next(replies)
            finally:
                closed.set()

        async def main() -> asyncio.Task[None]:
            reading = asyncio.get_running_loop().create_future()
            sender = native._send

            async def send(message: SessionMessage) -> None:
                await sender(message)
                reading.set_result(asyncio.current_task())

            native._send = send
            task = asyncio.create_task(run_sync(read))
            assert await reading is task
            return task

        assert asyncio.run(main()).cancelled()
        assert closed.is_set()


@pytest.mark.parametrize(
    "scenario",
    [
        _nested_schema_lookups.__name__,
        _nested_tts_streams.__name__,
        _shutdown_during_app_read.__name__,
    ],
)
async def test_workers_exit_without_deadlock(scenario: str) -> None:
    # A blocked worker can outlive the event loop and prevent interpreter exit.
    program = f"import {__name__} as scenarios\nscenarios.{scenario}()"
    with anyio.fail_after(10):
        await anyio.run_process([sys.executable, "-B", "-c", program], stderr=None)


async def test_cancelling_a_queued_hook_skips_it() -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Semaphore(0)
    release = Event()
    called = Event()

    def block() -> None:
        loop.call_soon_threadsafe(started.release)
        release.wait()

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        try:
            for _ in range(8):
                tasks.create_task(run_sync(block))
                await started.acquire()
            queued = tasks.create_task(run_sync(called.set))
            await anyio.wait_all_tasks_blocked()
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued
        finally:
            release.set()
    assert not called.is_set()


async def test_pending_cancellation_closes_instead_of_resuming_iterator() -> None:
    events = []

    def chunks() -> Iterator[int]:
        try:
            yield 1
            events.append("resumed")
            yield 2
        finally:
            events.append("closed")

    async def consume() -> None:
        async with aclosing(stream_sync(chunks)) as stream:
            assert await anext(stream) == 1
            task = asyncio.current_task()
            assert task is not None
            task.cancel()
            await anext(stream)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.create_task(consume())
    assert events == ["closed"]


async def test_tts_releases_the_borrowed_view_before_closing() -> None:
    buffer = bytearray(b"audio")

    class Speech(sync.TTSModel):
        def _invoke(self, request: TTSRequest) -> Iterator[memoryview]:
            del request
            try:
                yield memoryview(buffer)
            finally:
                buffer.clear()

    response = Speech._as_async()().invoke(
        model="m", credentials={}, content_text="hi", voice="v", tenant_id="t"
    )
    async with aclosing(response):
        assert bytes(await anext(response)) == b"audio"
    assert not buffer


async def test_cancelled_worker_cannot_start_another_reverse_call() -> None:
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()
    proceed = Event()
    with daemon(end=False) as (native, sent):
        app = sync.Session(native).app

        def read() -> None:
            loop.call_soon_threadsafe(ready.set)
            proceed.wait()
            with app.stream(AppInvocation(app_id="a", inputs={})) as replies:
                next(replies)

        task = asyncio.create_task(run_sync(read))
        await ready.wait()
        task.cancel()
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not sent


async def test_wrapped_async_validation_cannot_succeed_silently() -> None:
    async def reject() -> None:  # ruff: ignore[unused-async]
        raise ValueError

    def validate() -> object:
        return reject()

    with pytest.raises(TypeError, match="awaitable"):
        await run_sync(validate)


async def test_cancellation_exits_an_open_reverse_stream_in_its_original_scope() -> (
    None
):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    proceed = Event()
    closed = []

    async def chunks() -> AsyncGenerator[str, None]:
        await anyio.lowlevel.checkpoint()
        try:
            with anyio.CancelScope():
                yield "first"  # ruff: ignore[yield-in-context-manager-in-async-generator]
        except GeneratorExit:
            closed.append("done")

    def read() -> None:
        with closing(_iterate(aclosing(chunks()))) as stream:
            assert next(stream) == "first"
            loop.call_soon_threadsafe(started.set)
            proceed.wait()

    task = asyncio.create_task(run_sync(read))
    await started.wait()
    task.cancel()
    proceed.set()
    with pytest.raises(asyncio.CancelledError) as cancelled:
        await task
    assert cancelled.value.__cause__ is None
    assert closed == ["done"]


async def test_reverse_invocation_can_reenter_on_a_different_request() -> None:
    ready = Barrier(8)

    async def invoke() -> int:
        # A reverse invocation routed to this plugin is a separate request.
        return await asyncio.create_task(run_sync(int, "123"))

    def hook() -> int:
        ready.wait()
        return call_async(invoke)

    async with asyncio.timeout(2):
        assert await asyncio.gather(*(run_sync(hook) for _ in range(8))) == [123] * 8


async def test_generator_validation_cannot_succeed_silently() -> None:
    def validate() -> Iterator[None]:
        yield

    with pytest.raises(TypeError, match="generator"):
        await run_sync(validate)

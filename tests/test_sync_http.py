import asyncio
from collections.abc import AsyncGenerator, Callable, Iterator, Mapping
from contextlib import ExitStack, aclosing
from contextvars import ContextVar
from threading import Event, get_ident

import pytest
from werkzeug import Request, Response
from werkzeug.routing import Rule

from dify_plugin_sdk import (
    AppInvocation,
    EventDispatch,
    Subscription,
    call_on_close_in_worker,
    get_current_session,
    sync,
)
from dify_plugin_sdk import trigger as trigger_module
from dify_plugin_sdk.endpoint import Endpoints
from dify_plugin_sdk.session import use_session

from .sessions import action_session, daemon

pytestmark = pytest.mark.anyio


def _dispatch(
    trigger: bool, hook: Callable[[Request], Response]
) -> AsyncGenerator[dict, None]:
    class Endpoint(sync.Endpoint):
        def _invoke(self, r: Request, values: Mapping, settings: Mapping) -> Response:
            del values, settings
            return hook(r)

    class Trigger(sync.Trigger):
        def _dispatch_event(
            self, subscription: Subscription, request: Request
        ) -> EventDispatch:
            del subscription
            return EventDispatch(response=hook(request))

    session = get_current_session() or action_session("http")
    raw = b"GET / HTTP/1.1\r\nHost: local\r\n\r\n".hex()
    if trigger:
        triggers = trigger_module.Triggers()
        triggers.providers["p"] = trigger_module._Provider(
            Trigger._as_async(), None, {}, False
        )
        return triggers.dispatch(
            session,
            {
                "action": "dispatch_trigger_event",
                "provider": "p",
                "user_id": "u",
                "subscription": {"endpoint": "/"},
                "credentials": None,
                "credential_type": None,
                "raw_http_request": raw,
            },
        )
    endpoints = Endpoints()
    endpoints.routes.add(Rule("/", endpoint=Endpoint.as_async()))
    return endpoints.dispatch(
        session,
        {
            "action": "invoke_endpoint",
            "settings": {},
            "raw_http_request": raw,
        },
    )


@pytest.mark.parametrize("trigger", [False, True], ids=["endpoint", "trigger"])
@pytest.mark.parametrize("fail_close", [False, True])
async def test_cancelled_hook_closes_late_response_before_request(
    trigger: bool, fail_close: bool
) -> None:
    loop = asyncio.get_running_loop()
    loop_thread = get_ident()
    started = asyncio.Event()
    release = Event()
    closed = []
    error = OSError("close failed")
    marker = ContextVar("request", default="outside")

    class Body:
        def __iter__(self) -> Iterator[bytes]:
            pytest.fail("cancelled response was read")

        def close(self) -> None:
            assert get_ident() != loop_thread
            closed.append(("body", marker.get()))
            if fail_close:
                raise error

    def hook(request: Request) -> Response:
        token = marker.set("hook")
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        response = Response(Body())

        def close() -> None:
            assert get_ident() != loop_thread
            assert not request.input_stream.closed
            closed.append(("response", marker.get()))
            marker.reset(token)

        call_on_close_in_worker(
            response, lambda: closed.append(("worker", marker.get()))
        )
        response.call_on_close(close)
        return response

    async def invoke() -> None:
        async for _ in _dispatch(trigger, hook):
            pytest.fail("cancelled response was sent")

    task = asyncio.create_task(invoke())
    try:
        await started.wait()
        task.cancel("stopped")
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError, match="stopped") as cancelled:
        await task
    assert cancelled.value.__cause__ is (error if fail_close else None)
    assert closed == [("body", "hook"), ("worker", "hook"), ("response", "hook")]


@pytest.mark.parametrize("trigger", [False, True], ids=["endpoint", "trigger"])
async def test_response_keeps_hook_context_through_iteration_and_close(
    trigger: bool,
) -> None:
    marker = ContextVar("request", default="outside")
    events = []
    loop_thread = get_ident()

    def hook(request: Request) -> Response:
        token = marker.set(request.path)

        def body() -> Iterator[bytes]:
            events.append(marker.get())
            reading = marker.set("reading")
            try:
                yield b"part"
                assert trigger, "endpoint read beyond the first requested chunk"
            finally:
                marker.reset(reading)
                marker.set("finished")

        def release() -> None:
            events.append(marker.get())
            marker.set("worker")

        def close() -> None:
            assert get_ident() != loop_thread
            events.append(marker.get())
            marker.reset(token)
            events.append(marker.get())

        response = Response(body())
        call_on_close_in_worker(response, release)
        response.call_on_close(close)
        return response

    async with aclosing(_dispatch(trigger, hook)) as frames:
        if trigger:
            assert bytes.fromhex((await anext(frames))["response"]).endswith(
                b"\r\n\r\npart"
            )
        else:
            assert (await anext(frames))["status"] == 200
            assert events == []
            assert bytes.fromhex((await anext(frames))["result"]) == b"part"
            assert events == ["/"]
        assert marker.get() == "outside"
    assert events == ["/", "finished", "finished", "outside"]


@pytest.mark.parametrize("trigger", [False, True], ids=["endpoint", "trigger"])
async def test_response_cleanup_can_release_and_reuse_a_reverse_call(
    trigger: bool,
) -> None:
    def hook(_request: Request) -> Response:
        session = sync.get_current_session()
        assert session is not None
        stack = ExitStack()
        replies = stack.enter_context(
            session.app.stream(AppInvocation(app_id="a", inputs={}))
        )
        assert next(replies) == {"data": "01"}

        def read(key: str) -> None:
            assert session.storage.get(key) == b"\x01"

        class Body:
            def __iter__(self) -> Iterator[bytes]:
                yield b"part"
                if not trigger:
                    yield b"x" * session.config.MAX_OUTPUT_FRAME_BYTES
                    pytest.fail("endpoint read past the requested chunk")

            def close(self) -> None:
                stack.close()
                read("body")

        response = Response(Body())
        call_on_close_in_worker(response, lambda: read("worker"))
        response.call_on_close(lambda: read("response"))
        return response

    with daemon({"data": "01"}, "unread") as (session, calls), use_session(session):
        async with aclosing(_dispatch(trigger, hook)) as frames:
            if trigger:
                (frame,) = [frame async for frame in frames]
                assert bytes.fromhex(frame["response"]).endswith(b"\r\n\r\npart")
            else:
                assert (await anext(frames))["status"] == 200
                assert bytes.fromhex((await anext(frames))["result"]) == b"part"
        assert [request["key"] for _, request in calls[1:]] == [
            "body",
            "worker",
            "response",
        ]


async def test_buffered_endpoint_iterates_custom_sequence_in_hook_context() -> None:
    marker = ContextVar("request", default=b"outside")
    loop_thread = get_ident()

    class Body(tuple[bytes, ...]):
        __slots__ = ()

        def __iter__(self) -> Iterator[bytes]:
            assert get_ident() != loop_thread
            yield marker.get()

    def hook(request: Request) -> Response:
        marker.set(request.path.encode())
        return Response(Body())

    (frame,) = [frame async for frame in _dispatch(False, hook)]
    assert bytes.fromhex(frame["result"]) == b"/"

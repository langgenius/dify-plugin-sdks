"""Request state for actions and scripted reverse calls."""

import asyncio
import json
from collections.abc import Generator
from contextlib import contextmanager
from typing import Never

from dify_plugin_async import DifyPluginEnv, Session
from dify_plugin_async.frames import Frame, SessionMessage, encode_checked, encode_frame
from dify_plugin_async.session import BufferBudget

from .wire import reply


def _unexpected_send(message: SessionMessage) -> Never:
    msg = f"Unexpected session output: {message['data']['type']}"
    raise AssertionError(msg)


def action_session(session_id: str, frame_limit: int | None = None) -> Session:
    config = (
        DifyPluginEnv()
        if frame_limit is None
        else DifyPluginEnv(MAX_OUTPUT_FRAME_BYTES=frame_limit)
    )
    frame = Frame(event="request", session_id=session_id, data={})
    return Session(
        frame, _unexpected_send, config, BufferBudget(config.MAX_BUFFER_BYTES)
    )


@contextmanager
def daemon(
    *responses: dict | str, end: bool = True
) -> Generator[tuple[Session, list[tuple[str, dict]]], None, None]:
    calls: list[tuple[str, dict]] = []
    config = DifyPluginEnv(MAX_PENDING_INVOCATIONS=1, MAX_OUTPUT_FRAME_BYTES=8192)
    budget = BufferBudget(config.MAX_BUFFER_BYTES)

    async def send(message: SessionMessage) -> None:
        call = json.loads(encode_checked(message, config.MAX_OUTPUT_FRAME_BYTES))[
            "data"
        ]["data"]
        calls.append((call["type"], call["request"]))
        await asyncio.sleep(0)
        request_id = call["backwards_request_id"]
        for response in (*responses, None) if end else responses:
            data = response if isinstance(response, dict) else None
            frame = reply("s", request_id, data)
            if isinstance(response, str):
                frame["data"].update(event="error", message=response)
            session.deliver(frame["data"], len(encode_frame(frame)))

    session = Session(
        Frame(event="request", session_id="s", app_id="source", data={}),
        send,
        config,
        budget,
    )
    try:
        yield session, calls
        assert not session._pending
        assert budget.used == 0
    finally:
        session.close()

from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from .config import DifyPluginEnv
from .frames import Frame, ReverseCall, encode_checked, session_message
from .http import request_client, request_headers

if TYPE_CHECKING:
    from .session import BufferBudget


async def transaction(
    config: DifyPluginEnv, session_id: str, call: ReverseCall, budget: "BufferBudget"
) -> AsyncGenerator[dict[str, Any], None]:
    base = urlsplit(config.DIFY_PLUGIN_DAEMON_URL)
    path = base.path.rstrip("/") + "/backwards-invocation/transaction"
    # The daemon reads the POST through a 6 MiB LimitReader.
    body = encode_checked(
        session_message(session_id, "invoke", call),
        min(config.MAX_OUTPUT_FRAME_BYTES, 6 * 1024 * 1024),
    )
    request_id = call["backwards_request_id"]
    del call
    async with (
        request_client(requests_defaults=False) as client,
        client.stream(
            "POST",
            base._replace(path=path).geturl(),
            headers=request_headers({"Dify-Plugin-Session-ID": session_id}),
            content=body,
            timeout=config.MAX_INVOCATION_TIMEOUT,
        ) as response,
        aclosing(response.aiter_bytes()) as chunks,
    ):
        if not response.is_success:
            msg = f"Reverse invocation returned HTTP {response.status_code}"
            raise ConnectionError(msg)

        frames = _frames(chunks, config.MAX_INPUT_FRAME_BYTES, budget)
        async with aclosing(frames):
            async for frame in frames:
                if (
                    frame.event != "backwards_response"
                    or frame.session_id != session_id
                    or frame.data.get("backwards_request_id") != request_id
                ):
                    msg = "Mismatched reverse invocation response"
                    raise ValueError(msg)
                yield frame.data  # ruff: ignore[yield-in-context-manager-in-async-generator]
                if frame.data.get("event") == "end":
                    return
                del frame

    msg = "Reverse invocation closed without an end event"
    raise ConnectionError(msg)


async def _frames(
    chunks: AsyncGenerator[bytes, None], limit: int, budget: "BufferBudget"
) -> AsyncGenerator[Frame, None]:
    line = bytearray()
    reserved = 0
    try:
        async for chunk in chunks:
            # Include any unread tail when the caller pauses between replies.
            budget.reserve(len(chunk))
            reserved += len(chunk)
            offset = 0
            while offset < len(chunk):
                end = chunk.find(b"\n", offset)
                part = memoryview(chunk)[offset : end if end >= 0 else len(chunk)]
                if len(line) + len(part) > limit:
                    msg = "Reverse response exceeds the configured frame limit"
                    raise ValueError(msg)
                line.extend(part)
                if end < 0:
                    break
                offset = end + 1
                size = len(line) + 1
                budget.release(size)
                reserved -= size
                if line and not line.isspace():
                    frame = Frame.model_validate_json(line)
                    line.clear()
                    yield frame
                    del frame
                else:
                    line.clear()
    finally:
        budget.release(reserved)

"""Shared provider responses and local HTTP server for model and file tests."""

import asyncio
import ssl
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from http import HTTPStatus

import httpx2

from dify_plugin_async import Delta, OpenAICompatibleLLM, PromptMessage, ToolChoice
from dify_plugin_async.messages import ImagePromptMessageContent, UserPromptMessage

CHAT = {"mode": "chat", "endpoint_url": "https://model.test/v1"}
USAGE = {"prompt_tokens": 1, "completion_tokens": 1}
IMAGE = ImagePromptMessageContent(
    format="png", mime_type="image/png", url="https://cdn.test/i.png"
)


class Fragments(httpx2.AsyncByteStream):
    def __init__(self, content: bytes) -> None:
        self.content = content

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for offset in range(len(self.content)):
            yield self.content[offset : offset + 1]


async def complete(
    *,
    credentials: dict = CHAT,
    messages: Sequence[dict | PromptMessage] = (UserPromptMessage(content="hi"),),
    parameters: dict | None = None,
    tools: list[dict] | None = None,
    tool_choice: ToolChoice | None = None,
    model: OpenAICompatibleLLM | None = None,
    stream: bool = False,
) -> list[Delta]:
    return [
        chunk.delta
        async for chunk in (model or OpenAICompatibleLLM()).invoke(
            model="m",
            credentials=credentials,
            prompt_messages=messages,
            model_parameters=parameters or {},
            tools=tools,
            tool_choice=tool_choice,
            stop=None,
            stream=stream,
            user_id="u",
        )
    ]


type Handler = Callable[
    [str, dict[str, str], bytes, asyncio.StreamWriter], Awaitable[None]
]


@asynccontextmanager
async def vendor(
    handler: Handler, tls: ssl.SSLContext | None = None
) -> AsyncGenerator[str, None]:
    async def respond(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            first, *fields = head.decode("latin-1").strip().split("\r\n")
            headers = {
                field.partition(":")[0].lower(): field.partition(":")[2].strip()
                for field in fields
            }
            body = await reader.readexactly(int(headers.get("content-length", 0)))
            await handler(first.split()[1], headers, body, writer)
        finally:
            writer.close()
            await writer.wait_closed()

    async with asyncio.TaskGroup() as tasks:
        server = await asyncio.start_server(
            lambda r, w: tasks.create_task(respond(r, w)), "127.0.0.1", 0, ssl=tls
        )
        async with server:
            scheme = "https" if tls else "http"
            yield f"{scheme}://127.0.0.1:{server.sockets[0].getsockname()[1]}"


async def respond(
    writer: asyncio.StreamWriter, payload: bytes, content_type: str, status: int = 200
) -> None:
    writer.write(
        (
            f"HTTP/1.1 {status} {HTTPStatus(status).phrase}\r\n"
            f"Connection: close\r\nContent-Type: {content_type}\r\n\r\n"
        ).encode()
        + payload
    )
    await writer.drain()


def model_call(session: str, endpoint: str, *, stream: bool) -> dict:
    return {
        "session_id": session,
        "event": "request",
        "data": {
            "type": "model",
            "action": "invoke_llm",
            "provider": "local",
            "model": "chat",
            "model_type": "llm",
            "user_id": "user",
            "stream": stream,
            "model_parameters": {},
            "tools": None,
            "stop": None,
            "credentials": {
                "endpoint_url": endpoint,
                "mode": "chat",
                "function_calling_type": "tool_call",
                "api_key": "fixture",
            },
            "prompt_messages": [{"role": "user", "content": "Hello"}],
        },
    }

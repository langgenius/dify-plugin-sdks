import asyncio
import json
import ssl
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager
from email import policy
from email.parser import BytesParser
from http import HTTPStatus
from inspect import isawaitable
from pathlib import Path
from types import SimpleNamespace

import certifi
import httpx2
import pytest
import tiktoken

from dify_plugin_async import (
    AssistantMessage,
    DocumentPromptMessageContent,
    InputFile,
    LLMResult,
    LLMResultChunk,
    OpenAICompatibleLLM,
    PromptMessage,
    PromptMessageTool,
)
from dify_plugin_async.errors import InvokeError, InvokeRateLimitError
from dify_plugin_async.http import request_client

from .wire import call, receive, reply, results, send

pytestmark = pytest.mark.anyio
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


async def test_real_model_http_stream_and_nonstream(
    model_process: asyncio.subprocess.Process,
) -> None:
    release = asyncio.Event()
    tool_call = {
        "id": "lookup",
        "type": "function",
        "function": {"name": "read", "arguments": "{}"},
    }

    async def handler(
        path: str, headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        request = json.loads(body)
        assert headers["authorization"] == "Bearer fixture"
        assert request["messages"] == [{"role": "user", "content": "Hello"}]
        if not request["stream"]:
            reply = {
                "model": "chat",
                "system_fingerprint": "fp_buffered",
                "choices": [{"message": {"content": None, "tool_calls": [tool_call]}}],
                "usage": {
                    "prompt_tokens": 2,
                    "completion_tokens": 1,
                    "total_tokens": 3,
                },
            }
            await respond(writer, json.dumps(reply).encode(), "application/json")
            return
        assert path.endswith("/chat/completions")
        await respond(
            writer,
            b': ping\r\n\r\ndata: {"system_fingerprint":"fp_stream",'
            b'"choices":[{"delta":{"content":"first"}}]}\r\n\r\n',
            "text/event-stream",
        )
        if path.startswith("/truncated/"):
            return
        async with asyncio.timeout(5):
            await release.wait()
        writer.write(
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            b'data: {"usage":{"prompt_tokens":2,"completion_tokens":1}}\n\n'
            b"data: [DONE]\n\n"
        )

    async with vendor(handler) as url:
        await send(model_process, model_call("live", url, stream=True))
        first = await receive(model_process)
        try:
            assert first["data"]["data"]["delta"]["message"]["content"] == "first"
            await send(model_process, model_call("buffered", url, stream=False))
            completed = (await results(model_process, "buffered"))["buffered"]
            assert completed[0]["data"]["system_fingerprint"] == "fp_buffered"
            assert completed[0]["data"]["delta"]["message"]["tool_calls"] == [tool_call]
            assert completed[0]["data"]["delta"]["usage"]["total_tokens"] == 3
        finally:
            release.set()
        final = (await results(model_process, "live"))["live"][0]["data"]
        assert final["delta"]["finish_reason"] == "stop"
        assert final["system_fingerprint"] == "fp_stream"
        await send(model_process, model_call("cut", url + "/truncated", stream=True))
        assert [m["type"] for m in (await results(model_process, "cut"))["cut"]] == [
            "stream",
            "error",
            "end",
        ]


async def test_signed_file_round_trip_through_tool(
    process: asyncio.subprocess.Process,
) -> None:
    payload = b"\x00data\xff"
    uploaded = []

    async def handler(
        path: str, headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        if path == "/get?sig=a%2Fb":
            await respond(writer, payload, "application/octet-stream")
            return
        assert path == "/put?sig=c%2Fd"
        mime = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {headers['content-type']}\r\n\r\n".encode() + body
        )
        (part,) = mime.iter_parts()
        uploaded.append((
            part.get_filename(),
            part.get_content_type(),
            part.get_payload(decode=True),
        ))
        await respond(
            writer,
            json.dumps({
                "id": "123",
                "name": "notes.txt",
                "size": len(payload),
                "mime_type": "text/plain",
                "extension": "txt",
            }).encode(),
            "application/json",
            201,
        )

    async with vendor(handler) as url:
        await send(
            process,
            call(
                "file",
                file={
                    "dify_model_identity": "__dify__file__",
                    "type": "document",
                    "url": url + "/get?sig=a%2Fb",
                },
            ),
        )
        invoke = (await receive(process))["data"]["data"]
        assert invoke["type"] == "upload_file"
        assert invoke["request"] == {"filename": "notes.txt", "mimetype": "text/plain"}
        await send(
            process,
            reply(
                "file", invoke["backwards_request_id"], {"url": url + "/put?sig=c%2Fd"}
            ),
        )
        events = (await results(process, "file"))["file"]
        assert events[0]["data"]["message"]["json_object"] == {
            "tool_file_id": "123",
            "transfer_method": "tool_file",
            "type": "document",
        }
    assert uploaded == [("notes.txt", "text/plain", payload)]


async def test_download_retries_and_shares_only_completed_content() -> None:
    calls = []

    async def handler(
        path: str, _headers: dict, _body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        calls.append(path)
        await respond(
            writer, b"", "application/octet-stream", 503 if len(calls) == 1 else 200
        )

    async with vendor(handler) as url:
        file = InputFile(type="document", url=url + "/empty")
        with pytest.raises(httpx2.HTTPStatusError):
            await file.read()
        assert await asyncio.gather(file.read(), file.read()) == [b"", b""]
    assert calls == ["/empty", "/empty"]


async def test_redirect_authentication_and_ca_settings_follow_the_call_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    netrc = tmp_path / "netrc"
    netrc.write_text('machine 127.0.0.1 login plugin password ""\n')
    monkeypatch.setenv("NETRC", str(netrc))
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", certifi.where())
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))
    seen = []

    async def target(
        _path: str, headers: dict, _body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        seen.append(headers.get("authorization"))
        await respond(writer, b"ok", "text/plain")

    async with vendor(target) as url:
        destination = url.replace("127.0.0.1", "localhost")

        async def redirect(
            _path: str, headers: dict, _body: bytes, writer: asyncio.StreamWriter
        ) -> None:
            seen.append(headers.get("authorization"))
            response = (
                f"HTTP/1.1 302 Found\r\nLocation: {destination}\r\n"
                "Content-Length: 0\r\n\r\n"
            )
            writer.write(response.encode())
            await writer.drain()

        async with vendor(redirect) as origin, request_client() as client:
            assert (
                await client.get(origin, headers={"Authorization": "Bearer token"})
            ).text == "ok"
        with pytest.raises(FileNotFoundError):
            async with request_client(requests_defaults=False):
                pytest.fail("The file request must use SSL_CERT_FILE")
        monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
        async with request_client(requests_defaults=False) as files:
            assert (await files.get(url)).text == "ok"
    assert seen == ["Basic cGx1Z2luOg==", None, None]


async def test_reasoning_tool_fragments_and_cumulative_billing(
    model_process: asyncio.subprocess.Process,
) -> None:
    function = {
        "id": "stable",
        "index": 0,
        "function": {"name": "run", "arguments": "{"},
    }
    deltas = [
        {"reasoning_content": "why"},
        {},
        {"reasoning": " now"},
        {"tool_calls": [function]},
        {
            "tool_calls": [
                {"id": "other", "function": {"name": "list", "arguments": "[]"}}
            ]
        },
        {"tool_calls": [{**function, "function": {"arguments": "}"}}]},
    ]
    events: list[dict] = [{"choices": [{"delta": delta}]} for delta in deltas]
    events.extend([
        {"choices": [{"finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 7}},
        {"usage": {"prompt_tokens": None, "completion_tokens": 5}},
    ])

    async def handler(
        _path: str, _headers: dict, _body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        content = "\ufeff" + "".join(
            "data: " + json.dumps(event) + "\r\n\r\n" for event in events
        )
        await respond(writer, content.encode(), "text/event-stream")

    async with vendor(handler) as url:
        frame = model_call("thinking", url, stream=True)
        frame["data"]["model"] = "custom-chat"
        frame["data"]["credentials"].update(
            function_calling_type="tool_call",
            input_price="1.5",
            output_price="2.5",
            unit="0.001",
            currency="CNY",
        )
        await send(model_process, frame)
        frames = (await results(model_process, "thinking"))["thinking"]
    deltas = [frame["data"]["delta"] for frame in frames[:-1]]
    assert [delta["index"] for delta in deltas] == [1, 4, 6, 10]
    assert (
        "".join(d["message"]["content"] for d in deltas) == "<think>\nwhy now\n</think>"
    )
    assert deltas[-1]["message"]["tool_calls"] == [
        {
            "id": "stable",
            "type": "function",
            "function": {"name": "run", "arguments": "{}"},
        },
        {
            "id": "other",
            "type": "function",
            "function": {"name": "list", "arguments": "[]"},
        },
    ]
    assert deltas[-1]["usage"]["total_tokens"] == 12
    assert deltas[-1]["usage"]["total_price"] == "0.0230000"
    assert deltas[-1]["usage"]["currency"] == "CNY"


async def test_validate_credentials_and_read_predefined_model(
    model_process: asyncio.subprocess.Process,
) -> None:
    async def handler(
        path: str, _headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        assert json.loads(body)["messages"] == [{"role": "user", "content": "ping"}]
        assert path == "/v1/chat/completions"
        await respond(writer, b'{"object":"chat.completion"}', "application/json")

    async with vendor(handler) as url:
        frame = model_call("probe", url + "/v1", stream=False)
        for action in ("validate_model_credentials", "validate_provider_credentials"):
            frame["data"]["action"] = action
            await send(model_process, frame)
            assert (await results(model_process, "probe"))["probe"][0]["data"][
                "result"
            ] is True
        frame["data"]["action"] = "get_ai_model_schemas"
        await send(model_process, frame)
        schema = (await results(model_process, "probe"))["probe"][0]["data"][
            "model_schema"
        ]
        assert schema["model"] == "chat"
        assert schema["model_properties"]["mode"] == "chat"


async def test_closing_stdin_cancels_the_model_and_closes_vendor_connection(
    model_process: asyncio.subprocess.Process,
) -> None:
    closed = asyncio.Event()

    async def handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            length = next(
                line.split(b":")[1]
                for line in headers.lower().splitlines()
                if line.startswith(b"content-length:")
            )
            await reader.readexactly(int(length))
            await respond(
                writer,
                b'data: {"choices":[{"delta":{"content":"first"}}]}\n\n',
                "text/event-stream",
            )
            async with asyncio.timeout(5):
                assert await reader.read() == b""
            closed.set()
        finally:
            writer.close()
            await writer.wait_closed()

    async with asyncio.TaskGroup() as tasks:
        server = await asyncio.start_server(
            lambda r, w: tasks.create_task(handler(r, w)), "127.0.0.1", 0
        )
        async with server:
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            await send(model_process, model_call("aborted", url, stream=True))
            assert (await receive(model_process))["data"]["data"]["delta"]["message"][
                "content"
            ] == "first"
            assert model_process.stdin
            model_process.stdin.close()
            async with asyncio.timeout(5):
                await closed.wait()
                assert await model_process.wait() == 0


async def test_vendor_prompt_override_drives_http_and_token_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompts = []

    class History(OpenAICompatibleLLM):
        def _convert_prompt_message_to_dict(
            self, message: PromptMessage, credentials: dict | None = None
        ) -> dict:
            encoded = super()._convert_prompt_message_to_dict(message, credentials)
            if isinstance(message, AssistantMessage):
                encoded["reasoning_content"] = message.opaque_body
            if isinstance(message.content, list):
                encoded["content"].extend(
                    {"type": "file", "filename": part.filename, "data": part.data}
                    for part in message.content
                    if isinstance(part, DocumentPromptMessageContent)
                )
            return encoded

    async def upstream(
        _path: str, _headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        prompts.append(json.loads(body)["messages"])
        await respond(
            writer,
            b'{"choices":[{"message":{"content":"ok"}}],"usage":{"prompt_tokens":0,"completion_tokens":0}}',
            "application/json",
        )

    monkeypatch.setattr(
        tiktoken, "get_encoding", lambda _: SimpleNamespace(encode_ordinary=str.encode)
    )
    model = History()
    messages = [
        {"role": "assistant", "content": "thought", "opaque_body": "earlier"},
        {
            "role": "user",
            "content": [
                {"type": "text", "data": "read"},
                {
                    "type": "document",
                    "format": "txt",
                    "mime_type": "text/plain",
                    "base64_data": "WA==",
                    "filename": "example.txt",
                },
            ],
        },
    ]
    async with vendor(upstream) as url:
        credentials = {"mode": "chat", "endpoint_url": url}
        tokens = await model.get_num_tokens("m", credentials, messages)
        assert tokens == 3 + 2 * 3 + len("assistantthoughtearlieruserread")
        async with aclosing(
            model.invoke(
                model="m",
                credentials=credentials,
                prompt_messages=messages,
                model_parameters={},
                tools=None,
                stop=None,
                stream=False,
                user_id="u",
            )
        ) as stream:
            assert [c.delta.message.content async for c in stream] == ["ok"]
    assert prompts == [
        [
            {"role": "assistant", "content": "thought", "reasoning_content": "earlier"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "read"},
                    {
                        "type": "file",
                        "filename": "example.txt",
                        "data": "data:text/plain;base64,WA==",
                    },
                ],
            },
        ]
    ]


async def test_subclass_can_edit_the_buffered_result_and_map_provider_errors() -> None:
    class ReasoningModel(OpenAICompatibleLLM):
        @property
        def _invoke_error_mapping(
            self,
        ) -> dict[type[InvokeError], tuple[type[Exception], ...]]:
            return {InvokeRateLimitError: (ValueError,)}

        async def _invoke(
            self,
            model: str,
            credentials: dict,
            prompt_messages: list[PromptMessage],
            model_parameters: dict,
            tools: list[PromptMessageTool] | None = None,
            stop: list[str] | None = None,
            stream: bool = True,
            user: str | None = None,
        ) -> LLMResult | AsyncGenerator[LLMResultChunk, None]:
            reply = super()._invoke(
                model,
                credentials,
                prompt_messages,
                model_parameters,
                tools,
                stop,
                stream,
                user,
            )
            if isawaitable(reply):
                result = await reply
                assert isinstance(result, LLMResult)
                result.message.content = result.message.get_text_content().removeprefix(
                    "<think>secret</think>"
                )
                return result
            return reply

    async def upstream(
        path: str, _headers: dict, _body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        data = (
            b'{"choices":[{"message":{"content":"<think>secret</think>answer"}}],'
            b'"usage":{"prompt_tokens":1,"completion_tokens":2}}'
        )
        await respond(
            writer, data if "/bad/" not in path else b"invalid", "application/json"
        )

    model = ReasoningModel()
    async with vendor(upstream) as url:
        for path in ("/ok/", "/bad/"):
            async with aclosing(
                model.invoke(
                    model="m",
                    credentials={"endpoint_url": url + path, "mode": "chat"},
                    prompt_messages=[{"role": "user", "content": "hi"}],
                    model_parameters={},
                    tools=None,
                    stop=None,
                    stream=False,
                    user_id="u",
                )
            ) as stream:
                if path == "/ok/":
                    chunks = [chunk async for chunk in stream]
                    assert len(chunks) == 1
                    assert chunks[0].delta.message.content == "answer"
                    assert chunks[0].delta.usage is not None
                    assert chunks[0].delta.usage.total_tokens == 3
                else:
                    with pytest.raises(InvokeRateLimitError, match="Rate Limit Error"):
                        await anext(stream)


@pytest.mark.parametrize(
    ("setting", "wire_separator"),
    [
        (r"\0", b"\0"),
        (r"\x1e", b"\x1e"),
        (r"\u2028", "\u2028".encode()),
        ("é", "Ã©".encode()),
    ],
)
async def test_provider_stream_delimiter_uses_the_published_escape_format(
    setting: str, wire_separator: bytes
) -> None:
    async def upstream(
        _path: str, _headers: dict, _body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        events = [
            b'data: {"choices":[{"delta":{"content":"first"}}]}',
            (
                b'data: {"choices":[{"delta":{"content":"second"},'
                b'"finish_reason":"stop"}],'
                b'"usage":{"prompt_tokens":1,"completion_tokens":1}}'
            ),
            b"data: [DONE]",
        ]
        await respond(writer, wire_separator.join(events), "text/event-stream")

    async with (
        vendor(upstream) as url,
        aclosing(
            OpenAICompatibleLLM().invoke(
                model="m",
                credentials={
                    "endpoint_url": url,
                    "mode": "chat",
                    "stream_mode_delimiter": setting,
                },
                prompt_messages=[{"role": "user", "content": "hi"}],
                model_parameters={},
                tools=None,
                stop=None,
                stream=True,
                user_id="u",
            )
        ) as stream,
    ):
        assert [chunk.delta.message.content async for chunk in stream] == [
            "first",
            "second",
            "",
        ]


async def test_llm_credential_probe_and_generation_send_their_own_http_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limits = []
    original_send = httpx2.AsyncHTTPTransport.handle_async_request

    async def send_request(
        transport: httpx2.AsyncHTTPTransport, request: httpx2.Request
    ) -> httpx2.Response:
        limits.append(request.extensions["timeout"])
        return await original_send(transport, request)

    async def upstream(
        _path: str, _headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        request = json.loads(body)
        if request["messages"][0]["content"] == "ping":
            await respond(writer, b'{"object":"chat.completion"}', "application/json")
        else:
            await respond(
                writer,
                b'{"choices":[{"message":{"content":"ok"}}],"usage":{"prompt_tokens":1,"completion_tokens":1}}',
                "application/json",
            )

    monkeypatch.setenv("MAX_REQUEST_TIMEOUT", "2.5")
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send_request)
    async with vendor(upstream) as url:
        model = OpenAICompatibleLLM()
        credentials = {"endpoint_url": url, "mode": "chat"}
        await model.validate_credentials("m", credentials)
        async with aclosing(
            model.invoke(
                model="m",
                credentials=credentials,
                prompt_messages=[{"role": "user", "content": "hi"}],
                model_parameters={},
                tools=None,
                stop=None,
                stream=False,
                user_id="u",
            )
        ) as stream:
            assert [chunk.delta.message.content async for chunk in stream] == ["ok"]
    assert [(values["connect"], values["read"]) for values in limits] == [
        (10, 300),
        (10, 2.5),
    ]

"""Model endpoints can set a cookie during a redirect."""

import asyncio

import pytest

from dify_plugin_async import OpenAICompatibleLLM

from ..test_http_calls import respond, vendor


@pytest.mark.anyio
@pytest.mark.usefixtures("_isolated_http_env")
@pytest.mark.parametrize(
    "location",
    ["/dir/begin", "/dir/begin?q=" + "x" * 1100],
    ids=["short", "long-query"],
)
async def test_model_redirect_keeps_cookie(location: str) -> None:
    received = []

    async def provider(
        path: str, headers: dict, _body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        if path == "/chat/completions":
            redirect = f"Location: {location}"
        elif path == location:
            redirect = "Location: finish\r\nSet-Cookie: route=blue"
        else:
            cookie = headers.get("cookie")
            received.append(cookie)
            await respond(
                writer,
                b'{"object":"chat.completion"}',
                "application/json",
                status=200 if cookie == "route=blue" else 401,
            )
            return
        writer.writelines((
            b"HTTP/1.1 307 Temporary Redirect\r\n",
            redirect.encode(),
            b"\r\nContent-Length: 0\r\n\r\n",
        ))
        await writer.drain()

    async with vendor(provider) as url:
        credentials = {"endpoint_url": url, "mode": "chat", "api_key": "fixture"}
        await OpenAICompatibleLLM().validate_credentials("fixture", credentials)
    assert received == ["route=blue"]

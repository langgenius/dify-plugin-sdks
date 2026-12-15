from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import Mock

import httpx2
import pytest

from dify_plugin_async import http
from dify_plugin_async.http import request_client, request_headers

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("name", ["Bad Name", ""])
def test_invalid_request_header_names(name: str) -> None:
    with pytest.raises(ValueError, match="Invalid HTTP header name"):
        request_headers({name: "v"})


def test_request_headers_require_text() -> None:
    with pytest.raises(TypeError, match="HTTP header value must be text"):
        request_headers({"X-Num": 123})


@pytest.mark.parametrize(
    "value", [" leading", "bad\r\nInjected: 1", "bad\x7f", "café\u2603"]
)
def test_invalid_request_header_values(value: str) -> None:
    with pytest.raises(ValueError, match="Invalid HTTP header value"):
        request_headers({"X-Test": value})


def test_request_headers_trim_trailing_whitespace() -> None:
    ok = request_headers({"X-Ok": "val\t "})
    assert ok["x-ok"] == "val"


@pytest.mark.parametrize(
    ("rule", "use_proxy"),
    [("*", False), (" * ", False), ("*,localhost", False), ("0.0.0.0/0", True)],
)
async def test_no_proxy_distinguishes_wildcards_from_a_zero_prefix(
    monkeypatch: pytest.MonkeyPatch, rule: str, use_proxy: bool
) -> None:
    routes = []

    def transport(
        *, proxy: httpx2.Proxy | None, **_options: object
    ) -> httpx2.MockTransport:
        routes.append(proxy is not None)
        return httpx2.MockTransport(lambda _req: httpx2.Response(200))

    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", transport)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setenv("NO_PROXY", rule)
    async with request_client() as client:
        await client.get("http://198.51.100.1/x")
    assert routes == [use_proxy]


async def test_redirect_closes_unread_body_before_replaying_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closes = 0

    class RedirectBody(httpx2.AsyncByteStream):
        def __aiter__(self) -> AsyncIterator[bytes]:
            pytest.fail("An intermediate redirect body can be arbitrarily large")

        async def aclose(self) -> None:
            nonlocal closes
            await asyncio.sleep(0)
            closes += 1

    def receive(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/start":
            return httpx2.Response(
                308,
                headers={
                    "Location": "/finish",
                    "Set-Cookie": "route=blue",
                    "Content-Encoding": "gzip",
                },
                stream=RedirectBody(),
            )
        assert closes == 1
        assert request.headers["Cookie"] == "route=blue"
        assert request.method == "POST"
        return httpx2.Response(200, content=request.content)

    monkeypatch.setattr(
        httpx2, "AsyncHTTPTransport", lambda **_: httpx2.MockTransport(receive)
    )
    async with request_client() as client:
        result = await client.post("https://service.test/start", content=b"payload")
    assert result.content == b"payload"
    assert closes == 1


def test_custom_ca_bundle_bypasses_the_default_tls_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = http._tls_context(requests_defaults=True)
    assert http._tls_context(requests_defaults=True) is ctx
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(tmp_path))
    assert http._tls_context(requests_defaults=True) is not ctx


async def test_warm_tls_context_skips_worker_until_trust_settings_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    loop = asyncio.get_running_loop()
    submit = Mock(wraps=loop.run_in_executor)
    monkeypatch.setattr(http, "_default_tls", [None])
    monkeypatch.setattr(loop, "run_in_executor", submit)
    for _ in range(2):
        async with request_client(requests_defaults=False):
            pass
    assert submit.call_count == 1
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    async with request_client(requests_defaults=False):
        pass
    assert submit.call_count == 2

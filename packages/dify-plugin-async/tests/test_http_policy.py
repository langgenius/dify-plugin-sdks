import asyncio
import base64
import os
import ssl
from pathlib import Path
from unittest.mock import Mock

import httpx2
import pytest
import trustme

from dify_plugin_async import InputFile, OpenAICompatibleLLM
from dify_plugin_async.http import request_client

from .tls import https_proxy, server
from .vendor import respond, vendor
from .wire import call, receive, reply, results, send

pytestmark = pytest.mark.anyio


async def test_no_proxy_apex_cidr_and_redirects_follow_request_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routed = []

    async def origin(
        path: str, _headers: dict, _body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        routed.append(("direct", path))
        await respond(writer, b"direct", "text/plain")

    async with vendor(origin) as direct_url:
        apex = direct_url.replace("127.0.0.1", "localhost")

        async def gateway(
            path: str, _headers: dict, _body: bytes, writer: asyncio.StreamWriter
        ) -> None:
            routed.append(("proxy", path))
            if path.endswith("/start"):
                writer.write(
                    (
                        f"HTTP/1.1 302 Found\r\nLocation: {apex}/end\r\n"
                        "Content-Length: 0\r\n\r\n"
                    ).encode()
                )
                await writer.drain()
            else:
                await respond(writer, b"proxy", "text/plain")

        async with vendor(gateway) as proxy:
            monkeypatch.setenv("HTTP_PROXY", proxy)
            monkeypatch.setenv("NO_PROXY", ".localhost,127.0.0.0/8")
            async with request_client() as model:
                assert (await model.get("http://vendor.invalid/start")).text == "direct"
                assert (await model.get(direct_url + "/cidr")).text == "direct"
            # An HTTPX file URL with NO_PROXY=.localhost excludes subdomains only.
            assert (
                await InputFile(type="document", url=apex + "/input").read() == b"proxy"
            )
            assert (
                await InputFile(type="document", url=direct_url + "/file-cidr").read()
                == b"direct"
            )
            monkeypatch.setenv("NO_PROXY", "*")
            async with request_client() as model:
                assert (await model.get(direct_url + "/all")).text == "direct"
            monkeypatch.setenv("no_proxy", "")
            monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
            async with request_client() as model:
                assert (await model.get(apex + "/host")).text == "direct"
                assert (await model.get(direct_url + "/ip")).text == "direct"
    assert routed == [
        ("proxy", "http://vendor.invalid/start"),
        ("direct", "/end"),
        ("direct", "/cidr"),
        ("proxy", apex + "/input"),
        ("direct", "/file-cidr"),
        ("direct", "/all"),
        ("direct", "/host"),
        ("direct", "/ip"),
    ]


async def test_model_sends_one_auth_header_and_respects_explicit_netrc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = []

    async def capture(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            lines = (await reader.readuntil(b"\r\n\r\n")).splitlines()
            observed.append([
                line.partition(b":")[2].strip()
                for line in lines
                if line.lower().startswith(b"authorization:")
            ])
            length = next(
                line.partition(b":")[2]
                for line in lines
                if line.lower().startswith(b"content-length:")
            )
            await reader.readexactly(int(length))
            await respond(writer, b'{"object":"chat.completion"}', "application/json")
        finally:
            writer.close()
            await writer.wait_closed()

    netrc = tmp_path / ".netrc"
    netrc.write_text('machine 127.0.0.1 login hé password ""\n', encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("NETRC")
    async with server(capture) as port:
        provider = OpenAICompatibleLLM()
        credentials = {
            "endpoint_url": f"http://127.0.0.1:{port}",
            "mode": "chat",
            "extra_headers": {"authorization": "earlier"},
            "api_key": "chosen",
        }
        await provider.validate_credentials("fixture", credentials)
        monkeypatch.setenv("NETRC", "")
        await provider.validate_credentials("fixture", credentials)
        credentials["extra_headers"] = {
            "Authorization": "ignored",
            "authorization": "last",
        }
        await provider.validate_credentials("fixture", credentials)
        credentials["extra_headers"] = {
            "authorization": "ignored",
            "Authorization": "last",
        }
        await provider.validate_credentials("fixture", credentials)
        credentials.pop("api_key")
        await provider.validate_credentials("fixture", credentials)
        netrc.rename(tmp_path / "credentials")
        monkeypatch.setenv("NETRC", "~/credentials")
        await provider.validate_credentials("fixture", credentials)
        monkeypatch.delenv("NETRC")
        # The OS leaves the tilde untouched for a user without a home directory.
        monkeypatch.setattr(os.path, "expanduser", lambda path: path)
        await provider.validate_credentials("fixture", credentials)
    basic = b"Basic " + base64.b64encode("hé:".encode("latin-1"))
    bearer = [b"Bearer chosen"]
    assert observed == [[basic], bearer, bearer, bearer, [b"last"], [basic], [b"last"]]


async def test_no_proxy_ports_on_original_url_and_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = []

    def transport(
        *, proxy: httpx2.Proxy | None, **_options: object
    ) -> httpx2.MockTransport:
        def receive(request: httpx2.Request) -> httpx2.Response:
            routes.append((request.url.path, proxy is None))
            redirects = {
                "/start": "http://service.test:80/explicit",
                "/explicit": "/relative",
                "/relative": "http://service.test/implicit",
            }
            if target := redirects.get(request.url.path):
                return httpx2.Response(302, headers={"Location": target})
            return httpx2.Response(200)

        return httpx2.MockTransport(receive)

    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", transport)
    monkeypatch.setenv("HTTP_PROXY", "http://gateway.test")
    monkeypatch.setenv(
        "NO_PROXY", ".service.test:80,127.0.0.1:9876,::1:9876,OTHER.TEST:80"
    )
    for url in (
        "http://service.test:80/start",
        "http://127.0.0.1:9876/ipv4",
        "http://[::1]:9876/ipv6",
        "http://other.test:80/case",
    ):
        async with request_client(target_url=url) as model:
            assert (await model.get(url)).status_code == 200
    assert routes == [
        ("/start", True),
        ("/explicit", True),
        ("/relative", True),
        ("/implicit", False),
        ("/ipv4", False),
        ("/ipv6", True),
        ("/case", False),
    ]


async def test_https_proxy_and_target_both_trust_the_requests_ca_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway_ca, model_ca = trustme.CA(), trustme.CA()
    gateway_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    gateway_ca.issue_cert("127.0.0.1").configure_cert(gateway_tls)
    origin_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    model_ca.issue_cert("127.0.0.1").configure_cert(origin_tls)
    bundle = tmp_path / "requests.pem"
    bundle.write_bytes(gateway_ca.cert_pem.bytes() + model_ca.cert_pem.bytes())
    other_ca = tmp_path / "other.pem"
    trustme.CA().cert_pem.write_to_path(other_ca)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(bundle))
    monkeypatch.setenv("SSL_CERT_FILE", str(other_ca))
    tunnels = []

    async def origin(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            await respond(writer, b"ok", "text/plain")
        finally:
            writer.close()
            await writer.wait_closed()

    async with (
        server(origin, origin_tls) as origin_port,
        https_proxy(gateway_tls, {origin_port}, tunnels.append) as proxy_port,
    ):
        monkeypatch.setenv("HTTPS_PROXY", f"https://127.0.0.1:{proxy_port}")
        url = f"https://127.0.0.1:{origin_port}/models"
        async with request_client() as model:
            assert (await model.get(url)).text == "ok"
        for trusted_ca in (gateway_ca, model_ca):
            trusted_ca.cert_pem.write_to_path(bundle)
            async with request_client() as model:
                with pytest.raises(httpx2.ConnectError):
                    await model.get(url)
        async with request_client(requests_defaults=False) as files:
            with pytest.raises(httpx2.ConnectError):
                await files.get(url)
    assert tunnels == [f"CONNECT 127.0.0.1:{origin_port} HTTP/1.1".encode()] * 2


async def test_failed_download_redacts_both_signed_urls_on_stdio(
    process: asyncio.subprocess.Process,
) -> None:
    async def redirect(
        path: str, _headers: dict, _body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        if path.startswith("/source"):
            await respond(writer, b"file", "application/octet-stream")
            return
        if path.startswith("/dropped"):
            return
        writer.write(
            b"HTTP/1.1 302 Found\r\nLocation: https://example.com/next?sign=second\r\n"
            b"Content-Length: 0\r\n\r\n"
        )
        await writer.drain()

    async with vendor(redirect) as origin:
        file = InputFile(type="document", url=origin + "/file?sign=first")
        with pytest.raises(httpx2.HTTPStatusError) as failure:
            await file.read()
        await send(process, call("signed", file=file.model_dump()))
        error, end = (await results(process, "signed"))["signed"]
        source = InputFile(type="document", url=origin + "/source?sign=input")
        await send(process, call("upload", file=source.model_dump()))
        invoke = (await receive(process))["data"]["data"]
        assert invoke["type"] == "upload_file"
        dropped = origin + "/dropped?sign=upload"
        await send(
            process, reply("upload", invoke["backwards_request_id"], {"url": dropped})
        )
        upload, _ = (await results(process, "upload"))["upload"]
        with pytest.raises(httpx2.RemoteProtocolError) as interrupted:
            await InputFile(type="document", url=dropped).read()
    assert error["type"] == "error"
    assert end["type"] == "end"
    assert error["data"]["message"] == "File download returned HTTP 302"
    assert "sign=" not in str(error)
    assert failure.value.response.status_code == 302
    assert not failure.value.response.headers.get("Location")
    assert "sign=" not in str(failure.value.request.url)
    assert failure.value.__context__ is None
    assert upload["data"]["message"] == "File upload failed (RemoteProtocolError)"
    assert "sign=" not in str(upload)
    assert not str(interrupted.value.request.url)
    assert interrupted.value.__context__ is None

    invalid = InputFile(type="document", url="invalid://example.com/file?sign=dummy")
    with pytest.raises(ValueError, match="requires an HTTP") as malformed:
        await invalid.read()
    assert malformed.value.__context__ is None


async def test_signed_upload_redirect_to_receipt_drops_multipart_type(
    process: asyncio.subprocess.Process,
) -> None:
    hops = []

    async def handle(
        path: str, headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        if path == "/source":
            await respond(writer, b"content", "text/plain")
            return
        hops.append((path, headers.get("content-type", "").partition(";")[0], body))
        if path in {"/start", "/upload"}:
            redirect = "307 Temporary Redirect" if path == "/start" else "303 See Other"
            target = "/upload" if path == "/start" else "/receipt"
            writer.write(
                (
                    f"HTTP/1.1 {redirect}\r\nLocation: {target}\r\n"
                    "Content-Length: 0\r\n\r\n"
                ).encode()
            )
            await writer.drain()
        elif "content-type" in headers or body:
            await respond(writer, b"unexpected upload body or type", "text/plain", 415)
        else:
            await respond(
                writer,
                b'{"id":"receipt","name":"notes.txt","size":7,'
                b'"extension":"txt","mime_type":"text/plain"}',
                "application/json",
                201,
            )

    async with vendor(handle) as url:
        await send(
            process,
            call(
                "redirect",
                file={
                    "dify_model_identity": "__dify__file__",
                    "type": "document",
                    "url": url + "/source",
                },
            ),
        )
        invoke = (await receive(process))["data"]["data"]
        await send(
            process,
            reply("redirect", invoke["backwards_request_id"], {"url": url + "/start"}),
        )
        message, end = (await results(process, "redirect"))["redirect"]
    assert message["type"] == "stream", message
    assert message["data"]["message"]["json_object"]["tool_file_id"] == "receipt"
    assert end["type"] == "end"
    first, second, last = hops
    assert first == ("/start", "multipart/form-data", second[2])
    assert second[:2] == ("/upload", "multipart/form-data")
    assert b"content" in second[2]
    assert last == ("/receipt", "", b"")


async def test_request_client_loads_tls_and_netrc_in_one_worker_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    submit = Mock(wraps=loop.run_in_executor)
    monkeypatch.setattr(loop, "run_in_executor", submit)
    async with request_client():
        pass
    assert submit.call_count == 1

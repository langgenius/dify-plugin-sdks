"""Explicit release gate. Run pytest on this file to check the installed HTTP stack."""

import asyncio
import json
import ssl
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing, closing, suppress
from dataclasses import dataclass
from pathlib import Path
from weakref import WeakSet

import anyio
import httpx2
import pytest
import trustme

from dify_plugin_async import DifyPluginEnv, InputFile, OpenAICompatibleLLM
from dify_plugin_async.file import file_parameter

from ..tls import https_proxy, server

pytestmark = pytest.mark.anyio
OK = b'{"object":"chat.completion"}'


@dataclass
class Lab:
    origin: str
    stalled: str
    proxy: str
    trust: ssl.SSLContext
    started: asyncio.Event
    peer_closed: asyncio.Event
    events: list[tuple | bytes]


@pytest.fixture
async def lab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[Lab, None]:
    origin_ca, proxy_ca = trustme.CA(), trustme.CA()
    origin_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    origin_ca.issue_cert("localhost").configure_cert(origin_tls)
    proxy_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    proxy_ca.issue_cert("127.0.0.1").configure_cert(proxy_tls)
    bundle = tmp_path / "both.pem"
    bundle.write_bytes(origin_ca.cert_pem.bytes() + proxy_ca.cert_pem.bytes())
    origin_ca.cert_pem.write_to_path(tmp_path / "origin.pem")
    proxy_ca.cert_pem.write_to_path(tmp_path / "proxy.pem")
    trustme.CA().cert_pem.write_to_path(tmp_path / "untrusted.pem")
    monkeypatch.setenv("NETRC", "")
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(bundle))
    started, peer_closed = asyncio.Event(), asyncio.Event()
    writers = []
    events: list[tuple | bytes] = []
    for source, context in (("origin", origin_tls), ("proxy", proxy_tls)):
        context.set_servername_callback(
            lambda _sock, name, _ctx, source=source: events.append((source, name))
        )
    transports: WeakSet[asyncio.Transport] = WeakSet()
    loop = asyncio.get_running_loop()

    # Keep weak handles so teardown can close sockets left open by a failed gate.
    def track[**P, T](
        connect: Callable[P, Awaitable[tuple[asyncio.Transport, T]]],
    ) -> Callable[P, Awaitable[tuple[asyncio.Transport, T]]]:
        async def connect_and_track(
            *args: P.args, **kwargs: P.kwargs
        ) -> tuple[asyncio.Transport, T]:
            transport, protocol = await connect(*args, **kwargs)
            transports.add(transport)
            return transport, protocol

        return connect_and_track

    monkeypatch.setattr(loop, "create_connection", track(loop.create_connection))

    async def wait_for_close(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        writers.append(writer)
        started.set()
        with suppress(ConnectionError):
            await reader.read()
        peer_closed.set()

    async def paused_tls(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            header = await reader.readexactly(5)
            assert header[0] == 22  # TLS handshake record
            await reader.readexactly(int.from_bytes(header[3:], "big"))
            await wait_for_close(reader, writer)
        finally:
            writer.close()

    async def origin(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        with closing(writer), suppress(ConnectionError, asyncio.IncompleteReadError):
            headers = (await reader.readuntil(b"\r\n\r\n")).splitlines()
            path = headers[0].split()[1]
            if path == b"/upload":
                assert await reader.readexactly(1) == b"a"
                await wait_for_close(reader, writer)
                return
            if path == b"/stream":
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\na")
                await writer.drain()
                await wait_for_close(reader, writer)
                return
            fields = {
                name.lower(): value.strip()
                for name, _, value in (
                    line.partition(b":") for line in headers[1:] if line
                )
            }
            body = await reader.readexactly(int(fields.get(b"content-length", 0)))
            events.append((
                headers[0],
                fields.get(b"authorization"),
                fields.get(b"content-type"),
                json.loads(body) if body else None,
            ))
            if path.startswith(b"/slow"):
                await asyncio.sleep(1.5)
            status, body = b"200 OK", b"\x00\xffpayload" if path == b"/bytes" else OK
            if path.startswith(b"/redirect"):
                status, body = b"307 Temporary Redirect\r\nLocation: /ok", b""
            elif path.startswith(b"/failed"):
                status, body = b"401 Unauthorized", b"rejected"
            writer.write(
                b"HTTP/1.1 "
                + status
                + b"\r\nConnection: close\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\n\r\n"
                + body
            )
            await writer.drain()

    async with (
        server(origin, origin_tls) as good,
        server(paused_tls) as slow,
        https_proxy(proxy_tls, {good, slow}, events.append) as gateway,
    ):
        try:
            yield Lab(
                f"https://localhost:{good}",
                f"https://localhost:{slow}",
                f"https://127.0.0.1:{gateway}",
                ssl.create_default_context(cafile=bundle),
                started,
                peer_closed,
                events,
            )
        finally:
            for transport in transports:
                transport.abort()
            for writer in writers:
                writer.close()


def client(lab: Lab, via_proxy: bool) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        trust_env=False,
        verify=lab.trust,
        proxy=httpx2.Proxy(lab.proxy, ssl_context=lab.trust) if via_proxy else None,
        limits=httpx2.Limits(max_connections=1),
        timeout=httpx2.Timeout(4, pool=0.5),
    )


async def following(connection: httpx2.AsyncClient, lab: Lab) -> bytes | str:
    try:
        return (await connection.get(lab.origin)).content
    except httpx2.RequestError as exc:
        return type(exc).__name__


async def observed_close(lab: Lab) -> bool:
    try:
        async with asyncio.timeout(0.5):
            await lab.peer_closed.wait()
    except TimeoutError:
        return False
    return True


async def cancel(
    operation: Callable[[], Awaitable[object]], started: asyncio.Event, mode: str
) -> asyncio.CancelledError:
    scope_ready = asyncio.get_running_loop().create_future()

    async def run() -> asyncio.CancelledError:
        with anyio.CancelScope() as scope:
            scope_ready.set_result(scope)
            try:
                await operation()
            except asyncio.CancelledError as exc:
                if mode == "twice":
                    # Retain the first error if its cleanup finished in one loop turn.
                    with suppress(asyncio.CancelledError):
                        await asyncio.sleep(0)
                return exc
        pytest.fail("Operation ended without a cancellation")

    async with asyncio.TaskGroup() as tasks:
        task = tasks.create_task(run())
        async with asyncio.timeout(5):
            await started.wait()
        if mode == "scope":
            scope_ready.result().cancel()
        else:
            task.cancel()
            if mode == "twice":
                await asyncio.sleep(0)
                assert task.cancel()
    return task.result()


@pytest.mark.parametrize("via_proxy", [False, True], ids=["direct", "connect"])
async def test_certificate_failure_releases_pool(lab: Lab, via_proxy: bool) -> None:
    async with client(lab, via_proxy) as connection:
        wrong_host = lab.origin.replace("localhost", "127.0.0.1")
        with pytest.raises(httpx2.ConnectError) as rejected:
            await connection.get(wrong_host)
        assert "CERTIFICATE_VERIFY_FAILED" in str(rejected.value)
        assert await following(connection, lab) == OK


@pytest.mark.parametrize("via_proxy", [False, True], ids=["direct", "connect"])
@pytest.mark.parametrize("mode", ["once", "twice", "scope"])
@pytest.mark.parametrize("stage", ["handshake", "upload", "response"])
async def test_cancel_releases_peer_and_pool(
    lab: Lab, via_proxy: bool, mode: str, stage: str
) -> None:
    async with client(lab, via_proxy) as connection:

        async def upload() -> AsyncGenerator[bytes, None]:
            yield b"a"
            await asyncio.Event().wait()

        seen = asyncio.Event() if stage == "response" else lab.started

        async def run() -> None:
            if stage == "handshake":
                await connection.get(lab.stalled)
            elif stage == "upload":
                await connection.post(
                    lab.origin + "/upload",
                    headers={"Content-Length": "2"},
                    content=upload(),
                )
            else:
                async with (
                    connection.stream("GET", lab.origin + "/stream") as response,
                    aclosing(response.aiter_bytes()) as chunks,
                ):
                    assert await anext(chunks) == b"a"
                    seen.set()
                    await asyncio.Event().wait()

        retained = await cancel(run, seen, mode)
        before_close = await observed_close(lab)
        next_call = await following(connection, lab)
    observed = (before_close, next_call, await observed_close(lab))
    # Holding the traceback prevents GC from doing the client's cleanup for it.
    assert isinstance(retained, asyncio.CancelledError)
    assert observed == (True, OK, True)


async def public_call(operation: str, url: str) -> str:
    if operation == "file":
        file = file_parameter(
            {"dify_model_identity": "__dify__file__", "type": "document", "url": url},
            DifyPluginEnv(HTTPX_TIMEOUT=1),
        )
        assert isinstance(file, InputFile)
        return (await file.read()).hex()
    await OpenAICompatibleLLM().validate_credentials(
        "fixture", {"mode": "chat", "endpoint_url": url, "api_key": "test"}
    )
    return "valid"


@pytest.mark.parametrize("via_proxy", [False, True], ids=["direct", "connect"])
@pytest.mark.parametrize("operation", ["model", "file"])
async def test_public_call_releases_handshake(
    lab: Lab, monkeypatch: pytest.MonkeyPatch, via_proxy: bool, operation: str
) -> None:
    if via_proxy:
        monkeypatch.setenv("HTTPS_PROXY", lab.proxy)

    retained = await cancel(
        lambda: public_call(operation, lab.stalled), lab.started, "once"
    )
    peer_closed = await observed_close(lab)
    assert await public_call(operation, lab.origin) == (
        OK.hex() if operation == "file" else "valid"
    )
    assert isinstance(retained, asyncio.CancelledError)
    assert peer_closed


@pytest.fixture(scope="session")
def published(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Use the PyPI SDK with the sync repository's own pinned dependencies."""
    root = Path(__file__).resolve().parents[4]
    directory = tmp_path_factory.mktemp("published")
    lock = str(directory / "constraints.txt")
    env = directory / "env"
    python = env / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    commands = [
        [
            "uv",
            "export",
            "--frozen",
            "--project",
            str(root),
            "--no-dev",
            "--no-hashes",
            "--no-emit-project",
            "--output-file",
            lock,
            "--quiet",
        ],
        ["uv", "venv", "--python", sys.executable, str(env)],
        [
            "uv",
            "pip",
            "install",
            "--python",
            str(python),
            "--constraint",
            lock,
            "dify-plugin==0.11.1",
            "requests==2.34.2",
            "httpx==0.28.1",
        ],
    ]
    for command in commands:
        subprocess.run(command, check=True)  # ruff: ignore[subprocess-without-shell-equals-true]
    return python


@pytest.mark.parametrize(
    ("via_proxy", "ca"),
    [
        (False, "both"),
        (False, "untrusted"),
        (True, "both"),
        (True, "origin"),
        (True, "proxy"),
    ],
    ids=["direct", "untrusted", "connect", "untrusted-proxy", "untrusted-target"],
)
async def test_published_http_contract(
    lab: Lab,
    published: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    via_proxy: bool,
    ca: str,
) -> None:
    if via_proxy:
        monkeypatch.setenv("HTTPS_PROXY", lab.proxy)
    for variable in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        monkeypatch.setenv(variable, str(tmp_path / (ca + ".pem")))
    monkeypatch.setenv("HTTPX_TIMEOUT", "1")
    wrong = lab.origin.replace("localhost", "127.0.0.1")
    credential_error = "CredentialsValidateFailedError"
    cases = (
        [
            ("file", lab.origin + "/bytes", b"\x00\xffpayload".hex()),
            ("file", lab.origin + "/redirect", "HTTPStatusError 307"),
            ("file", lab.origin + "/failed", "HTTPStatusError 401"),
            ("file", lab.origin + "/slow", "ReadTimeout"),
            ("file", wrong, "ConnectError"),
            ("model", lab.origin, "valid"),
            ("model", lab.origin + "/redirect", "valid"),
            ("model", lab.origin + "/failed", credential_error),
            ("model", wrong, credential_error),
        ]
        if ca == "both"
        else [
            ("file", lab.origin, "ConnectError"),
            ("model", lab.origin, credential_error),
        ]
    )
    runner = Path(__file__).with_name("published_http.py")
    process = await asyncio.create_subprocess_exec(
        published,
        "-I",
        runner,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        output, _ = await process.communicate(
            json.dumps([case[:2] for case in cases]).encode()
        )
        assert process.returncode == 0
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    expected = [result for _, _, result in cases]
    assert json.loads(output) == expected
    reference = list(lab.events)
    lab.events.clear()
    actual = []
    for kind, url, _ in cases:
        try:
            actual.append(await public_call(kind, url))
        except Exception as exc:
            failure = type(exc).__name__
            if isinstance(exc, httpx2.HTTPStatusError):
                failure += f" {exc.response.status_code}"
            actual.append(failure)
    assert actual == expected
    assert lab.events == reference

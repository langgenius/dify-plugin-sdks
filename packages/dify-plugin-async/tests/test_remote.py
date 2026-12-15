import asyncio
import json
import socket
import struct
import sys
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, Mock

import pytest

from dify_plugin_async import DifyPluginEnv, Plugin, remote
from dify_plugin_async.plugin import Connection

from .conftest import PLUGIN
from .plugin.tool import actions
from .wire import call

type _Peers = asyncio.Queue[tuple[asyncio.StreamReader, asyncio.StreamWriter]]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (None, ("configured", 7000)),
        ("host:6500", ("host", 6500)),
        ("tcp://[::1]:6500", ("::1", 6500)),
        ("http://host", ("host", 80)),
    ],
)
def test_remote_address(url: str | None, expected: tuple[str, int]) -> None:
    config = DifyPluginEnv(
        REMOTE_INSTALL_URL=url,
        REMOTE_INSTALL_HOST="configured",
        REMOTE_INSTALL_PORT=7000,
    )
    assert remote._address(config) == expected


@pytest.mark.parametrize(
    "url",
    ["host", "host:0", "host:65536", "host:private-key", "tcp://private-key@host:1"],
)
def test_invalid_remote_address_hides_credentials(url: str) -> None:
    with pytest.raises(ValueError, match="REMOTE_INSTALL_URL") as exc:
        remote._address(DifyPluginEnv(REMOTE_INSTALL_URL=url))
    assert "private-key" not in str(exc.value)


def test_remote_requires_a_key_and_a_nonempty_host() -> None:
    with pytest.raises(ValueError, match="REMOTE_INSTALL_KEY"):
        DifyPluginEnv(INSTALL_METHOD="remote", REMOTE_INSTALL_KEY=None)
    config = DifyPluginEnv(
        INSTALL_METHOD="remote",
        REMOTE_INSTALL_KEY="private-key",
        REMOTE_INSTALL_URL=None,
        REMOTE_INSTALL_HOST=" ",
    )
    with pytest.raises(ValueError, match="REMOTE_INSTALL_HOST") as exc:
        remote._address(config)
    assert "private-key" not in str(exc.value)


async def _receive(reader: asyncio.StreamReader) -> dict:
    while line := await reader.readline():
        if line.strip():
            return json.loads(line)
    pytest.fail("Plugin disconnected before sending the expected frame")


@pytest.fixture
async def daemon(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[Plugin, _Peers]]:
    monkeypatch.chdir(PLUGIN / "tool")
    monkeypatch.setitem(sys.modules, "actions", actions)
    monkeypatch.setattr(remote, "_RECONNECT_DELAY", 0)
    peers: _Peers = asyncio.Queue()

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peers.put_nowait((reader, writer))

    async with await asyncio.start_server(accept, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        config = DifyPluginEnv(
            INSTALL_METHOD="remote",
            REMOTE_INSTALL_URL=f"tcp://127.0.0.1:{port}",
            REMOTE_INSTALL_KEY="private-key",
            MAX_WORKER=1,
            MAX_INPUT_FRAME_BYTES=70_000,
        )
        yield Plugin(config), peers


@pytest.mark.anyio
@pytest.mark.parametrize("split", [False, True])
async def test_remote_stops_on_handshake_failure(
    daemon: tuple[Plugin, _Peers], caplog: pytest.LogCaptureFixture, split: bool
) -> None:
    plugin, peers = daemon

    async def reject() -> None:
        reader, writer = await peers.get()
        try:
            assert (await _receive(reader))["type"] == "handshake"
            writer.write(b"handshake fa")
            if split:
                await writer.drain()
                assert (await _receive(reader))["type"] == "manifest_declaration"
            writer.write(b"iled, invalid key\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        tasks.create_task(reject())
        with pytest.raises(PermissionError, match="REMOTE_INSTALL_KEY") as exc:
            await plugin.serve()
    assert "private-key" not in str(exc.value) + caplog.text
    assert peers.empty()


@pytest.mark.anyio
@pytest.mark.parametrize("reset", [False, True])
async def test_remote_reconnects_and_releases_active_session(
    daemon: tuple[Plugin, _Peers], caplog: pytest.LogCaptureFixture, reset: bool
) -> None:
    plugin, peers = daemon
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        serving = tasks.create_task(plugin.serve())
        for attempt in range(2):
            reader, writer = await peers.get()
            try:
                assert await _receive(reader) == {
                    "type": "handshake",
                    "data": {"key": "private-key"},
                }
                assert (await _receive(reader))["type"] == "manifest_declaration"
                assert (await _receive(reader))["type"] == "tool_declaration"
                assert (await _receive(reader))["type"] == "asset_chunk"
                assert (await _receive(reader))["type"] == "end"
                assert (await _receive(reader))["event"] == "heartbeat"
                if attempt == 0:
                    writer.write(
                        json.dumps(call("same", key="pending")).encode()
                        + b'\n{"partial":'
                    )
                    await writer.drain()
                    assert (await _receive(reader))["data"]["type"] == "invoke"
                    if reset:
                        sock = writer.get_extra_info("socket")
                        sock.setsockopt(
                            socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                        )
                    else:
                        writer.write_eof()
                        assert (await _receive(reader))["data"]["data"][
                            "error_type"
                        ] == "CancelledError"
                        assert (await _receive(reader))["data"]["type"] == "end"
                    continue

                # Exercise both sides of a limit above asyncio's default 64 KiB.
                request = json.dumps(call("same", echo="协议")).encode()
                writer.write(request.ljust(70_001) + b"\n")
                await writer.drain()
                assert "frame limit" in (await _receive(reader))["data"]["error"]
                writer.write(request.ljust(70_000) + b"\n")
                await writer.drain()
                stream = await _receive(reader)
                assert stream["session_id"] == "same"
                assert stream["data"]["data"]["message"] == {"text": "协议"}
                assert (await _receive(reader))["data"]["type"] == "end"
                serving.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await serving
                assert not (await reader.read()).strip()
            finally:
                writer.close()
                await writer.wait_closed()
    assert "private-key" not in caplog.text


@pytest.mark.anyio
async def test_reset_during_shutdown_preserves_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = DifyPluginEnv(INSTALL_METHOD="remote", REMOTE_INSTALL_KEY="key")
    registration = Mock()
    registration.remote_messages.return_value = (message for message in ())
    reader = remote._RemoteReader()
    writer = Mock(spec=asyncio.StreamWriter)
    writer.transport.get_write_buffer_size.return_value = 0
    writer.is_closing.return_value = False
    ready = asyncio.Event()
    writer.write.side_effect = lambda _: ready.set()
    connect = AsyncMock(side_effect=[(reader, writer)])
    monkeypatch.setattr(remote, "_connect", connect)
    monkeypatch.setattr(remote, "_RECONNECT_DELAY", 0)
    async with asyncio.TaskGroup() as tasks:
        serving = tasks.create_task(
            remote.serve_remote(config, Connection(config, registration).run)
        )
        await ready.wait()
        reader.set_exception(ConnectionResetError())
        serving.cancel("shutdown")
        with pytest.raises(asyncio.CancelledError, match="shutdown"):
            await serving
    writer.wait_closed.assert_awaited_once()


@pytest.mark.anyio
async def test_remote_bounds_connect_retries_and_propagates_registration_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = DifyPluginEnv(INSTALL_METHOD="remote", REMOTE_INSTALL_KEY="key")
    connect = AsyncMock(side_effect=ConnectionRefusedError)
    monkeypatch.setattr(remote, "_connect", connect)
    monkeypatch.setattr(remote, "_RECONNECT_DELAY", 0)
    with pytest.raises(ConnectionRefusedError):
        await remote.serve_remote(config, AsyncMock())
    assert connect.await_count == 3

    writer = Mock(spec=asyncio.StreamWriter)
    connect.side_effect = [ConnectionRefusedError(), (asyncio.StreamReader(), writer)]
    with pytest.raises(FileNotFoundError):
        await remote.serve_remote(config, AsyncMock(side_effect=FileNotFoundError))
    writer.wait_closed.assert_awaited_once()

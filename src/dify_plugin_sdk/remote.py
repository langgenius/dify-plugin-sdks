import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from typing import SupportsIndex
from urllib.parse import urlsplit

from .config import DifyPluginEnv
from .plugin import _close_writer

logger = logging.getLogger(__name__)
_CONNECT_ATTEMPTS = 3
_RECONNECT_DELAY = 5
_HANDSHAKE_FAILURE = b"handshake failed, "


class _RemoteReader(asyncio.StreamReader):
    # The daemon may reject the key before registration finishes writing.
    _prefix: bytes | None = b""

    @property
    def rejected(self) -> bool:
        return self._prefix == _HANDSHAKE_FAILURE

    def feed_data(self, data: Iterable[SupportsIndex]) -> None:
        if self._prefix is not None:
            data = bytes(data)
            prefix = self._prefix + data[: len(_HANDSHAKE_FAILURE) - len(self._prefix)]
            self._prefix = prefix if _HANDSHAKE_FAILURE.startswith(prefix) else None
            if self.rejected:
                self.feed_eof()
                return
        super().feed_data(data)


async def _connect(
    host: str, port: int, limit: int
) -> tuple[_RemoteReader, asyncio.StreamWriter]:
    loop = asyncio.get_running_loop()
    reader = _RemoteReader(limit=limit)
    protocol = asyncio.StreamReaderProtocol(reader)
    transport, _ = await loop.create_connection(lambda: protocol, host, port)
    return reader, asyncio.StreamWriter(transport, protocol, reader, loop)


def _address(config: DifyPluginEnv) -> tuple[str, int]:
    url = config.REMOTE_INSTALL_URL
    if url is None:
        if not config.REMOTE_INSTALL_HOST.strip():
            msg = "Missing REMOTE_INSTALL_HOST"
            raise ValueError(msg)
        return config.REMOTE_INSTALL_HOST, config.REMOTE_INSTALL_PORT

    # Parser errors can include credentials embedded in a malformed URL.
    with suppress(ValueError):
        address = urlsplit(url if "://" in url else f"tcp://{url}")
        port = address.port
        if address.scheme == "http" and port is None:
            port = 80
        authority_only = (
            address.path in {"", "/"} and not address.query and not address.fragment
        )
        if (
            authority_only
            and address.scheme in {"tcp", "http"}
            and address.hostname
            and port
            and address.username is None
        ):
            return address.hostname, port
    msg = "Invalid REMOTE_INSTALL_URL, expected host:port or tcp://host:port"
    raise ValueError(msg)


async def serve_remote(
    config: DifyPluginEnv,
    run: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]],
) -> None:
    host, port = _address(config)
    failures = 0
    while True:
        try:
            reader, writer = await _connect(host, port, config.MAX_INPUT_FRAME_BYTES)
        except OSError:
            failures += 1
            if failures >= _CONNECT_ATTEMPTS:
                raise
        else:
            failures = 0
            try:
                await run(reader, writer)
            finally:
                await _close_writer(writer, writer.transport, config.SHUTDOWN_TIMEOUT)
            if reader.rejected:
                msg = "Remote plugin handshake failed. Check REMOTE_INSTALL_KEY"
                raise PermissionError(msg)
        logger.warning(
            "Reconnecting to the plugin daemon in %s seconds", _RECONNECT_DELAY
        )
        await asyncio.sleep(_RECONNECT_DELAY)

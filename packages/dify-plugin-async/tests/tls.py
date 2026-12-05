import asyncio
import ssl
from collections.abc import AsyncGenerator, Callable, Coroutine
from contextlib import asynccontextmanager, suppress


@asynccontextmanager
async def server(
    handle: Callable[
        [asyncio.StreamReader, asyncio.StreamWriter], Coroutine[None, None, None]
    ],
    tls: ssl.SSLContext | None = None,
) -> AsyncGenerator[int, None]:
    async with asyncio.TaskGroup() as tasks:
        listener = await asyncio.start_server(
            lambda r, w: tasks.create_task(handle(r, w)), "127.0.0.1", 0, ssl=tls
        )
        async with listener:
            yield listener.sockets[0].getsockname()[1]


@asynccontextmanager
async def https_proxy(
    tls: ssl.SSLContext, ports: set[int], on_connect: Callable[[bytes], None]
) -> AsyncGenerator[int, None]:
    async def relay(reader: asyncio.StreamReader, dest: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(65536):
                dest.write(data)
                await dest.drain()
        except ConnectionError:
            pass
        finally:
            dest.close()

    async def gateway(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            first = (await reader.readuntil(b"\r\n\r\n")).splitlines()[0]
            on_connect(first)
            method, authority, _ = first.split()
            host, _, port = authority.rpartition(b":")
            assert method == b"CONNECT"
            assert host in {b"localhost", b"127.0.0.1"}
            assert int(port) in ports
            peer, upstream = await asyncio.open_connection("127.0.0.1", int(port))
            try:
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                await asyncio.gather(relay(reader, upstream), relay(peer, writer))
            finally:
                upstream.close()
                with suppress(OSError):
                    await upstream.wait_closed()
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async with server(gateway, tls) as port:
        yield port

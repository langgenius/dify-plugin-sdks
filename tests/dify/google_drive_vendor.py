"""Serve the Google Drive metadata and media used by drive.py on a local port."""

import argparse
import asyncio
import json
import ssl
import sys
from contextlib import suppress
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import trustme

MEDIA = "application/octet-stream"


async def serve(ca_file: Path, host: str, port: int) -> None:
    ca = trustme.CA()
    ca.cert_pem.write_to_path(ca_file)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("www.googleapis.com").configure_cert(tls)

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            connect = (await reader.readuntil(b"\r\n\r\n")).splitlines()[0]
            if connect.split()[:2] != [b"CONNECT", b"www.googleapis.com:443"]:
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
                return
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            await writer.start_tls(tls)
            headers = (await reader.readuntil(b"\r\n\r\n")).splitlines()
            assert b"authorization: bearer fixture-only" in [h.lower() for h in headers]
            url = urlsplit(headers[0].decode().split()[1])
            prefix = "/drive/v3/files/"
            assert url.path.startswith(prefix)
            size = int(url.path.removeprefix(prefix))
            assert size in {1024, 3 << 20, (3 << 20) + 1, 7 << 20}
            if parse_qs(url.query).get("alt") == ["media"]:
                mime = MEDIA
                body = (bytes(range(256)) * ((size + 255) // 256))[:size]
            else:
                mime = "application/json"
                body = json.dumps({
                    "name": "data.bin",
                    "id": str(size),
                    "mimeType": MEDIA,
                    "size": str(size),
                }).encode()
            head = (
                f"HTTP/1.1 200 OK\r\nContent-Type: {mime}\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
            ).encode()
            writer.write(head + body)
            await writer.drain()
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()

    async with await asyncio.start_server(handle, host, port) as server:
        sys.stdout.write(
            f"Serving Google Drive on {host}:{server.sockets[0].getsockname()[1]}\n"
        )
        sys.stdout.flush()
        await server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ca_file", type=Path)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    asyncio.run(serve(args.ca_file, args.host, args.port))

import asyncio
import io
import json
from collections.abc import AsyncGenerator, Callable, Iterator, Mapping
from typing import BinaryIO

from werkzeug import Request, Response
from werkzeug.wsgi import FileWrapper

from dify_plugin_async import Endpoint

cancel: Callable[[str], bool] | None = None
closed: list[str] = []
uploads: list[BinaryIO] = []


class Events(Endpoint):
    async def _invoke(self, r: Request, values: Mapping, settings: Mapping) -> Response:
        if target := settings.get("cancel"):
            assert cancel is not None
            return Response(str(cancel(target)))
        if settings.get("inspect"):
            return Response(
                json.dumps({
                    "closed": closed,
                    "uploads": [stream.closed for stream in uploads],
                })
            )
        if "item" in values:
            if r.mimetype == "multipart/form-data":
                source = r.files["file"].stream
                uploads.append(source)
                data = source.read()
            else:
                data = r.get_data()
            return Response(
                data,
                status=201,
                headers=[
                    ("X-Route-Id", str(values["item"])),
                    ("Set-Cookie", "one=1"),
                    ("Set-Cookie", "two=2"),
                    ("X-Setting", settings["label"]),
                ],
                content_type="application/octet-stream",
            )

        mode = values["mode"]
        if mode in {"file", "bighead"}:
            if mode == "file":
                size = int(settings["size"])
                data = (bytes(range(256)) * (size // 256 + 1))[:size]
                body_obj: object = FileWrapper(io.BytesIO(data), buffer_size=512)
                headers = None
            else:
                body_obj = b"ignored"
                headers = {"X-Large": "h" * int(settings["header_size"])}
            return Response(
                body_obj, headers=headers, content_type="application/octet-stream"
            )
        if mode == "batch":

            class Batch:
                def __iter__(self) -> Iterator[bytes]:
                    try:
                        for _ in range(16):
                            closed.append("read")
                            yield bytes(512)
                    finally:
                        closed.append("iterator")

            response = Response(Batch(), content_type="application/octet-stream")
            response.call_on_close(lambda: closed.append("response"))
            return response

        async def pieces() -> AsyncGenerator[str | bytes | memoryview, None]:
            try:
                if mode == "chunks":
                    for piece in settings["chunks"]:
                        yield bytes.fromhex(piece)
                    return
                yield "hé"
                if mode == "wait":
                    await asyncio.Event().wait()
                yield memoryview(b"\x00\xff")
                if mode == "fail":
                    msg = "upstream ended"
                    raise OSError(msg)
            finally:
                closed.append(mode + ":body")

        response = Response(
            pieces(), status=206, content_type="application/octet-stream"
        )
        response.call_on_close(lambda: closed.append(mode + ":response"))
        return response

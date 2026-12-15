import logging
from abc import ABC, abstractmethod
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Generator,
    Mapping,
)
from contextlib import aclosing
from http import HTTPStatus
from typing import Any

from pydantic import BaseModel, ConfigDict
from werkzeug import Request, Response
from werkzeug.exceptions import HTTPException
from werkzeug.routing import Map, Rule

from .declarations import declaration, implementation
from .errors import extract_channel_closed, frame_limit_error, is_session_closed
from .frames import hex_chunks
from .http_message import BODYLESS_STATUSES, pop_request, response_chunks
from .session import Session

logger = logging.getLogger(__name__)


class Endpoint(ABC):
    def __init__(self, session: Session) -> None:
        self.session = session

    @abstractmethod
    async def _invoke(
        self, r: Request, values: Mapping[str, Any], settings: Mapping[str, Any]
    ) -> Response: ...

    async def invoke(
        self, r: Request, values: Mapping[str, Any], settings: Mapping[str, Any]
    ) -> Response:
        return await self._invoke(r, values, settings)


class EndpointInvokeRequest(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    settings: dict[str, Any]
    raw_http_request: str


async def _stream_response(
    session: Session, request: Request, response: Response, chunks: AsyncIterator[bytes]
) -> AsyncGenerator[dict[str, Any], None]:
    bodyless = response.status_code in BODYLESS_STATUSES or request.method == "HEAD"
    headers = (
        response.get_wsgi_headers(request.environ) if bodyless else response.headers
    )
    if bodyless:
        headers.remove("Transfer-Encoding")
        if response.status_code == HTTPStatus.RESET_CONTENT:
            headers["Content-Length"] = "0"
    head = {"status": response.status_code, "headers": dict(headers.items())}
    remaining = session.frames.remaining(head)
    if remaining < 0:
        limit = session.config.MAX_OUTPUT_FRAME_BYTES
        raise frame_limit_error(limit - remaining, limit)
    if bodyless:
        yield head
        return
    stream_max_raw = session.frames.hex_capacity({"result": ""})
    streaming = isinstance(response.response, AsyncIterable | Generator)
    if streaming:
        yield head
        buffered = None
    else:
        inline_max_raw = session.frames.hex_capacity({**head, "result": ""})
        buffered = bytearray()
    async for chunk in chunks:
        if not streaming and not chunk:
            continue
        if buffered is not None:
            if len(buffered) + len(chunk) <= inline_max_raw:
                buffered.extend(chunk)
                del chunk
                continue
            yield head
            if buffered:
                yield {"result": buffered.hex()}
            buffered = None
        for part in hex_chunks(chunk, stream_max_raw):
            yield {"result": part}
            del part
        del chunk
    if buffered is not None:
        yield head if inline_max_raw < 0 else {**head, "result": buffered.hex()}


class Endpoints:
    def __init__(self) -> None:
        self.routes = Map()

    def load(self, entry: dict[str, Any]) -> list[str]:
        paths: list[str] = []
        for item in entry.get("endpoints", []):
            route = declaration(item) if isinstance(item, str) else item
            cls = implementation(route["extra"]["python"]["source"], Endpoint)
            path = route["path"]
            self.routes.add(Rule(path, methods=[route["method"]], endpoint=cls))
            paths.append(path)
        return paths

    async def dispatch(
        self, session: Session, data: dict[str, Any]
    ) -> AsyncGenerator[dict[str, Any], None]:
        if data.get("action") != "invoke_endpoint":
            return
        call = EndpointInvokeRequest.model_validate(data)
        del data
        with pop_request(call) as request:
            try:
                endpoint, values = self.routes.bind_to_environ(request.environ).match()
            except (HTTPException, ValueError):
                response = Response("Not Found", status=404)
            except Exception:
                logger.exception("Failed to dispatch endpoint")
                response = Response("Internal Server Error", status=500)
            else:
                try:
                    response = await endpoint(session).invoke(
                        request, values, call.settings
                    )
                except Exception as exc:
                    if (closed := extract_channel_closed(exc)) is not None:
                        raise closed from None
                    if session.is_closed or is_session_closed(exc):
                        raise
                    logger.exception("Failed to invoke endpoint")
                    response = Response("Internal Server Error", status=500)

            async with (
                response_chunks(response) as chunks,
                aclosing(
                    _stream_response(session, request, response, chunks)
                ) as frames,
            ):
                async for frame in frames:
                    yield frame
                    del frame

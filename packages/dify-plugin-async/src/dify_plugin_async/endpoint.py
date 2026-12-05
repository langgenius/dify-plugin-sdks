import logging
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, AsyncIterable, Generator, Mapping

from pydantic import BaseModel, ConfigDict
from werkzeug import Request, Response
from werkzeug.exceptions import HTTPException
from werkzeug.routing import Map, Rule

from .declarations import declaration, implementation
from .http_message import collect_body, decode_request, response_chunks
from .session import Session

logger = logging.getLogger(__name__)


class Endpoint(ABC):
    def __init__(self, session: Session) -> None:
        self.session = session

    @abstractmethod
    async def _invoke(
        self, r: Request, values: Mapping, settings: Mapping
    ) -> Response: ...

    async def invoke(self, r: Request, values: Mapping, settings: Mapping) -> Response:
        return await self._invoke(r, values, settings)


class EndpointInvokeRequest(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    settings: dict
    raw_http_request: str


class Endpoints:
    def __init__(self) -> None:
        self.routes = Map()

    def load(self, entry: dict) -> list[str]:
        paths = []
        for item in entry.get("endpoints", []):
            route = declaration(item) if isinstance(item, str) else item
            cls = implementation([route["extra"]["python"]["source"]], Endpoint)
            path = route["path"]
            self.routes.add(Rule(path, methods=[route["method"]], endpoint=cls))
            paths.append(path)
        return paths

    async def dispatch(
        self, session: Session, data: dict
    ) -> AsyncGenerator[dict, None]:
        call = EndpointInvokeRequest.model_validate(data)
        with decode_request(call.raw_http_request) as request:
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
                except Exception:
                    logger.exception("Failed to invoke endpoint")
                    response = Response("Internal Server Error", status=500)

            async with response_chunks(response) as chunks:
                head = {
                    "status": response.status_code,
                    "headers": dict(response.headers.items()),
                }
                if isinstance(response.response, AsyncIterable | Generator):
                    yield head
                    async for chunk in chunks:
                        yield {"result": chunk.hex()}
                else:
                    body = await collect_body(
                        chunks, session.config.MAX_OUTPUT_FRAME_BYTES
                    )
                    yield {**head, "result": body.hex()}

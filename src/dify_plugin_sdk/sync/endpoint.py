from abc import abstractmethod
from collections.abc import Mapping
from typing import Any

from werkzeug import Request, Response

from ..declarations import SyncPlugin
from ..endpoint import Endpoint as AsyncEndpoint
from ..http_message import run_sync_response
from .session import Session, sync_session


class Endpoint(SyncPlugin):
    def __init__(self, session: Session) -> None:
        self.session = session

    @abstractmethod
    def _invoke(
        self, r: Request, values: Mapping[str, Any], settings: Mapping[str, Any]
    ) -> Response: ...

    def invoke(
        self, r: Request, values: Mapping[str, Any], settings: Mapping[str, Any]
    ) -> Response:
        return self._invoke(r, values, settings)

    @classmethod
    def _as_async(cls) -> type[AsyncEndpoint]:
        class Adapter(AsyncEndpoint):
            async def _invoke(
                self, r: Request, values: Mapping[str, Any], settings: Mapping[str, Any]
            ) -> Response:
                return await run_sync_response(
                    lambda: cls(sync_session(self.session)).invoke(r, values, settings)
                )

        return Adapter

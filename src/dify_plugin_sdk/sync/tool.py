from abc import abstractmethod
from collections.abc import AsyncGenerator, Iterator
from functools import cached_property
from typing import Any

from ..declarations import SyncPlugin
from ..invoke_message import InvokeMessage
from ..tool import Tool as AsyncTool
from ..tool import ToolProvider as AsyncToolProvider
from ..tool import _ToolBase
from ..tool_schema import CredentialCheckResult, ParameterOption, ToolParameter
from ._bridge import run_sync, stream_sync
from .oauth import OAuthAdapter, OAuthProvider
from .session import Session, sync_parameters, sync_session


class Tool(_ToolBase[Session], SyncPlugin):
    @abstractmethod
    def _invoke(self, tool_parameters: dict[str, Any]) -> Iterator[InvokeMessage]: ...

    def invoke(self, tool_parameters: dict[str, Any]) -> Iterator[InvokeMessage]:
        config = self._session.config if self._session else None
        values = self._convert_parameters(tool_parameters, config)
        return self._invoke(sync_parameters(values))

    def _get_runtime_parameters(self) -> list[ToolParameter]:
        return []

    @classmethod
    def has_runtime_parameters(cls) -> bool:
        return cls._get_runtime_parameters is not Tool._get_runtime_parameters

    def get_runtime_parameters(self) -> list[ToolParameter]:
        return self._get_runtime_parameters()

    def fetch_parameter_options(self, parameter: str) -> list[ParameterOption]:
        return self._fetch_parameter_options(parameter)

    def _fetch_parameter_options(self, parameter: str) -> list[ParameterOption]:
        msg = (
            "This plugin should implement `_fetch_parameter_options` method "
            "to enable dynamic select parameter"
        )
        raise NotImplementedError(msg)

    @classmethod
    def _as_async(cls) -> type[AsyncTool]:
        class Adapter(AsyncTool):
            has_runtime_parameters = cls.has_runtime_parameters

            def _sync(self) -> Tool:
                session = sync_session(self._session) if self._session else None
                return cls(self.runtime, session)

            def _invoke(
                self, tool_parameters: dict[str, Any]
            ) -> AsyncGenerator[InvokeMessage, None]:
                return stream_sync(lambda: self._sync().invoke(tool_parameters))

            # The synchronous entry point already converts the parameters.
            invoke = _invoke

            async def _get_runtime_parameters(self) -> list[ToolParameter]:
                return await run_sync(lambda: self._sync().get_runtime_parameters())

            async def _fetch_parameter_options(
                self, parameter: str
            ) -> list[ParameterOption]:
                return await run_sync(
                    lambda: self._sync().fetch_parameter_options(parameter)
                )

        return Adapter


class ToolProvider(OAuthProvider, SyncPlugin):
    def validate_credentials(
        self, credentials: dict[str, Any]
    ) -> CredentialCheckResult | dict[str, object] | None:
        return self._validate_credentials(credentials)

    def _validate_credentials(
        self, credentials: dict[str, Any]
    ) -> CredentialCheckResult | dict[str, object] | None:
        msg = "The tool you are using does not support credentials validation"
        raise NotImplementedError(msg)

    @classmethod
    def _as_async(cls) -> type[AsyncToolProvider]:
        class Adapter(OAuthAdapter[ToolProvider], AsyncToolProvider):
            @cached_property
            def _sync(self) -> ToolProvider:
                return cls()

            async def _validate_credentials(
                self, credentials: dict[str, Any]
            ) -> CredentialCheckResult | dict[str, object] | None:
                return await run_sync(
                    lambda: self._sync.validate_credentials(credentials)
                )

        return Adapter

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Self

from .file import file_parameter
from .invoke_message import InvokeMessage, LogMetadata, ToolMessage
from .oauth import DynamicSelect, OAuthProvider
from .tool_schema import (
    CredentialCheckResult,
    CredentialType,
    ToolParameter,
    ToolSelector,
)

if TYPE_CHECKING:
    from .session import Session


@dataclass(frozen=True, slots=True)
class ToolRuntime:
    credentials: dict
    credential_type: CredentialType
    user_id: str | None
    session_id: str | None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "credential_type", CredentialType(self.credential_type)
        )


def _tool_parameter(value: object, timeout: float | None) -> object:
    items = value if isinstance(value, list) else [value]
    if not items or not isinstance(items[0], dict):
        return value
    identity = items[0].get("dify_model_identity")
    if not isinstance(identity, str) or identity not in {
        "__dify__file__",
        "__dify__tool_selector__",
    }:
        return value
    if not all(
        isinstance(item, dict) and item.get("dify_model_identity") == identity
        for item in items
    ):
        return value
    if identity == "__dify__file__":
        parsed = [file_parameter(item, timeout) for item in items]
    else:
        parsed = [ToolSelector.model_validate(item) for item in items]
    return parsed if isinstance(value, list) else parsed[0]


class ToolLike[T: InvokeMessage]:
    response_type: type[T]

    @staticmethod
    def _convert_parameters(parameters: dict, timeout: float | None) -> dict:
        return {
            name: _tool_parameter(value, timeout) for name, value in parameters.items()
        }

    def create_text_message(self, text: str) -> T:
        return self.response_type(type="text", message={"text": text})

    def create_json_message(self, json: Mapping | list) -> T:
        return self.response_type(type="json", message={"json_object": json})

    def create_blob_message(self, blob: bytes, meta: dict | None = None) -> T:
        return self.response_type(
            type="blob", message=InvokeMessage.BlobMessage(blob=blob), meta=meta
        )

    def create_image_message(self, image_url: str) -> T:
        return self.response_type(type="image", message={"text": image_url})

    def create_link_message(self, link: str) -> T:
        return self.response_type(type="link", message={"text": link})

    def create_variable_message(self, variable_name: str, variable_value: object) -> T:
        return self.response_type(
            type="variable",
            message={"variable_name": variable_name, "variable_value": variable_value},
        )

    def create_stream_variable_message(
        self, variable_name: str, variable_value: str
    ) -> T:
        return self.response_type(
            type="variable",
            message={
                "variable_name": variable_name,
                "variable_value": variable_value,
                "stream": True,
            },
        )

    def create_log_message(
        self,
        label: str,
        data: Mapping[str, Any],
        status: InvokeMessage.LogMessage.LogStatus
        | str = InvokeMessage.LogMessage.LogStatus.SUCCESS,
        parent: InvokeMessage | None = None,
        metadata: Mapping[LogMetadata, Any] | None = None,
    ) -> T:
        parent_id = (
            parent.message.id
            if parent and isinstance(parent.message, InvokeMessage.LogMessage)
            else None
        )
        return self.response_type(
            type="log",
            message={
                "label": label,
                "status": status,
                "data": data,
                "parent_id": parent_id,
                "metadata": metadata,
            },
        )

    def finish_log_message(
        self,
        log: InvokeMessage,
        status: InvokeMessage.LogMessage.LogStatus
        | str = InvokeMessage.LogMessage.LogStatus.SUCCESS,
        error: str | None = None,
        data: Mapping[str, Any] | None = None,
        metadata: Mapping[LogMetadata, Any] | None = None,
    ) -> T:
        if not isinstance(log.message, InvokeMessage.LogMessage):
            msg = "Log message payload is required"
            raise TypeError(msg)
        return self.response_type(
            type="log",
            message={
                "id": log.message.id,
                "label": log.message.label,
                "parent_id": log.message.parent_id,
                "status": status,
                "error": error,
                "data": data or log.message.data,
                "metadata": metadata or log.message.metadata,
            },
        )

    def create_retriever_resource_message(
        self,
        retriever_resources: list[dict],
        context: str,
    ) -> T:
        return self.response_type(
            type="retriever_resources",
            message={"retriever_resources": retriever_resources, "context": context},
        )


class Tool(ToolLike[ToolMessage], DynamicSelect, ABC):
    response_type = ToolMessage

    def __init__(self, runtime: ToolRuntime, session: Session | None) -> None:
        self.runtime = runtime
        self._session = session

    @property
    def session(self) -> Session:
        if self._session is None:
            msg = "A tool constructed from credentials has no Dify session"
            raise RuntimeError(msg)
        return self._session

    @classmethod
    def from_credentials(cls, credentials: dict, user_id: str | None = None) -> Self:
        """Construct a tool for a provider's credential check."""
        return cls(
            ToolRuntime(credentials, CredentialType.API_KEY, user_id, None), None
        )

    @abstractmethod
    def _invoke(self, tool_parameters: dict) -> AsyncGenerator[InvokeMessage, None]: ...

    def invoke(self, tool_parameters: dict) -> AsyncGenerator[InvokeMessage, None]:
        timeout = self._session.config.HTTPX_TIMEOUT if self._session else None
        return self._invoke(self._convert_parameters(tool_parameters, timeout))

    async def _get_runtime_parameters(self) -> list[ToolParameter]:
        return []

    @classmethod
    def has_runtime_parameters(cls) -> bool:
        return cls._get_runtime_parameters is not Tool._get_runtime_parameters

    async def get_runtime_parameters(self) -> list[ToolParameter]:
        return await self._get_runtime_parameters()


class CredentialProvider(OAuthProvider, ABC):
    @abstractmethod
    async def validate_credentials(
        self, credentials: dict
    ) -> CredentialCheckResult | dict | None: ...


class ToolProviderCredentialValidationError(Exception):
    """Report a tool credential failure to Dify."""


class ToolProvider(CredentialProvider):
    """Validate credentials for a tool provider declaration."""

    async def validate_credentials(
        self, credentials: dict
    ) -> CredentialCheckResult | dict | None:
        return await self._validate_credentials(credentials)

    async def _validate_credentials(
        self, credentials: dict
    ) -> CredentialCheckResult | dict | None:
        msg = "The tool you are using does not support credentials validation"
        raise NotImplementedError(msg)

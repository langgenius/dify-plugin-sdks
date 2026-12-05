from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import aclosing
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Self

from pydantic import ValidationError

from .invoke_message import ToolMessage

if TYPE_CHECKING:
    from .session import Session


class ToolProviderType(StrEnum):
    BUILT_IN = "builtin"
    WORKFLOW = "workflow"
    API = "api"
    APP = "app"
    DATASET_RETRIEVAL = "dataset-retrieval"
    MCP = "mcp"

    @classmethod
    def value_of(cls, value: str) -> Self:
        return cls(value)


class ToolInvocation:
    def __init__(self, session: Session) -> None:
        self._session = session

    async def invoke_builtin_tool(
        self, provider: str, tool_name: str, parameters: dict[str, Any]
    ) -> AsyncGenerator[ToolMessage, None]:
        return await self.invoke(
            ToolProviderType.BUILT_IN, provider, tool_name, parameters
        )

    async def invoke_workflow_tool(
        self, provider: str, tool_name: str, parameters: dict[str, Any]
    ) -> AsyncGenerator[ToolMessage, None]:
        return await self.invoke(
            ToolProviderType.WORKFLOW, provider, tool_name, parameters
        )

    async def invoke_api_tool(
        self, provider: str, tool_name: str, parameters: dict[str, Any]
    ) -> AsyncGenerator[ToolMessage, None]:
        return await self.invoke(ToolProviderType.API, provider, tool_name, parameters)

    async def invoke(
        self,
        provider_type: ToolProviderType,
        provider: str,
        tool_name: str,
        parameters: dict[str, Any],
        credential_id: str | None = None,
    ) -> AsyncGenerator[ToolMessage, None]:
        payload = {
            "tool_type": provider_type.value,
            "provider": provider,
            "tool": tool_name,
            "tool_parameters": parameters,
        }
        if self._session.app_id:
            payload["app_id"] = self._session.app_id
        if credential_id is None:
            credentials = self._session.context.get("credentials", {})
            credential_id = (
                credentials.get("tool_credentials", {}).get(provider) or None
            )
        if credential_id is not None:
            payload["credential_id"] = credential_id
        return self._messages(payload)

    async def _messages(self, payload: dict) -> AsyncGenerator[ToolMessage, None]:
        async with aclosing(self._session.invoke("tool", payload)) as replies:
            async for reply in replies:
                try:
                    message = ToolMessage.model_validate(reply)
                except ValidationError as exc:
                    msg = f"Failed to parse response: {exc}"
                    raise Exception(msg) from exc
                yield message  # ruff: ignore[yield-in-context-manager-in-async-generator]

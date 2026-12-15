from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import aclosing
from enum import StrEnum
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field

from .invoke_message import ToolMessage, validated_replies

if TYPE_CHECKING:
    from .session import Session


class ToolProviderType(StrEnum):
    BUILT_IN = "builtin"
    WORKFLOW = "workflow"
    API = "api"
    APP = "app"
    DATASET_RETRIEVAL = "dataset-retrieval"
    MCP = "mcp"


class ToolInvocation(BaseModel):
    """Input to a tool call. Set credential_id to "" to skip the session default."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    provider_type: ToolProviderType
    provider: str = Field(min_length=1)
    tool_name: str = Field(min_length=1)
    parameters: dict[str, Any]
    credential_id: str | None = None


class _ToolRequest(TypedDict):
    tool_type: str
    provider: str
    tool: str
    tool_parameters: dict[str, Any]
    app_id: NotRequired[str]
    credential_id: NotRequired[str]


class ToolClient:
    def __init__(self, session: Session) -> None:
        self._session = session

    def stream(
        self, request: ToolInvocation
    ) -> aclosing[AsyncGenerator[ToolMessage, None]]:
        payload: _ToolRequest = {
            "tool_type": request.provider_type.value,
            "provider": request.provider,
            "tool": request.tool_name,
            "tool_parameters": request.parameters,
        }
        if self._session.app_id:
            payload["app_id"] = self._session.app_id
        credential_id = request.credential_id
        if credential_id is None:
            credentials = self._session.context.get("credentials") or {}
            tool_credentials = credentials.get("tool_credentials") or {}
            credential_id = tool_credentials.get(request.provider) or None
        if credential_id is not None:
            payload["credential_id"] = credential_id
        return aclosing(validated_replies(self._session, "tool", payload, ToolMessage))

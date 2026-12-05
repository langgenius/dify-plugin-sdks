import time
from collections.abc import AsyncGenerator, Iterator
from contextlib import aclosing
from typing import Any, Literal, Self

from pydantic import model_validator

from . import provider_actions
from .agent import Agents
from .datasource_actions import Datasources
from .declarations import ProviderCall, declaration, load_provider
from .endpoint import Endpoints
from .manifest import Manifest
from .model_actions import Models
from .session import Session
from .tool import Tool, ToolProvider, ToolProviderCredentialValidationError, ToolRuntime
from .tool_schema import CredentialCheckResult, CredentialType, ToolParameter
from .trigger import Triggers


class ToolGetRuntimeParametersRequest(ProviderCall):
    tool: str


class ToolInvokeRequest(ToolGetRuntimeParametersRequest):
    credential_type: CredentialType = CredentialType.API_KEY
    tool_parameters: dict


class ToolValidateCredentialsRequest(ProviderCall):
    credential_type: Literal["api_key", "oauth2"] | None = None
    result_format: Literal["detailed"] | None = None

    @model_validator(mode="after")
    def require_detailed_credential_type(self) -> Self:
        if self.result_format == "detailed" and self.credential_type is None:
            msg = "credential_type is required for detailed credential checks"
            raise ValueError(msg)
        return self


class Registration:
    def __init__(self) -> None:
        self.manifest = Manifest.model_validate(declaration("manifest.yaml"))
        self.tools: dict[str, dict[str, type[Tool]]] = {}
        self.providers: dict[str, type[ToolProvider]] = {}
        self.oauth_tools: set[str] = set()
        self.models = Models()
        self.datasources = Datasources()
        self.triggers = Triggers()
        self.agents = Agents()
        self.endpoints = Endpoints()
        self._installed: list[str] = []
        paths = self.manifest.plugins
        for kind, sources, load in (
            ("tool", paths.tools, self._load_tool),
            ("model", paths.models, self.models.load),
            ("endpoint", paths.endpoints, self.endpoints.load),
            ("agent", paths.agent_strategies, self.agents.load),
            (None, paths.datasources, self.datasources.load),
            ("trigger provider", paths.triggers, self.triggers.load),
        ):
            for path in sources:
                name = load(declaration(path))
                if kind is not None:
                    self._installed.append(f"Installed {kind}: {name}")

    def _load_tool(self, entry: dict) -> str:
        name = entry["identity"]["name"]
        self.providers[name], self.tools[name] = load_provider(
            entry, "tools", ToolProvider, Tool
        )
        if entry.get("oauth_schema") is not None:
            self.oauth_tools.add(name)
        else:
            self.oauth_tools.discard(name)
        return name

    def startup_messages(self) -> Iterator[dict]:
        yield self.manifest.model_dump(mode="json")
        for message in self._installed:
            yield {
                "event": "log",
                "data": {
                    "level": "INFO",
                    "message": message,
                    "timestamp": time.time(),
                },
            }

    def dispatch(
        self, session: Session, data: dict[str, Any]
    ) -> AsyncGenerator[dict, None]:
        match data.get("type"):
            case "model":
                handler = self.models.dispatch
            case "datasource":
                handler = self.datasources.dispatch
            case "trigger":
                handler = self.triggers.dispatch
            case "agent_strategy":
                handler = self.agents.dispatch
            case "endpoint" if data.get("action") == "invoke_endpoint":
                handler = self.endpoints.dispatch
            case "oauth" | "dynamic_parameter":
                return provider_actions.dispatch(self, session, data)
            case _:
                handler = self._dispatch_tool
        return handler(session, data)

    def _tool_type(self, provider: str, name: str) -> type[Tool]:
        tool = self.tools.get(provider, {}).get(name)
        if tool is None:
            msg = f"Tool `{name}` not found for provider `{provider}`"
            raise ValueError(msg)
        return tool

    async def _dispatch_tool(
        self, session: Session, data: dict[str, Any]
    ) -> AsyncGenerator[dict, None]:
        match data.get("type"), data.get("action"):
            case "tool", "invoke_tool":
                request = ToolInvokeRequest.model_validate(data)
                if request.provider not in self.providers:
                    msg = f"Provider `{request.provider}` not found"
                    raise ValueError(msg)
                tool = self._tool_type(request.provider, request.tool)
                runtime = ToolRuntime(
                    request.credentials,
                    request.credential_type,
                    request.user_id,
                    session.session_id,
                )
                async with aclosing(
                    tool(runtime, session).invoke(request.tool_parameters)
                ) as messages:
                    async for message in messages:
                        for frame in message.frames():
                            yield frame
            case "tool", "get_tool_runtime_parameters":
                request = ToolGetRuntimeParametersRequest.model_validate(data)
                tool = self._tool_type(request.provider, request.tool)
                if not tool.has_runtime_parameters():
                    msg = f"Tool `{request.tool}` does not implement runtime parameters"
                    raise ValueError(msg)
                runtime = ToolRuntime(
                    request.credentials,
                    CredentialType.API_KEY,
                    request.user_id,
                    session.session_id,
                )
                parameters = await tool(runtime, session).get_runtime_parameters()
                yield {
                    "parameters": [
                        ToolParameter.model_validate(value).model_dump(
                            mode="json", by_alias=True
                        )
                        for value in parameters
                    ]
                }
            case "tool", "validate_tool_credentials":
                request = ToolValidateCredentialsRequest.model_validate(data)
                provider = self.providers.get(request.provider)
                if provider is None:
                    msg = f"Provider `{request.provider}` not found"
                    raise ValueError(msg)
                reported = await provider().validate_credentials(request.credentials)
                result = (
                    CredentialCheckResult(
                        status="valid", reason_code=None, retryable=False
                    )
                    if reported is None
                    else CredentialCheckResult.model_validate(reported)
                )
                if request.result_format == "detailed":
                    yield result.model_dump(mode="json")
                elif result.status == "valid":
                    yield {"result": True}
                else:
                    raise ToolProviderCredentialValidationError(
                        result.reason_code or result.status
                    )

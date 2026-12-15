from collections.abc import AsyncGenerator
from typing import Any, Literal, Self

from pydantic import model_validator

from .declarations import ProviderCall, ProviderRegistry
from .provider_actions import ParameterOptionsRequest
from .session import Session
from .tool import Tool, ToolProvider, ToolProviderCredentialValidationError, ToolRuntime
from .tool_schema import CredentialCheckResult, CredentialType, ToolParameter
from .workers import closing_stream


class ToolGetRuntimeParametersRequest(ProviderCall):
    tool: str


class ToolInvokeRequest(ToolGetRuntimeParametersRequest):
    credential_type: CredentialType = CredentialType.API_KEY
    tool_parameters: dict[str, Any]


class ToolValidateCredentialsRequest(ProviderCall):
    credential_type: Literal["api_key", "oauth2"] | None = None
    result_format: Literal["detailed"] | None = None

    @model_validator(mode="after")
    def require_detailed_credential_type(self) -> Self:
        if self.result_format == "detailed" and self.credential_type is None:
            msg = "credential_type is required for detailed credential checks"
            raise ValueError(msg)
        return self


def _runtime(
    session: Session,
    call: ProviderCall,
    credential_type: CredentialType = CredentialType.API_KEY,
) -> ToolRuntime:
    return ToolRuntime(
        call.credentials, credential_type, call.user_id, session.session_id
    )


class Tools(ProviderRegistry[ToolProvider, Tool]):
    def load(self, entry: dict[str, Any]) -> str:
        return self._register(entry, "tools", ToolProvider, Tool)

    def _provider(self, name: str) -> type[ToolProvider]:
        provider = self._providers.get(name)
        if provider is None:
            msg = f"Provider `{name}` not found"
            raise ValueError(msg)
        return provider.provider

    def _tool_type(self, provider: str, name: str) -> type[Tool]:
        tool = self._member(provider, name, Tool)
        if tool is None:
            msg = f"Tool `{name}` not found for provider `{provider}`"
            raise ValueError(msg)
        return tool

    def option_target(
        self, session: Session, request: ParameterOptionsRequest
    ) -> Tool | None:
        tool = self._member(request.provider, request.provider_action, Tool)
        return tool(_runtime(session, request), session) if tool is not None else None

    async def dispatch(
        self, session: Session, data: dict[str, Any]
    ) -> AsyncGenerator[dict[str, Any], None]:
        match data.get("action"):
            case "invoke_tool":
                request = ToolInvokeRequest.model_validate(data)
                self._provider(request.provider)
                tool = self._tool_type(request.provider, request.tool)
                runtime = _runtime(session, request, request.credential_type)
                async with closing_stream(
                    tool(runtime, session).invoke(request.tool_parameters)
                ) as messages:
                    async for message in messages:
                        for frame in session.frames.message_frames(
                            message,
                            chunked=message.type is message.MessageType.BLOB,
                        ):
                            yield frame
                            del frame
                        del message
            case "get_tool_runtime_parameters":
                request = ToolGetRuntimeParametersRequest.model_validate(data)
                tool = self._tool_type(request.provider, request.tool)
                if not tool.has_runtime_parameters():
                    msg = f"Tool `{request.tool}` does not implement runtime parameters"
                    raise ValueError(msg)
                runtime = _runtime(session, request)
                parameters = await tool(runtime, session).get_runtime_parameters()
                yield {
                    "parameters": [
                        ToolParameter.model_validate(value).model_dump(
                            mode="json", by_alias=True
                        )
                        for value in parameters
                    ]
                }
            case "validate_tool_credentials":
                request = ToolValidateCredentialsRequest.model_validate(data)
                provider = self._provider(request.provider)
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

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from .tool_schema import AuthReasonCode

if TYPE_CHECKING:
    from werkzeug import Request

    from .tool_schema import ParameterOption


class OAuthCredentials(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    metadata: dict[str, Any] = Field(default_factory=dict)
    credentials: dict[str, Any]
    expires_at: int = -1


class ToolOAuthCredentials(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    credentials: dict[str, Any]
    expires_at: int | None = -1


class TriggerOAuthCredentials(ToolOAuthCredentials):
    """Credentials returned by a trigger's OAuth callback."""


class DatasourceOAuthCredentials(ToolOAuthCredentials):
    name: str | None = None
    avatar_url: str | None = None


class OAuthRevokeResult(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    status: Literal["revoked", "unsupported", "temporarily_unavailable", "failed"]
    reason_code: AuthReasonCode | None
    retryable: StrictBool


class ToolProviderOAuthError(Exception):
    """A tool provider could not complete the OAuth operation."""


class DatasourceOAuthError(Exception):
    """A datasource provider could not complete the OAuth operation."""


def _credentials(result: OAuthCredentials | ToolOAuthCredentials) -> OAuthCredentials:
    if isinstance(result, OAuthCredentials):
        return result
    return OAuthCredentials(
        metadata={"avatar_url": result.avatar_url, "name": result.name}
        if isinstance(result, DatasourceOAuthCredentials)
        else {},
        credentials=result.credentials,
        expires_at=-1 if result.expires_at is None else result.expires_at,
    )


class OAuthProvider:
    _oauth_kind: ClassVar[str] = "tool"

    def _unsupported_oauth(self, hook: str) -> str:
        kind = self._oauth_kind
        if kind == "datasource":
            if hook != "_oauth_refresh_credentials":
                return "This method should be implemented by a subclass"
            kind = "tool"
        return (
            f"The {kind} you are using does not support OAuth, "
            f"please implement `{hook}` method"
        )

    async def oauth_get_authorization_url(
        self, redirect_uri: str, system_credentials: Mapping[str, Any]
    ) -> str:
        return await self._oauth_get_authorization_url(redirect_uri, system_credentials)

    async def _oauth_get_authorization_url(
        self, redirect_uri: str, system_credentials: Mapping[str, Any]
    ) -> str:
        del redirect_uri, system_credentials
        msg = self._unsupported_oauth("_oauth_get_authorization_url")
        raise NotImplementedError(msg)

    async def oauth_get_credentials(
        self, redirect_uri: str, system_credentials: Mapping[str, Any], request: Request
    ) -> OAuthCredentials:
        result = await self._oauth_get_credentials(
            redirect_uri, system_credentials, request
        )
        return _credentials(result)

    async def _oauth_get_credentials(
        self, redirect_uri: str, system_credentials: Mapping[str, Any], request: Request
    ) -> OAuthCredentials | ToolOAuthCredentials:
        del redirect_uri, system_credentials, request
        msg = self._unsupported_oauth("_oauth_get_credentials")
        raise NotImplementedError(msg)

    async def oauth_refresh_credentials(
        self,
        redirect_uri: str,
        system_credentials: Mapping[str, Any],
        credentials: Mapping[str, Any],
    ) -> OAuthCredentials | ToolOAuthCredentials:
        result = await self._oauth_refresh_credentials(
            redirect_uri, system_credentials, credentials
        )
        return _credentials(result)

    async def _oauth_refresh_credentials(
        self,
        redirect_uri: str,
        system_credentials: Mapping[str, Any],
        credentials: Mapping[str, Any],
    ) -> OAuthCredentials | ToolOAuthCredentials:
        del redirect_uri, system_credentials, credentials
        msg = self._unsupported_oauth("_oauth_refresh_credentials")
        raise NotImplementedError(msg)

    async def oauth_revoke_credentials(
        self, system_credentials: Mapping[str, Any], credentials: Mapping[str, Any]
    ) -> OAuthRevokeResult:
        return await self._oauth_revoke_credentials(system_credentials, credentials)

    async def _oauth_revoke_credentials(
        self, system_credentials: Mapping[str, Any], credentials: Mapping[str, Any]
    ) -> OAuthRevokeResult:
        msg = "Please implement `_oauth_revoke_credentials` to revoke OAuth credentials"
        raise NotImplementedError(msg)


class TriggerOAuthProvider(OAuthProvider):
    _oauth_kind = "trigger"

    async def oauth_get_authorization_url(
        self, redirect_uri: str, system_credentials: Mapping[str, Any]
    ) -> str:
        return await self._oauth_get_authorization_url(
            redirect_uri=redirect_uri, system_credentials=system_credentials
        )

    async def oauth_get_credentials(
        self, redirect_uri: str, system_credentials: Mapping[str, Any], request: Request
    ) -> OAuthCredentials:
        result = await self._oauth_get_credentials(
            redirect_uri=redirect_uri,
            system_credentials=system_credentials,
            request=request,
        )
        return OAuthCredentials(
            metadata=result.metadata if isinstance(result, OAuthCredentials) else {},
            credentials=result.credentials,
            expires_at=result.expires_at or -1,
        )

    async def oauth_refresh_credentials(
        self,
        redirect_uri: str,
        system_credentials: Mapping[str, Any],
        credentials: Mapping[str, Any],
    ) -> OAuthCredentials | ToolOAuthCredentials:
        return await self._oauth_refresh_credentials(
            redirect_uri=redirect_uri,
            system_credentials=system_credentials,
            credentials=credentials,
        )


class DynamicSelect:
    async def fetch_parameter_options(self, parameter: str) -> list[ParameterOption]:
        return await self._fetch_parameter_options(parameter)

    async def _fetch_parameter_options(self, parameter: str) -> list[ParameterOption]:
        msg = (
            "This plugin should implement `_fetch_parameter_options` method "
            "to enable dynamic select parameter"
        )
        raise NotImplementedError(msg)

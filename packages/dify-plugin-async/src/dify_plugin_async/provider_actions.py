from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import Field
from pydantic_core import to_jsonable_python

from .declarations import ProviderCall, ProviderRequest
from .http_message import pop_request
from .tool_schema import CredentialType

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from .datasource_actions import Datasources
    from .oauth import OAuthProvider
    from .session import Session
    from .tool_actions import Tools
    from .trigger import Triggers


class OAuthGetAuthorizationUrlRequest(ProviderRequest):
    redirect_uri: str
    system_credentials: dict[str, Any]


class OAuthGetCredentialsRequest(OAuthGetAuthorizationUrlRequest):
    raw_http_request: str


class OAuthRefreshCredentialsRequest(OAuthGetAuthorizationUrlRequest):
    credentials: dict[str, Any]


class OAuthRevokeCredentialsRequest(ProviderCall):
    system_credentials: dict[str, Any] = Field(default_factory=dict)


class ParameterOptionsRequest(ProviderCall):
    credential_type: CredentialType = CredentialType.UNAUTHORIZED
    provider_action: str
    parameter: str


_OAUTH_REQUESTS = {
    "get_authorization_url": OAuthGetAuthorizationUrlRequest,
    "get_credentials": OAuthGetCredentialsRequest,
    "refresh_credentials": OAuthRefreshCredentialsRequest,
    "revoke_credentials": OAuthRevokeCredentialsRequest,
}


@dataclass(slots=True)
class ProviderActions:
    triggers: Triggers
    tools: Tools
    datasources: Datasources

    def _oauth_provider(self, session: Session, name: str) -> OAuthProvider:
        provider = self.triggers.oauth_provider(name, session)
        if provider is None:
            provider = self.tools.oauth_provider(name)
        if provider is None:
            provider = self.datasources.oauth_provider(name)
        if provider is None:
            msg = f"Provider `{name}` does not support OAuth"
            raise ValueError(msg)
        return provider

    async def oauth(
        self, session: Session, data: dict[str, Any]
    ) -> AsyncGenerator[dict[str, Any], None]:
        action = data.get("action")
        if (
            not isinstance(action, str)
            or (schema := _OAUTH_REQUESTS.get(action)) is None
        ):
            return
        request = schema.model_validate(data)
        del data
        provider = self._oauth_provider(session, request.provider)
        if isinstance(request, OAuthRevokeCredentialsRequest):
            result = await provider.oauth_revoke_credentials(
                system_credentials=request.system_credentials,
                credentials=request.credentials,
            )
            yield result.model_dump(mode="json")
        elif isinstance(request, OAuthGetCredentialsRequest):
            with pop_request(request) as callback:
                credentials = await provider.oauth_get_credentials(
                    redirect_uri=request.redirect_uri,
                    system_credentials=request.system_credentials,
                    request=callback,
                )
            # Keep the daemon's keys even when the provider uses serialization aliases.
            yield {
                "metadata": credentials.metadata or {},
                "credentials": credentials.credentials,
                "expires_at": credentials.expires_at,
            }
        elif isinstance(request, OAuthRefreshCredentialsRequest):
            credentials = await provider.oauth_refresh_credentials(
                redirect_uri=request.redirect_uri,
                system_credentials=request.system_credentials,
                credentials=request.credentials,
            )
            yield {
                "credentials": credentials.credentials,
                "expires_at": credentials.expires_at,
            }
        else:
            url = await provider.oauth_get_authorization_url(
                redirect_uri=request.redirect_uri,
                system_credentials=request.system_credentials,
            )
            yield {"authorization_url": url}

    async def dynamic_parameter(
        self, session: Session, data: dict[str, Any]
    ) -> AsyncGenerator[dict[str, Any], None]:
        if data.get("action") != "fetch_parameter_options":
            return
        request = ParameterOptionsRequest.model_validate(data)
        target = self.triggers.option_target(session, request)
        if target is None:
            target = self.tools.option_target(session, request)
        if target is None:
            msg = "Cannot find the target to fetch parameter options"
            raise ValueError(msg)
        options = await target.fetch_parameter_options(parameter=request.parameter)
        yield {"options": to_jsonable_python(options, by_alias=True)}

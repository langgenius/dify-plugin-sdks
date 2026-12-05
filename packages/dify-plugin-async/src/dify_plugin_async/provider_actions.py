from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic_core import to_jsonable_python

from .http_message import decode_request
from .tool import ToolRuntime
from .tool_schema import CredentialType

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from .oauth import OAuthProvider
    from .registration import Registration
    from .session import Session


class _ProviderRequest(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    user_id: str
    provider: str


class OAuthGetAuthorizationUrlRequest(_ProviderRequest):
    redirect_uri: str
    system_credentials: dict[str, Any]


class OAuthGetCredentialsRequest(OAuthGetAuthorizationUrlRequest):
    raw_http_request: str


class OAuthRefreshCredentialsRequest(OAuthGetAuthorizationUrlRequest):
    credentials: dict[str, Any]


class OAuthRevokeCredentialsRequest(_ProviderRequest):
    system_credentials: dict[str, Any] = Field(default_factory=dict)
    credentials: dict[str, Any]


class DynamicParameterFetchParameterOptionsRequest(_ProviderRequest):
    credentials: dict[str, Any]
    credential_type: CredentialType = CredentialType.UNAUTHORIZED
    provider_action: str
    parameter: str


_OAUTH_REQUESTS = {
    "get_authorization_url": OAuthGetAuthorizationUrlRequest,
    "get_credentials": OAuthGetCredentialsRequest,
    "refresh_credentials": OAuthRefreshCredentialsRequest,
    "revoke_credentials": OAuthRevokeCredentialsRequest,
}


def _oauth_provider(
    registration: Registration, session: Session, name: str
) -> OAuthProvider:
    constructor = registration.triggers.oauth_provider(name, session)
    if constructor is not None:
        return constructor
    if name in registration.oauth_tools:
        return registration.providers[name]()
    datasource = registration.datasources.oauth_provider(name)
    if datasource is None:
        msg = f"Provider `{name}` does not support OAuth"
        raise ValueError(msg)
    return datasource


async def _oauth(
    registration: Registration,
    session: Session,
    request: OAuthGetAuthorizationUrlRequest | OAuthRevokeCredentialsRequest,
) -> dict:
    provider = _oauth_provider(registration, session, request.provider)
    if isinstance(request, OAuthRevokeCredentialsRequest):
        result = await provider.oauth_revoke_credentials(
            system_credentials=request.system_credentials,
            credentials=request.credentials,
        )
        return result.model_dump(mode="json")
    if isinstance(request, OAuthGetCredentialsRequest):
        with decode_request(request.raw_http_request) as callback:
            credentials = await provider.oauth_get_credentials(
                redirect_uri=request.redirect_uri,
                system_credentials=request.system_credentials,
                request=callback,
            )
        return to_jsonable_python(
            {
                "metadata": credentials.metadata or {},
                "credentials": credentials.credentials,
                "expires_at": credentials.expires_at,
            },
            by_alias=True,
        )
    if isinstance(request, OAuthRefreshCredentialsRequest):
        credentials = await provider.oauth_refresh_credentials(
            redirect_uri=request.redirect_uri,
            system_credentials=request.system_credentials,
            credentials=request.credentials,
        )
        return to_jsonable_python(
            {
                "credentials": credentials.credentials,
                "expires_at": credentials.expires_at,
            },
            by_alias=True,
        )
    url = await provider.oauth_get_authorization_url(
        redirect_uri=request.redirect_uri, system_credentials=request.system_credentials
    )
    return {"authorization_url": url}


async def _parameter_options(
    registration: Registration,
    session: Session,
    request: DynamicParameterFetchParameterOptionsRequest,
) -> dict:
    target = registration.triggers.option_target(
        request.provider,
        request.provider_action,
        session,
        request.credentials,
        request.credential_type,
    )
    if target is None:
        tool = registration.tools.get(request.provider, {}).get(request.provider_action)
        if tool is None:
            msg = "Cannot find the target to fetch parameter options"
            raise ValueError(msg)
        runtime = ToolRuntime(
            request.credentials,
            CredentialType.API_KEY,
            request.user_id,
            session.session_id,
        )
        target = tool(runtime, session)
    options = await target.fetch_parameter_options(parameter=request.parameter)
    return {"options": to_jsonable_python(options, by_alias=True)}


async def dispatch(
    registration: Registration, session: Session, data: dict[str, Any]
) -> AsyncGenerator[dict, None]:
    kind, action = data.get("type"), data.get("action")
    if kind == "dynamic_parameter" and action == "fetch_parameter_options":
        yield await _parameter_options(
            registration,
            session,
            DynamicParameterFetchParameterOptionsRequest.model_validate(data),
        )
    elif (
        kind == "oauth"
        and isinstance(action, str)
        and (schema := _OAUTH_REQUESTS.get(action))
    ):
        yield await _oauth(registration, session, schema.model_validate(data))

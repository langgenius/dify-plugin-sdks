"""The same provider hooks for exercising public stdio requests in both SDKs."""

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from functools import wraps

from pydantic import BaseModel, Field
from werkzeug import Request

RELEASE = os.environ["DIFY_TEST_PROVIDER_SDK"] == "0.11.1"

if RELEASE:
    from dify_plugin.entities import I18nObject, ParameterOption
    from dify_plugin.entities.oauth import (
        OAuthCredentials,
        OAuthRevokeResult,
        ToolOAuthCredentials,
        TriggerOAuthCredentials,
    )
    from dify_plugin.interfaces.tool import Tool, ToolProvider
else:
    from dify_plugin_async import (
        OAuthCredentials,
        OAuthRevokeResult,
        ParameterOption,
        Tool,
        ToolOAuthCredentials,
        ToolProvider,
        TriggerOAuthCredentials,
    )
    from dify_plugin_async.i18n import I18nObject


def _hook[**P, T](function: Callable[P, T]) -> Callable[P, T | Awaitable[T]]:
    if RELEASE:
        return function

    @wraps(function)
    async def execute(*args: P.args, **kwargs: P.kwargs) -> T:
        await asyncio.sleep(0)
        return function(*args, **kwargs)

    return execute


class Contact(BaseModel):
    email: str = Field(serialization_alias="emailAddress")


class IssuedCredentials(OAuthCredentials):
    credentials: dict = Field(serialization_alias="tokenSet")
    expires_at: int = Field(serialization_alias="expiresAt")
    local_cache_key: str = "local"


class Account(ToolProvider):
    if RELEASE:

        def oauth_get_credentials(
            self, *args: object, **kwargs: object
        ) -> IssuedCredentials:
            issued = super().oauth_get_credentials(*args, **kwargs)
            return IssuedCredentials(
                credentials=issued.credentials,
                metadata=issued.metadata,
                expires_at=issued.expires_at,
            )

    else:

        async def oauth_get_credentials(
            self, *args: object, **kwargs: object
        ) -> IssuedCredentials:
            issued = await super().oauth_get_credentials(*args, **kwargs)
            return IssuedCredentials(
                credentials=issued.credentials,
                metadata=issued.metadata,
                expires_at=issued.expires_at,
            )

    @_hook
    def _oauth_get_authorization_url(self, uri: str, system: dict, /) -> str:
        return uri + "?client=" + system["client_id"]

    @_hook
    def _oauth_get_credentials(
        self, uri: str, system: dict, callback: Request, /
    ) -> ToolOAuthCredentials:
        return ToolOAuthCredentials(
            credentials={
                "redirect": uri,
                "client": system["client_id"],
                "codes": callback.args.getlist("code"),
                "title": callback.headers["X-Title"],
                "contact": Contact(email="user@example.org"),
            },
            expires_at=0,
        )

    @_hook
    def _oauth_refresh_credentials(
        self, uri: str, system: dict, previous: dict, /
    ) -> IssuedCredentials:
        return IssuedCredentials(
            credentials={**previous, "client": system["client_id"], "redirect": uri},
            expires_at=-1,
        )

    @_hook
    def _oauth_revoke_credentials(
        self, system: dict, issued: dict, /
    ) -> OAuthRevokeResult:
        return OAuthRevokeResult(
            status="revoked" if issued and not system else "failed",
            reason_code=None,
            retryable=False,
        )


class TriggerProbe:
    @_hook
    def _oauth_get_authorization_url(
        self, *, redirect_uri: str, system_credentials: dict
    ) -> str:
        return f"{redirect_uri}?trigger={system_credentials['client_id']}"

    @_hook
    def _oauth_get_credentials(
        self, *, redirect_uri: str, system_credentials: dict, request: Request
    ) -> TriggerOAuthCredentials:
        return TriggerOAuthCredentials(
            credentials={
                "redirect": redirect_uri,
                "client": system_credentials["client_id"],
                "credential_type": self.runtime.credential_type.value,
                "stored": self.runtime.credentials,
            },
            expires_at=request.args.get("expiry", type=int),
        )

    @_hook
    def _oauth_refresh_credentials(
        self, *, redirect_uri: str, system_credentials: dict, credentials: dict
    ) -> TriggerOAuthCredentials:
        return TriggerOAuthCredentials(
            credentials={
                "redirect": redirect_uri,
                "client": system_credentials["client_id"],
            },
            expires_at=credentials["expiry"],
        )


class Catalog(Tool):
    @_hook
    def _fetch_parameter_options(self, name: str, /) -> list[ParameterOption]:
        context = [
            self.runtime.user_id,
            self.runtime.session_id,
            self.runtime.credential_type.value,
            self.runtime.credentials["catalog"],
            name,
        ]
        return [ParameterOption(value=42, label=I18nObject(en_us="/".join(context)))]

    if RELEASE:

        def _invoke(self, tool_parameters: dict) -> Iterator:
            yield self.create_text_message(tool_parameters["message"])

    else:

        async def _invoke(self, tool_parameters: dict) -> AsyncIterator:
            yield self.create_text_message(tool_parameters["message"])

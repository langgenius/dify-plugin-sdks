from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode

from werkzeug import Request

from dify_plugin_async.i18n import I18nObject
from dify_plugin_async.oauth import (
    OAuthCredentials,
    OAuthRevokeResult,
    TriggerOAuthCredentials,
)
from dify_plugin_async.tool_schema import CredentialType, ParameterOption
from dify_plugin_async.trigger import (
    Subscription,
    TriggerSubscriptionConstructor,
    UnsubscribeResult,
)


class ContractConstructor(TriggerSubscriptionConstructor):
    async def _validate_api_key(self, credentials: Mapping[str, Any]) -> None:
        if credentials.get("api_key") != "valid":
            msg = "invalid credentials"
            raise ValueError(msg)

    async def _oauth_get_authorization_url(
        self, redirect_uri: str, system_credentials: Mapping[str, Any]
    ) -> str:
        query = urlencode({
            "redirect_uri": redirect_uri,
            "client_id": system_credentials["client_id"],
        })
        return f"https://provider.invalid/authorize?{query}"

    async def _oauth_get_credentials(
        self, redirect_uri: str, system_credentials: Mapping[str, Any], request: Request
    ) -> TriggerOAuthCredentials:
        del redirect_uri, system_credentials
        return TriggerOAuthCredentials(
            credentials={
                "access_token": f"token-{request.args['code']}",
                "refresh_token": "refresh",
            }
        )

    async def _oauth_refresh_credentials(
        self,
        redirect_uri: str,
        system_credentials: Mapping[str, Any],
        credentials: Mapping[str, Any],
    ) -> OAuthCredentials:
        del redirect_uri, system_credentials
        return OAuthCredentials(
            credentials={**credentials, "access_token": "refreshed"}
        )

    async def _oauth_revoke_credentials(
        self, system_credentials: Mapping[str, Any], credentials: Mapping[str, Any]
    ) -> OAuthRevokeResult:
        del system_credentials, credentials
        return OAuthRevokeResult(status="revoked", reason_code=None, retryable=False)

    async def _fetch_parameter_options(
        self,
        parameter: str,
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> list[ParameterOption]:
        assert credentials == self.runtime.credentials
        assert credential_type is self.runtime.credential_type
        return [ParameterOption(value="echo", label=I18nObject(en_US=parameter))]

    async def _create_subscription(
        self,
        endpoint: str,
        parameters: Mapping[str, Any],
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> Subscription:
        assert credentials == self.runtime.credentials
        return Subscription(
            expires_at=100,
            endpoint=endpoint,
            parameters=parameters,
            properties={
                "external_id": "subscription",
                "credential_type": credential_type.value,
            },
        )

    async def _refresh_subscription(
        self,
        subscription: Subscription,
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> Subscription:
        assert credentials == self.runtime.credentials
        assert credential_type is self.runtime.credential_type
        return subscription.model_copy(update={"expires_at": 200})

    async def _delete_subscription(
        self,
        subscription: Subscription,
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> UnsubscribeResult:
        assert credential_type is self.runtime.credential_type
        return UnsubscribeResult(
            success=credentials.get("api_key") != "invalid",
            message=subscription.properties["external_id"],
        )

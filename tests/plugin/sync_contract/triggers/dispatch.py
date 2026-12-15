from collections.abc import Mapping
from urllib.parse import urlencode

from werkzeug import Request, Response

from dify_plugin_sdk import (
    CredentialType,
    EventDispatch,
    I18nObject,
    OAuthCredentials,
    OAuthRevokeResult,
    ParameterOption,
    Subscription,
    TriggerOAuthCredentials,
    UnsubscribeResult,
)
from dify_plugin_sdk.sync import Trigger, TriggerSubscriptionConstructor


class ContractTrigger(Trigger):
    def _dispatch_event(
        self, subscription: Subscription, request: Request
    ) -> EventDispatch:
        assert subscription.parameters is not None
        data = request.get_json()
        return EventDispatch(
            user_id=data["sender"],
            events=[subscription.parameters["event"]],
            response=Response("accepted", status=202),
            payload=data,
        )


class ContractConstructor(TriggerSubscriptionConstructor):
    def _validate_api_key(self, credentials: Mapping) -> None:
        assert credentials["api_key"] == "valid"

    def _oauth_get_authorization_url(
        self, redirect_uri: str, system_credentials: Mapping
    ) -> str:
        query = urlencode({
            "redirect_uri": redirect_uri,
            "client_id": system_credentials["client_id"],
        })
        return f"https://provider.invalid/authorize?{query}"

    def _oauth_get_credentials(
        self, redirect_uri: str, system_credentials: Mapping, request: Request
    ) -> TriggerOAuthCredentials:
        del redirect_uri, system_credentials
        return TriggerOAuthCredentials(
            credentials={
                "access_token": f"token-{request.args['code']}",
                "refresh_token": "refresh",
            }
        )

    def _oauth_refresh_credentials(
        self, redirect_uri: str, system_credentials: Mapping, credentials: Mapping
    ) -> OAuthCredentials:
        del redirect_uri, system_credentials
        return OAuthCredentials(
            credentials={**credentials, "access_token": "refreshed"}
        )

    def _oauth_revoke_credentials(
        self, system_credentials: Mapping, credentials: Mapping
    ) -> OAuthRevokeResult:
        del system_credentials, credentials
        return OAuthRevokeResult(status="revoked", reason_code=None, retryable=False)

    def _fetch_parameter_options(
        self, parameter: str, credentials: Mapping, credential_type: CredentialType
    ) -> list[ParameterOption]:
        assert credentials == self.runtime.credentials
        assert credential_type is self.runtime.credential_type
        return [ParameterOption(value="echo", label=I18nObject(en_US=parameter))]

    def _create_subscription(
        self,
        endpoint: str,
        parameters: Mapping,
        credentials: Mapping,
        credential_type: CredentialType,
    ) -> Subscription:
        assert credentials == self.runtime.credentials
        return Subscription(
            endpoint=endpoint,
            parameters=parameters,
            expires_at=100,
            properties={
                "external_id": "subscription",
                "credential_type": credential_type.value,
            },
        )

    def _refresh_subscription(
        self,
        subscription: Subscription,
        credentials: Mapping,
        credential_type: CredentialType,
    ) -> Subscription:
        assert credentials == self.runtime.credentials
        assert credential_type is self.runtime.credential_type
        return subscription.model_copy(update={"expires_at": 200})

    def _delete_subscription(
        self,
        subscription: Subscription,
        credentials: Mapping,
        credential_type: CredentialType,
    ) -> UnsubscribeResult:
        assert credential_type is self.runtime.credential_type
        return UnsubscribeResult(
            success=credentials == self.runtime.credentials,
            message=subscription.properties["external_id"],
        )

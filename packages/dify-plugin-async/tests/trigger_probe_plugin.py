from collections.abc import Mapping
from datetime import date
from typing import Any

from werkzeug import Request, Response

from dify_plugin_async.tool_schema import CredentialType
from dify_plugin_async.trigger import (
    Event,
    EventDispatch,
    EventIgnoreError,
    EventRuntime,
    Subscription,
    SubscriptionError,
    Trigger,
    TriggerProviderCredentialValidationError,
    TriggerRuntime,
    TriggerSubscriptionConstructor,
    TriggerValidationError,
    UnsubscribeResult,
    Variables,
)


def context(runtime: TriggerRuntime | EventRuntime) -> dict:
    return {
        "session": runtime.session.session_id,
        "credential_type": runtime.credential_type.value,
        "credentials": runtime.credentials,
    }


class WebhookDispatch(EventDispatch):
    local_cache_key: str = "private"


class WebhookVariables(Variables):
    local_cache_key: str = "private"


class Webhook(Trigger):
    async def _dispatch_event(
        self, subscription: Subscription, request: Request
    ) -> EventDispatch:
        if subscription.properties.get("reject"):
            msg = "invalid webhook"
            raise TriggerValidationError(msg)
        return WebhookDispatch(
            user_id=request.args["state"],
            events=["first", "second"],
            response=Response(
                b"\x00\xff" + request.get_data(),
                status=207,
                content_type="application/octet-stream",
                headers=[
                    ("Set-Cookie", "a=1"),
                    ("Set-Cookie", "b=2"),
                    ("X-Trace", "one"),
                    ("X-Trace", "two"),
                ],
            ),
            payload={
                "runtime": context(self.runtime),
                "day": date(2026, 1, 2),
                "path": request.path,
                "tag": request.args.getlist("tag"),
                "title": request.headers["X-Title"],
                "properties": subscription.properties,
            },
        )


class WebhookEvent(Event):
    async def _on_event(
        self,
        request: Request,
        parameters: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> Variables:
        if parameters.get("ignore"):
            raise EventIgnoreError
        if parameters.get("error"):
            msg = "event failed"
            raise ValueError(msg)
        return WebhookVariables(
            variables={
                "runtime": context(self.runtime),
                "day": date(2026, 1, 2),
                "subscription": self.runtime.subscription.model_dump(),
                "payload": payload,
                "parameters": parameters,
                "body": request.get_data().hex(),
                "title": request.headers["X-Title"],
            }
        )


class WebhookSubscriptions(TriggerSubscriptionConstructor):
    async def _validate_api_key(self, credentials: Mapping[str, Any]) -> None:
        assert self.runtime.credentials == credentials
        assert self.runtime.credential_type.value == "api-key"
        if not credentials.get("valid"):
            msg = "key rejected"
            raise TriggerProviderCredentialValidationError(msg)

    async def _create_subscription(
        self,
        endpoint: str,
        parameters: Mapping[str, Any],
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> Subscription:
        assert self.runtime.credentials == credentials
        assert self.runtime.credential_type is credential_type
        if parameters.get("busy"):
            msg = "retry later"
            raise SubscriptionError(
                msg, error_code="429", external_response={"retry": 1}
            )
        return Subscription(
            endpoint=endpoint, parameters=parameters, properties=context(self.runtime)
        )

    async def _refresh_subscription(
        self,
        subscription: Subscription,
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> Subscription:
        assert self.runtime.credentials == credentials
        assert self.runtime.credential_type is credential_type
        return subscription.model_copy(
            update={
                "expires_at": 1234,
                "properties": {
                    **subscription.properties,
                    "refresh": context(self.runtime),
                },
            }
        )

    async def _delete_subscription(
        self,
        subscription: Subscription,
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> UnsubscribeResult:
        assert self.runtime.credential_type is credential_type
        assert self.runtime.credentials == credentials
        return UnsubscribeResult(
            success=credentials.get("remove", True),
            message=subscription.properties.get("message"),
        )

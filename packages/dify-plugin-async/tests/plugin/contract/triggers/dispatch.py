from werkzeug import Request, Response

from dify_plugin_async.trigger import (
    EventDispatch,
    Subscription,
    Trigger,
    TriggerValidationError,
)

from .constructor import ContractConstructor

__all__ = ["ContractConstructor", "ContractTrigger"]


class ContractTrigger(Trigger):
    async def _dispatch_event(
        self, subscription: Subscription, request: Request
    ) -> EventDispatch:
        if subscription.properties.get("reject"):
            msg = "invalid webhook"
            raise TriggerValidationError(msg)
        data = request.get_json()
        return EventDispatch(
            user_id=data.get("sender", ""),
            events=["echo"],
            response=Response("accepted", status=202),
            payload=data,
        )

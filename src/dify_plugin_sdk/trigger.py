from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from werkzeug import Request, Response

from .declarations import (
    ProviderCall,
    ProviderRequest,
    implementation,
    implementations,
    load_members,
)
from .http_message import encode_response, pop_request, response_chunks
from .oauth import DynamicSelect, TriggerOAuthProvider
from .provider_actions import ParameterOptionsRequest
from .session import Session
from .tool_schema import CredentialType, ParameterOption


class Subscription(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    expires_at: int = -1
    endpoint: str
    parameters: Mapping[str, Any] | None = None
    properties: Mapping[str, Any] = Field(default_factory=dict)


class UnsubscribeResult(BaseModel):
    success: bool
    message: str | None = None


class EventDispatch(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, hide_input_in_errors=True)
    user_id: str = ""
    events: list[str] = Field(default_factory=list)
    response: Response
    payload: Mapping[str, Any] = Field(default_factory=dict)


class Variables(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    variables: Mapping[str, Any]


# Only the public dispatch fields belong on the wire, even for plugin subclasses.
_DISPATCH = TypeAdapter(EventDispatch)
_VARIABLES = TypeAdapter(Mapping[str, Any])


class TriggerError(Exception):
    """Report a trigger failure to Dify."""


class _SubscriptionOperationError(TriggerError):
    def __init__(
        self,
        message: str,
        error_code: str | None = None,
        external_response: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.external_response = external_response


class SubscriptionError(_SubscriptionOperationError):
    """The external service could not create or refresh a subscription."""


class UnsubscribeError(_SubscriptionOperationError):
    """The external service could not delete a subscription."""


class TriggerValidationError(TriggerError):
    """The webhook request failed validation."""


class TriggerProviderCredentialValidationError(TriggerError):
    """The trigger provider rejected its credentials."""


class TriggerDispatchError(TriggerError):
    """The provider could not dispatch the webhook."""


class TriggerProviderOAuthError(TriggerError):
    """The trigger provider reported an OAuth failure."""


class EventIgnoreError(TriggerError):
    """Finish an event invocation with cancelled=True."""


@dataclass(frozen=True, slots=True)
class TriggerRuntime:
    session: Session
    credential_type: CredentialType
    credentials: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class EventRuntime:
    session: Session
    credential_type: CredentialType
    subscription: Subscription
    credentials: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class TriggerSubscriptionConstructorRuntime(TriggerRuntime):
    """Credentials for a subscription operation in the current session."""


class Trigger(ABC):
    def __init__(self, runtime: TriggerRuntime) -> None:
        self.runtime = runtime

    async def dispatch_event(
        self, subscription: Subscription, request: Request
    ) -> EventDispatch:
        return await self._dispatch_event(subscription=subscription, request=request)

    @abstractmethod
    async def _dispatch_event(
        self, subscription: Subscription, request: Request
    ) -> EventDispatch: ...


class Event(DynamicSelect, ABC):
    def __init__(self, runtime: EventRuntime) -> None:
        self.runtime = runtime

    async def on_event(
        self,
        request: Request,
        parameters: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> Variables:
        return await self._on_event(
            request=request, parameters=parameters, payload=payload
        )

    @abstractmethod
    async def _on_event(
        self,
        request: Request,
        parameters: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> Variables: ...

    async def fetch_parameter_options(self, parameter: str) -> list[ParameterOption]:
        return await self._fetch_parameter_options(parameter=parameter)


class TriggerSubscriptionConstructor(TriggerOAuthProvider, ABC):
    def __init__(self, runtime: TriggerSubscriptionConstructorRuntime) -> None:
        self.runtime = runtime

    async def validate_api_key(self, credentials: Mapping[str, Any]) -> None:
        await self._validate_api_key(credentials=credentials)

    async def _validate_api_key(self, credentials: Mapping[str, Any]) -> None:
        msg = (
            "This plugin should implement `_validate_api_key` method "
            "to enable credentials validation"
        )
        raise NotImplementedError(msg)

    async def fetch_parameter_options(self, parameter: str) -> list[ParameterOption]:
        return await self._fetch_parameter_options(
            parameter=parameter,
            credentials=self.runtime.credentials or {},
            credential_type=self.runtime.credential_type,
        )

    async def _fetch_parameter_options(
        self,
        parameter: str,
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> list[ParameterOption]:
        msg = (
            "This plugin should implement `_fetch_parameter_options` method "
            "to enable dynamic select parameter"
        )
        raise NotImplementedError(msg)

    async def create_subscription(
        self,
        endpoint: str,
        parameters: Mapping[str, Any],
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> Subscription:
        return await self._create_subscription(
            endpoint=endpoint,
            parameters=parameters,
            credentials=credentials,
            credential_type=credential_type,
        )

    @abstractmethod
    async def _create_subscription(
        self,
        endpoint: str,
        parameters: Mapping[str, Any],
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> Subscription: ...

    async def refresh_subscription(
        self,
        subscription: Subscription,
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> Subscription:
        return await self._refresh_subscription(
            subscription=subscription,
            credentials=credentials,
            credential_type=credential_type,
        )

    @abstractmethod
    async def _refresh_subscription(
        self,
        subscription: Subscription,
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> Subscription: ...

    async def delete_subscription(
        self,
        subscription: Subscription,
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> UnsubscribeResult:
        return await self._delete_subscription(
            subscription=subscription,
            credentials=credentials,
            credential_type=credential_type,
        )

    @abstractmethod
    async def _delete_subscription(
        self,
        subscription: Subscription,
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> UnsubscribeResult: ...


class TriggerInvokeEventRequest(ProviderCall):
    event: str
    credential_type: CredentialType = CredentialType.API_KEY
    subscription: Subscription
    raw_http_request: str
    parameters: dict[str, Any]
    payload: dict[str, Any] = Field(default_factory=dict)


class TriggerDispatchEventRequest(ProviderRequest):
    subscription: Subscription
    credentials: dict[str, Any] | None
    credential_type: CredentialType | None
    raw_http_request: str


class TriggerSubscribeRequest(ProviderCall):
    credential_type: CredentialType
    endpoint: str
    parameters: dict[str, Any]


class TriggerRefreshRequest(ProviderCall):
    credential_type: CredentialType
    subscription: Subscription


@dataclass(slots=True)
class _Provider:
    handler: type[Trigger]
    constructor: type[TriggerSubscriptionConstructor] | None
    events: dict[str, type[Event]]
    supports_oauth: bool


class Triggers:
    def __init__(self) -> None:
        self.providers: dict[str, _Provider] = {}

    def load(self, entry: dict[str, Any]) -> str:
        name = entry["identity"]["name"]
        if name in self.providers:
            msg = f"Trigger provider `{name}` is already registered"
            raise ValueError(msg)
        source = entry["extra"]["python"]["source"]
        handler = implementation(source, Trigger)
        constructor = entry.get("subscription_constructor")
        constructor_source = source
        constructors = implementations(
            source, TriggerSubscriptionConstructor, include_imported=True
        )
        if not constructors and constructor and constructor.get("extra"):
            constructor_source = constructor["extra"]["python"]["source"]
            if constructor_source != source:
                constructors = implementations(
                    constructor_source,
                    TriggerSubscriptionConstructor,
                    include_imported=True,
                )
        if len(constructors) > 1:
            msg = (
                f"Multiple TriggerSubscriptionConstructor subclasses found "
                f"in {constructor_source}. Only a single implementation is supported."
            )
            raise ValueError(msg)
        if constructor is not None and not constructors:
            msg = (
                "Trigger subscription constructor configuration declared "
                f"but no implementation found in {constructor_source}."
            )
            raise ValueError(msg)

        self.providers[name] = _Provider(
            handler,
            constructors[0] if constructors else None,
            load_members(entry, "events", Event, reject_duplicates=True),
            constructor is not None and constructor.get("oauth_schema") is not None,
        )
        return name

    def _provider(self, name: str) -> _Provider:
        if name not in self.providers:
            msg = f"Trigger provider `{name}` not found"
            raise ValueError(msg)
        return self.providers[name]

    def _constructor(
        self, session: Session, call: ProviderCall, credential_type: CredentialType
    ) -> TriggerSubscriptionConstructor:
        constructor = self._provider(call.provider).constructor
        if constructor is None:
            msg = (
                f"Trigger provider `{call.provider}` does not define a "
                "subscription constructor"
            )
            raise ValueError(msg)
        return constructor(
            TriggerSubscriptionConstructorRuntime(
                session, credential_type, call.credentials
            )
        )

    def oauth_provider(
        self, provider: str, session: Session
    ) -> TriggerSubscriptionConstructor | None:
        entry = self.providers.get(provider)
        if entry and entry.supports_oauth and entry.constructor:
            return entry.constructor(
                TriggerSubscriptionConstructorRuntime(
                    session, CredentialType.UNAUTHORIZED
                )
            )
        return None

    def option_target(
        self, session: Session, request: ParameterOptionsRequest
    ) -> Event | TriggerSubscriptionConstructor | None:
        if request.provider_action == "provider":
            return self._constructor(session, request, request.credential_type)
        entry = self.providers.get(request.provider)
        event = entry.events.get(request.provider_action) if entry else None
        if event is None:
            return None
        return event(
            EventRuntime(
                session,
                request.credential_type,
                Subscription(endpoint="NO_SUBSCRIPTION"),
                request.credentials,
            )
        )

    async def dispatch(
        self, session: Session, data: dict[str, Any]
    ) -> AsyncGenerator[dict[str, Any], None]:
        match data.get("action"):
            case "invoke_trigger_event":
                call = TriggerInvokeEventRequest.model_validate(data)
                del data
                events = self._provider(call.provider).events
                if call.event not in events:
                    msg = (
                        f"Event `{call.event}` not found in provider `{call.provider}`"
                    )
                    raise ValueError(msg)
                event = events[call.event](
                    EventRuntime(
                        session,
                        call.credential_type,
                        call.subscription,
                        call.credentials,
                    )
                )
                with pop_request(call) as request:
                    try:
                        result = await event.on_event(
                            request=request,
                            parameters=call.parameters,
                            payload=call.payload,
                        )
                    except EventIgnoreError:
                        output = {"variables": {}, "cancelled": True}
                    else:
                        output = {
                            "variables": _VARIABLES.dump_python(
                                result.variables, mode="json"
                            ),
                            "cancelled": False,
                        }
                yield output
            case "dispatch_trigger_event":
                call = TriggerDispatchEventRequest.model_validate(data)
                del data
                handler = self._provider(call.provider).handler(
                    TriggerRuntime(
                        session,
                        call.credential_type or CredentialType.UNAUTHORIZED,
                        call.credentials,
                    )
                )
                with pop_request(call) as request:
                    dispatched = await handler.dispatch_event(
                        subscription=call.subscription, request=request
                    )
                    response = dispatched.response
                    try:
                        result = _DISPATCH.dump_python(
                            dispatched, mode="json", exclude={"response"}
                        )
                        result["response"] = ""
                        remaining = session.frames.remaining(result)
                    except BaseException:
                        async with response_chunks(response, encoded=True):
                            pass
                        raise
                    result["response"] = await encode_response(
                        response,
                        method=request.method,
                        max_frame_bytes=remaining,
                    )
                yield result
            case "validate_trigger_credentials":
                call = ProviderCall.model_validate(data)
                constructor = self._constructor(session, call, CredentialType.API_KEY)
                await constructor.validate_api_key(credentials=call.credentials)
                yield {"result": True}
            case (
                "subscribe_trigger"
                | "refresh_trigger"
                | "unsubscribe_trigger" as action
            ):
                call = (
                    TriggerSubscribeRequest
                    if action == "subscribe_trigger"
                    else TriggerRefreshRequest
                ).model_validate(data)
                constructor = self._constructor(session, call, call.credential_type)
                if isinstance(call, TriggerSubscribeRequest):
                    subscription = await constructor.create_subscription(
                        endpoint=call.endpoint,
                        parameters=call.parameters,
                        credentials=call.credentials,
                        credential_type=call.credential_type,
                    )
                else:
                    operation = (
                        constructor.delete_subscription
                        if action == "unsubscribe_trigger"
                        else constructor.refresh_subscription
                    )
                    subscription = await operation(
                        subscription=call.subscription,
                        credentials=call.credentials,
                        credential_type=call.credential_type,
                    )
                yield {"subscription": subscription.model_dump(mode="json")}

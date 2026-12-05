from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from werkzeug import Request, Response

from .declarations import ProviderCall, declaration, implementation, implementations
from .http_message import decode_request, encode_response
from .oauth import DynamicSelect, TriggerOAuthProvider
from .session import Session
from .tool_schema import CredentialType, ParameterOption

_JSON_MAPPING = TypeAdapter(Mapping[str, Any])


class Subscription(BaseModel):
    expires_at: int = -1
    endpoint: str
    parameters: Mapping[str, Any] | None = None
    properties: Mapping[str, Any] = Field(default_factory=dict)


class UnsubscribeResult(BaseModel):
    success: bool
    message: str | None = None


class EventDispatch(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    user_id: str = ""
    events: list[str] = Field(default_factory=list)
    response: Response
    payload: Mapping[str, Any] = Field(default_factory=dict)


class Variables(BaseModel):
    variables: Mapping[str, Any]


class TriggerError(Exception):
    """Report a trigger failure to Dify."""


class _SubscriptionOperationError(TriggerError):
    def __init__(
        self,
        message: str,
        error_code: str | None = None,
        external_response: dict | None = None,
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
    parameters: dict
    payload: dict = Field(default_factory=dict)


class TriggerDispatchEventRequest(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    provider: str
    subscription: Subscription
    credentials: dict | None
    credential_type: CredentialType | None
    raw_http_request: str
    user_id: str


class TriggerSubscribeRequest(ProviderCall):
    credential_type: CredentialType
    endpoint: str
    parameters: dict


class TriggerRefreshRequest(ProviderCall):
    credential_type: CredentialType
    subscription: Subscription


class TriggerUnsubscribeRequest(TriggerRefreshRequest):
    """Delete an existing subscription."""


class TriggerValidateProviderCredentialsRequest(ProviderCall):
    """Validate an API key for subscriptions."""


@dataclass(slots=True)
class _Provider:
    handler: type[Trigger]
    constructor: type[TriggerSubscriptionConstructor] | None
    events: dict[str, type[Event]]
    supports_oauth: bool


class Triggers:
    def __init__(self) -> None:
        self.providers: dict[str, _Provider] = {}

    def load(self, entry: dict) -> str:
        name = entry["identity"]["name"]
        if name in self.providers:
            msg = f"Trigger provider `{name}` is already registered"
            raise ValueError(msg)
        source = entry["extra"]["python"]["source"]
        handler = implementation([source], Trigger)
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

        events = {}
        for path in entry.get("events", []):
            event = declaration(path)
            event_name = event["identity"]["name"]
            if event_name in events:
                msg = (
                    f"Event `{event_name}` is already registered for provider `{name}`"
                )
                raise ValueError(msg)
            events[event_name] = implementation(
                [event["extra"]["python"]["source"]], Event
            )
        self.providers[name] = _Provider(
            handler,
            constructors[0] if constructors else None,
            events,
            constructor is not None and constructor.get("oauth_schema") is not None,
        )
        return name

    def _provider(self, name: str) -> _Provider:
        if name not in self.providers:
            msg = f"Trigger provider `{name}` not found"
            raise ValueError(msg)
        return self.providers[name]

    def _constructor(
        self, provider: str, runtime: TriggerSubscriptionConstructorRuntime
    ) -> TriggerSubscriptionConstructor:
        constructor = self._provider(provider).constructor
        if constructor is None:
            msg = (
                f"Trigger provider `{provider}` does not define a "
                "subscription constructor"
            )
            raise ValueError(msg)
        return constructor(runtime)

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
        self,
        provider: str,
        action: str,
        session: Session,
        credentials: dict,
        credential_type: CredentialType,
    ) -> Event | TriggerSubscriptionConstructor | None:
        if action == "provider":
            return self._constructor(
                provider,
                TriggerSubscriptionConstructorRuntime(
                    session, credential_type, credentials
                ),
            )
        entry = self.providers.get(provider)
        if entry and action in entry.events:
            return entry.events[action](
                EventRuntime(
                    session,
                    credential_type,
                    Subscription(endpoint="NO_SUBSCRIPTION"),
                    credentials,
                )
            )
        return None

    async def dispatch(
        self, session: Session, data: dict
    ) -> AsyncGenerator[dict, None]:
        match data.get("action"):
            case "invoke_trigger_event":
                call = TriggerInvokeEventRequest.model_validate(data)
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
                with decode_request(call.raw_http_request) as request:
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
                            "variables": _JSON_MAPPING.dump_python(
                                result.variables, mode="json"
                            ),
                            "cancelled": False,
                        }
                yield output
            case "dispatch_trigger_event":
                call = TriggerDispatchEventRequest.model_validate(data)
                handler = self._provider(call.provider).handler(
                    TriggerRuntime(
                        session,
                        call.credential_type or CredentialType.UNAUTHORIZED,
                        call.credentials,
                    )
                )
                with decode_request(call.raw_http_request) as request:
                    dispatched = await handler.dispatch_event(
                        subscription=call.subscription, request=request
                    )
                    response = await encode_response(
                        dispatched.response,
                        max_frame_bytes=session.config.MAX_OUTPUT_FRAME_BYTES,
                    )
                yield {
                    "user_id": dispatched.user_id,
                    "events": dispatched.events,
                    "response": response,
                    "payload": _JSON_MAPPING.dump_python(
                        dispatched.payload, mode="json"
                    ),
                }
            case "validate_trigger_credentials":
                call = TriggerValidateProviderCredentialsRequest.model_validate(data)
                constructor = self._constructor(
                    call.provider,
                    TriggerSubscriptionConstructorRuntime(
                        session, CredentialType.API_KEY, call.credentials
                    ),
                )
                await constructor.validate_api_key(credentials=call.credentials)
                yield {"result": True}
            case (
                "subscribe_trigger"
                | "refresh_trigger"
                | "unsubscribe_trigger" as action
            ):
                if action == "subscribe_trigger":
                    call = TriggerSubscribeRequest.model_validate(data)
                elif action == "refresh_trigger":
                    call = TriggerRefreshRequest.model_validate(data)
                else:
                    call = TriggerUnsubscribeRequest.model_validate(data)
                constructor = self._constructor(
                    call.provider,
                    TriggerSubscriptionConstructorRuntime(
                        session, call.credential_type, call.credentials
                    ),
                )
                if isinstance(call, TriggerSubscribeRequest):
                    subscription = await constructor.create_subscription(
                        endpoint=call.endpoint,
                        parameters=call.parameters,
                        credentials=call.credentials,
                        credential_type=call.credential_type,
                    )
                elif isinstance(call, TriggerUnsubscribeRequest):
                    subscription = await constructor.delete_subscription(
                        subscription=call.subscription,
                        credentials=call.credentials,
                        credential_type=call.credential_type,
                    )
                else:
                    subscription = await constructor.refresh_subscription(
                        subscription=call.subscription,
                        credentials=call.credentials,
                        credential_type=call.credential_type,
                    )
                yield {"subscription": subscription.model_dump(mode="json")}

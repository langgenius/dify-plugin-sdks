from abc import abstractmethod
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass
from functools import cached_property, wraps
from typing import Any, Concatenate, Protocol

from werkzeug import Request

from .. import trigger
from ..declarations import SyncPlugin
from ..http_message import run_sync_response
from ..oauth import OAuthCredentials, ToolOAuthCredentials
from ..tool_schema import CredentialType, ParameterOption
from ..trigger import EventDispatch, Subscription, UnsubscribeResult, Variables
from ._bridge import run_sync
from .oauth import OAuthAdapter, OAuthProvider
from .session import Session, sync_session


class _Adapter[T](Protocol):
    @property
    def _sync(self) -> T: ...


def _hook[T, **P, R](
    method: Callable[Concatenate[T, P], R],
) -> Callable[Concatenate[_Adapter[T], P], Coroutine[Any, Any, R]]:
    @wraps(method)
    async def call(self: _Adapter[T], /, *args: P.args, **kwargs: P.kwargs) -> R:
        return await run_sync(lambda: method(self._sync, *args, **kwargs))

    return call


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


class Trigger(SyncPlugin):
    def __init__(self, runtime: TriggerRuntime) -> None:
        self.runtime = runtime

    def dispatch_event(
        self, subscription: Subscription, request: Request
    ) -> EventDispatch:
        return self._dispatch_event(subscription=subscription, request=request)

    @abstractmethod
    def _dispatch_event(
        self, subscription: Subscription, request: Request
    ) -> EventDispatch: ...

    @classmethod
    def _as_async(cls) -> type[trigger.Trigger]:
        class Adapter(trigger.Trigger):
            @cached_property
            def _sync(self) -> Trigger:
                runtime = self.runtime
                return cls(
                    TriggerRuntime(
                        sync_session(runtime.session),
                        runtime.credential_type,
                        runtime.credentials,
                    )
                )

            async def _dispatch_event(
                self, subscription: Subscription, request: Request
            ) -> EventDispatch:
                return await run_sync_response(
                    lambda: self._sync.dispatch_event(
                        subscription=subscription, request=request
                    )
                )

        return Adapter


class Event(SyncPlugin):
    def __init__(self, runtime: EventRuntime) -> None:
        self.runtime = runtime

    def on_event(
        self,
        request: Request,
        parameters: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> Variables:
        return self._on_event(request=request, parameters=parameters, payload=payload)

    @abstractmethod
    def _on_event(
        self,
        request: Request,
        parameters: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> Variables: ...

    def fetch_parameter_options(self, parameter: str) -> list[ParameterOption]:
        return self._fetch_parameter_options(parameter=parameter)

    def _fetch_parameter_options(self, parameter: str) -> list[ParameterOption]:
        msg = (
            "This plugin should implement `_fetch_parameter_options` method "
            "to enable dynamic select parameter"
        )
        raise NotImplementedError(msg)

    @classmethod
    def _as_async(cls) -> type[trigger.Event]:
        class Adapter(trigger.Event):
            @cached_property
            def _sync(self) -> Event:
                runtime = self.runtime
                return cls(
                    EventRuntime(
                        sync_session(runtime.session),
                        runtime.credential_type,
                        runtime.subscription,
                        runtime.credentials,
                    )
                )

            _on_event = _hook(cls.on_event)
            _fetch_parameter_options = _hook(cls.fetch_parameter_options)

        return Adapter


class TriggerSubscriptionConstructor(OAuthProvider, SyncPlugin):
    _oauth_kind = "trigger"

    def __init__(self, runtime: TriggerSubscriptionConstructorRuntime) -> None:
        self.runtime = runtime

    def validate_api_key(self, credentials: Mapping[str, Any]) -> None:
        return self._validate_api_key(credentials=credentials)

    def _validate_api_key(self, credentials: Mapping[str, Any]) -> None:
        msg = (
            "This plugin should implement `_validate_api_key` method "
            "to enable credentials validation"
        )
        raise NotImplementedError(msg)

    def fetch_parameter_options(self, parameter: str) -> list[ParameterOption]:
        return self._fetch_parameter_options(
            parameter=parameter,
            credentials=self.runtime.credentials or {},
            credential_type=self.runtime.credential_type,
        )

    def _fetch_parameter_options(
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

    def oauth_get_authorization_url(
        self, redirect_uri: str, system_credentials: Mapping[str, Any]
    ) -> str:
        return self._oauth_get_authorization_url(
            redirect_uri=redirect_uri, system_credentials=system_credentials
        )

    def oauth_get_credentials(
        self, redirect_uri: str, system_credentials: Mapping[str, Any], request: Request
    ) -> OAuthCredentials:
        result = self._oauth_get_credentials(
            redirect_uri=redirect_uri,
            system_credentials=system_credentials,
            request=request,
        )
        return OAuthCredentials(
            metadata=result.metadata if isinstance(result, OAuthCredentials) else {},
            credentials=result.credentials,
            expires_at=result.expires_at or -1,
        )

    def oauth_refresh_credentials(
        self,
        redirect_uri: str,
        system_credentials: Mapping[str, Any],
        credentials: Mapping[str, Any],
    ) -> OAuthCredentials | ToolOAuthCredentials:
        return self._oauth_refresh_credentials(
            redirect_uri=redirect_uri,
            system_credentials=system_credentials,
            credentials=credentials,
        )

    def create_subscription(
        self,
        endpoint: str,
        parameters: Mapping[str, Any],
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> Subscription:
        return self._create_subscription(
            endpoint=endpoint,
            parameters=parameters,
            credentials=credentials,
            credential_type=credential_type,
        )

    @abstractmethod
    def _create_subscription(
        self,
        endpoint: str,
        parameters: Mapping[str, Any],
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> Subscription: ...

    def refresh_subscription(
        self,
        subscription: Subscription,
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> Subscription:
        return self._refresh_subscription(
            subscription=subscription,
            credentials=credentials,
            credential_type=credential_type,
        )

    @abstractmethod
    def _refresh_subscription(
        self,
        subscription: Subscription,
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> Subscription: ...

    def delete_subscription(
        self,
        subscription: Subscription,
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> UnsubscribeResult:
        return self._delete_subscription(
            subscription=subscription,
            credentials=credentials,
            credential_type=credential_type,
        )

    @abstractmethod
    def _delete_subscription(
        self,
        subscription: Subscription,
        credentials: Mapping[str, Any],
        credential_type: CredentialType,
    ) -> UnsubscribeResult: ...

    @classmethod
    def _as_async(cls) -> type[trigger.TriggerSubscriptionConstructor]:
        class Adapter(
            OAuthAdapter[TriggerSubscriptionConstructor],
            trigger.TriggerSubscriptionConstructor,
        ):
            @cached_property
            def _sync(self) -> TriggerSubscriptionConstructor:
                runtime = self.runtime
                return cls(
                    TriggerSubscriptionConstructorRuntime(
                        sync_session(runtime.session),
                        runtime.credential_type,
                        runtime.credentials,
                    )
                )

            _validate_api_key = _hook(cls.validate_api_key)
            fetch_parameter_options = _hook(cls.fetch_parameter_options)
            _create_subscription = _hook(cls.create_subscription)
            _refresh_subscription = _hook(cls.refresh_subscription)
            _delete_subscription = _hook(cls.delete_subscription)

        return Adapter

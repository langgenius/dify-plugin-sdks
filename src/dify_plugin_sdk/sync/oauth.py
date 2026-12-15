from collections.abc import Mapping
from typing import Any, ClassVar

from werkzeug import Request

from ..oauth import (
    OAuthCredentials,
    OAuthRevokeResult,
    ToolOAuthCredentials,
    _credentials,
)
from ._bridge import run_sync


class OAuthProvider:
    _oauth_kind: ClassVar[str] = "tool"

    def _unsupported_oauth(self, hook: str) -> str:
        kind = self._oauth_kind
        if kind == "datasource":
            if hook != "_oauth_refresh_credentials":
                return "This method should be implemented by a subclass"
            kind = "tool"
        return (
            f"The {kind} you are using does not support OAuth, "
            f"please implement `{hook}` method"
        )

    def oauth_get_authorization_url(
        self, redirect_uri: str, system_credentials: Mapping[str, Any]
    ) -> str:
        return self._oauth_get_authorization_url(redirect_uri, system_credentials)

    def _oauth_get_authorization_url(
        self, redirect_uri: str, system_credentials: Mapping[str, Any]
    ) -> str:
        del redirect_uri, system_credentials
        msg = self._unsupported_oauth("_oauth_get_authorization_url")
        raise NotImplementedError(msg)

    def oauth_get_credentials(
        self, redirect_uri: str, system_credentials: Mapping[str, Any], request: Request
    ) -> OAuthCredentials:
        return _credentials(
            self._oauth_get_credentials(redirect_uri, system_credentials, request)
        )

    def _oauth_get_credentials(
        self, redirect_uri: str, system_credentials: Mapping[str, Any], request: Request
    ) -> OAuthCredentials | ToolOAuthCredentials:
        del redirect_uri, system_credentials, request
        msg = self._unsupported_oauth("_oauth_get_credentials")
        raise NotImplementedError(msg)

    def oauth_refresh_credentials(
        self,
        redirect_uri: str,
        system_credentials: Mapping[str, Any],
        credentials: Mapping[str, Any],
    ) -> OAuthCredentials | ToolOAuthCredentials:
        return _credentials(
            self._oauth_refresh_credentials(
                redirect_uri, system_credentials, credentials
            )
        )

    def _oauth_refresh_credentials(
        self,
        redirect_uri: str,
        system_credentials: Mapping[str, Any],
        credentials: Mapping[str, Any],
    ) -> OAuthCredentials | ToolOAuthCredentials:
        del redirect_uri, system_credentials, credentials
        msg = self._unsupported_oauth("_oauth_refresh_credentials")
        raise NotImplementedError(msg)

    def oauth_revoke_credentials(
        self, system_credentials: Mapping[str, Any], credentials: Mapping[str, Any]
    ) -> OAuthRevokeResult:
        return self._oauth_revoke_credentials(system_credentials, credentials)

    def _oauth_revoke_credentials(
        self, system_credentials: Mapping[str, Any], credentials: Mapping[str, Any]
    ) -> OAuthRevokeResult:
        msg = "Please implement `_oauth_revoke_credentials` to revoke OAuth credentials"
        raise NotImplementedError(msg)


class OAuthAdapter[Provider: OAuthProvider]:
    _sync: Provider

    async def oauth_get_authorization_url(
        self, redirect_uri: str, system_credentials: Mapping[str, Any]
    ) -> str:
        return await run_sync(
            lambda: self._sync.oauth_get_authorization_url(
                redirect_uri=redirect_uri, system_credentials=system_credentials
            )
        )

    async def oauth_get_credentials(
        self, redirect_uri: str, system_credentials: Mapping[str, Any], request: Request
    ) -> OAuthCredentials:
        return await run_sync(
            lambda: self._sync.oauth_get_credentials(
                redirect_uri=redirect_uri,
                system_credentials=system_credentials,
                request=request,
            )
        )

    async def oauth_refresh_credentials(
        self,
        redirect_uri: str,
        system_credentials: Mapping[str, Any],
        credentials: Mapping[str, Any],
    ) -> OAuthCredentials | ToolOAuthCredentials:
        return await run_sync(
            lambda: self._sync.oauth_refresh_credentials(
                redirect_uri=redirect_uri,
                system_credentials=system_credentials,
                credentials=credentials,
            )
        )

    async def oauth_revoke_credentials(
        self, system_credentials: Mapping[str, Any], credentials: Mapping[str, Any]
    ) -> OAuthRevokeResult:
        return await run_sync(
            lambda: self._sync.oauth_revoke_credentials(
                system_credentials=system_credentials, credentials=credentials
            )
        )

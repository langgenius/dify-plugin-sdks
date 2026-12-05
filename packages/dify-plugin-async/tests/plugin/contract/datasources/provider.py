from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode

from werkzeug import Request

from dify_plugin_async.datasource import DatasourceProvider
from dify_plugin_async.oauth import DatasourceOAuthCredentials


class ContractDatasourceProvider(DatasourceProvider):
    async def _validate_credentials(self, credentials: dict) -> None:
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
    ) -> DatasourceOAuthCredentials:
        del redirect_uri, system_credentials
        return DatasourceOAuthCredentials(
            credentials={
                "access_token": "token-" + request.args["code"],
                "refresh_token": "refresh",
            },
            name="Contract account",
            avatar_url="https://provider.invalid/avatar.png",
        )

    async def _oauth_refresh_credentials(
        self,
        redirect_uri: str,
        system_credentials: Mapping[str, Any],
        credentials: Mapping[str, Any],
    ) -> DatasourceOAuthCredentials:
        del redirect_uri, system_credentials
        return DatasourceOAuthCredentials(
            credentials={**credentials, "access_token": "refreshed"},
            name="Contract account",
            avatar_url="https://provider.invalid/avatar.png",
        )

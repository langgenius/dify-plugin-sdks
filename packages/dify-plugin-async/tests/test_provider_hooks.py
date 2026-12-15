from __future__ import annotations

from collections.abc import AsyncGenerator, Mapping
from unittest.mock import Mock

import pytest
from pydantic import ValidationError
from werkzeug import Request

from dify_plugin_async.invoke_message import InvokeMessage, LogMetadata
from dify_plugin_async.oauth import (
    DatasourceOAuthCredentials,
    DynamicSelect,
    OAuthCredentials,
    OAuthProvider,
    ToolOAuthCredentials,
    TriggerOAuthProvider,
)
from dify_plugin_async.tool import Tool, ToolProvider, ToolRuntime
from dify_plugin_async.tool_schema import CredentialType
from dify_plugin_async.trigger import EventDispatch, Subscription, Variables

pytestmark = pytest.mark.anyio


async def test_missing_oauth_hooks_identify_the_required_method() -> None:
    provider = OAuthProvider()
    req = Mock(spec=Request)
    with pytest.raises(NotImplementedError, match="_oauth_get_authorization_url"):
        await provider.oauth_get_authorization_url("https://cb", {})
    with pytest.raises(NotImplementedError, match="_oauth_get_credentials"):
        await provider.oauth_get_credentials("https://cb", {}, req)
    with pytest.raises(NotImplementedError, match="_oauth_refresh_credentials"):
        await provider.oauth_refresh_credentials("https://cb", {}, {})
    with pytest.raises(NotImplementedError, match="_oauth_revoke_credentials"):
        await provider.oauth_revoke_credentials({}, {})


async def test_datasource_oauth_returns_metadata_and_normalizes_expiry() -> None:
    class DSProvider(OAuthProvider):
        _oauth_kind = "datasource"

        async def _oauth_get_credentials(
            self, redirect_uri: str, system_credentials: Mapping, request: Request
        ) -> DatasourceOAuthCredentials:
            del redirect_uri, system_credentials, request
            return DatasourceOAuthCredentials(
                credentials={"k": "v"}, expires_at=None, name="n", avatar_url="u"
            )

    ds = DSProvider()
    with pytest.raises(NotImplementedError, match="implemented by a subclass"):
        await ds.oauth_get_authorization_url("https://cb", {})
    with pytest.raises(NotImplementedError, match="tool"):
        await ds.oauth_refresh_credentials("https://cb", {}, {})
    creds = await ds.oauth_get_credentials("https://cb", {}, Mock(spec=Request))
    assert creds.expires_at == -1
    assert creds.metadata == {"avatar_url": "u", "name": "n"}


async def test_trigger_oauth_normalizes_expiry_and_refreshes_credentials() -> None:
    class TrigOAuth(TriggerOAuthProvider):
        async def _oauth_get_credentials(
            self, redirect_uri: str, system_credentials: Mapping, request: Request
        ) -> ToolOAuthCredentials:
            del redirect_uri, system_credentials, request
            return ToolOAuthCredentials(credentials={"t": "1"}, expires_at=None)

        async def _oauth_refresh_credentials(
            self, redirect_uri: str, system_credentials: Mapping, credentials: Mapping
        ) -> OAuthCredentials:
            del redirect_uri, system_credentials, credentials
            return OAuthCredentials(credentials={"t": "2"}, expires_at=10)

    trig = TrigOAuth()
    t_creds = await trig.oauth_get_credentials("https://cb", {}, Mock(spec=Request))
    assert t_creds.expires_at == -1
    t_ref = await trig.oauth_refresh_credentials("https://cb", {}, {})
    assert t_ref.credentials == {"t": "2"}


async def test_dynamic_select_requires_a_parameter_options_hook() -> None:
    with pytest.raises(NotImplementedError, match="_fetch_parameter_options"):
        await DynamicSelect().fetch_parameter_options("p")


class DummyTool(Tool):
    async def _invoke(self, tool_parameters: dict) -> AsyncGenerator:
        del tool_parameters
        yield self.create_text_message("ok")


async def test_tool_from_credentials_has_no_session_or_runtime_parameters() -> None:
    tool = DummyTool.from_credentials({})
    with pytest.raises(RuntimeError, match="no Dify session"):
        _ = tool.session
    assert not DummyTool.has_runtime_parameters()
    assert await tool.get_runtime_parameters() == []


def test_tool_creates_typed_output_messages() -> None:
    tool = DummyTool.from_credentials({})
    assert tool.create_image_message("https://img").type.value == "image"
    assert tool.create_link_message("https://lnk").type.value == "link"
    assert tool.create_variable_message("k", 1).type.value == "variable"
    assert tool.create_stream_variable_message("k", "v").type.value == "variable"
    assert tool.create_retriever_resource_message([{"a": 1}], "ctx").type.value == (
        "retriever_resources"
    )


def test_finishing_log_distinguishes_empty_updates_from_missing_updates() -> None:
    tool = DummyTool.from_credentials({})
    started_log = tool.create_log_message(
        "step", data={"old": 1}, metadata={LogMetadata.PROVIDER: "openai"}
    )
    finished_empty = tool.finish_log_message(started_log, data={}, metadata={})
    assert isinstance(finished_empty.message, InvokeMessage.LogMessage)
    assert finished_empty.message.data == {}
    assert finished_empty.message.metadata == {}
    finished_keep = tool.finish_log_message(started_log)
    assert isinstance(finished_keep.message, InvokeMessage.LogMessage)
    assert finished_keep.message.data == {"old": 1}
    with pytest.raises(TypeError, match="Log message payload is required"):
        tool.finish_log_message(tool.create_text_message("not-log"))


async def test_tool_provider_requires_a_credentials_validator() -> None:
    with pytest.raises(NotImplementedError, match="credentials validation"):
        await ToolProvider().validate_credentials({})


def test_tool_runtime_preserves_credentials() -> None:
    runtime = ToolRuntime({"k": "v"}, CredentialType.API_KEY, "u1", "s1")
    assert runtime.credentials == {"k": "v"}
    assert runtime.credential_type is CredentialType.API_KEY


@pytest.mark.parametrize(
    ("model", "payload"),
    [
        (Subscription, {"properties": {"secret": "whsec_SUB"}}),
        (EventDispatch, {"payload": {"secret": "whsec_DISP"}}),
        (Variables, {"variables": "whsec_VAR"}),
    ],
)
def test_trigger_validation_errors_hide_secrets(
    model: type[Subscription | EventDispatch | Variables], payload: dict
) -> None:
    with pytest.raises(ValidationError) as error:
        model.model_validate(payload)
    assert "whsec_" not in str(error.value)

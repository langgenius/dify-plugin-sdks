from collections.abc import Iterator, Mapping

import pytest
from werkzeug import Request, Response

from dify_plugin_sdk import (
    AgentRuntime,
    CredentialCheckResult,
    CredentialType,
    InvokeMessage,
    ModelSchema,
    ParameterOption,
    ToolEntity,
    ToolOAuthCredentials,
    ToolParameter,
)
from dify_plugin_sdk.endpoint import Endpoints
from dify_plugin_sdk.provider_actions import ParameterOptionsRequest
from dify_plugin_sdk.session import use_session
from dify_plugin_sdk.sync import (
    AgentProvider,
    AgentStrategy,
    Endpoint,
    InputFile,
    Tool,
    ToolProvider,
    get_current_session,
)
from dify_plugin_sdk.tool_actions import Tools

from .sessions import action_session, daemon

pytestmark = pytest.mark.anyio

_EXTRA = {"python": {"source": "tests/test_sync_tools.py"}}
_FILE = {
    "dify_model_identity": "__dify__file__",
    "type": "document",
    "url": "/report",
    "filename": "report.txt",
}


class Catalog(Tool):
    def _invoke(self, tool_parameters: dict) -> Iterator[InvokeMessage]:
        assert self.session is get_current_session()
        source = tool_parameters["files"][0]
        assert isinstance(source, InputFile)
        yield self.create_text_message(source.filename or "")
        key = tool_parameters["selector"].tool_name
        yield self.create_text_message(self.session.storage.get(key).decode())

    def _get_runtime_parameters(self) -> list[ToolParameter]:
        return [
            ToolParameter.model_validate({
                "name": "folder",
                "type": "dynamic-select",
                "label": {"en_US": self.runtime.credentials["catalog"]},
                "form": "form",
            })
        ]

    def _fetch_parameter_options(self, parameter: str) -> list[ParameterOption]:
        return [
            ParameterOption.model_validate({
                "value": self.runtime.user_id,
                "label": {"en_US": parameter},
            })
        ]


class Account(ToolProvider):
    def _validate_credentials(self, credentials: dict) -> CredentialCheckResult | None:
        if credentials.get("expired"):
            return CredentialCheckResult(
                status="invalid", reason_code="credential_expired", retryable=False
            )
        return None

    def _oauth_get_credentials(
        self, redirect_uri: str, system_credentials: Mapping, request: Request
    ) -> ToolOAuthCredentials:
        del redirect_uri, system_credentials
        return ToolOAuthCredentials(
            credentials={"code": request.args["code"]}, expires_at=None
        )


@pytest.fixture
def tools() -> Tools:
    registry = Tools()
    registry.load({
        "identity": {"name": "store"},
        "extra": _EXTRA,
        "oauth_schema": {},
        "tools": [{"identity": {"name": "lookup"}, "extra": _EXTRA}],
    })
    return registry


async def test_registered_sync_tool_converts_inputs_and_calls_dify(
    tools: Tools,
) -> None:
    request = {
        "action": "invoke_tool",
        "provider": "store",
        "tool": "lookup",
        "user_id": "u",
        "credentials": {},
        "tool_parameters": {
            "files": [_FILE],
            "selector": {
                "dify_model_identity": "__dify__tool_selector__",
                "provider_id": "provider",
                "tool_name": "report",
                "tool_description": "",
                "tool_configuration": {},
                "tool_parameters": {},
            },
        },
    }
    with daemon({"data": b"ready".hex()}) as (session, calls), use_session(session):
        messages = [
            frame["message"] async for frame in tools.dispatch(session, request)
        ]
    assert messages == [{"text": "report.txt"}, {"text": "ready"}]
    assert calls == [("storage", {"opt": "get", "key": "report"})]


async def test_sync_tool_runtime_parameters_and_options(tools: Tools) -> None:
    session = action_session("options")
    fields = {"user_id": "u", "provider": "store", "credentials": {"catalog": "Team"}}
    request = {**fields, "action": "get_tool_runtime_parameters", "tool": "lookup"}
    (result,) = [frame async for frame in tools.dispatch(session, request)]
    assert result["parameters"][0]["label"]["en_US"] == "Team"
    target = tools.option_target(
        session,
        ParameterOptionsRequest.model_validate({
            **fields,
            "provider_action": "lookup",
            "parameter": "folder",
        }),
    )
    assert target is not None
    (option,) = await target.fetch_parameter_options("folder")
    assert (option.value, option.label.en_us) == ("u", "folder")


async def test_sync_provider_credentials_and_oauth(tools: Tools) -> None:
    provider = tools.oauth_provider("store")
    assert provider is not None
    assert await provider.validate_credentials({}) is None
    result = await provider.validate_credentials({"expired": True})
    assert isinstance(result, CredentialCheckResult)
    assert result.reason_code == "credential_expired"
    with Request.from_values("/?code=granted") as callback:
        auth = await provider.oauth_get_credentials("/return", {}, callback)
    assert auth.credentials == {"code": "granted"}
    assert auth.expires_at == -1
    with pytest.raises(NotImplementedError, match="credentials validation"):
        await ToolProvider._as_async()().validate_credentials({})
    assert await AgentProvider._as_async()().validate_credentials({}) is None


def test_sync_tool_from_credentials_without_session_or_optional_hooks() -> None:
    class Check(Tool):
        def _invoke(self, tool_parameters: dict) -> Iterator[InvokeMessage]:
            yield self.create_text_message(
                self.runtime.credentials[tool_parameters["key"]]
            )

    tool = Check.from_credentials({"account": "demo"}, "u")
    assert tool.runtime.credential_type is CredentialType.API_KEY
    assert list(tool.invoke({"key": "account"})) == [tool.create_text_message("demo")]
    with pytest.raises(RuntimeError, match="no Dify session"):
        _ = tool.session
    assert not Check._as_async().has_runtime_parameters()
    assert tool.get_runtime_parameters() == []
    with pytest.raises(NotImplementedError, match="_fetch_parameter_options"):
        tool.fetch_parameter_options("missing")


@pytest.mark.usefixtures("byte_encoding")
async def test_sync_agent_shares_prompt_and_token_helpers() -> None:
    class Strategy(AgentStrategy):
        def _invoke(self, parameters: dict) -> Iterator[InvokeMessage]:
            assert isinstance(parameters["source"], InputFile)
            tool = ToolEntity.model_validate({
                "identity": {
                    "author": "a",
                    "provider": "p",
                    "name": "lookup",
                    "label": {"en_US": "Lookup"},
                }
            })
            (prompt,) = self._init_prompt_tools([tool])
            model = ModelSchema.model_validate({
                "model": "chat",
                "model_type": "llm",
                "model_properties": {"context_size": 30},
                "parameter_rules": [{"name": "limit", "use_template": "max_tokens"}],
            })
            options = {"limit": 30}
            self.recalc_llm_max_tokens(
                model, [{"role": "user", "content": prompt.name}], options
            )
            yield self.create_json_message([
                self.session.session_id,
                self.runtime.user_id,
                options,
            ])

    agent = Strategy._as_async()(AgentRuntime("u"), action_session("s"))
    (message,) = [item async for item in agent.invoke({"source": _FILE})]
    assert message == agent.create_json_message(["s", "u", {"limit": 24}])


class Download(Endpoint):
    def _invoke(self, r: Request, values: Mapping, settings: Mapping) -> Response:
        def chunks() -> Iterator[bytes]:
            yield self.session.storage.get(values["key"])
            yield r.get_data()

        return Response(chunks(), status=settings["status"])


async def test_sync_endpoint_streams_response_for_a_matched_route() -> None:
    endpoints = Endpoints()
    endpoints.load({
        "endpoints": [{"path": "/<key>", "method": "POST", "extra": _EXTRA}]
    })
    raw = b"POST /name HTTP/1.1\r\nHost: test\r\nContent-Length: 1\r\n\r\n!"
    request = {
        "action": "invoke_endpoint",
        "raw_http_request": raw.hex(),
        "settings": {"status": 201},
    }
    with daemon({"data": b"hello".hex()}) as (session, calls), use_session(session):
        head, first, last = [
            frame async for frame in endpoints.dispatch(session, request)
        ]
    assert calls == [("storage", {"opt": "get", "key": "name"})]
    assert head["status"] == 201
    assert bytes.fromhex(first["result"] + last["result"]) == b"hello!"

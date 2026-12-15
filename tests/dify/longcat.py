"""Compare three installed LongCat providers with the Dify model client."""

import argparse
import json
import sys
from decimal import Decimal
from uuid import UUID, uuid4

from core.plugin.impl.exc import PluginInvokeError
from core.plugin.impl.model import PluginModelClient
from core.plugin.impl.plugin import PluginInstaller
from graphon.model_runtime.entities.message_entities import (
    AudioPromptMessageContent,
    DocumentPromptMessageContent,
    ImagePromptMessageContent,
    PromptMessageTool,
    TextPromptMessageContent,
    ToolPromptMessage,
    UserPromptMessage,
)
from graphon.model_runtime.errors.invoke import InvokeServerUnavailableError
from graphon.model_runtime.errors.validate import CredentialsValidateFailedError


def check_counts(
    client: PluginModelClient, model: dict, credentials: dict, *, legacy: bool
) -> None:
    user = UserPromptMessage(content="x")
    tool = PromptMessageTool(
        name="weather", description="city name", parameters={"type": "object"}
    )
    history = ToolPromptMessage(
        name="name alias", tool_call_id="call-id", content="result"
    )
    mixed = UserPromptMessage(
        content=[
            TextPromptMessageContent(data="x"),
            ImagePromptMessageContent(
                format="png", mime_type="image/png", url="https://example.invalid/x"
            ),
        ]
    )
    chat = {"mode": "chat"}
    completion = {"mode": "completion"}
    tool_call = {**chat, "function_calling_type": "tool_call"}
    for settings, message, tools, upstream, published in (
        ({}, user, None, 8, 8),
        (chat, user, None, 8, 8),
        (completion, user, None, 8, 1),
        ({}, user, [tool], 20, 24),
        (tool_call, user, [tool], 20, 24),
        (completion, user, [tool], 20, 17),
        (completion, mixed, None, 8, 1),
        (tool_call, history, None, 11, 11),
        ({**chat, "function_calling_type": "function_call"}, history, None, 11, 11),
        (chat, history, None, 9, 9),
        (chat, UserPromptMessage(content=None), None, 7, 7),
    ):
        count = client.get_llm_num_tokens(
            **model,
            credentials={**credentials, **settings},
            prompt_messages=[message],
            tools=tools,
        )
        assert count == (upstream if legacy else published)


def check(
    tenant: str, endpoint: str, *, legacy: bool, candidate: bool
) -> tuple[dict, list, list, dict]:
    manager = PluginModelClient()
    (identity,) = [
        plugin.plugin_unique_identifier
        for plugin in PluginInstaller().list_plugins(tenant)
        if plugin.plugin_unique_identifier.startswith("langgenius/longcat:")
    ]
    provider = {
        "tenant_id": tenant,
        "user_id": str(uuid4()),
        "plugin_id": "langgenius/longcat",
        "provider": "longcat",
        "plugin_unique_identifier": identity,
    }
    model = {"model_type": "llm", "model": "LongCat-2.0"}
    credentials = {"endpoint_url": endpoint, "api_key": "fixture"}
    check_counts(manager, {**provider, **model}, credentials, legacy=legacy)
    for validate, selection in (
        (manager.validate_provider_credentials, {}),
        (manager.validate_model_credentials, model),
    ):
        assert validate(**provider, **selection, credentials=credentials.copy())
        try:
            validate(
                **provider,
                **selection,
                credentials={**credentials, "api_key": "rejected"},
            )
        except CredentialsValidateFailedError:
            pass
        else:
            msg = "Invalid credentials accepted"
            raise AssertionError(msg)
    for action in (manager.get_model_schema, manager.validate_model_credentials):
        try:
            action(
                **provider,
                model_type="text-embedding",
                model=model["model"],
                credentials=credentials.copy(),
            )
        except PluginInvokeError as exc:
            detail = json.loads(exc.description)
            assert detail["error_type"] == "KeyError"
            assert detail["message"] == "<ModelType.TEXT_EMBEDDING: 'text-embedding'>"
        else:
            msg = "The LLM handled a request for an undeclared model type"
            raise AssertionError(msg)
    schema = manager.get_model_schema(**provider, **model, credentials=credentials)
    assert schema is not None
    assert schema.model_properties["context_size"] == 1048576
    assert {r.name: r.label.zh_hans for r in schema.parameter_rules} == {
        "temperature": "温度",
        "max_tokens": "最大标记",
        "top_p": "Top P",
        "enable_thinking": "思考模式",
    }

    def invoke(
        *,
        stream: bool,
        scenario: str | None = None,
        prompt: UserPromptMessage | None = None,
        tools: list[PromptMessageTool] | None = None,
        parameters: dict | None = None,
    ) -> list[dict]:
        creds = credentials.copy()
        if scenario:
            creds["extra_headers"] = {"X-Case": scenario}
        return [
            chunk.model_dump(mode="json")
            for chunk in manager.invoke_llm(
                **provider,
                model=model["model"],
                credentials=creds,
                prompt_messages=[prompt or UserPromptMessage(content="say hello")],
                tools=tools,
                model_parameters=(
                    {"enable_thinking": True, "temperature": 0.5}
                    if parameters is None
                    else parameters
                ),
                stop=["END"],
                stream=stream,
            )
        ]

    buffered, streamed = invoke(stream=False), invoke(stream=True)
    for frames in (buffered, streamed):
        assert (
            "".join(f["delta"]["message"]["content"] for f in frames) == "hello world"
        )
        usage = frames[-1]["delta"]["usage"]
        assert usage["total_tokens"] == 1333
        assert usage["currency"] == "USD"
        assert Decimal(usage["total_price"]) == Decimal("0.0005997")
        assert usage.pop("latency") >= 0
    assert [f["delta"]["index"] for f in streamed] == (
        [1, 3, 6] if legacy else [1, 3, 5]
    )
    assert streamed[-1]["delta"]["finish_reason"] == "stop"
    assert buffered[0]["delta"]["index"] == 0
    assert buffered[0]["delta"]["finish_reason"] is None

    errors = {}
    if not legacy:
        mixed_prompt = UserPromptMessage(
            content=[
                TextPromptMessageContent(data="x"),
                DocumentPromptMessageContent(
                    format="pdf",
                    mime_type="application/pdf",
                    url="https://example.invalid/doc",
                ),
                AudioPromptMessageContent(
                    format="wav",
                    mime_type="audio/wav",
                    url="https://example.invalid/audio",
                ),
            ]
        )
        tool = PromptMessageTool(
            name="weather", description="city name", parameters={"type": "object"}
        )
        for stream in (False, True):
            frames = invoke(
                stream=stream,
                scenario="mixed_estimate",
                prompt=mixed_prompt,
                tools=[tool],
            )
            usage = frames[-1]["delta"]["usage"]
            assert usage["prompt_tokens"] == 24
            assert usage["completion_tokens"] == 2
            assert Decimal(usage["total_price"]) == Decimal("0.0000096")
        for case, fragment in (
            ("401", "status code 401"),
            ("429", "status code 429"),
            ("503", "status code 503"),
            ("invalid_json", "Expecting property name"),
            ("invalid_sse", "Invalid JSON"),
            ("early_eof", "Stream ended before the model finished"),
            ("vendor_event", "model busy"),
            ("vendor_body", "model busy" if candidate else "'choices'"),
            ("completion_on_chat", "Model response has neither content nor tool calls"),
            ("disconnect", "Server Unavailable Error"),
        ):
            try:
                invoke(
                    stream=case in {"invalid_sse", "early_eof", "vendor_event"},
                    scenario=case,
                )
            except InvokeServerUnavailableError as exc:
                description = str(exc)
                assert case == "disconnect"
                assert fragment in description
                errors[case] = type(exc).__name__
            except PluginInvokeError as exc:
                assert case != "disconnect"
                detail = json.loads(exc.description)
                assert detail["error_type"] == "InvokeError"
                assert fragment in detail["message"]
                assert detail["args"]["description"] == detail["message"]
                assert detail["args"]["traceback"]
                errors[case] = (
                    detail["error_type"] if case == "vendor_body" else detail["message"]
                )
            else:
                msg = f"Vendor failure {case} returned a result"
                raise AssertionError(msg)
    if candidate:
        for stream in (False, True):
            try:
                invoke(
                    stream=stream,
                    parameters={"temperature": 3, "vendor_option": {"mode": "strict"}},
                )
            except PluginInvokeError as exc:
                detail = json.loads(exc.description)
                assert detail["error_type"] == "InvokeError"
                message = detail["args"]["description"]
                assert message == detail["message"]
                assert "status code 400" in message
                assert "temperature must be at most 1" in message
            else:
                msg = "The caller did not receive the vendor's parameter rejection"
                raise AssertionError(msg)
    return schema.model_dump(mode="json"), buffered, streamed, errors


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("vendor", help="OpenAI API base URL seen by the daemon")
    parser.add_argument(
        "tenants",
        nargs=3,
        type=UUID,
        help="Upstream lock, 0.11.1, candidate workspaces in order",
    )
    args = parser.parse_args()
    original, published, migrated = [
        check(str(t), args.vendor.rstrip("/"), legacy=i == 0, candidate=i == 2)
        for i, t in enumerate(args.tenants)
    ]
    assert original[:2] == published[:2]
    assert published == migrated
    sys.stdout.write("LongCat passed all three product installations.\n")

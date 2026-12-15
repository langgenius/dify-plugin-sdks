import json
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest

from dify_plugin_async import (
    CredentialsValidateFailedError,
    InvokeAuthorizationError,
    InvokeError,
    LLMRequest,
    ModelSchema,
    OpenAICompatibleLLM,
    PromptMessageTool,
    ToolChoice,
)
from dify_plugin_async.messages import (
    AudioPromptMessageContent,
    SystemPromptMessage,
    TextPromptMessageContent,
    ToolPromptMessage,
    UserPromptMessage,
    VideoPromptMessageContent,
)
from dify_plugin_async.openai_compatible import auth_headers, endpoint_url

from .vendor import CHAT, IMAGE, USAGE, complete

pytestmark = pytest.mark.anyio


def test_azure_api_version_applies_only_to_completions() -> None:
    deployment = "https://my.openai.azure.com/openai/deployments/d"
    azure = {"endpoint_url": f"{deployment}?api-version=2024-02-01"}
    assert (
        endpoint_url("chat/completions", azure)
        == f"{deployment}/chat/completions?api-version=2024-02-01"
    )
    assert endpoint_url("rerank", azure) == f"{deployment}/rerank"


def test_authorization_and_multipart_headers_override_custom_headers() -> None:
    merged = auth_headers(
        {
            "api_key": "secret",
            "extra_headers": {
                "Authorization": "Bearer old",
                "X-A": "1",
                "Content-Length": "42",
            },
        },
        base={"Accept-Charset": "utf-8"},
        extra={
            "Content-Type": "multipart/form-data; boundary=x",
            "Content-Length": "4",
        },
        include_extra_headers=True,
    )
    assert merged["authorization"] == "Bearer secret"
    assert merged["x-a"] == "1"
    assert merged["content-type"] == "multipart/form-data; boundary=x"
    assert merged["content-length"] == "4"


@pytest.mark.parametrize(
    "invalid",
    [
        {"extra_headers": []},
        {"extra_headers": 123},
        {"extra_headers": "X-Foo: bar"},
        {"api_key": 999},
    ],
)
async def test_invalid_authorization_is_rejected_before_sending_a_request(
    model_endpoint: Mock, invalid: dict
) -> None:
    credentials = {**CHAT, **invalid}
    with pytest.raises(InvokeAuthorizationError):
        await complete(credentials=credentials)
    with pytest.raises(CredentialsValidateFailedError):
        await OpenAICompatibleLLM().validate_credentials("m", credentials)
    model_endpoint.assert_not_called()


@pytest.mark.parametrize(
    ("credentials", "error"),
    [
        ({}, "Expected a chat or text completion request"),
        ({"endpoint_url": CHAT["endpoint_url"]}, "Unknown completion type"),
    ],
)
async def test_missing_completion_mode_is_rejected(
    model_endpoint: Mock, credentials: dict, error: str
) -> None:
    with pytest.raises(InvokeError, match=error):
        await complete(credentials=credentials)
    with pytest.raises(CredentialsValidateFailedError):
        await OpenAICompatibleLLM().validate_credentials("m", credentials)
    model_endpoint.assert_not_called()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.usefixtures("byte_encoding")
async def test_validation_uses_prepared_credentials(
    model_endpoint: Mock, stream: bool
) -> None:
    class Vendor(OpenAICompatibleLLM):
        def prepare_request(self, request: LLMRequest) -> None:
            if request.purpose == "count":
                return
            request.credentials["extra_headers"]["X-Model"] = request.model
            request.credentials = {
                **request.credentials,
                **CHAT,
                "stream_mode_auth": "use" if stream else "not_use",
                "validate_credentials_max_tokens": 12,
            }

    credentials = {"extra_headers": {}, "mode": "completion"}
    model = Vendor()
    assert (
        await model.get_num_tokens("m", credentials, [UserPromptMessage(content="x")])
        == 1
    )
    model_endpoint.return_value = httpx2.Response(
        200, text="[DONE]" if stream else '{"object":"chat.completion"}'
    )
    await model.validate_credentials("m", credentials)
    request = model_endpoint.call_args.args[0]
    assert str(request.url) == "https://model.test/v1/chat/completions"
    assert request.headers["X-Model"] == "m"
    payload = json.loads(request.content)
    assert payload.get("stream") is (True if stream else None)
    assert payload["max_tokens"] == 12
    assert credentials == {"extra_headers": {}, "mode": "completion"}


@pytest.mark.parametrize("replace", [False, True])
@pytest.mark.parametrize("stream", [False, True])
async def test_prepared_credentials_determine_parameters_and_pricing_once(
    model_endpoint: Mock, monkeypatch: pytest.MonkeyPatch, replace: bool, stream: bool
) -> None:
    class Vendor(OpenAICompatibleLLM):
        def prepare_request(self, request: LLMRequest) -> None:
            request.credentials["extra_headers"]["X-Model"] = request.model
            request.model_parameters["options"]["format"] = "text"
            if replace:
                request.credentials = request.credentials.copy()
            request.credentials.update(
                mode="chat", input_price=3, unit=1, temperature=0.25
            )

        async def get_customizable_model_schema(
            self, model: str, credentials: dict
        ) -> ModelSchema:
            schema = await super().get_customizable_model_schema(model, credentials)
            for rule in schema.parameter_rules:
                if rule.name == "temperature":
                    rule.required = True
            return schema

    model = Vendor()
    schema = AsyncMock(wraps=model.get_model_schema)
    monkeypatch.setattr(model, "get_model_schema", schema)
    credentials = {"endpoint_url": CHAT["endpoint_url"], "extra_headers": {}}
    if not replace:
        credentials.update(mode="chat", input_price=1, unit=1)
    parameters = {"options": {}}
    if stream:
        model_endpoint.return_value = httpx2.Response(
            200, text=f"data: {json.dumps({'usage': USAGE})}\n\ndata: [DONE]"
        )
    (delta,) = await complete(
        model=model, credentials=credentials, parameters=parameters, stream=stream
    )
    schema.assert_awaited_once()
    payload = json.loads(model_endpoint.call_args.args[0].content)
    assert payload["temperature"] == pytest.approx(0.25)
    assert payload["options"] == {"format": "text"}
    assert delta.usage is not None
    assert delta.usage.total_price == 3
    assert credentials.get("input_price") == (None if replace else 1)
    assert credentials["extra_headers"] == {}
    assert parameters == {"options": {}}


@pytest.mark.usefixtures("byte_encoding")
async def test_count_then_invoke_reuses_the_original_prompt_and_tools(
    model_endpoint: Mock,
) -> None:
    class Vendor(OpenAICompatibleLLM):
        def prepare_request(self, request: LLMRequest) -> None:
            content = request.prompt_messages[0].content
            assert isinstance(content, list)
            assert isinstance(content[0], TextPromptMessageContent)
            content[0].data += "!"
            assert request.tools
            request.tools[0].parameters["required"].append("x")
            if request.tool_choice:
                request.tool_choice.mode = "required"
            if request.stop is not None:
                request.stop.append("end")

    model = Vendor()
    credentials = {**CHAT, "function_calling_type": "tool_call"}
    messages = [UserPromptMessage(content=[TextPromptMessageContent(data="hi")])]
    tools = [
        PromptMessageTool(name="calc", description="calc", parameters={"required": []})
    ]
    choice = ToolChoice(mode="auto")
    stop = ["stop"]
    count = await model.get_num_tokens("m", credentials, messages, tools)
    model_endpoint.return_value = httpx2.Response(
        200, json={"choices": [{"message": {"content": "ok"}}]}
    )
    (chunk,) = [
        chunk
        async for chunk in model.invoke(
            model="m",
            credentials=credentials,
            prompt_messages=messages,
            model_parameters={},
            tools=tools,
            tool_choice=choice,
            stop=stop,
            stream=False,
        )
    ]
    payload = json.loads(model_endpoint.call_args.args[0].content)
    assert payload["messages"][0]["content"][0]["text"] == "hi!"
    assert payload["tools"][0]["function"]["parameters"]["required"] == ["x"]
    assert payload["tool_choice"] == "required"
    assert payload["stop"] == ["stop", "end"]
    assert chunk.delta.usage is not None
    assert chunk.delta.usage.prompt_tokens == count
    assert messages[0].get_text_content() == "hi"
    assert tools[0].parameters["required"] == []
    assert choice.mode == "auto"
    assert stop == ["stop"]


@pytest.mark.parametrize(
    ("parameters", "expected"),
    [
        ({"response_format": {"type": "json_object"}}, {"type": "json_object"}),
        ({"response_format": "json_schema"}, {"type": "json_schema"}),
        (
            {"response_format": "json_schema", "json_schema": {"name": "result"}},
            {"type": "json_schema", "json_schema": {"name": "result"}},
        ),
    ],
)
async def test_response_format_reaches_the_provider_without_duplicate_schema(
    model_endpoint: Mock, parameters: dict, expected: dict
) -> None:
    await complete(parameters=parameters)
    payload = json.loads(model_endpoint.call_args.args[0].content)
    assert payload["response_format"] == expected
    assert "json_schema" not in payload


@pytest.mark.parametrize("response_format", [None, ""])
async def test_empty_response_format_preserves_standalone_json_schema(
    model_endpoint: Mock, response_format: str | None
) -> None:
    schema = (
        {"type": "object"}
        if response_format is not None
        else "[" * 12_000 + "]" * 12_000
    )
    await complete(
        parameters={"response_format": response_format, "json_schema": schema}
    )
    request = model_endpoint.call_args.args[0]
    assert request.url.path == "/v1/chat/completions"
    payload = json.loads(request.content)
    assert "response_format" not in payload
    assert payload["json_schema"] == schema


@pytest.mark.parametrize(("temperature", "expected"), [(None, 0.7), (0.3, 0.3)])
async def test_required_template_alias_uses_the_default_for_null(
    model_endpoint: Mock, temperature: float | None, expected: float
) -> None:
    model = OpenAICompatibleLLM.from_declarations([
        {
            "model": "m",
            "model_type": "llm",
            "model_properties": {},
            "parameter_rules": [
                {
                    "name": "temp_alias",
                    "use_template": "temperature",
                    "required": True,
                    "default": 0.7,
                }
            ],
        }
    ])
    await complete(
        model=model, parameters={"temperature": temperature, "extra": None, "keep": 1}
    )
    payload = json.loads(model_endpoint.call_args.args[0].content)
    assert payload["temp_alias"] == pytest.approx(expected)
    assert payload["keep"] == 1
    assert "temperature" not in payload
    assert "extra" not in payload


@pytest.mark.parametrize("stream", [False, True])
async def test_provider_can_translate_parameters_before_encoding_the_request(
    model_endpoint: Mock, stream: bool
) -> None:
    class Vendor(OpenAICompatibleLLM):
        def prepare_request(self, request: LLMRequest) -> None:
            request.credentials = {**request.credentials, "endpoint_model_name": "v2"}
            request.user_id = None
            enabled = request.model_parameters.pop("enable_thinking")
            request.model_parameters["thinking"] = {
                "type": "enabled" if enabled else "disabled"
            }

    parameters = {"enable_thinking": False, "vendor_option": 1}
    if stream:
        model_endpoint.return_value = httpx2.Response(
            200, text=f"data: {json.dumps({'usage': USAGE})}\n\ndata: [DONE]"
        )
    await complete(model=Vendor(), parameters=parameters, stream=stream)
    payload = json.loads(model_endpoint.call_args.args[0].content)
    assert payload == {
        "model": "v2",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": stream,
        "thinking": {"type": "disabled"},
        "vendor_option": 1,
    }
    assert parameters == {"enable_thinking": False, "vendor_option": 1}


async def test_disabled_calling_omits_tool_results_and_keeps_message_media(
    model_endpoint: Mock,
) -> None:
    audio = AudioPromptMessageContent(
        format="wav", mime_type="audio/wav", url="https://cdn.test/a.wav"
    )
    video = VideoPromptMessageContent(
        format="mp4", mime_type="video/mp4", url="https://cdn.test/v.mp4"
    )
    await complete(
        credentials={**CHAT, "function_calling_type": "no_call"},
        messages=[
            SystemPromptMessage(content=[audio]),
            UserPromptMessage(),
            UserPromptMessage(content=[IMAGE, video]),
            ToolPromptMessage(tool_call_id="c1", content="res", name="calc"),
        ],
    )
    system, empty, user = json.loads(model_endpoint.call_args.args[0].content)[
        "messages"
    ]
    assert system == {"role": "system", "content": [audio.model_dump(mode="json")]}
    assert empty == {"role": "user", "content": []}
    assert user["role"] == "user"
    assert [block["type"] for block in user["content"]] == ["image_url", "video_url"]


@pytest.mark.parametrize("mode", ["tool_call", "function_call", "no_call"])
async def test_tool_history_uses_the_selected_call_format(
    model_endpoint: Mock, mode: str
) -> None:
    function = {"name": "calc", "arguments": "{}"}
    call = {"id": "call_1", "type": "function", "function": function}
    tool = {"name": "calc", "description": "c", "parameters": {}}
    await complete(
        credentials={**CHAT, "function_calling_type": mode},
        messages=[
            {"role": "assistant", "content": "calling", "tool_calls": [call]},
            ToolPromptMessage(tool_call_id="call_1", content="42", name="calc"),
        ],
        tools=[tool],
    )
    payload = json.loads(model_endpoint.call_args.args[0].content)
    if mode == "no_call":
        assert payload["messages"] == [{"role": "assistant", "content": "calling"}]
        assert "tools" not in payload
        assert "functions" not in payload
        return
    assistant, reply = payload["messages"]
    if mode == "tool_call":
        assert assistant["tool_calls"] == [call]
        assert reply == {"role": "tool", "content": "42", "tool_call_id": "call_1"}
    else:
        assert assistant["function_call"] == function
        assert reply == {"role": "function", "name": "calc", "content": "42"}
        assert payload["functions"][0]["name"] == "calc"
        assert "tools" not in payload


async def test_completion_mode_accepts_text_blocks(model_endpoint: Mock) -> None:
    model_endpoint.return_value = httpx2.Response(
        200, json={"choices": [{"text": "done"}], "usage": USAGE}
    )
    (delta,) = await complete(
        credentials={**CHAT, "mode": "completion"},
        messages=[UserPromptMessage(content=[TextPromptMessageContent(data="hi")])],
    )
    assert json.loads(model_endpoint.call_args.args[0].content)["prompt"] == "hi"
    assert delta.message.content == "done"


async def test_completion_mode_rejects_nontext_input(model_endpoint: Mock) -> None:
    with pytest.raises(InvokeError, match="Completion mode requires text input"):
        await complete(
            credentials={**CHAT, "mode": "completion"},
            messages=[UserPromptMessage(content=[IMAGE])],
        )
    model_endpoint.assert_not_called()


@pytest.mark.parametrize(
    ("mode", "choice", "expected"),
    [
        ("tool_call", {"mode": "auto"}, "auto"),
        ("tool_call", {"mode": "none"}, "none"),
        ("tool_call", {"mode": "required"}, "required"),
        (
            "tool_call",
            {"mode": "tool", "name": "calc"},
            {"type": "function", "function": {"name": "calc"}},
        ),
        ("function_call", {"mode": "tool", "name": "calc"}, {"name": "calc"}),
        ("function_call", {"mode": "required"}, {"name": "calc"}),
        ("function_call", {"mode": "none"}, "none"),
    ],
)
async def test_explicit_tool_choice_overrides_model_defaults(
    model_endpoint: Mock, mode: str, choice: dict, expected: object
) -> None:
    await complete(
        credentials={**CHAT, "function_calling_type": mode},
        tools=[{"name": "calc", "description": "calc", "parameters": {}}],
        parameters={"tool_choice": "auto"},
        tool_choice=ToolChoice.model_validate(choice),
    )
    payload = json.loads(model_endpoint.call_args.args[0].content)
    if mode == "tool_call":
        assert payload["tool_choice"] == expected
    else:
        assert "tool_choice" not in payload
        assert payload["function_call"] == expected


async def test_required_legacy_choice_cannot_silently_become_automatic(
    model_endpoint: Mock,
) -> None:
    tools = [
        {"name": name, "description": name, "parameters": {}} for name in ("a", "b")
    ]
    with pytest.raises(InvokeError, match="multiple tools"):
        await complete(
            credentials={**CHAT, "function_calling_type": "function_call"},
            tools=tools,
            tool_choice=ToolChoice(mode="required"),
        )
    with pytest.raises(InvokeError, match="enabled tool"):
        await complete(tool_choice=ToolChoice(mode="required"))
    model_endpoint.assert_not_called()


async def test_disabled_tools_cannot_be_reenabled_by_parameter_defaults(
    model_endpoint: Mock,
) -> None:
    tool = {"name": "calc", "parameters": {}}
    await complete(
        credentials={**CHAT, "function_calling_type": "tool_call"},
        parameters={
            "tools": [{"type": "function", "function": tool}],
            "functions": [tool],
            "tool_choice": "auto",
            "function_call": {"name": "calc"},
        },
        tool_choice=ToolChoice(mode="none"),
    )
    payload = json.loads(model_endpoint.call_args.args[0].content)
    assert {"functions", "tools", "tool_choice", "function_call"}.isdisjoint(payload)

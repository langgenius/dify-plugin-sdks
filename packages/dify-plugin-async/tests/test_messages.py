from decimal import Decimal

import pytest
from pydantic import ValidationError

from dify_plugin_async import (
    AgentModelConfig,
    AssistantMessage,
    DeveloperPromptMessage,
    InvokeMessage,
    LLMInvocation,
    LLMResultChunk,
    LogMetadata,
    PromptMessage,
    PromptMessageRole,
    SystemPromptMessage,
    ToolMessage,
    ToolPromptMessage,
    UserPromptMessage,
)
from dify_plugin_async.messages import parse_prompt_message

from .tool_action_plugin import Catalog


@pytest.mark.parametrize(
    "kind", ["text", "link", "image", "image_link", "binary_link", "file"]
)
def test_text_payloads_cannot_be_misread_as_json(kind: str) -> None:
    message = ToolMessage(
        type=kind, message={"text": "match", "json_object": [], "extra": "discard"}
    )
    assert isinstance(message.message, InvokeMessage.TextMessage)
    assert message.message.to_dict() == {"text": "match"}
    assert message.model_dump(mode="json")["message"] == {"text": "match"}


def test_json_message_keeps_the_object_when_the_provider_includes_text() -> None:
    amount = Decimal("1.00000000000000000001")
    payload = {
        "text": "one match",
        "json_object": {"price": amount},
        "suppress_output": True,
    }
    message = InvokeMessage("json", payload, {"cursor": "next"})
    assert isinstance(message.message, InvokeMessage.JsonMessage)
    assert message.message.json_object == {"price": amount}
    assert message.message.to_dict() == payload
    replay = ToolMessage.model_validate_json(message.model_dump_json())
    assert isinstance(replay.message, InvokeMessage.JsonMessage)
    assert replay.message.json_object == {"price": str(amount)}
    assert replay.message.to_dict()["suppress_output"] is True
    assert replay.meta == {"cursor": "next"}


@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        ("blob", {"text": "missing blob"}),
        ("blob", InvokeMessage.TextMessage(text="missing blob")),
        ("text", b"binary"),
        ("link", {"json_object": []}),
        ("json", {"text": "missing object"}),
        ("file", {"blob": "YQ=="}),
        ("variable", {"text": "missing variable"}),
        ("log", {"text": "missing log"}),
        ("retriever_resources", {"text": "missing resources"}),
    ],
)
def test_mismatched_payloads_are_rejected(kind: str, payload: object) -> None:
    with pytest.raises(ValidationError, match="message"):
        ToolMessage(type=kind, message=payload)


def test_typed_file_marker_round_trips_with_its_reference() -> None:
    marker = InvokeMessage.FileMessage(file_marker="file_marker")
    message = ToolMessage(
        type=InvokeMessage.MessageType.FILE,
        message=marker,
        meta={"file": {"id": "original"}},
    )
    assert ToolMessage.model_validate_json(message.model_dump_json()) == message
    with pytest.raises(ValidationError, match=r"meta\.file"):
        ToolMessage(type=InvokeMessage.MessageType.FILE, message=marker, meta={})


def test_log_completion_preserves_custom_metadata_and_precise_prices() -> None:
    tool = Catalog.from_credentials({})
    amount = Decimal("0.007500")
    log = tool.create_log_message(
        "search",
        {},
        status="start",
        metadata={"total_price": amount, "region": "eu"},
    )
    payload = log.model_dump()
    payload["message"]["trace_id"] = "trace"
    result = tool.finish_log_message(ToolMessage.model_validate(payload))
    assert isinstance(result.message, InvokeMessage.LogMessage)
    assert result.model_dump(mode="json")["message"]["trace_id"] == "trace"
    assert result.message.metadata == {"total_price": amount, "region": "eu"}
    assert next(iter(result.message.metadata)) is LogMetadata.TOTAL_PRICE
    assert result.model_dump(mode="json")["message"]["metadata"] == {
        "total_price": "0.007500",
        "region": "eu",
    }


@pytest.mark.parametrize(
    ("model", "role"),
    [
        (AssistantMessage, "assistant"),
        (UserPromptMessage, "user"),
        (DeveloperPromptMessage, "developer"),
        (SystemPromptMessage, "system"),
        (ToolPromptMessage, "tool"),
    ],
)
def test_prompt_roles_select_their_own_models(
    model: type[PromptMessage], role: str
) -> None:
    fields = {"role": role, "tool_call_id": "call"}
    assert isinstance(parse_prompt_message(fields), model)
    other_role = "user" if role == "assistant" else "assistant"
    with pytest.raises(ValidationError, match="role"):
        model.model_validate({**fields, "role": other_role})


@pytest.mark.parametrize(
    ("fields", "model"),
    [
        ({"role": "tool", "tool_call_id": "call"}, "ToolPromptMessage"),
        ({"role": "assistant", "tool_calls": [{"id": "call"}]}, "AssistantMessage"),
        (
            {"role": "assistant", "opaque_body": {"signature": "abc"}},
            "AssistantMessage",
        ),
    ],
)
def test_generic_prompts_reject_fields_they_would_drop(
    fields: dict, model: str
) -> None:
    with pytest.raises(ValidationError, match=model):
        PromptMessage.model_validate(fields)


def test_null_tool_calls_from_daemon_are_empty() -> None:
    chunk = LLMResultChunk.model_validate({
        "model": "chat",
        "delta": {"index": 0, "message": {"content": "", "tool_calls": None}},
    })
    assert chunk.delta.message.tool_calls == []
    assert chunk.delta.message.is_empty()
    with pytest.raises(ValidationError, match="tool_calls"):
        AssistantMessage.model_validate({"tool_calls": ""})


def test_agent_history_serializes_only_fields_declared_for_each_role() -> None:
    class ExtendedAssistant(AssistantMessage):
        internal: str

    assistant = ExtendedAssistant(internal="private", opaque_body={"signature": "abc"})
    generic = PromptMessage(role=PromptMessageRole.USER, content="question")
    plain = PromptMessage(role=PromptMessageRole.ASSISTANT, content="answer")
    config = {"provider": "local", "model": "chat", "mode": "chat"}
    history = AgentModelConfig.model_validate({
        **config,
        "history_prompt_messages": [
            generic,
            plain,
            assistant,
            {"role": "tool", "tool_call_id": "call"},
        ],
    })
    normalized = AssistantMessage(content="answer")
    assert history.history_prompt_messages[:3] == [generic, normalized, assistant]
    assert all(not message.is_empty() for message in history.history_prompt_messages)
    payload = LLMInvocation(
        config=history, prompt_messages=history.history_prompt_messages
    ).to_payload(stream=True)
    assert payload["history_prompt_messages"] == payload["prompt_messages"]
    user, answer, reply, tool = payload["prompt_messages"]
    assert user == generic.model_dump(mode="json")
    assert answer == normalized.model_dump(mode="json")
    assert answer["tool_calls"] == []
    assert reply["opaque_body"] == {"signature": "abc"}
    assert "internal" not in reply
    assert tool["tool_call_id"] == "call"
    with pytest.raises(ValidationError) as error:
        AgentModelConfig.model_validate({
            **config,
            "history_prompt_messages": [{"role": "tool"}],
        })
    assert error.value.errors()[0]["loc"] == (
        "history_prompt_messages",
        0,
        "tool",
        "tool_call_id",
    )


def test_retriever_preserves_dify_citation_metadata() -> None:
    citation = {
        "title": "文件名",
        "summary": "摘要",
        "position": 1,
        "content": "摘录",
        "document_asset_id": "v1",
        "document_revision": 3,
        "document_version": 2026,
        "files": [
            {
                "id": "file",
                "name": "report.pdf",
                "extension": "pdf",
                "mime_type": "application/pdf",
                "source_url": "/files/file",
                "size": 107,
            }
        ],
        "knowledge_fs_citation": {
            "id": "kfs_" + "1" * 32,
            "control_space_id": "00000000-0000-0000-0000-000000000004",
            "space_name": "资料库",
            "node_id": "n",
            "document_asset_id": "v1",
            "artifact_hash": "hash",
            "document_version": 2026,
            "page_number": 1,
            "section_path": ["标题"],
        },
        "doc_metadata": {"nested": [1, False, {"n": 9007199254740993}]},
    }
    message = ToolMessage(
        type="retriever_resources",
        message={"retriever_resources": [citation], "context": "text"},
    )
    (result,) = message.model_dump(mode="json")["message"]["retriever_resources"]
    assert {key: result[key] for key in citation} == citation

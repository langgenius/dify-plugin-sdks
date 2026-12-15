import pytest
from pydantic import ValidationError

from dify_plugin_async import (
    AppInvocation,
    ClassConfig,
    LLMMode,
    NodeModelConfig,
    ParameterConfig,
    ParameterExtractorInvocation,
    QuestionClassifierInvocation,
)

from .sessions import daemon

pytestmark = pytest.mark.anyio


async def test_chat_stream_preserves_events_and_sends_on_first_iteration() -> None:
    events = [
        {"event": "message", "answer": "hi"},
        {"event": "message_end", "metadata": {"a": True}},
    ]
    with daemon(*events) as (session, requests):
        fields = {
            "app_id": "chat",
            "inputs": {"filters": [9_007_199_254_740_993, None]},
            "query": "你好",
            "conversation_id": "thread",
            "user": "external",
        }
        request = AppInvocation.model_validate(fields)
        async with session.app.stream(request):
            pass
        assert not requests
        async with session.app.stream(request) as stream:
            assert [event async for event in stream] == events
        assert requests == [("app", fields | {"response_mode": "streaming"})]


async def test_unread_app_replies_are_released_after_break_or_error() -> None:
    with daemon({"event": "workflow_started"}, "stopped") as (session, _):
        request = AppInvocation(app_id="app", inputs={})
        async with session.app.stream(request) as stream:
            assert await anext(stream) == {"event": "workflow_started"}
            assert session._pending
        assert await anext(stream, None) is None
        async with session.app.stream(request) as stream:
            await anext(stream)
            with pytest.raises(Exception, match=r"^stopped$"):
                await anext(stream)


@pytest.mark.parametrize(
    ("chat", "result"),
    [
        ({"query": "hey", "conversation_id": None}, {"answer": "greetings"}),
        ({}, {"answer": "done"}),
        ({}, {"data": {"outputs": {"num": 0}}}),
    ],
)
async def test_app_complete_reads_one_reply(chat: dict, result: dict) -> None:
    with daemon(result, "unread") as (session, requests):
        request = AppInvocation(app_id="app", inputs={}, query=chat.get("query"))
        assert await session.app.complete(request) == result
        assert requests == [
            (
                "app",
                {
                    "app_id": "app",
                    "inputs": {},
                    "user": None,
                    "response_mode": "blocking",
                    **chat,
                },
            )
        ]


async def test_fetch_app_distinguishes_empty_metadata_from_no_reply() -> None:
    with daemon({}, "unread") as (session, requests):
        assert await session.app.fetch_app("app") == {}
        assert requests == [("fetch_app", {"app_id": "app"})]
    with daemon() as (session, _), pytest.raises(Exception, match="No response"):
        await session.app.fetch_app("app")


def _classifier() -> QuestionClassifierInvocation:
    return QuestionClassifierInvocation(
        model=NodeModelConfig(provider="p", name="m"),
        query="Area?",
        classes=[ClassConfig(id="0", name="Other")],
    )


async def test_node_requests_and_outputs() -> None:
    result = {
        "inputs": {"query": "Area?"},
        "process_data": {"time": 0.12},
        "outputs": {"n": 0, "ok": False, "items": []},
    }
    with daemon(result, "unread") as (session, requests):
        parameter = {
            "name": "room",
            "type": "select",
            "options": ["A", "B"],
            "description": "Room",
            "required": False,
        }
        request = ParameterExtractorInvocation(
            model=NodeModelConfig(
                provider="p",
                name="m",
                mode=LLMMode.COMPLETION,
                completion_params={"temperature": 0},
            ),
            query="Area?",
            instruction="Extract",
            parameters=[ParameterConfig.model_validate(parameter)],
        )
        extracted = await session.workflow_node.parameter_extractor(request)
        classified = await session.workflow_node.question_classifier(_classifier())
        assert extracted.model_dump() == classified.model_dump() == result
        assert requests == [
            (
                "node_parameter_extractor",
                {
                    "parameters": [parameter],
                    "model": {
                        "provider": "p",
                        "name": "m",
                        "mode": "completion",
                        "completion_params": {"temperature": 0},
                    },
                    "query": "Area?",
                    "instruction": "Extract",
                },
            ),
            (
                "node_question_classifier",
                {
                    "classes": [{"id": "0", "name": "Other"}],
                    "model": {
                        "provider": "p",
                        "name": "m",
                        "mode": "chat",
                        "completion_params": {},
                    },
                    "query": "Area?",
                    "instruction": "",
                },
            ),
        ]


@pytest.mark.parametrize(
    ("events", "error"),
    [
        ([], "No response"),
        (["failed"], "^failed$"),
        ([{"inputs": {"secret": "sensitive"}, "process_data": {}}], "outputs"),
    ],
)
async def test_node_failure_releases_unread_data(events: list, error: str) -> None:
    with daemon(*events) as (session, _):
        with pytest.raises(Exception, match=error) as caught:
            await session.workflow_node.question_classifier(_classifier())
        assert "sensitive" not in str(caught.value)


def test_chat_fields_require_a_query_and_callers_cannot_override_the_mode() -> None:
    with pytest.raises(ValidationError, match="chat query"):
        AppInvocation(app_id="a", inputs={}, conversation_id="thread")
    with pytest.raises(ValidationError, match="response_mode"):
        AppInvocation.model_validate({
            "app_id": "a",
            "inputs": {},
            "response_mode": "streaming",
        })

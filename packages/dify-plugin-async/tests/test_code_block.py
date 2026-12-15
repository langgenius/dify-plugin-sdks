import asyncio
from collections.abc import AsyncIterator
from typing import Self
from unittest.mock import AsyncMock

import pytest

from dify_plugin_async import (
    AssistantMessage,
    Delta,
    InvokeError,
    LargeLanguageModel,
    LLMResult,
    LLMResultChunk,
)
from dify_plugin_async.code_block import CodeBlockText, code_block_prompt
from dify_plugin_async.messages import (
    ImagePromptMessageContent,
    SystemPromptMessage,
    TextPromptMessageContent,
    UserPromptMessage,
)
from dify_plugin_async.model import LLMResultWithStructuredOutput


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('````json\n{"a": 1}\n````', '{"a": 1}\n'),
        ('`````json\n{"a": 1}\n`````', '{"a": 1}\n'),
        ('``````json\n{"inner": "```"}\n``````', '{"inner": "```"}\n'),
        ('```json\n{"a": 1}\n   ```', '{"a": 1}\n'),
        ("```xml\n  <x>a</x>\n  ```", "  <x>a</x>\n"),
        ("```xml\n    ```\n  <x/>\n```", "    ```\n  <x/>\n"),
        ("```xml\n\t```\n<x/>\n```", "\t```\n<x/>\n"),
        ("```xml\n    ```", "    ```"),
        ("```xml\n    ```code```\n</xml>\n```", "    ```code```\n</xml>\n"),
        ("```xml\n    <x/>```", "    <x/>"),
        ('```json\n{"a":1}``` \n', '{"a":1}'),
        ('```json\n{"a":1}``` ', '{"a":1}'),
        ('```json\n{"a":1}``` ```\n', '{"a":1}``` '),
        ('```json\n{"code": "``` foo"}\n```', '{"code": "``` foo"}\n'),
        ('```json\n{"s": "a```b"}\n```', '{"s": "a```b"}\n'),
        ('hello\n```json\n{"a":1}\n```', 'hello\n{"a":1}\n'),
        ('hello\n````json\n{"a":1}\n````', 'hello\n{"a":1}\n'),
        ('{"a":1}``` \nnext', '{"a":1}next'),
        ('{"a":1}``` \r\nnext', '{"a":1}next'),
        ('{"a":1}```\r', '{"a":1}'),
        ('{"a":1}``` \rfoo', '{"a":1}``` \rfoo'),
        ('```json{"a": 1}```', '{"a": 1}'),
        ("```xml <a/>```", "<a/>"),
        ("```json```", ""),
        ("```json``", ""),
        ("```", ""),
        ('```json title=demo\n{"x": 2}\n```', '{"x": 2}\n'),
        ("   \n  plain", "   \n  plain"),
        ("  ``", "  ``"),
        ("```json", ""),
        ("hello\n```json", "hello\n"),
        ("plain```", "plain"),
        ("```json\n  ``", "  ``"),
    ],
)
def test_fence_removal_is_independent_of_chunk_boundaries(
    raw: str, expected: str
) -> None:
    for chunks in ((raw,), raw):
        parser = CodeBlockText()
        assert (
            "".join(parser.feed(part) for part in chunks) + parser.flush() == expected
        )
        assert not parser.flush()


def test_long_lines_preserve_indentation_and_content() -> None:
    spaces = " " * 200_000
    word = "a" * 200_000
    body = '{"k":"' + word + '"}'
    for text, expected in (
        (f"```json\n{body}\n```", body + "\n"),
        (spaces + "ok", spaces + "ok"),
        (f"```{word}\n{{}}\n```", "{}\n"),
        (f"x\n```{word}\ny", "x\ny"),
        (f"```xml\n     {spaces}```\n<x/>\n```", f"     {spaces}```\n<x/>\n"),
        ('```json\n{"a":1}```' + spaces + "\nignored", '{"a":1}'),
    ):
        parser = CodeBlockText()
        assert parser.feed(text) + parser.flush() == expected


def test_prompt_preserves_system_text_and_appends_fence_after_image() -> None:
    image = ImagePromptMessageContent(
        format="png", mime_type="image/png", url="https://i"
    )
    system, user = code_block_prompt(
        [
            SystemPromptMessage(
                content=[TextPromptMessageContent(data="Rule A"), image]
            ),
            UserPromptMessage(content=[image]),
        ],
        "JSON",
    )
    assert "Rule A" in system.get_text_content()
    assert user.content == [image, TextPromptMessageContent(data="```JSON\n")]


def test_empty_prompt_gets_instructions_and_opening_fence() -> None:
    system, user = code_block_prompt(
        [SystemPromptMessage(), UserPromptMessage()], "XML"
    )
    assert "Please output a valid XML object." in system.get_text_content()
    assert user.content == "```XML\n"


def test_chat_format_preserves_the_original_user_prompt() -> None:
    original = UserPromptMessage(content="question")
    _, user = code_block_prompt([original], "JSON")
    assert user.content == "question\n```JSON\n"
    assert original.content == "question"


def test_empty_stop_tokens_are_ignored() -> None:
    assert LargeLanguageModel.enforce_stop_tokens("hello", [""]) == "hello"
    assert LargeLanguageModel.enforce_stop_tokens("helloEND", ["", "END"]) == "hello"


async def _format(
    monkeypatch: pytest.MonkeyPatch, output: object
) -> list[LLMResultChunk]:
    model = LargeLanguageModel.from_declarations([
        {
            "model": "m",
            "model_type": "llm",
            "model_properties": {},
            "parameter_rules": [
                {"name": "response_format", "use_template": "response_format"}
            ],
        }
    ])
    monkeypatch.setattr(model, "_invoke", AsyncMock(return_value=output))
    return [
        chunk
        async for chunk in model.invoke(
            model="m",
            credentials={},
            prompt_messages=[],
            model_parameters={"response_format": "JSON"},
            tools=None,
            stop=None,
            stream=not isinstance(output, LLMResult),
            user_id="u",
        )
    ]


@pytest.mark.anyio
async def test_completion_format_uses_declared_mode_without_credential_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = LargeLanguageModel.from_declarations([
        {
            "model": "m",
            "model_type": "llm",
            "model_properties": {"mode": "completion"},
            "parameter_rules": [
                {"name": "response_format", "use_template": "response_format"}
            ],
        }
    ])
    invoke = AsyncMock(
        return_value=LLMResult(model="m", message=AssistantMessage(content="{}"))
    )
    monkeypatch.setattr(model, "_invoke", invoke)
    async for _ in model.invoke(
        model="m",
        credentials={},
        prompt_messages=[{"role": "user", "content": "Original input"}],
        model_parameters={"response_format": "JSON"},
        tools=None,
        stop=None,
        stream=False,
        user_id="u",
    ):
        pass
    assert invoke.await_args is not None
    (prompt,) = invoke.await_args.args[0].prompt_messages
    assert isinstance(prompt, UserPromptMessage)
    assert prompt.content.endswith("Original input\n```JSON\n")


@pytest.mark.anyio
@pytest.mark.parametrize("structured", [False, True])
async def test_buffered_result_keeps_provider_message(
    monkeypatch: pytest.MonkeyPatch, structured: bool
) -> None:
    raw = '```json\n{"k": 1}\n```'
    message = AssistantMessage(content=raw)
    result = (
        LLMResultWithStructuredOutput(
            model="m", message=message, structured_output={"k": 1}
        )
        if structured
        else LLMResult(model="m", message=message)
    )
    (chunk,) = await _format(monkeypatch, result)
    assert chunk.delta.message.content == '{"k": 1}\n'
    assert getattr(chunk, "structured_output", None) == (
        {"k": 1} if structured else None
    )
    assert result.message.content == raw


@pytest.mark.anyio
async def test_stream_delivers_final_text_before_finish_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def source() -> AsyncIterator[LLMResultChunk]:
        yield LLMResultChunk(
            model="m",
            delta=Delta(
                index=0,
                message=AssistantMessage(content='```json\n{"a":'),
                finish_reason="",
            ),
        )
        await asyncio.sleep(0)
        yield LLMResultChunk(
            model="m",
            delta=Delta(
                index=1,
                message=AssistantMessage(content="1}\n```"),
                finish_reason="stop",
            ),
        )

    chunks = await _format(monkeypatch, source())
    assert chunks[-2].delta.message.content == "1}\n"
    assert chunks[-1].delta.finish_reason == "stop"
    assert not chunks[-1].delta.message.content


@pytest.mark.anyio
async def test_stream_without_finish_reason_keeps_partial_backticks_at_eof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def source() -> AsyncIterator[LLMResultChunk]:
        for index, text in enumerate(("plain`", "`")):
            await asyncio.sleep(0)
            yield LLMResultChunk(
                model="m",
                delta=Delta(index=index, message=AssistantMessage(content=text)),
            )

    chunks = await _format(monkeypatch, source())
    assert (
        "".join(chunk.delta.message.get_text_content() for chunk in chunks) == "plain``"
    )


@pytest.mark.anyio
@pytest.mark.parametrize("fail", [False, True], ids=["complete", "iterator-failure"])
async def test_stream_closes_the_iterator_before_its_source(
    monkeypatch: pytest.MonkeyPatch, fail: bool
) -> None:
    closed = []

    class Parts:
        sent = False

        def __aiter__(self) -> Self:
            return self

        async def __anext__(self) -> LLMResultChunk:
            if self.sent:
                raise StopAsyncIteration
            self.sent = True
            message = AssistantMessage(content='```json\n{"ok":1}\n```')
            return LLMResultChunk(model="m", delta=Delta(index=0, message=message))

        async def aclose(self) -> None:
            closed.append("iterator")

    class Chunks:
        def __aiter__(self) -> AsyncIterator[LLMResultChunk]:
            if fail:
                msg = "bad iterator"
                raise RuntimeError(msg)
            return Parts()

        async def aclose(self) -> None:
            closed.append("iterable")

    if fail:
        with pytest.raises(InvokeError, match="bad iterator"):
            await _format(monkeypatch, Chunks())
        assert closed == ["iterable"]
    else:
        chunks = await _format(monkeypatch, Chunks())
        assert (
            "".join(chunk.delta.message.get_text_content() for chunk in chunks)
            == '{"ok":1}\n'
        )
        assert closed == ["iterator", "iterable"]

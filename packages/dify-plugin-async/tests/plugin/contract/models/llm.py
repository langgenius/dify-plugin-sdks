import asyncio
from collections.abc import AsyncGenerator, Sized
from typing import Literal, cast

from pydantic import JsonValue

from dify_plugin_async.messages import AssistantMessage, PromptMessage
from dify_plugin_async.model import (
    LargeLanguageModel,
    LLMPollingResult,
    LLMPollingStatus,
    LLMResult,
    LLMResultChunk,
)
from dify_plugin_async.tool_schema import PromptMessageTool


class EchoLLM(LargeLanguageModel):
    async def validate_credentials(self, model: str, credentials: dict) -> None:
        del model
        if credentials.get("api_key") != "valid":
            msg = "invalid credentials"
            raise ValueError(msg)

    async def _invoke(
        self,
        model: str,
        credentials: dict,
        prompt_messages: list[PromptMessage],
        model_parameters: dict,
        tools: list[PromptMessageTool] | None = None,
        stop: list[str] | None = None,
        stream: bool = True,
        user: str | None = None,
    ) -> LLMResult | AsyncGenerator[LLMResultChunk, None]:
        del credentials, model_parameters, tools, stop, user
        result = LLMResult(
            model=model, message=AssistantMessage(content=prompt_messages[0].content)
        )
        if not stream:
            return result

        async def chunks() -> AsyncGenerator[LLMResultChunk, None]:
            await asyncio.sleep(0)
            yield result.to_llm_result_chunk()

        return chunks()

    async def get_num_tokens(
        self,
        model: str,
        credentials: dict,
        prompt_messages: list[PromptMessage],
        tools: list[PromptMessageTool] | None,
    ) -> int:
        del model, credentials, tools
        return sum(len(cast("Sized", message.content)) for message in prompt_messages)

    async def _start_polling(
        self,
        model: str,
        credentials: dict,
        prompt_messages: list[PromptMessage],
        model_parameters: dict,
        tools: list[PromptMessageTool] | None = None,
        stop: list[str] | None = None,
        stream: Literal[False] = False,
        user: str | None = None,
        json_schema: dict[str, JsonValue] | None = None,
    ) -> LLMPollingResult:
        del credentials, model_parameters, tools, stop, stream, user
        return LLMPollingResult(
            status=LLMPollingStatus.RUNNING,
            plugin_state={
                "model": model,
                "content": prompt_messages[0].content,
                "json_schema": json_schema,
            },
            next_check_after_seconds=1,
        )

    async def _check_polling(
        self,
        model: str,
        credentials: dict,
        plugin_state: dict[str, JsonValue],
        user: str | None = None,
    ) -> LLMPollingResult:
        del credentials, user
        return LLMPollingResult(
            status=LLMPollingStatus.SUCCEEDED,
            result=LLMResult(
                model=model,
                message=AssistantMessage.model_validate({
                    "content": plugin_state["content"]
                }),
            ),
        )

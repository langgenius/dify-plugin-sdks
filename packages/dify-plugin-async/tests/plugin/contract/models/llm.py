import asyncio
from collections.abc import AsyncGenerator, Sequence, Sized
from typing import cast

from dify_plugin_async.messages import AssistantMessage, PromptMessage
from dify_plugin_async.model import (
    CheckPollingRequest,
    LargeLanguageModel,
    LLMPollingResult,
    LLMPollingStatus,
    LLMRequest,
    LLMResult,
    LLMResultChunk,
    StartPollingRequest,
)
from dify_plugin_async.tool_schema import PromptMessageTool


class EchoLLM(LargeLanguageModel):
    async def validate_credentials(self, model: str, credentials: dict) -> None:
        del model
        if credentials.get("api_key") != "valid":
            msg = "invalid credentials"
            raise ValueError(msg)

    async def _invoke(
        self, request: LLMRequest
    ) -> LLMResult | AsyncGenerator[LLMResultChunk, None]:
        result = LLMResult(
            model=request.model,
            message=AssistantMessage(content=request.prompt_messages[0].content),
        )
        if not request.stream:
            return result

        async def chunks() -> AsyncGenerator[LLMResultChunk, None]:
            await asyncio.sleep(0)
            yield result.to_llm_result_chunk()

        return chunks()

    async def get_num_tokens(
        self,
        model: str,
        credentials: dict,
        prompt_messages: Sequence[PromptMessage],
        tools: Sequence[PromptMessageTool] | None,
    ) -> int:
        del model, credentials, tools
        return sum(len(cast("Sized", message.content)) for message in prompt_messages)

    async def _start_polling(self, request: StartPollingRequest) -> LLMPollingResult:
        return LLMPollingResult(
            status=LLMPollingStatus.RUNNING,
            plugin_state={
                "model": request.model,
                "content": request.prompt_messages[0].content,
                "json_schema": request.json_schema,
            },
            next_check_after_seconds=1,
        )

    async def _check_polling(self, request: CheckPollingRequest) -> LLMPollingResult:
        return LLMPollingResult(
            status=LLMPollingStatus.SUCCEEDED,
            result=LLMResult(
                model=request.model,
                message=AssistantMessage.model_validate({
                    "content": request.plugin_state["content"]
                }),
            ),
        )

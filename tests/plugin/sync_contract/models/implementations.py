from collections.abc import Iterator, Sequence
from decimal import Decimal

import dify_plugin_sdk as sdk
from dify_plugin_sdk.sync import (
    LargeLanguageModel,
    ModerationModel,
    RerankModel,
    Speech2TextModel,
    TextEmbeddingModel,
    TTSModel,
)


class ContractLLM(LargeLanguageModel):
    def validate_credentials(self, model: str, credentials: dict) -> None:
        assert model == "echo"
        assert credentials["api_key"] == "valid"

    def _invoke(self, request: sdk.LLMRequest) -> Iterator[sdk.LLMResultChunk]:
        result = sdk.LLMResult(
            model=request.model,
            message=sdk.AssistantMessage(content=request.prompt_messages[0].content),
        )
        yield result.to_llm_result_chunk()

    def get_num_tokens(
        self,
        model: str,
        credentials: dict,
        prompt_messages: Sequence[sdk.PromptMessage],
        tools: Sequence[sdk.PromptMessageTool] | None,
    ) -> int:
        del model, credentials, tools
        return sum(len(message.get_text_content()) for message in prompt_messages)

    def _start_polling(self, request: sdk.StartPollingRequest) -> sdk.LLMPollingResult:
        return sdk.LLMPollingResult(
            status=sdk.LLMPollingStatus.RUNNING,
            plugin_state={
                "model": request.model,
                "content": request.prompt_messages[0].content,
                "json_schema": request.json_schema,
            },
            next_check_after_seconds=1,
        )

    def _check_polling(self, request: sdk.CheckPollingRequest) -> sdk.LLMPollingResult:
        return sdk.LLMPollingResult(
            status=sdk.LLMPollingStatus.SUCCEEDED,
            result=sdk.LLMResult(
                model=request.model,
                message=sdk.AssistantMessage.model_validate(request.plugin_state),
            ),
        )


class ContractEmbedding(TextEmbeddingModel):
    def get_num_tokens(
        self, model: str, credentials: dict, texts: list[str]
    ) -> list[int]:
        del model, credentials
        return [len(text) for text in texts]

    def _invoke(self, request: sdk.EmbeddingRequest) -> sdk.TextEmbeddingResult:
        tokens = self.get_num_tokens(request.model, request.credentials, request.texts)
        return sdk.TextEmbeddingResult(
            model=request.model,
            embeddings=[[float(n)] for n in tokens],
            usage=sdk.EmbeddingUsage(
                tokens=0,
                total_tokens=0,
                unit_price=Decimal(0),
                price_unit=Decimal(0),
                total_price=Decimal(0),
                currency="USD",
                latency=0,
            ),
        )

    def _invoke_multimodal(
        self, request: sdk.MultimodalEmbeddingRequest
    ) -> sdk.MultiModalEmbeddingResult:
        result = self._invoke(
            sdk.EmbeddingRequest(
                model=request.model,
                credentials=request.credentials,
                texts=[doc.content for doc in request.documents],
                user_id=request.user_id,
                input_type=request.input_type,
            )
        )
        return sdk.MultiModalEmbeddingResult(**result.model_dump())


class ContractRerank(RerankModel):
    def _invoke(self, request: sdk.RerankRequest) -> sdk.RerankResult:
        return sdk.RerankResult(
            model=request.model,
            docs=[sdk.RerankDocument(index=0, text=request.docs[0], score=0.9)],
        )

    def _invoke_multimodal(
        self, request: sdk.MultimodalRerankRequest
    ) -> sdk.MultiModalRerankResult:
        return sdk.MultiModalRerankResult(
            model=request.model,
            docs=[sdk.RerankDocument(index=0, text=request.docs[0].content, score=0.9)],
        )


class ContractTTS(TTSModel):
    def _invoke(self, request: sdk.TTSRequest) -> bytes:
        return request.content_text.encode()


class ContractSpeechToText(Speech2TextModel):
    def _invoke(self, request: sdk.SpeechRequest) -> str:
        return request.file.read().decode()


class ContractModeration(ModerationModel):
    def _invoke(self, request: sdk.ModerationRequest) -> bool:
        return request.text == "blocked"

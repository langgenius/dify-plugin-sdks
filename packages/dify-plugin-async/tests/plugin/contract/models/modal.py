from decimal import Decimal

from dify_plugin_async.model_modal import (
    EmbeddingRequest,
    EmbeddingUsage,
    ModerationModel,
    ModerationRequest,
    MultimodalEmbeddingRequest,
    MultiModalEmbeddingResult,
    MultimodalRerankRequest,
    MultiModalRerankResult,
    RerankDocument,
    RerankModel,
    RerankRequest,
    RerankResult,
    Speech2TextModel,
    SpeechRequest,
    TextEmbeddingModel,
    TextEmbeddingResult,
    TTSModel,
    TTSRequest,
)


class ContractCredentials:
    async def validate_credentials(self, model: str, credentials: dict) -> None:
        del model
        if credentials.get("api_key") != "valid":
            msg = "invalid credentials"
            raise ValueError(msg)


class ContractEmbedding(ContractCredentials, TextEmbeddingModel):
    async def get_num_tokens(
        self, model: str, credentials: dict, texts: list[str]
    ) -> list[int]:
        del model, credentials
        return [len(text) for text in texts]

    async def _invoke(self, request: EmbeddingRequest) -> TextEmbeddingResult:
        tokens = await self.get_num_tokens(
            request.model, request.credentials, request.texts
        )
        return TextEmbeddingResult(
            model=request.model,
            embeddings=[[float(n)] for n in tokens],
            usage=EmbeddingUsage(
                tokens=0,
                total_tokens=0,
                unit_price=Decimal(0),
                price_unit=Decimal(0),
                total_price=Decimal(0),
                currency="USD",
                latency=0,
            ),
        )

    async def _invoke_multimodal(
        self, request: MultimodalEmbeddingRequest
    ) -> MultiModalEmbeddingResult:
        result = await self._invoke(
            EmbeddingRequest(
                model=request.model,
                credentials=request.credentials,
                texts=[item.content for item in request.documents],
                user_id=request.user_id,
                input_type=request.input_type,
            )
        )
        return MultiModalEmbeddingResult(
            model=result.model, embeddings=result.embeddings, usage=result.usage
        )


class ContractRerank(ContractCredentials, RerankModel):
    async def _invoke(self, request: RerankRequest) -> RerankResult:
        return RerankResult(
            model=request.model,
            docs=[RerankDocument(index=0, text=request.docs[0], score=0.9)],
        )

    async def _invoke_multimodal(
        self, request: MultimodalRerankRequest
    ) -> MultiModalRerankResult:
        return MultiModalRerankResult(
            model=request.model,
            docs=[RerankDocument(index=0, text=request.docs[0].content, score=0.9)],
        )


class ContractTTS(ContractCredentials, TTSModel):
    async def _invoke(self, request: TTSRequest) -> bytes:
        return request.content_text.encode()


class ContractSpeechToText(ContractCredentials, Speech2TextModel):
    async def _invoke(self, request: SpeechRequest) -> str:
        return request.file.read().decode()


class ContractModeration(ContractCredentials, ModerationModel):
    async def _invoke(self, request: ModerationRequest) -> bool:
        return request.text == "blocked"

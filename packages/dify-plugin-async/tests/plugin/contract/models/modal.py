from collections.abc import Sequence
from decimal import Decimal
from typing import IO

from dify_plugin_async.model_modal import (
    EmbeddingInputType,
    EmbeddingUsage,
    ModerationModel,
    MultiModalContent,
    MultiModalEmbeddingResult,
    MultiModalRerankResult,
    RerankDocument,
    RerankModel,
    RerankResult,
    Speech2TextModel,
    TextEmbeddingModel,
    TextEmbeddingResult,
    TTSModel,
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

    async def _invoke(
        self,
        model: str,
        credentials: dict,
        texts: list[str],
        user: str | None = None,
        input_type: EmbeddingInputType = EmbeddingInputType.DOCUMENT,
    ) -> TextEmbeddingResult:
        del user, input_type
        return TextEmbeddingResult(
            model=model,
            embeddings=[
                [float(n)] for n in await self.get_num_tokens(model, credentials, texts)
            ],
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
        self,
        model: str,
        credentials: dict,
        documents: list[MultiModalContent],
        user: str | None = None,
        input_type: EmbeddingInputType = EmbeddingInputType.DOCUMENT,
    ) -> MultiModalEmbeddingResult:
        result = await self._invoke(
            model, credentials, [item.content for item in documents], user, input_type
        )
        return MultiModalEmbeddingResult(**result.model_dump())


class ContractRerank(ContractCredentials, RerankModel):
    async def _invoke(
        self,
        model: str,
        credentials: dict,
        query: str,
        docs: list[str],
        score_threshold: float | None = None,
        top_n: int | None = None,
        user: str | None = None,
    ) -> RerankResult:
        del credentials, query, score_threshold, top_n, user
        return RerankResult(
            model=model, docs=[RerankDocument(index=0, text=docs[0], score=0.9)]
        )

    async def _invoke_multimodal(
        self,
        model: str,
        credentials: dict,
        query: MultiModalContent,
        docs: Sequence[MultiModalContent],
        score_threshold: float | None = None,
        top_n: int | None = None,
        user: str | None = None,
    ) -> MultiModalRerankResult:
        result = await self._invoke(
            model,
            credentials,
            query.content,
            [item.content for item in docs],
            score_threshold,
            top_n,
            user,
        )
        return MultiModalRerankResult(**result.model_dump())


class ContractTTS(ContractCredentials, TTSModel):
    async def _invoke(
        self,
        model: str,
        tenant_id: str,
        credentials: dict,
        content_text: str,
        voice: str,
        user: str | None = None,
    ) -> bytes:
        del model, tenant_id, credentials, voice, user
        return content_text.encode()


class ContractSpeechToText(ContractCredentials, Speech2TextModel):
    async def _invoke(
        self, model: str, credentials: dict, file: IO[bytes], user: str | None = None
    ) -> str:
        del model, credentials, user
        return file.read().decode()


class ContractModeration(ContractCredentials, ModerationModel):
    async def _invoke(
        self, model: str, credentials: dict, text: str, user: str | None = None
    ) -> bool:
        del model, credentials, user
        return text == "blocked"

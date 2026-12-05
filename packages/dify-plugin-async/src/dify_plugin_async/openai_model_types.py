"""OpenAI compatible embedding, rerank and audio adapters."""

import json
import math
import os
from collections.abc import AsyncGenerator, Generator
from contextlib import (
    AsyncExitStack,
    ExitStack,
    aclosing,
    asynccontextmanager,
    contextmanager,
)
from dataclasses import dataclass
from functools import partial
from http import HTTPStatus
from inspect import isawaitable
from itertools import batched
from operator import itemgetter
from pathlib import Path
from tempfile import SpooledTemporaryFile
from threading import Event
from time import monotonic
from typing import IO, cast
from urllib.parse import urljoin, urlsplit, urlunsplit
from uuid import uuid4

import httpx2

from . import workers
from .config import DifyPluginEnv
from .errors import InvokeAuthorizationError, InvokeError
from .http import request_client, request_headers
from .http_content import decode_requests_content
from .model_modal import (
    EmbeddingInputType,
    EmbeddingUsage,
    RerankDocument,
    RerankModel,
    RerankResult,
    Speech2TextModel,
    TextEmbeddingModel,
    TextEmbeddingResult,
    TTSModel,
)
from .model_schema import ModelPropertyKey, ModelSchema, PriceType
from .openai_compatible import (
    _HTTP_ERRORS,
    CredentialsValidateFailedError,
    _body,
)
from .session import get_current_session

_AUDIO_CHUNK_BYTES = 64 * 1024
_AUDIO_BATCH_BYTES = 1024 * 1024
_AUDIO_BATCH_READS = 128


@dataclass
class _AudioUpload:
    body: IO[bytes]
    content_type: str
    length: int

    async def __aiter__(self) -> AsyncGenerator[bytes, None]:
        # Each iteration starts a new send, including a redirected POST.
        await workers.run_blocking(lambda: self.body.seek(0), wait_on_cancel=True)
        read = partial(self.body.read, _AUDIO_CHUNK_BYTES)
        while chunk := await workers.run_blocking(read, wait_on_cancel=True):
            yield chunk


def _config() -> DifyPluginEnv:
    session = get_current_session()
    return session.config if session else DifyPluginEnv()


@contextmanager
def _credential_check() -> Generator[None, None, None]:
    try:
        yield
    except Exception as exc:
        raise CredentialsValidateFailedError(str(exc)) from exc


@asynccontextmanager
async def _post(
    path: str,
    credentials: dict,
    *,
    payload: dict | None = None,
    multipart: _AudioUpload | None = None,
) -> AsyncGenerator[httpx2.Response, None]:
    base = credentials.get(
        "endpoint_url",
        "https://api.openai.com/v1/" if path == "audio/transcriptions" else "",
    )
    if path == "rerank":
        # Jina joins the path component, dropping any query and fragment.
        parts = urlsplit(base)
        url = urlunsplit(
            parts._replace(
                path=parts.path.rstrip("/") + "/rerank", query="", fragment=""
            )
        )
    else:
        url = urljoin(base.rstrip("/") + "/", path)
    headers = {}
    if key := credentials.get("api_key"):
        headers["Authorization"] = f"Bearer {key}"
    if multipart is not None:
        headers["Content-Type"] = multipart.content_type
        headers["Content-Length"] = str(multipart.length)
    try:
        fields = request_headers(headers)
    except (TypeError, ValueError) as exc:
        raise InvokeAuthorizationError from exc
    timeout = (
        httpx2.Timeout(60)
        if path == "rerank"
        else httpx2.Timeout(300, connect=10, write=10)
    )
    async with (
        request_client(target_url=url) as client,
        client.stream(
            "POST",
            url,
            headers=fields,
            json=payload,
            content=multipart,
            timeout=timeout,
        ) as response,
    ):
        yield response


async def _response_body(response: httpx2.Response) -> str | bytes:
    async with aclosing(_body(response)) as chunks:
        raw = b"".join([chunk async for chunk in chunks])
    return decode_requests_content(response, raw)


async def _check_audio_status(response: httpx2.Response) -> None:
    if response.status_code != HTTPStatus.OK:
        reason = await _response_body(response)
        if isinstance(reason, bytes):
            reason = reason.decode("utf-8", errors="replace")
        raise ValueError(reason or "Bad Request Error")


def _vectors(rows: object, count: int, dimension: int | None) -> list[list[float]]:
    if not isinstance(rows, list) or len(rows) != count:
        msg = "Embedding response must contain one vector per input"
        raise ValueError(msg)
    if not all(isinstance(row, dict) for row in rows):
        msg = "Embedding response entries must be objects"
        raise ValueError(msg)
    if any("index" in row for row in rows):
        indices = [row.get("index") for row in rows]
        if any(type(index) is not int for index in indices) or set(indices) != set(
            range(count)
        ):
            msg = "Embedding indices must cover every input exactly once"
            raise ValueError(msg)
        rows = sorted(rows, key=itemgetter("index"))

    vectors = []
    for row in rows:
        vector = row.get("embedding")
        if not isinstance(vector, list) or not vector:
            msg = "Embedding vectors must be nonempty arrays"
            raise ValueError(msg)
        if dimension is None:
            dimension = len(vector)
        if len(vector) != dimension:
            msg = "Embedding vectors must have consistent dimensions across batches"
            raise ValueError(msg)
        if not all(
            type(value) in {int, float} and math.isfinite(value) for value in vector
        ):
            msg = "Embedding vectors must contain finite numeric values"
            raise ValueError(msg)
        vectors.append(vector)
    return vectors


class _OpenAIHTTP:
    @property
    def _invoke_error_mapping(
        self,
    ) -> dict[type[InvokeError], tuple[type[Exception], ...]]:
        return _HTTP_ERRORS.copy()


class OpenAICompatibleEmbedding(_OpenAIHTTP, TextEmbeddingModel):
    async def _fit_embedding(self, text: str, limit: int) -> str:
        full_count = await self._get_num_tokens_by_gpt2(text)
        if full_count <= limit:
            return text
        # BPE merges can make a longer prefix fit after a shorter one failed.
        low, high = 0, len(text)
        for estimate in (limit, len(text) * limit // full_count):
            if (
                low < estimate < high
                and await self._get_num_tokens_by_gpt2(text[:estimate]) <= limit
            ):
                low = estimate
        while high - low > 1:
            pivot = (high + low) // 2
            if await self._get_num_tokens_by_gpt2(text[:pivot]) <= limit:
                low = pivot
            else:
                high = pivot
        return text[:low]

    async def get_customizable_model_schema(
        self, model: str, credentials: dict
    ) -> ModelSchema:
        return ModelSchema.model_validate({
            "model": model,
            "model_type": "text-embedding",
            "fetch_from": "customizable-model",
            "model_properties": {
                "context_size": int(credentials.get("context_size", 512)),
                "max_chunks": 1,
            },
            "pricing": {
                "input": credentials.get("input_price", 0),
                "unit": credentials.get("unit", 0),
                "currency": credentials.get("currency", "USD"),
            },
        })

    async def get_num_tokens(
        self, model: str, credentials: dict, texts: list[str]
    ) -> list[int]:
        del model, credentials
        return [await self._get_num_tokens_by_gpt2(text) for text in texts]

    async def validate_credentials(self, model: str, credentials: dict) -> None:
        payload = {
            "input": ["ping"],
            "model": credentials.get("endpoint_model_name", model),
        }
        with _credential_check():
            async with _post("embeddings", credentials, payload=payload) as response:
                if response.status_code != HTTPStatus.OK:
                    status = response.status_code
                    msg = f"Credentials validation failed with status code {status}"
                    raise CredentialsValidateFailedError(msg)
                try:
                    result = json.loads(await _response_body(response))
                except json.JSONDecodeError as exc:
                    msg = "Credentials validation failed: JSON decode error"
                    raise CredentialsValidateFailedError(msg) from exc
                if "model" not in result:
                    msg = "Credentials validation failed: invalid response"
                    raise CredentialsValidateFailedError(msg)

    async def _invoke(
        self,
        model: str,
        credentials: dict,
        texts: list[str],
        user: str | None = None,
        input_type: EmbeddingInputType = EmbeddingInputType.DOCUMENT,
    ) -> TextEmbeddingResult:
        del input_type
        started = monotonic()
        context_size = await self._get_context_size(model, credentials)
        max_chunks = await self._get_max_chunks(model, credentials)
        if context_size < 0:
            msg = "Embedding context size must be nonnegative"
            raise ValueError(msg)
        model_name = credentials.get("endpoint_model_name", model)
        embeddings = []
        tokens = 0
        for batch in batched(texts, max_chunks):
            inputs = [await self._fit_embedding(text, context_size) for text in batch]
            payload = {
                "model": model_name,
                "input": inputs,
                "encoding_format": "float",
            }
            if user:
                payload["user"] = user
            async with _post("embeddings", credentials, payload=payload) as response:
                if response.status_code >= HTTPStatus.BAD_REQUEST:
                    msg = f"Model endpoint returned HTTP {response.status_code}"
                    raise httpx2.HTTPStatusError(
                        msg, request=response.request, response=response
                    )
                result = json.loads(await _response_body(response))
            embeddings.extend(
                _vectors(
                    result["data"],
                    len(batch),
                    len(embeddings[0]) if embeddings else None,
                )
            )
            tokens += result["usage"]["total_tokens"]

        price = await self.get_price(model, credentials, PriceType.INPUT, tokens)
        return TextEmbeddingResult(
            model=model,
            embeddings=embeddings,
            usage=EmbeddingUsage(
                tokens=tokens,
                total_tokens=tokens,
                unit_price=price.unit_price,
                price_unit=price.unit,
                total_price=price.total_amount,
                currency=price.currency,
                latency=monotonic() - started,
            ),
        )


class OpenAICompatibleRerank(RerankModel):
    async def get_customizable_model_schema(
        self, model: str, credentials: dict
    ) -> ModelSchema:
        del credentials
        return ModelSchema.model_validate({
            "model": model,
            "model_type": "rerank",
            "fetch_from": "customizable-model",
            "model_properties": {},
        })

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
        del user
        if not docs:
            return RerankResult(model=model, docs=[])
        if not credentials["endpoint_url"]:
            msg = "server_url is required"
            raise ValueError(msg)
        if not model:
            msg = "model_name is required"
            raise ValueError(msg)
        payload = {
            "model": credentials.get("endpoint_model_name", model),
            "query": query,
            "documents": docs,
            "top_n": top_n,
            "return_documents": True,
        }
        async with _post("rerank", credentials, payload=payload) as response:
            if response.status_code >= HTTPStatus.BAD_REQUEST:
                msg = f"Model endpoint returned HTTP {response.status_code}"
                raise ValueError(msg)
            rows = json.loads(await _response_body(response))["results"]
        scores = [row["relevance_score"] for row in rows]
        low = min(scores)
        span = max(scores) - low or 1.0
        ranked = []
        for row in rows:
            index = row["index"]
            text = docs[index]
            document = row.get("document")
            if isinstance(document, dict):
                text = document.get("text", text)
            elif isinstance(document, str) and document:
                text = document
            score = (row["relevance_score"] - low) / span
            if score_threshold is None or score >= score_threshold:
                ranked.append(RerankDocument(index=index, text=text, score=score))
        ranked.sort(key=lambda doc: doc.score, reverse=True)
        return RerankResult(model=model, docs=ranked)

    async def validate_credentials(self, model: str, credentials: dict) -> None:
        with _credential_check():
            await self._invoke(
                model=model,
                credentials=credentials,
                query="What is the capital of the United States?",
                docs=[
                    (
                        "Carson City is the capital city of the American state of "
                        "Nevada. At the 2010 United States Census, Carson City had a "
                        "population of 55,274."
                    ),
                    (
                        "The Commonwealth of the Northern Mariana Islands is a group "
                        "of islands in the Pacific Ocean that are a political division "
                        "controlled by the United States. Its capital is Saipan."
                    ),
                ],
                score_threshold=0.8,
            )


def _audio_header(source: IO[bytes], model: str | None, boundary: str) -> bytes:
    name = getattr(source, "name", None)
    if isinstance(name, str) and (name.startswith("<") or name.endswith(">")):
        name = None
    filename = (
        Path(os.fsdecode(name)).name
        if isinstance(name, (str, bytes)) and name
        else "file"
    )
    filename = filename.translate(str.maketrans({"\r": "%0D", "\n": "%0A", '"': "%22"}))
    model_part = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n'
        f"\r\n{model}\r\n"
        if model is not None
        else ""
    )
    # The published upload omits the file part MIME header even for known extensions.
    return (
        f'{model_part}--{boundary}\r\nContent-Disposition: form-data; name="file"; '
        f'filename="{filename}"\r\n\r\n'
    ).encode()


@asynccontextmanager
async def _audio_upload(
    source: IO[bytes], model: str | None, limit: int
) -> AsyncGenerator[_AudioUpload, None]:
    boundary = uuid4().hex
    remaining = limit
    stopped = Event()
    # The async context closes the temporary file on a worker.
    body = SpooledTemporaryFile(max_size=_AUDIO_CHUNK_BYTES)  # ruff: ignore[open-file-with-context-handler]

    def copy_batch() -> int | None:
        nonlocal remaining
        budget = _AUDIO_BATCH_BYTES
        # Group short reads and give other requests a worker between batches.
        for _ in range(_AUDIO_BATCH_READS):
            if stopped.is_set() or budget <= 0:
                break
            chunk = source.read(min(_AUDIO_CHUNK_BYTES, remaining + 1, budget))
            if not chunk:
                body.write(f"\r\n--{boundary}--\r\n".encode())
                return body.tell()
            if len(chunk) > remaining:
                msg = "Audio input exceeds the configured byte limit"
                raise ValueError(msg)
            body.write(chunk)
            budget -= len(chunk)
            remaining -= len(chunk)
        return None

    try:
        await workers.run_blocking(
            lambda: body.write(_audio_header(source, model, boundary)),
            wait_on_cancel=True,
        )
        length = None
        while length is None:
            length = await workers.run_blocking(copy_batch, stop_on_cancel=stopped.set)
        yield _AudioUpload(body, f"multipart/form-data; boundary={boundary}", length)
    finally:
        await workers.close_in_worker(body.close)


class OpenAICompatibleSpeech2Text(_OpenAIHTTP, Speech2TextModel):
    async def _invoke(
        self,
        model: str,
        credentials: dict,
        file: IO[bytes],
        user: str | None = None,
    ) -> str:
        del user
        name = credentials.get("endpoint_model_name", model)
        async with AsyncExitStack() as responses:
            async with _audio_upload(
                file, name, _config().MAX_INPUT_FRAME_BYTES
            ) as form:
                response = await responses.enter_async_context(
                    _post("audio/transcriptions", credentials, multipart=form)
                )
            await _check_audio_status(response)
            return json.loads(await _response_body(response))["text"]

    async def validate_credentials(self, model: str, credentials: dict) -> None:
        with _credential_check(), ExitStack() as files:
            sample = await workers.run_blocking(
                lambda: files.enter_context(
                    Path(self._get_demo_file_path()).open("rb")
                ),
                wait_on_cancel=True,
            )
            await self._invoke(model, credentials, sample)


async def _audio_chunks(response: httpx2.Response) -> AsyncGenerator[bytes, None]:
    # Fixed-length bodies use 4 KiB reads; transfer chunks arrive live.
    chunked = "chunked" in response.headers.get("transfer-encoding", "").lower()
    chunks = response.aiter_bytes(chunk_size=None if chunked else 4096)
    try:
        async with aclosing(chunks) as audio:
            async for part in audio:
                for offset in range(0, len(part), 4096):
                    yield part[offset : offset + 4096]
    except (httpx2.ReadError, httpx2.RemoteProtocolError) as exc:
        raise ValueError(str(exc)) from exc


class OpenAICompatibleTTS(_OpenAIHTTP, TTSModel):
    async def get_customizable_model_schema(
        self, model: str, credentials: dict
    ) -> ModelSchema:
        voices = [
            {"name": voice, "mode": voice, "language": "en-US"}
            for name in credentials.get("voices", "alloy").split(",")
            if (voice := name.strip())
        ] or [{"name": "Alloy", "mode": "alloy", "language": "en-US"}]
        return ModelSchema.model_validate({
            "model": model,
            "model_type": "tts",
            "fetch_from": "customizable-model",
            "model_properties": {
                "audio_type": credentials.get("audio_type", "mp3"),
                "word_limit": int(credentials.get("word_limit", 4096)),
                "default_voice": voices[0]["mode"],
                "voices": voices,
            },
        })

    async def get_tts_model_voices(
        self, model: str, credentials: dict, language: str | None = None
    ) -> list[dict]:
        del language
        schema = await self.get_customizable_model_schema_from_credentials(
            model, credentials
        )
        if schema is None or ModelPropertyKey.VOICES not in schema.model_properties:
            msg = "this model does not support voice"
            raise ValueError(msg)
        return [
            {"name": voice["name"], "value": voice["mode"]}
            for voice in schema.model_properties[ModelPropertyKey.VOICES]
        ]

    async def _invoke(
        self,
        model: str,
        tenant_id: str,
        credentials: dict,
        content_text: str,
        voice: str,
        user: str | None = None,
    ) -> AsyncGenerator[bytes, None]:
        del tenant_id, user
        audio_type = await self._get_model_audio_type(model, credentials)
        word_limit = await self._get_model_word_limit(model, credentials)
        for text in self._split_text_into_sentences(content_text, word_limit or 2000):
            payload = {
                "model": credentials.get("endpoint_model_name", model),
                "input": text,
                "voice": voice,
                "response_format": audio_type,
            }
            async with _post("audio/speech", credentials, payload=payload) as response:
                await _check_audio_status(response)
                async with aclosing(_audio_chunks(response)) as audio:
                    async for part in audio:
                        yield part

    async def validate_credentials(self, model: str, credentials: dict) -> None:
        with _credential_check():
            voice = await self._get_model_default_voice(model, credentials)
            audio = self._invoke(
                model=model,
                tenant_id="validate",
                credentials=credentials,
                content_text="Test.",
                voice=cast("str", voice),
            )
            if isawaitable(audio):
                if not await audio:
                    raise StopAsyncIteration
            else:
                async with aclosing(audio) as stream:
                    await anext(stream)

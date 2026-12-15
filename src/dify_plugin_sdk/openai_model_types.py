"""OpenAI compatible embedding, rerank and audio adapters."""

import json
import re
from collections.abc import AsyncGenerator, Generator, Iterator, Sequence
from contextlib import (
    AsyncExitStack,
    aclosing,
    asynccontextmanager,
    contextmanager,
    nullcontext,
)
from dataclasses import dataclass
from functools import partial
from http import HTTPStatus
from inspect import isawaitable
from itertools import batched
from math import isfinite
from operator import itemgetter
from pathlib import Path
from tempfile import SpooledTemporaryFile
from threading import Event
from time import monotonic
from types import MethodType
from typing import IO, Annotated, Any
from uuid import uuid4

import httpx2
import tiktoken
from pydantic import (
    BaseModel,
    ConfigDict,
    FailFast,
    FiniteFloat,
    PositiveInt,
    TypeAdapter,
    ValidationError,
)

from . import workers
from .audio import open_audio_file
from .errors import (
    CredentialsValidateFailedError,
    InvokeAuthorizationError,
    InvokeBadRequestError,
    InvokeServerUnavailableError,
)
from .http import decode_requests_content, read_response, request_client
from .model_modal import (
    EmbeddingRequest,
    EmbeddingUsage,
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
from .model_schema import ModelPropertyKey, ModelSchema, PriceType
from .openai_compatible import (
    MODEL_RESPONSE_LIMIT,
    OpenAIHTTPMixin,
    auth_headers,
    endpoint_url,
    read_body_prefix,
)
from .session import active_config
from .usage import _TOKEN_CHUNK_CHARS, _count_chunk

_AUDIO_CHUNK_BYTES = 64 * 1024
_AUDIO_BATCH_BYTES = 1024 * 1024
_AUDIO_BATCH_READS = 128
_GPT2_BOUNDARY = re.compile(r"(?<=\S)[ \t\r\n]")
_STRICT_NUMBERS = ConfigDict(strict=True, hide_input_in_errors=True)
_SCORE = TypeAdapter(FiniteFloat, config=_STRICT_NUMBERS)
_VECTOR = TypeAdapter(
    Annotated[list[FiniteFloat], FailFast()],
    config=_STRICT_NUMBERS,
)


@dataclass(slots=True)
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


@contextmanager
def _credential_check() -> Generator[None, None, None]:
    try:
        yield
    except CredentialsValidateFailedError:
        raise
    except Exception as exc:
        cause = (
            exc
            if isinstance(exc, httpx2.HTTPError | httpx2.InvalidURL)
            else exc.__cause__
        )
        if isinstance(cause, httpx2.HTTPError | httpx2.InvalidURL):
            msg = f"Model endpoint request failed ({type(cause).__name__})"
            raise CredentialsValidateFailedError(msg) from None
        raise CredentialsValidateFailedError(str(exc)) from exc


def _service_url(path: str, credentials: dict[str, Any]) -> str:
    default = "https://api.openai.com/v1/" if path == "audio/transcriptions" else ""
    return endpoint_url(path, credentials, default=default)


@asynccontextmanager
async def _post(
    path: str,
    credentials: dict[str, Any],
    *,
    body: dict[str, object] | _AudioUpload,
    client: httpx2.AsyncClient | None = None,
) -> AsyncGenerator[httpx2.Response, None]:
    url = _service_url(path, credentials)
    multipart = body if isinstance(body, _AudioUpload) else None
    extra = (
        {
            "Content-Type": multipart.content_type,
            "Content-Length": str(multipart.length),
        }
        if multipart is not None
        else None
    )
    try:
        fields = auth_headers(credentials, extra=extra)
    except (TypeError, ValueError) as exc:
        raise InvokeAuthorizationError from exc
    timeout = (
        httpx2.Timeout(60)
        if path == "rerank"
        else httpx2.Timeout(300, connect=10, write=10)
    )
    if client is not None:
        # Match stateless per-request calls while keeping connection pooling.
        client.cookies.clear()
    owned = (
        nullcontext(client) if client is not None else request_client(target_url=url)
    )
    async with (
        owned as active,
        active.stream(
            "POST",
            url,
            headers=fields,
            json=body if multipart is None else None,
            content=multipart,
            timeout=timeout,
        ) as response,
    ):
        yield response


async def _response_json(
    response: httpx2.Response,
    non_object_message: str,
    *,
    remaining: int | None = None,
) -> tuple[dict[str, object], int]:
    left = active_config().MAX_MODEL_RESPONSE_BYTES if remaining is None else remaining
    raw = await read_response(response, left, MODEL_RESPONSE_LIMIT)
    data = json.loads(decode_requests_content(response, raw))
    if not isinstance(data, dict):
        raise TypeError(non_object_message)
    return data, left - len(raw)


async def _check_audio_status(response: httpx2.Response) -> None:
    if response.status_code != HTTPStatus.OK:
        reason = decode_requests_content(response, await read_body_prefix(response))
        if isinstance(reason, bytes):
            reason = reason.decode("utf-8", errors="replace")
        raise InvokeBadRequestError(reason or None)


def _number_error(exc: ValidationError, message: str) -> TypeError | ValueError:
    # Providers can map wrong types and out-of-range numbers to different errors.
    value = exc.errors(include_url=False)[0]["input"]
    return ValueError(message) if type(value) in {int, float} else TypeError(message)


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
        try:
            vectors.append(_VECTOR.validate_python(vector))
        except ValidationError as exc:
            msg = "Embedding vectors must contain finite numeric values"
            raise _number_error(exc, msg) from None
    return vectors


def _fit_text(text: str, limit: int, encoding: tiktoken.Encoding, cancel: Event) -> str:
    start = 0
    window = _TOKEN_CHUNK_CHARS
    while True:
        if cancel.is_set():
            return ""
        # GPT-2 starts a new piece at whitespace after a nonspace.
        end = start + 2 * window
        boundary = _GPT2_BOUNDARY.search(text, start + window, end + 1)
        if boundary:
            end = boundary.start()
        elif (
            end < len(text)
            and (len(text) - start) * (1 if text.isascii() else 4) <= limit
        ):
            # Even one token per UTF-8 byte fits this unbroken input.
            return text
        chunk = text[start:end]
        full_count = _count_chunk(encoding, chunk)
        if full_count > limit:
            break
        if boundary is None and end < len(text):
            # A cut within a piece can change token merges. Recount from the
            # same start until we reach a safe boundary or exceed the budget.
            window *= 2
            continue
        if end >= len(text) or full_count == limit:
            return text[:end]
        start = end
        window = _TOKEN_CHUNK_CHARS
        limit -= full_count

    # BPE merges can make a longer prefix fit after a shorter one failed.
    low, high = 0, len(chunk)
    for estimate in (limit, len(chunk) * limit // full_count):
        if cancel.is_set():
            return ""
        if low < estimate < high and _count_chunk(encoding, chunk[:estimate]) <= limit:
            low = estimate
    while high - low > 1:
        if cancel.is_set():
            return ""
        pivot = (high + low) // 2
        if _count_chunk(encoding, chunk[:pivot]) <= limit:
            low = pivot
        else:
            high = pivot
    return text[: start + low]


async def _fit_gpt2_batch(batch: Sequence[str], limit: int) -> list[str]:
    cancel = Event()

    def fit_all() -> list[str]:
        if cancel.is_set():
            return []
        encoding = tiktoken.get_encoding("gpt2")
        fitted: list[str] = []
        for text in batch:
            if cancel.is_set():
                break
            fitted.append(_fit_text(text, limit, encoding, cancel))
        return fitted

    return await workers.run_blocking(fit_all, stop_on_cancel=cancel.set)


class _EmbeddingLimits(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    context_size: PositiveInt
    max_chunks: PositiveInt = 1


class OpenAICompatibleEmbedding(OpenAIHTTPMixin, TextEmbeddingModel):
    async def _input_limits(
        self, model: str, credentials: dict[str, Any]
    ) -> _EmbeddingLimits:
        return _EmbeddingLimits(
            context_size=await self._get_context_size(model, credentials),
            max_chunks=await self._get_max_chunks(model, credentials),
        )

    async def _fit_embedding(self, text: str, limit: int) -> str:
        if self._uses_default_gpt2_tokens():
            (fitted,) = await _fit_gpt2_batch([text], limit)
            return fitted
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

    def _uses_default_fit(self) -> bool:
        fit = self._fit_embedding
        return (
            self._uses_default_gpt2_tokens()
            and isinstance(fit, MethodType)
            and fit.__func__ is _DEFAULT_FIT_EMBEDDING
        )

    async def _fit_batch(self, batch: Sequence[str], limit: int) -> list[str]:
        if not self._uses_default_fit():
            return [await self._fit_embedding(text, limit) for text in batch]
        return await _fit_gpt2_batch(batch, limit)

    async def get_customizable_model_schema(
        self, model: str, credentials: dict[str, Any]
    ) -> ModelSchema:
        return ModelSchema.model_validate({
            "model": model,
            "model_type": "text-embedding",
            "fetch_from": "customizable-model",
            "model_properties": _EmbeddingLimits(
                context_size=credentials.get("context_size", 512)
            ).model_dump(),
            "pricing": {
                "input": credentials.get("input_price", 0),
                "unit": credentials.get("unit", 0),
                "currency": credentials.get("currency", "USD"),
            },
        })

    async def validate_credentials(
        self, model: str, credentials: dict[str, Any]
    ) -> None:
        payload: dict[str, object] = {
            "input": ["ping"],
            "model": credentials.get("endpoint_model_name") or model,
        }
        with _credential_check(), self.invocation():
            await self._input_limits(model, credentials)
            async with _post("embeddings", credentials, body=payload) as response:
                if response.status_code != HTTPStatus.OK:
                    status = response.status_code
                    msg = f"Credentials validation failed with status code {status}"
                    raise CredentialsValidateFailedError(msg)
                invalid = "Credentials validation failed: invalid response"
                try:
                    result, _ = await _response_json(response, invalid)
                except json.JSONDecodeError as exc:
                    msg = "Credentials validation failed: JSON decode error"
                    raise CredentialsValidateFailedError(msg) from exc
                if "model" not in result:
                    raise CredentialsValidateFailedError(invalid)

    async def _invoke(self, request: EmbeddingRequest) -> TextEmbeddingResult:
        started = monotonic()
        model, credentials = request.model, request.credentials
        limits = await self._input_limits(model, credentials)
        model_name = credentials.get("endpoint_model_name") or model
        embeddings = []
        tokens = 0
        if request.texts:
            remaining = active_config().MAX_MODEL_RESPONSE_BYTES
            async with request_client(
                target_url=_service_url("embeddings", credentials)
            ) as client:
                for batch in batched(request.texts, limits.max_chunks):
                    inputs = await self._fit_batch(batch, limits.context_size)
                    payload: dict[str, object] = {
                        "model": model_name,
                        "input": inputs,
                        "encoding_format": "float",
                    }
                    if request.user_id:
                        payload["user"] = request.user_id
                    async with _post(
                        "embeddings", credentials, body=payload, client=client
                    ) as response:
                        if response.status_code >= HTTPStatus.BAD_REQUEST:
                            msg = f"Model endpoint returned HTTP {response.status_code}"
                            raise httpx2.HTTPStatusError(
                                msg, request=response.request, response=response
                            )
                        result, remaining = await _response_json(
                            response,
                            "Embedding response must be a JSON object",
                            remaining=remaining,
                        )
                    embeddings.extend(
                        _vectors(
                            result["data"],
                            len(batch),
                            len(embeddings[0]) if embeddings else None,
                        )
                    )
                    usage = result.get("usage")
                    batch_tokens = (
                        usage.get("total_tokens") if isinstance(usage, dict) else None
                    )
                    if type(batch_tokens) is not int or batch_tokens < 0:
                        msg = (
                            "Embedding usage.total_tokens must be a "
                            "non-negative integer"
                        )
                        raise ValueError(msg)
                    tokens += batch_tokens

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


_DEFAULT_FIT_EMBEDDING = vars(OpenAICompatibleEmbedding)["_fit_embedding"]


def _normalized_scores(rows: list[object]) -> Iterator[float]:
    scores = []
    for row in rows:
        if not isinstance(row, dict):
            msg = "Rerank results must contain objects"
            raise TypeError(msg)
        try:
            scores.append(_SCORE.validate_python(row["relevance_score"]))
        except ValidationError as exc:
            msg = "Rerank relevance_score must be a finite number"
            raise _number_error(exc, msg) from None
    low = min(scores)
    high = max(scores)
    # Opposite extremes can overflow the span even when both scores are finite.
    scale = 1.0 if isfinite(high - low) else 0.5
    base = low * scale
    span = high * scale - base or 1.0
    return ((score * scale - base) / span for score in scores)


class OpenAICompatibleRerank(OpenAIHTTPMixin, RerankModel):
    async def get_customizable_model_schema(
        self, model: str, credentials: dict[str, Any]
    ) -> ModelSchema:
        del credentials
        return ModelSchema.model_validate({
            "model": model,
            "model_type": "rerank",
            "fetch_from": "customizable-model",
            "model_properties": {},
        })

    async def _invoke(self, request: RerankRequest) -> RerankResult:
        model, credentials, docs = request.model, request.credentials, request.docs
        if not docs:
            return RerankResult(model=model, docs=[])
        if not credentials.get("endpoint_url"):
            msg = "server_url is required"
            raise ValueError(msg)
        if not model:
            msg = "model_name is required"
            raise ValueError(msg)
        payload: dict[str, object] = {
            "model": credentials.get("endpoint_model_name") or model,
            "query": request.query,
            "documents": docs,
            "top_n": request.top_n,
            "return_documents": True,
        }
        async with _post("rerank", credentials, body=payload) as response:
            if response.status_code >= HTTPStatus.BAD_REQUEST:
                msg = f"Model endpoint returned HTTP {response.status_code}"
                raise InvokeServerUnavailableError(msg)
            body, _ = await _response_json(
                response, "Rerank response must be a JSON object"
            )
        rows = body["results"]
        if not isinstance(rows, list):
            msg = "Rerank results must be an array"
            raise TypeError(msg)
        if not rows:
            return RerankResult(model=model, docs=[])
        scores = _normalized_scores(rows)
        seen_indices: set[int] = set()
        ranked = []
        for row, score in zip(rows, scores, strict=True):
            index = row["index"]
            if type(index) is not int or not 0 <= index < len(docs):
                msg = "Rerank result index must refer to an input document"
                raise ValueError(msg)
            if index in seen_indices:
                msg = f"Duplicate rerank result index: {index}"
                raise ValueError(msg)
            seen_indices.add(index)
            text = docs[index]
            document = row.get("document")
            if isinstance(document, dict) and isinstance(
                doc_text := document.get("text"), str
            ):
                text = doc_text
            elif isinstance(document, str) and document:
                text = document
            if request.score_threshold is None or score >= request.score_threshold:
                ranked.append(RerankDocument(index=index, text=text, score=score))
        ranked.sort(key=lambda doc: doc.score, reverse=True)
        if request.top_n is not None and request.top_n >= 0:
            del ranked[request.top_n :]
        return RerankResult(model=model, docs=ranked)

    async def validate_credentials(
        self, model: str, credentials: dict[str, Any]
    ) -> None:
        with _credential_check():
            request = RerankRequest(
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
            await self._invoke(request)


def _audio_header(source: IO[bytes], model: str | None, boundary: str) -> bytes:
    name = getattr(source, "name", None)
    if isinstance(name, bytes):
        name = name.decode("utf-8", errors="replace")
    if isinstance(name, str) and (name.startswith("<") or name.endswith(">")):
        name = None
    filename = (Path(name).name if isinstance(name, str) and name else "") or "file"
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
    ).encode("utf-8", errors="replace")


@asynccontextmanager
async def _audio_upload(
    source: IO[bytes], model: str | None, limit: int
) -> AsyncGenerator[_AudioUpload, None]:
    boundary = uuid4().hex
    remaining = limit
    stopped = Event()
    # The async context closes the temporary file on a worker.
    body = SpooledTemporaryFile(max_size=_AUDIO_CHUNK_BYTES)  # ruff: ignore[open-file-without-context-manager]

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


class OpenAICompatibleSpeech2Text(OpenAIHTTPMixin, Speech2TextModel):
    async def _invoke(self, request: SpeechRequest) -> str:
        credentials = request.credentials
        name = credentials.get("endpoint_model_name", request.model)
        limit = active_config().MAX_INPUT_FRAME_BYTES
        async with AsyncExitStack() as responses:
            async with _audio_upload(request.file, name, limit) as form:
                response = await responses.enter_async_context(
                    _post("audio/transcriptions", credentials, body=form)
                )
            await _check_audio_status(response)
            invalid = "Speech2Text response must be a JSON object with string text"
            data, _ = await _response_json(response, invalid)
            if not isinstance(text := data.get("text"), str):
                raise TypeError(invalid)
            return text

    async def validate_credentials(
        self, model: str, credentials: dict[str, Any]
    ) -> None:
        with _credential_check():
            async with open_audio_file(
                lambda: Path(self._get_demo_file_path()).open("rb")
            ) as sample:
                await self._invoke(
                    SpeechRequest(model=model, credentials=credentials, file=sample)
                )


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


class OpenAICompatibleTTS(OpenAIHTTPMixin, TTSModel):
    async def get_customizable_model_schema(
        self, model: str, credentials: dict[str, Any]
    ) -> ModelSchema:
        raw_voices = credentials.get("voices")
        raw_voices = "alloy" if raw_voices is None else raw_voices
        if not isinstance(raw_voices, str):
            msg = "voices must be a string"
            raise TypeError(msg)
        voices = [
            {"name": voice, "mode": voice, "language": "en-US"}
            for name in raw_voices.split(",")
            if (voice := name.strip())
        ] or [{"name": "Alloy", "mode": "alloy", "language": "en-US"}]
        raw_limit = credentials.get("word_limit")
        if raw_limit is None or (isinstance(raw_limit, str) and not raw_limit):
            word_limit = 4096
        elif isinstance(raw_limit, bool) or not isinstance(raw_limit, int | str):
            msg = "word_limit must be a positive integer"
            raise TypeError(msg)
        else:
            word_limit = int(raw_limit)
            if word_limit <= 0:
                msg = "word_limit must be a positive integer"
                raise ValueError(msg)
        return ModelSchema.model_validate({
            "model": model,
            "model_type": "tts",
            "fetch_from": "customizable-model",
            "model_properties": {
                "audio_type": credentials.get("audio_type", "mp3"),
                "word_limit": word_limit,
                "default_voice": voices[0]["mode"],
                "voices": voices,
            },
        })

    async def get_tts_model_voices(
        self, model: str, credentials: dict[str, Any], language: str | None = None
    ) -> list[dict[str, str]]:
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

    async def _invoke(self, request: TTSRequest) -> AsyncGenerator[bytes, None]:
        model, credentials = request.model, request.credentials
        audio_type = await self._get_model_audio_type(model, credentials)
        word_limit = await self._get_model_word_limit(model, credentials)
        if not request.content_text:
            return
        sentences = self._split_text_into_sentences(
            request.content_text, word_limit or 2000
        )
        remaining = active_config().MAX_MODEL_RESPONSE_BYTES
        async with request_client(
            target_url=_service_url("audio/speech", credentials)
        ) as client:
            for text in sentences:
                payload: dict[str, object] = {
                    "model": credentials.get("endpoint_model_name") or model,
                    "input": text,
                    "voice": request.voice,
                    "response_format": audio_type,
                }
                async with (
                    _post(
                        "audio/speech", credentials, body=payload, client=client
                    ) as response,
                    aclosing(_audio_chunks(response)) as audio,
                ):
                    await _check_audio_status(response)
                    async for part in audio:
                        remaining -= len(part)
                        if remaining < 0:
                            raise ValueError(MODEL_RESPONSE_LIMIT)
                        yield part

    async def validate_credentials(
        self, model: str, credentials: dict[str, Any]
    ) -> None:
        with _credential_check(), self.invocation():
            voice = await self._get_model_default_voice(model, credentials)
            if not isinstance(voice, str):
                msg = "default_voice must be a string"
                raise TypeError(msg)
            if not voice:
                msg = "default_voice must not be empty"
                raise ValueError(msg)
            request = TTSRequest(
                model=model,
                tenant_id="validate",
                credentials=credentials,
                content_text="Test.",
                voice=voice,
            )
            audio = self._invoke(request)
            if isawaitable(audio):
                if not await audio:
                    raise StopAsyncIteration
            else:
                async with aclosing(audio) as stream:
                    await anext(stream)

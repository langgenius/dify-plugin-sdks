import asyncio
import json
import threading
from collections.abc import AsyncGenerator, AsyncIterator
from io import BytesIO
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
import tiktoken

from dify_plugin_async import (
    CredentialsValidateFailedError,
    InvokeAuthorizationError,
    InvokeBadRequestError,
    InvokeConnectionError,
    InvokeError,
    InvokeServerUnavailableError,
    ModelPropertyKey,
    OpenAICompatibleEmbedding,
    OpenAICompatibleRerank,
    OpenAICompatibleSpeech2Text,
    OpenAICompatibleTTS,
    TTSModel,
    openai_model_types,
)

pytestmark = pytest.mark.anyio
CREDENTIALS = {"endpoint_url": "https://model.test/v1", "endpoint_model_name": ""}


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> Mock:
    handler = Mock()
    monkeypatch.setattr(
        openai_model_types,
        "request_client",
        lambda **_kwargs: httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )
    return handler


@pytest.mark.parametrize(
    ("model", "credentials", "error", "message"),
    [
        ("rk", {}, InvokeError, "server_url is required"),
        ("", CREDENTIALS, InvokeError, "model_name is required"),
        (
            "rk",
            {**CREDENTIALS, "api_key": 123},
            InvokeAuthorizationError,
            "Incorrect model credentials",
        ),
    ],
)
async def test_rerank_rejects_invalid_requests_before_sending(
    endpoint: Mock,
    model: str,
    credentials: dict,
    error: type[InvokeError],
    message: str,
) -> None:
    with pytest.raises(error, match=message):
        await OpenAICompatibleRerank().invoke(
            model=model, credentials=credentials, query="q", docs=["a"]
        )
    endpoint.assert_not_called()


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b"[]", "Rerank response must be a JSON object"),
        (b'{"results":{}}', "Rerank results must be an array"),
        (b'{"results":["not-a-dict"]}', "Rerank results must contain objects"),
        (b'{"results":[{"index":0,"relevance_score":NaN}]}', "finite number"),
        (b'{"results":[{"index":0,"relevance_score":true}]}', "finite number"),
    ],
)
async def test_rerank_rejects_invalid_results(
    endpoint: Mock, body: bytes, error: str
) -> None:
    endpoint.return_value = httpx2.Response(200, content=body)
    with pytest.raises(InvokeError, match=error):
        await OpenAICompatibleRerank().invoke(
            model="rk", credentials=CREDENTIALS, query="q", docs=["original"]
        )


@pytest.mark.parametrize(("top_n", "expected"), [(None, [(0, "original")]), (0, [])])
async def test_rerank_applies_top_n_to_documents_with_null_text(
    endpoint: Mock, top_n: int | None, expected: list[tuple[int, str]]
) -> None:
    row = {"index": 0, "document": {"text": None}, "relevance_score": 2}
    endpoint.return_value = httpx2.Response(200, json={"results": [row]})
    result = await OpenAICompatibleRerank().invoke(
        model="rk", credentials=CREDENTIALS, query="q", docs=["original"], top_n=top_n
    )
    assert [(doc.index, doc.text) for doc in result.docs] == expected


@pytest.mark.usefixtures("offline_tokens")
@pytest.mark.parametrize(
    ("value", "error"),
    [
        (True, InvokeBadRequestError),
        ("0.5", InvokeBadRequestError),
        pytest.param(10**400, InvokeServerUnavailableError, id="overflow"),
    ],
)
async def test_provider_can_distinguish_invalid_types_from_numeric_overflow(
    endpoint: Mock, value: object, error: type[InvokeError]
) -> None:
    class ProviderErrors:
        @property
        def _invoke_error_mapping(self) -> dict:
            return {
                InvokeBadRequestError: (TypeError,),
                InvokeServerUnavailableError: (ValueError,),
            }

    class Embedding(ProviderErrors, OpenAICompatibleEmbedding): ...

    class Rerank(ProviderErrors, OpenAICompatibleRerank): ...

    endpoint.return_value = httpx2.Response(
        200, json={"data": [{"embedding": [1, value]}], "usage": {"total_tokens": 1}}
    )
    with pytest.raises(error, match="finite numeric"):
        await Embedding().invoke(model="emb", credentials=CREDENTIALS, texts=["hello"])

    endpoint.return_value = httpx2.Response(
        200, json={"results": [{"index": 0, "relevance_score": value}]}
    )
    with pytest.raises(error, match="finite number"):
        await Rerank().invoke(
            model="rk", credentials=CREDENTIALS, query="q", docs=["a"]
        )


@pytest.mark.parametrize(
    ("scores", "expected"),
    [([-1e308, 1e308], [(1, 1.0), (0, 0.0)]), ([10**308], [(0, 0.0)])],
)
async def test_rerank_normalizes_large_finite_scores(
    endpoint: Mock, scores: list[float], expected: list[tuple[int, float]]
) -> None:
    endpoint.return_value = httpx2.Response(
        200,
        json={
            "results": [
                {"index": index, "relevance_score": score}
                for index, score in enumerate(scores)
            ]
        },
    )
    result = await OpenAICompatibleRerank().invoke(
        model="rk", credentials=CREDENTIALS, query="q", docs=["a", "b"]
    )
    assert [(doc.index, doc.score) for doc in result.docs] == expected
    assert json.loads(endpoint.call_args.args[0].content)["model"] == "rk"


@pytest.mark.parametrize(
    ("scores", "error"),
    [([10**400], "finite number"), ([0.9, 0.1], "Duplicate rerank result index")],
)
async def test_rerank_rejects_overflow_and_duplicate_indices(
    endpoint: Mock, scores: list[float], error: str
) -> None:
    endpoint.return_value = httpx2.Response(
        200,
        json={"results": [{"index": 0, "relevance_score": score} for score in scores]},
    )
    with pytest.raises(InvokeError, match=error):
        await OpenAICompatibleRerank().invoke(
            model="rk", credentials=CREDENTIALS, query="q", docs=["a", "b"]
        )


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (httpx2.ConnectError("down"), InvokeServerUnavailableError),
        (httpx2.ReadTimeout("slow"), InvokeConnectionError),
    ],
)
async def test_rerank_translates_transport_errors(
    endpoint: Mock, failure: Exception, error: type[InvokeError]
) -> None:
    endpoint.side_effect = failure
    with pytest.raises(error):
        await OpenAICompatibleRerank().invoke(
            model="rk", credentials=CREDENTIALS, query="q", docs=["a"]
        )


def embedding_response(count: int, *, tokens: int = 1) -> bytes:
    return json.dumps({
        "data": [{"index": i, "embedding": [1.0, 2]} for i in range(count)],
        "usage": {"total_tokens": tokens},
    }).encode()


@pytest.mark.parametrize("body", [b'["model"]', b"null", b"{}"])
async def test_embedding_credentials_require_a_model_in_the_response(
    endpoint: Mock, body: bytes
) -> None:
    endpoint.return_value = httpx2.Response(200, content=body)
    with pytest.raises(CredentialsValidateFailedError, match="invalid response"):
        await OpenAICompatibleEmbedding().validate_credentials("emb", CREDENTIALS)


async def test_empty_embedding_input_costs_nothing_and_skips_http(
    endpoint: Mock,
) -> None:
    result = await OpenAICompatibleEmbedding().invoke(
        model="emb", credentials=CREDENTIALS, texts=[]
    )
    assert result.embeddings == []
    assert (
        result.usage.tokens
        == result.usage.total_tokens
        == result.usage.total_price
        == 0
    )
    endpoint.assert_not_called()


@pytest.mark.usefixtures("offline_tokens")
@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b"null", "JSON object"),
        (b"[]", "JSON object"),
        (embedding_response(1, tokens=-1), "non-negative integer"),
    ],
)
async def test_embedding_rejects_invalid_results(
    endpoint: Mock, body: bytes, error: str
) -> None:
    endpoint.return_value = httpx2.Response(200, content=body)
    with pytest.raises(InvokeError, match=error):
        await OpenAICompatibleEmbedding().invoke(
            model="emb", credentials=CREDENTIALS, texts=["hello"]
        )
    assert json.loads(endpoint.call_args.args[0].content)["model"] == "emb"


@pytest.mark.usefixtures("offline_tokens")
async def test_embedding_response_limit_is_shared_across_batches(
    endpoint: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch = embedding_response(1)
    monkeypatch.setenv("MAX_MODEL_RESPONSE_BYTES", str(len(batch) + 5))
    endpoint.side_effect = lambda _request: httpx2.Response(200, content=batch)
    with pytest.raises(InvokeError, match="byte limit"):
        await OpenAICompatibleEmbedding().invoke(
            model="emb", credentials=CREDENTIALS, texts=["a", "b"]
        )
    assert endpoint.call_count == 2


@pytest.fixture
def embedding() -> OpenAICompatibleEmbedding:
    return OpenAICompatibleEmbedding.from_declarations([
        {
            "model": "emb",
            "model_type": "text-embedding",
            "model_properties": {"context_size": 5, "max_chunks": 8},
        }
    ])


@pytest.mark.usefixtures("byte_encoding")
async def test_embedding_keeps_one_token_budget_across_long_words_and_spaces(
    endpoint: Mock,
) -> None:
    limit = 210_000
    model = OpenAICompatibleEmbedding.from_declarations([
        {
            "model": "emb",
            "model_type": "text-embedding",
            "model_properties": {"context_size": limit, "max_chunks": 2},
        }
    ])
    full = "x" * limit
    longer = "word " * 45_000
    endpoint.return_value = httpx2.Response(200, content=embedding_response(2))
    await model.invoke(model="emb", credentials=CREDENTIALS, texts=[full, longer])
    assert json.loads(endpoint.call_args.args[0].content)["input"] == [
        full,
        longer[:limit],
    ]


async def test_embedding_fits_across_token_estimation_boundaries(
    endpoint: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Splitting ab|cd gives two tokens. In the full word bc merges first,
    # leaving three tokens a, bc, d.
    ranks = {bytes([i]): i for i in range(256)}
    ranks.update({
        b"bc": 256,
        b"ab": 257,
        b"cd": 258,
        b" x": 259,
        b"xx": 260,
        b"xxxx": 261,
    })
    encoding = tiktoken.Encoding(
        "boundary",
        pat_str=r" ?[a-z]+| ",
        mergeable_ranks=ranks,
        special_tokens={},
    )
    monkeypatch.setattr(tiktoken, "get_encoding", lambda _: encoding)
    text = " x" * 49_999 + "abcd"
    limit = 50_001
    model = OpenAICompatibleEmbedding.from_declarations([
        {
            "model": "emb",
            "model_type": "text-embedding",
            "model_properties": {"context_size": limit, "max_chunks": 3},
        }
    ])
    assert await model.get_num_tokens("emb", {}, [text]) == [limit]
    assert len(encoding.encode_ordinary(text)) == limit + 1

    # The complete word fits, even though it exceeds the initial search window.
    unbroken = "x" * (4 * limit)
    assert len(encoding.encode_ordinary(unbroken)) == limit
    longer = text * 4
    encode = encoding.encode_ordinary

    def encode_window(value: str) -> list[int]:
        assert len(value) < len(longer)
        return encode(value)

    monkeypatch.setattr(encoding, "encode_ordinary", encode_window)
    endpoint.return_value = httpx2.Response(200, content=embedding_response(3))
    await model.invoke(
        model="emb", credentials=CREDENTIALS, texts=[text, longer, unbroken]
    )
    sent = json.loads(endpoint.call_args.args[0].content)["input"]
    assert sent == [text[:-1], text[:-1], unbroken]
    assert all(len(encode(value)) == limit for value in sent)


@pytest.mark.usefixtures("offline_tokens")
async def test_embedding_trims_a_batch_in_one_worker_submission(
    embedding: OpenAICompatibleEmbedding,
    endpoint: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    endpoint.return_value = httpx2.Response(200, content=embedding_response(4))
    loop = asyncio.get_running_loop()
    submit = Mock(wraps=loop.run_in_executor)
    monkeypatch.setattr(loop, "run_in_executor", submit)
    result = await embedding.invoke(
        model="emb",
        credentials=CREDENTIALS,
        texts=["word " * 30, "abcdef", "short", "hi"],
    )
    assert result.embeddings == [[1.0, 2.0]] * 4
    assert json.loads(endpoint.call_args.args[0].content)["input"] == [
        "word ",
        "abcde",
        "short",
        "hi",
    ]
    submit.assert_called_once()


@pytest.mark.usefixtures("offline_tokens")
async def test_cancelling_embedding_preparation_preserves_reason_and_skips_http(
    embedding: OpenAICompatibleEmbedding,
    endpoint: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()

    def blocked_encode(value: str) -> bytes:
        loop.call_soon_threadsafe(started.set)
        release.wait()
        return value.encode()

    monkeypatch.setattr(
        tiktoken.get_encoding("gpt2"), "encode_ordinary", blocked_encode
    )
    task = asyncio.create_task(
        embedding.invoke(
            model="emb", credentials=CREDENTIALS, texts=["word " * 40, "word " * 40]
        )
    )
    try:
        await started.wait()
        task.cancel("stop-fit")
        loop.call_soon(release.set)
        with pytest.raises(asyncio.CancelledError, match="stop-fit") as cancelled:
            await task
    finally:
        release.set()
    assert cancelled.value.__cause__ is None
    endpoint.assert_not_called()


@pytest.mark.usefixtures("offline_tokens")
async def test_custom_token_counter_controls_truncation(
    embedding: OpenAICompatibleEmbedding,
    endpoint: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = embedding._get_num_tokens_by_gpt2

    async def count(text: str) -> int:
        return 2 * await original(text)

    monkeypatch.setattr(embedding, "_get_num_tokens_by_gpt2", count)
    assert await embedding.get_num_tokens("emb", {}, ["ab", "cde"]) == [4, 6]
    endpoint.return_value = httpx2.Response(200, content=embedding_response(2))
    await embedding.invoke(model="emb", credentials=CREDENTIALS, texts=["ab中中", "x"])
    assert json.loads(endpoint.call_args.args[0].content)["input"] == ["ab", "x"]


@pytest.mark.usefixtures("offline_tokens")
async def test_custom_fit_hook_processes_each_embedding_input(endpoint: Mock) -> None:
    class UppercaseEmbedding(OpenAICompatibleEmbedding):
        async def _fit_embedding(self, text: str, limit: int) -> str:
            return (await super()._fit_embedding(text, limit)).upper()

    endpoint.return_value = httpx2.Response(200, content=embedding_response(2))
    model = UppercaseEmbedding.from_declarations([
        {
            "model": "emb",
            "model_type": "text-embedding",
            "model_properties": {"context_size": 3, "max_chunks": 2},
        }
    ])
    await model.invoke(model="emb", credentials=CREDENTIALS, texts=["abcdef", "ghijkl"])
    assert json.loads(endpoint.call_args.args[0].content)["input"] == ["ABC", "GHI"]


@pytest.mark.parametrize("body", [["not-dict"], {"text": 123}])
async def test_transcription_requires_string_text(endpoint: Mock, body: object) -> None:
    endpoint.return_value = httpx2.Response(200, json=body)
    with pytest.raises(InvokeError, match="string text"):
        await OpenAICompatibleSpeech2Text().invoke(
            model="whisper", credentials=CREDENTIALS, file=BytesIO(b"abc")
        )


async def test_cancelling_credential_check_while_opening_the_sample_closes_it(
    endpoint: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    sample = BytesIO(b"sample")

    def open_sample(_mode: str) -> BytesIO:
        loop.call_soon_threadsafe(started.set)
        if not release.wait(timeout=5):
            raise TimeoutError
        return sample

    path = Mock()
    path.open = open_sample
    monkeypatch.setattr(openai_model_types, "Path", lambda _: path)
    task = asyncio.create_task(
        OpenAICompatibleSpeech2Text().validate_credentials("whisper", CREDENTIALS)
    )
    try:
        await started.wait()
        task.cancel("stop-validation")
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError, match="stop-validation"):
        await task
    assert sample.closed
    endpoint.assert_not_called()


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (b"\xff\xfe.mp3", "��.mp3"),
        (b"<stdin>", "file"),
        ("/", "file"),
        ("clip\ud800.wav", "clip?.wav"),
    ],
)
async def test_audio_upload_sends_a_valid_filename(
    endpoint: Mock, name: str | bytes, expected: str
) -> None:
    endpoint.return_value = httpx2.Response(200, json={"text": "hi"})
    buf = BytesIO(b"abc")
    buf.name = name
    await OpenAICompatibleSpeech2Text().invoke(
        model="whisper", credentials=CREDENTIALS, file=buf
    )
    assert f'filename="{expected}"'.encode() in endpoint.call_args.args[0].content


@pytest.mark.parametrize(
    ("credentials", "voice", "limit"),
    [
        ({"voices": None, "word_limit": ""}, "alloy", 4096),
        ({"voices": "", "word_limit": "500"}, "Alloy", 500),
    ],
)
async def test_speech_schema_supplies_missing_voice_and_word_limit(
    credentials: dict, voice: str, limit: int
) -> None:
    schema = await OpenAICompatibleTTS().get_customizable_model_schema(
        "tts", credentials
    )
    assert schema.model_properties[ModelPropertyKey.DEFAULT_VOICE] == "alloy"
    assert schema.model_properties[ModelPropertyKey.VOICES][0]["name"] == voice
    assert schema.model_properties[ModelPropertyKey.WORD_LIMIT] == limit


async def test_speech_voices_require_text() -> None:
    with pytest.raises(TypeError, match="voices must be a string"):
        await OpenAICompatibleTTS().get_customizable_model_schema(
            "tts", {"voices": 123}
        )


@pytest.mark.parametrize("limit", [True, 3.5, 0, -5, "0"])
async def test_speech_word_limit_requires_a_positive_integer(limit: object) -> None:
    with pytest.raises((TypeError, ValueError), match="word_limit"):
        await OpenAICompatibleTTS().get_customizable_model_schema(
            "tts", {"word_limit": limit}
        )


async def test_declared_negative_sentence_limit_prevents_speech_request(
    endpoint: Mock,
) -> None:
    model = OpenAICompatibleTTS.from_declarations([
        {"model": "tts", "model_type": "tts", "model_properties": {"word_limit": -1}}
    ])
    stream = model.invoke(
        model="tts",
        tenant_id="t",
        credentials=CREDENTIALS,
        content_text="hello",
        voice="alloy",
    )
    assert isinstance(stream, AsyncGenerator)
    with pytest.raises(InvokeError, match="greater than 0"):
        await anext(stream)
    endpoint.assert_not_called()


async def test_empty_speech_does_not_require_an_endpoint() -> None:
    stream = OpenAICompatibleTTS().invoke(
        model="tts", tenant_id="t", credentials={}, content_text="", voice="alloy"
    )
    assert [part async for part in stream] == []


async def test_voice_without_a_language_is_only_returned_without_a_filter() -> None:
    model = TTSModel.from_declarations([
        {
            "model": "t",
            "model_type": "tts",
            "fetch_from": "predefined-model",
            "model_properties": {"voices": [{"name": "A", "mode": "a"}]},
        }
    ])
    assert await model.get_tts_model_voices("t", {}, "en-US") == []
    assert await model.get_tts_model_voices("t", {}, None) == [
        {"name": "A", "value": "a"}
    ]


async def test_speech_response_limit_is_shared_across_sentences(
    endpoint: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MAX_MODEL_RESPONSE_BYTES", "10")
    endpoint.side_effect = lambda _request: httpx2.Response(200, content=b"123456")
    stream = OpenAICompatibleTTS().invoke(
        model="tts-1",
        tenant_id="t",
        credentials={**CREDENTIALS, "word_limit": 20},
        content_text="First sentence here. Second sentence here.",
        voice="alloy",
    )
    assert isinstance(stream, AsyncGenerator)
    assert await anext(stream) == b"123456"
    with pytest.raises(InvokeError, match="byte limit"):
        await anext(stream)
    assert endpoint.call_count == 2


async def test_speech_credentials_require_audio_from_a_buffered_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = OpenAICompatibleTTS()
    monkeypatch.setattr(model, "_invoke", AsyncMock(side_effect=[b"", b"wave"]))
    with pytest.raises(CredentialsValidateFailedError) as error:
        await model.validate_credentials("tts", CREDENTIALS)
    assert isinstance(error.value.__cause__, StopAsyncIteration)
    await model.validate_credentials("tts", CREDENTIALS)


@pytest.mark.parametrize("voice", [None, ""])
async def test_speech_credentials_require_a_default_voice(
    endpoint: Mock, voice: str | None
) -> None:
    model = OpenAICompatibleTTS.from_declarations([
        {
            "model": "tts",
            "model_type": "tts",
            "model_properties": {"default_voice": voice},
        }
    ])
    with pytest.raises(CredentialsValidateFailedError, match="default_voice"):
        await model.validate_credentials("tts", CREDENTIALS)
    endpoint.assert_not_called()


@pytest.mark.parametrize("error", [httpx2.ConnectError, httpx2.ReadError])
async def test_speech_credential_errors_redact_signed_urls(
    endpoint: Mock, error: type[httpx2.RequestError]
) -> None:
    url = "https://model.test/v1?api_key=secret"

    class FailedBody(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            raise error(url)
            yield b""

    if error is httpx2.ConnectError:
        endpoint.side_effect = error(url)
    else:
        endpoint.return_value = httpx2.Response(200, stream=FailedBody())

    with pytest.raises(CredentialsValidateFailedError, match=error.__name__) as invalid:
        await OpenAICompatibleTTS().validate_credentials("tts", {"endpoint_url": url})
    assert "secret" not in str(invalid.value)
    assert invalid.value.__cause__ is None

import asyncio
import json
import ssl
import threading
from collections.abc import AsyncGenerator
from contextlib import aclosing
from decimal import Decimal
from email import policy
from email.parser import BytesParser
from io import BytesIO
from pathlib import Path
from typing import IO
from unittest.mock import Mock

import pytest
import tiktoken
import trustme

from dify_plugin_async.errors import InvokeBadRequestError, InvokeError
from dify_plugin_async.model_modal import EmbeddingInputType, RerankResult
from dify_plugin_async.openai_compatible import CredentialsValidateFailedError
from dify_plugin_async.openai_model_types import (
    OpenAICompatibleEmbedding,
    OpenAICompatibleRerank,
    OpenAICompatibleSpeech2Text,
    OpenAICompatibleTTS,
)

from .test_http_calls import respond, vendor
from .tls import server

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("_isolated_http_env")]


@pytest.fixture
def offline_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    marker = "<|endoftext|>"
    encoding = tiktoken.Encoding(
        "test-bytes",
        pat_str="(?s:.+)",
        mergeable_ranks={bytes([n]): n for n in range(256)},
        special_tokens={marker: 256},
    )
    monkeypatch.setattr(tiktoken, "get_encoding", lambda _: encoding)


async def test_provider_reads_outlive_the_serverless_idle_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAX_REQUEST_TIMEOUT", "0.015")
    responses = {
        "/embeddings": b'{"model":"m"}',
        "/rerank": b'{"results":[{"index":0,"relevance_score":1}]}',
        "/audio/transcriptions": b'{"text":"transcribed"}',
        "/audio/speech": b"audio",
    }

    async def upstream(
        path: str, _headers: dict, _body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        await asyncio.sleep(0.06)
        await respond(writer, responses[path], "application/octet-stream")

    async with vendor(upstream) as endpoint:
        credentials = {"endpoint_url": endpoint}
        await OpenAICompatibleEmbedding().validate_credentials("m", credentials)
        result = await OpenAICompatibleRerank().invoke(
            model="m", credentials=credentials, query="q", docs=["doc"]
        )
        assert result.docs[0].text == "doc"
        with BytesIO(b"source") as source:
            assert (
                await OpenAICompatibleSpeech2Text().invoke(
                    model="m", credentials=credentials, file=source
                )
                == "transcribed"
            )
        stream = OpenAICompatibleTTS().invoke(
            model="m",
            credentials=credentials,
            content_text="test",
            voice="voice",
            tenant_id="tenant",
        )
        async with aclosing(stream) as audio:
            assert [chunk async for chunk in audio] == [b"audio"]


@pytest.mark.usefixtures("offline_tokens")
async def test_embedding_https_batches_preserve_order_and_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ca = trustme.CA()
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("127.0.0.1").configure_cert(tls)
    bundle = tmp_path / "ca.pem"
    ca.cert_pem.write_to_path(bundle)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(bundle))
    requests = []

    async def upstream(
        path: str, headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        requests.append((path, headers["authorization"], json.loads(body)))
        if len(requests) == 1:
            rows = [
                {"index": 1, "embedding": [7, 8]},
                {"index": 0, "embedding": [5, 6]},
            ]
        else:
            rows = [{"embedding": [9, 10]}]
        await respond(
            writer,
            json.dumps({"data": rows, "usage": {"total_tokens": len(rows)}}).encode(),
            "application/json",
        )

    model = OpenAICompatibleEmbedding.from_declarations({
        "public": {
            "model": "public",
            "model_type": "text-embedding",
            "model_properties": {"context_size": 4, "max_chunks": 2},
            "pricing": {"input": ".15", "unit": ".1", "currency": "EUR"},
        }
    })
    async with vendor(upstream, tls) as endpoint:
        credentials = {
            "endpoint_url": endpoint + "/v1/",
            "endpoint_model_name": "served",
            "api_key": "clé",
        }
        result = await model.invoke(
            model="public",
            credentials=credentials,
            texts=["a中!", "ab", ""],
            input_type=EmbeddingInputType.QUERY,
            user_id="caller",
        )
    assert result.model == "public"
    assert result.embeddings == [[5, 6], [7, 8], [9, 10]]
    assert result.usage.total_tokens == result.usage.tokens == 3
    assert result.usage.total_price == Decimal(".0450000")
    assert result.usage.currency == "EUR"
    assert requests == [
        (
            "/v1/embeddings",
            "Bearer clé",
            {
                "input": batch,
                "model": "served",
                "encoding_format": "float",
                "user": "caller",
            },
        )
        for batch in (["a中", "ab"], [""])
    ]
    assert await model.get_num_tokens("public", {}, ["中", "<|endoftext|>", ""]) == [
        3,
        13,
        0,
    ]


@pytest.mark.usefixtures("offline_tokens")
@pytest.mark.parametrize(
    ("invalid", "message"),
    [
        ([{"index": 0, "embedding": [1]}, {"index": 0, "embedding": [2]}], "indices"),
        (
            [{"index": True, "embedding": [1]}, {"index": 0, "embedding": [2]}],
            "indices",
        ),
        ([{"embedding": [True]}, {"embedding": [2]}], "finite numeric"),
        ([{"embedding": [float("inf")]}, {"embedding": [2]}], "finite numeric"),
        ([{"embedding": [1, 2]}, {"embedding": [3, 4]}], "dimensions"),
        ([{"embedding": [1]}], "one vector per input"),
    ],
)
async def test_embedding_rejects_invalid_batch_before_the_next_request(
    invalid: list, message: str
) -> None:
    received = []

    async def upstream(
        _path: str, _headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        batch = json.loads(body)["input"]
        received.append(batch)
        rows = (
            [{"embedding": [n]} for n in range(len(batch))]
            if len(received) == 1
            else invalid
        )
        await respond(
            writer,
            json.dumps({"data": rows, "usage": {"total_tokens": 2}}).encode(),
            "application/json",
        )

    model = OpenAICompatibleEmbedding.from_declarations({
        "m": {
            "model": "m",
            "model_type": "text-embedding",
            "model_properties": {"max_chunks": 2},
        }
    })
    async with vendor(upstream) as endpoint:
        with pytest.raises(InvokeError, match=message):
            await model.invoke(
                model="m",
                credentials={"endpoint_url": endpoint},
                texts=["a", "b", "c", "d", "e"],
            )
    assert received == [["a", "b"], ["c", "d"]]


async def test_encoded_rerank_and_credential_response() -> None:
    requests = []

    async def upstream(
        path: str, _headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        request = json.loads(body)
        requests.append((path, request))
        if path.endswith("/embeddings"):
            reply = {"model": "名"}
        elif "invalid" in path:
            reply = {"invalid": "results"}
        else:
            reply = {
                "results": [
                    {"index": 1, "document": {"text": "été"}, "relevance_score": 6},
                    {"index": 2, "document": "译本", "relevance_score": 12},
                    {"index": 0, "relevance_score": 0},
                ]
            }
        # Requests detects the JSON encoding when the response omits Content-Type.
        writer.write(
            b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n"
            + json.dumps(reply, ensure_ascii=False).encode("utf-16")
        )
        await writer.drain()

    async with vendor(upstream) as endpoint:
        credentials = {
            "endpoint_url": endpoint + "/v1",
            "endpoint_model_name": "upstream",
        }
        await OpenAICompatibleEmbedding().validate_credentials("m", credentials)
        rerank = OpenAICompatibleRerank()
        docs = ["first", "second", "third"]
        result = await rerank.invoke(
            model="m",
            credentials=credentials,
            query="phrase",
            docs=docs,
            score_threshold=0.5,
            top_n=3,
        )
        assert [(d.index, d.text, d.score) for d in result.docs] == [
            (2, "译本", 1),
            (1, "été", 0.5),
        ]
        assert (
            await rerank.invoke(model="m", credentials=credentials, query="", docs=[])
        ).docs == []
        with pytest.raises(CredentialsValidateFailedError) as error:
            await rerank.validate_credentials(
                "m", {"endpoint_url": endpoint + "/invalid"}
            )
        assert str(error.value) == "'results'"
    assert requests[:2] == [
        ("/v1/embeddings", {"input": ["ping"], "model": "upstream"}),
        (
            "/v1/rerank",
            {
                "query": "phrase",
                "documents": docs,
                "model": "upstream",
                "top_n": 3,
                "return_documents": True,
            },
        ),
    ]
    assert len(requests) == 3


@pytest.mark.parametrize(
    ("name", "sent_name", "content_type"),
    [
        ('recordings/é"té.wav', "é%22té.wav", "application/json; charset=iso-8859-1"),
        ("recordings/café.wav".encode(), "café.wav", "text/plain"),
        ("<recording.wav", "file", "text/plain"),
    ],
)
async def test_audio_upload_uses_the_remaining_bytes_and_the_declared_charset(
    name: str | bytes, sent_name: str, content_type: str
) -> None:
    observed = []

    async def upstream(
        path: str, headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        message = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + headers["content-type"].encode() + b"\r\n\r\n" + body
        )
        model, audio = list(message.iter_parts())
        observed.append((
            path,
            headers["authorization"],
            model.get_param("name", header="content-disposition"),
            model.get_payload(decode=True),
            audio.get_filename(),
            audio.get("Content-Type"),
            audio.get_payload(decode=True),
        ))
        await respond(
            writer,
            '{"text":"été"}'.encode("latin-1"),
            content_type,
        )

    threads = set()

    class Audio(BytesIO):
        name: str | bytes

        def read(self, size: int | None = -1, /) -> bytes:
            threads.add(threading.get_ident())
            return super().read(2 if size is None or size < 0 else min(2, size))

    source = Audio(b"header\x00\xff\x80a")
    source.name = name
    source.seek(6)
    model = OpenAICompatibleSpeech2Text()
    async with vendor(upstream) as endpoint:
        credentials = {
            "endpoint_url": endpoint + "/v1/",
            "api_key": "key",
            "endpoint_model_name": "alias",
        }
        result = await model.invoke(model="m", credentials=credentials, file=source)
        await model.validate_credentials("m", credentials)
    assert result == "été"
    assert not source.closed
    assert source.tell() == 10
    assert threads
    assert threading.get_ident() not in threads
    assert observed[0] == (
        "/v1/audio/transcriptions",
        "Bearer key",
        "model",
        b"alias",
        sent_name,
        None,
        b"\x00\xff\x80a",
    )
    assert observed[1][4] == "audio.mp3"
    assert len(observed[1][-1]) == 218880
    source.close()


async def test_audio_budget_and_cancellation_preserve_file_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    loop = asyncio.get_running_loop()
    release = threading.Event()

    class Paused(BytesIO):
        reads = 0

        def read(self, size: int | None = -1, /) -> bytes:
            self.reads += 1
            loop.call_soon_threadsafe(started.set)
            release.wait()
            return super().read(1 if size is None or size < 0 else min(1, size))

    model = OpenAICompatibleSpeech2Text()
    credentials = {"endpoint_url": "http://127.0.0.1:1"}
    monkeypatch.setenv("MAX_INPUT_FRAME_BYTES", "2")
    with (
        BytesIO(b"123") as source,
        pytest.raises(InvokeError, match="Audio input exceeds"),
    ):
        await model.invoke(model="m", credentials=credentials, file=source)

    with Paused(b"12") as source:
        task = asyncio.create_task(
            model.invoke(model="m", credentials=credentials, file=source)
        )
        try:
            await started.wait()
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert source.reads == 1
        assert source.tell() == 1


async def test_redirects_replay_the_same_audio_from_a_nonseekable_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    submit = Mock(wraps=loop.run_in_executor)
    monkeypatch.setattr(loop, "run_in_executor", submit)

    class Recording(BytesIO):
        name = "speech.wav"
        reads = 0

        def read(self, size: int | None = -1, /) -> bytes:
            self.reads += 1
            assert size is not None
            assert size > 0
            return super().read(min(size, 1013))

        def seek(self, *_args: object) -> int:
            raise OSError

        def seekable(self) -> bool:
            return False

    audio = bytes(range(256)) * 700
    requests = []

    async def redirect(
        path: str, headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        assert int(headers["content-length"]) == len(body)
        assert "transfer-encoding" not in headers
        requests.append((path, headers["content-type"], body))
        if len(requests) == 1:
            # A provider may redirect after the caller's original file has changed.
            source.getbuffer()[4:] = b"z" * len(audio)
            writer.write(
                b"HTTP/1.1 307 Temporary Redirect\r\n"
                b"Location: /again\r\nContent-Length: 0\r\n\r\n"
            )
        elif len(requests) == 2:
            writer.write(
                b"HTTP/1.1 308 Permanent Redirect\r\n"
                b"Location: /final\r\nContent-Length: 0\r\n\r\n"
            )
        else:
            await respond(writer, b'{"text":"ok"}', "application/json")
        await writer.drain()

    with Recording(b"skip" + audio) as source:
        assert source.read(4) == b"skip"
        async with vendor(redirect) as endpoint:
            result = await OpenAICompatibleSpeech2Text().invoke(
                model="whisper", credentials={"endpoint_url": endpoint}, file=source
            )
        assert result == "ok"
        assert not source.closed
        assert source.tell() == len(audio) + 4
        # Short reads should share worker submissions even with three sends.
        assert submit.call_count < source.reads // 2

    assert [path for path, *_ in requests] == [
        "/audio/transcriptions",
        "/again",
        "/final",
    ]
    assert requests[0][1:] == requests[1][1:] == requests[2][1:]
    _, content_type, body = requests[0]
    form = BytesParser(policy=policy.default).parsebytes(
        b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + body
    )
    model_part, file_part = form.iter_parts()
    assert model_part.get_payload(decode=True) == b"whisper"
    assert file_part.get_filename() == "speech.wav"
    assert file_part.get_payload(decode=True) == audio


async def test_audio_source_read_failure_precedes_the_http_request() -> None:
    class FailingRecording(BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            content = super().read(size)
            if not content:
                msg = "recording was truncated"
                raise OSError(msg)
            return content

    requests = []

    async def upstream(
        path: str, _headers: dict, _body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        requests.append(path)
        await respond(writer, b'{"text":"ok"}', "application/json")

    with FailingRecording(b"a" * (256 * 1024)) as source:
        async with vendor(upstream) as endpoint:
            with pytest.raises(InvokeError, match="recording was truncated"):
                await OpenAICompatibleSpeech2Text().invoke(
                    model="m", credentials={"endpoint_url": endpoint}, file=source
                )
        assert source.tell() == 256 * 1024
        assert not source.closed
    assert requests == []


async def test_audio_sentences_keep_the_provider_bytes_and_voice_schema() -> None:
    served = []
    audio = [b"RIFF\x00\xfa", b"\x98\x00WAVE"]

    async def upstream(
        path: str, _headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        served.append((path, json.loads(body)))
        await respond(writer, audio[len(served) - 1], "audio/wav")

    model = OpenAICompatibleTTS()
    async with vendor(upstream) as endpoint:
        credentials = {
            "endpoint_url": endpoint,
            "audio_type": "wav",
            "word_limit": 4,
            "voices": "声, echo",
        }
        assert await model.get_tts_model_mime_type("m", credentials) == "audio/wav"
        assert await model.get_tts_model_voices("m", credentials, "de") == [
            {"name": "声", "value": "声"},
            {"name": "echo", "value": "echo"},
        ]
        stream = model.invoke(
            model="m",
            credentials=credentials,
            content_text="One.Two.",
            voice="echo",
            tenant_id="t",
        )
        assert isinstance(stream, AsyncGenerator)
        async with aclosing(stream):
            assert [part async for part in stream] == audio
    assert served == [
        (
            "/audio/speech",
            {"model": "m", "input": text, "voice": "echo", "response_format": "wav"},
        )
        for text in ["One.", "Two."]
    ]


@pytest.mark.parametrize("finish", [True, False], ids=["complete", "truncated"])
async def test_fixed_length_audio_packet_survives_tcp_fragmentation(
    finish: bool,
) -> None:
    sent = asyncio.Event()
    resume = asyncio.Event()

    async def upstream(
        _path: str, _headers: dict, _body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nx")
        await writer.drain()
        sent.set()
        await resume.wait()
        if finish:
            writer.write(b"2")
            await writer.drain()

    async with vendor(upstream) as endpoint:
        model = OpenAICompatibleTTS()
        stream = model.invoke(
            model="m",
            credentials={"endpoint_url": endpoint},
            content_text="hi",
            voice="v",
            tenant_id="t",
        )
        assert isinstance(stream, AsyncGenerator)
        async with aclosing(stream):
            first = asyncio.create_task(anext(stream))
            try:
                await sent.wait()
                await asyncio.sleep(0.02)
                assert not first.done()
            finally:
                resume.set()
            if finish:
                assert await first == b"x2"
                assert [part async for part in stream] == []
            else:
                with pytest.raises(InvokeError) as error:
                    await first
                assert type(error.value) is InvokeError


@pytest.mark.parametrize("validate", [False, True], ids=["consumer", "credentials"])
async def test_chunked_audio_releases_upstream_after_the_first_packet(
    *, validate: bool
) -> None:
    closed = asyncio.Event()
    received = []

    async def upstream(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            fields = (await reader.readuntil(b"\r\n\r\n")).splitlines()
            size = next(
                int(line.partition(b":")[2])
                for line in fields
                if line.lower().startswith(b"content-length:")
            )
            received.append(json.loads(await reader.readexactly(size)))
            writer.write(
                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nOK\r\n"
            )
            await writer.drain()
            assert await reader.read() == b""
            closed.set()
        finally:
            writer.close()
            await writer.wait_closed()

    async with server(upstream) as port:
        model = OpenAICompatibleTTS()
        credentials = {"endpoint_url": f"http://127.0.0.1:{port}", "voices": "custom"}
        if validate:
            await model.validate_credentials("m", credentials)
        else:
            stream = model.invoke(
                model="m",
                credentials=credentials,
                content_text="hello",
                voice="v",
                tenant_id="t",
            )
            assert isinstance(stream, AsyncGenerator)
            async with aclosing(stream):
                assert await anext(stream) == b"OK"
        async with asyncio.timeout(2):
            await closed.wait()
    assert received[0]["voice"] == ("custom" if validate else "v")


@pytest.mark.usefixtures("offline_tokens")
async def test_vendor_failure_keeps_public_error_types() -> None:
    async def upstream(
        _path: str, _headers: dict, _body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        await respond(
            writer,
            "clé refusée".encode("latin-1"),
            "text/plain",
            status=401,
        )

    async with vendor(upstream) as endpoint:
        credentials = {"endpoint_url": endpoint}
        with pytest.raises(InvokeBadRequestError):
            await OpenAICompatibleEmbedding().invoke(
                model="m", credentials=credentials, texts=["a"]
            )
        with pytest.raises(CredentialsValidateFailedError) as error:
            await OpenAICompatibleTTS().validate_credentials("m", credentials)
        assert str(error.value) == "clé refusée"


async def test_audio_upload_distinguishes_a_null_alias_from_an_empty_model_field() -> (
    None
):
    fields = []

    async def upstream(
        _path: str, headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        form = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + headers["content-type"].encode() + b"\r\n\r\n" + body
        )
        fields.append([
            (
                p.get_param("name", header="content-disposition"),
                p.get_payload(decode=True),
            )
            for p in form.iter_parts()
        ])
        await respond(writer, b'{"text":"x"}', "application/json")

    async with vendor(upstream) as endpoint:
        for alias in (None, ""):
            with BytesIO(b"x") as source:
                await OpenAICompatibleSpeech2Text().invoke(
                    model="name",
                    credentials={
                        "endpoint_url": endpoint,
                        "endpoint_model_name": alias,
                    },
                    file=source,
                )
    assert fields == [[("file", b"x")], [("model", b""), ("file", b"x")]]


async def test_declared_json_charset_takes_precedence_over_a_conflicting_bom() -> None:
    async def upstream(
        _path: str, _headers: dict, _body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        await respond(writer, '{"model":"é"}'.encode("utf-16"), "application/json")

    async with vendor(upstream) as endpoint:
        with pytest.raises(CredentialsValidateFailedError, match="JSON decode error"):
            await OpenAICompatibleEmbedding().validate_credentials(
                "m", {"endpoint_url": endpoint}
            )


async def test_rerank_subclass_wraps_vendor_calls_and_credential_checks() -> None:
    seen = []

    class DomainRerank(OpenAICompatibleRerank):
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
            seen.append(user)
            return await super()._invoke(
                model,
                credentials,
                "domain: " + query,
                docs,
                score_threshold,
                top_n,
                user,
            )

    queries = []

    async def upstream(
        _path: str, _headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        queries.append(json.loads(body)["query"])
        await respond(
            writer, b'{"results":[{"index":0,"relevance_score":7}]}', "application/json"
        )

    async with vendor(upstream) as endpoint:
        model = DomainRerank()
        credentials = {"endpoint_url": endpoint}
        result = await model.invoke(
            model="m",
            credentials=credentials,
            query="original",
            docs=["content"],
            user_id="caller",
        )
        assert result.docs[0].text == "content"
        await model.validate_credentials("m", credentials)
    assert seen == ["caller", None]
    assert queries == [
        "domain: original",
        "domain: What is the capital of the United States?",
    ]


async def test_stt_validation_closes_the_sample_supplied_by_the_subclass(
    tmp_path: Path,
) -> None:
    sample = tmp_path / "custom.wav"
    sample.write_bytes(b"chosen recording")
    opened = []

    class Speech(OpenAICompatibleSpeech2Text):
        def _get_demo_file_path(self) -> str:
            return str(sample)

        async def _invoke(
            self,
            model: str,
            credentials: dict,
            file: IO[bytes],
            user: str | None = None,
        ) -> str:
            opened.append(file)
            return await super()._invoke(model, credentials, file, user)

    async def reject(
        _path: str, _headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        assert b'filename="custom.wav"' in body
        assert b"chosen recording" in body
        await respond(writer, b"invalid credential", "text/plain", 401)

    async with vendor(reject) as endpoint:
        with pytest.raises(CredentialsValidateFailedError, match="invalid credential"):
            await Speech().validate_credentials("m", {"endpoint_url": endpoint})
    assert opened[0].closed

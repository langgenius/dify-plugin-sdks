import asyncio
import gc
import json
import weakref
from contextlib import closing
from io import BytesIO
from typing import assert_type

import pytest

from dify_plugin_sdk import (
    AppInvocation,
    DifyPluginEnv,
    EmbeddingInputType,
    LLMInvocation,
    LLMMode,
    LLMModelConfig,
    LLMResultChunk,
    ModerationModelConfig,
    MultiModalEmbeddingModelConfig,
    MultiModalRerankModelConfig,
    NodeModelConfig,
    ParameterExtractorInvocation,
    QuestionClassifierInvocation,
    RerankModelConfig,
    SessionClosedError,
    Speech2TextModelConfig,
    TextEmbeddingModelConfig,
    ToolInvocation,
    ToolMessage,
    ToolProviderType,
    TTSModelConfig,
)
from dify_plugin_sdk.file import FileType, file_parameter
from dify_plugin_sdk.frames import SessionMessage
from dify_plugin_sdk.session import use_session
from dify_plugin_sdk.sync import File, InputFile, Session, get_current_session
from dify_plugin_sdk.sync._bridge import run_sync  # ruff: ignore[import-private-name]
from dify_plugin_sdk.sync.session import sync_parameters, sync_session

from .sessions import action_session, daemon
from .vendor import respond, vendor

pytestmark = pytest.mark.anyio


def test_view_belongs_to_the_request_even_when_ids_are_reused() -> None:
    first = action_session("same")
    second = action_session("same")
    with use_session(first):
        view = sync_session(first)
        assert get_current_session() is view
        assert view.config is first.config
        assert view.context is first.context
        assert view.frames is first.frames
        with use_session(second):
            assert get_current_session() is sync_session(second)
            assert get_current_session() is not view
        assert get_current_session() is view
        assert not view.is_closed
        first.close()
        assert view.is_closed
        with pytest.raises(SessionClosedError):
            view.require_open()
    assert get_current_session() is None
    reference = weakref.ref(view)
    del view, first
    gc.collect()
    assert reference() is None


async def test_worker_sees_the_same_session_and_can_reuse_a_reverse_slot() -> None:
    responses = [{"data": "00ff"}, {"data": "01"}]
    with daemon(*responses) as (native, calls), use_session(native):
        view = sync_session(native)

        def invoke() -> None:
            session = get_current_session()
            assert isinstance(session, Session)
            assert session is view
            assert session.session_id == "s"
            assert session.app_id == "source"
            with closing(session.invoke("raw", {"id": 1})) as replies:
                assert not calls
                assert next(replies) == responses[0]
            assert session.first("raw", {"id": 2}) == responses[0]
            assert list(session.invoke("raw", {"id": 3})) == responses
            value = assert_type(session.storage.get(key="k"), bytes)
            assert value == b"\x00\xff"

        await run_sync(invoke)
        assert calls[-1] == ("storage", {"opt": "get", "key": "k"})


async def test_storage_writes_and_existence() -> None:
    with daemon({"data": "ok"}) as (native, calls):
        storage = sync_session(native).storage
        await run_sync(storage.set, "k", val=b"\xff")
        await run_sync(storage.delete, "k")
        assert calls == [
            ("storage", {"opt": "set", "key": "k", "value": "ff"}),
            ("storage", {"opt": "del", "key": "k"}),
        ]
    with daemon({"data": False}) as (native, _):
        assert await run_sync(sync_session(native).storage.exist, "k") is False


async def test_app_stream_closes_on_early_return_and_propagates_remote_errors() -> None:
    response = {"answer": "hi"}
    request = AppInvocation(app_id="a", inputs={})
    with daemon(response, "failed") as (native, calls):
        app = sync_session(native).app

        def call() -> None:
            with app.stream(request) as replies:
                assert not calls
                assert next(replies) == response
            assert next(replies, None) is None
            assert app.complete(request) == response
            assert app.fetch_app("a") == response
            with app.stream(request) as replies:
                assert next(replies) == response
                with pytest.raises(Exception, match=r"^failed$"):
                    next(replies)

        await run_sync(call)
        assert calls[0][1]["response_mode"] == "streaming"
        assert calls[1][1]["response_mode"] == "blocking"
        assert calls[2] == ("fetch_app", {"app_id": "a"})


async def test_cancelling_a_pending_app_read_releases_the_request() -> None:
    with daemon(end=False) as (native, _):
        sender = native._send
        reading = asyncio.get_running_loop().create_future()

        async def send(message: SessionMessage) -> None:
            await sender(message)
            reading.set_result(asyncio.current_task())

        native._send = send

        def call() -> None:
            with sync_session(native).app.stream(
                AppInvocation(app_id="a", inputs={})
            ) as replies:
                next(replies)

        task = asyncio.create_task(run_sync(call))
        owner = await reading
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert owner is task


async def test_workflow_node_results() -> None:
    model = NodeModelConfig(provider="p", name="m")
    extract = ParameterExtractorInvocation(model=model, query="q", parameters=[])
    classify = QuestionClassifierInvocation(model=model, query="q", classes=[])
    response = {"inputs": {}, "process_data": {}, "outputs": {"n": 0}}
    with daemon(response) as (native, calls):
        node = sync_session(native).workflow_node
        assert (await run_sync(node.parameter_extractor, extract)).outputs == {"n": 0}
        assert (await run_sync(node.question_classifier, classify)).outputs == {"n": 0}
        assert [kind for kind, _ in calls] == [
            "node_parameter_extractor",
            "node_question_classifier",
        ]


async def test_llm_stream_releases_unread_chunks_before_completion() -> None:
    request = LLMInvocation(
        config=LLMModelConfig(provider="p", model="m", mode=LLMMode.CHAT),
        prompt_messages=[],
    )
    deltas = [
        {"model": "m", "delta": {"index": i, "message": {"content": part}}}
        for i, part in enumerate("ab")
    ]
    with daemon(*deltas) as (native, calls):
        llm = sync_session(native).model.llm

        def call() -> None:
            with llm.stream(request) as chunks:
                chunk = assert_type(next(chunks), LLMResultChunk)
                assert chunk.delta.message.content == "a"
            assert llm.complete(request).message.content == "ab"

        await run_sync(call)
        assert [payload["stream"] for _, payload in calls] == [True, False]


async def test_tool_stream_uses_session_credentials_and_closes_early() -> None:
    request = ToolInvocation(
        provider_type=ToolProviderType.BUILT_IN,
        provider="lookup",
        tool_name="search",
        parameters={},
    )
    with daemon({"type": "text", "message": {"text": "hi"}}, "unread") as (
        native,
        calls,
    ):
        session = sync_session(native)
        session.context["credentials"] = {"tool_credentials": {"lookup": "selected"}}

        def call() -> None:
            with session.tool.stream(request) as messages:
                assert next(messages).message == ToolMessage.TextMessage(text="hi")

        await run_sync(call)
        assert calls[0][1]["credential_id"] == "selected"


async def test_embeddings_and_rerank() -> None:
    usage = {
        "tokens": 1,
        "total_tokens": 1,
        "unit_price": 0,
        "price_unit": 1,
        "total_price": 0,
        "currency": "USD",
        "latency": 0,
    }
    text = {"content_type": "text", "content": "x"}
    config = {"model": "m", "provider": "p"}
    with daemon({"model": "m", "embeddings": [[0.5]], "usage": usage}) as (
        native,
        calls,
    ):
        model = sync_session(native).model
        result = await run_sync(
            model.text_embedding, TextEmbeddingModelConfig(**config), ["x"]
        )
        multi = await run_sync(
            model.multimodal_embedding,
            MultiModalEmbeddingModelConfig(**config, tenant_id="tenant"),
            [text],
            input_type=EmbeddingInputType.DOCUMENT,
        )
        assert result.embeddings == multi.embeddings == [[0.5]]
        assert [request["input_type"] for _, request in calls] == ["query", "document"]
    docs = [{"index": 0, "text": "x", "score": 0.9}]
    with daemon({"model": "m", "docs": docs}) as (native, calls):
        model = sync_session(native).model
        ranked = await run_sync(
            model.rerank,
            RerankModelConfig(**config, top_n=1, score_threshold=0),
            ["x"],
            "q",
        )
        multimodal = await run_sync(
            model.multimodal_rerank, MultiModalRerankModelConfig(**config), text, [text]
        )
        assert ranked.docs == multimodal.docs
        assert ranked.docs[0].text == "x"
        assert [kind for kind, _ in calls] == ["rerank", "multimodal_rerank"]


async def test_audio_summary_and_moderation() -> None:
    voice = TTSModelConfig(provider="p", model="m", voice="voice")
    with daemon({"result": "00"}, {"result": ""}) as (native, _):
        model = sync_session(native).model

        def listen() -> None:
            with model.tts(voice, "hello") as chunks:
                assert next(chunks) == b"\x00"
            with model.tts(voice, "again") as chunks:
                assert list(chunks) == [b"\x00", b""]

        await run_sync(listen)
    with daemon({"result": "hello"}) as (native, calls):
        model = sync_session(native).model
        speech = Speech2TextModelConfig(provider="p", model="m")
        assert await run_sync(model.speech2text, speech, BytesIO(b"\xff")) == "hello"
        assert calls[0][1]["file"] == "ff"
    with daemon({"summary": "short"}) as (native, _):
        summarize = sync_session(native).model.system_summary
        assert await run_sync(summarize, "long", "", min_summarize_length=1) == "short"
    with daemon({"result": False}) as (native, _):
        moderate = sync_session(native).model.moderation
        check = ModerationModelConfig(provider="p", model="m")
        assert await run_sync(moderate, check, "hello") is False


async def test_input_file_views_share_downloads_and_preserve_their_own_limit() -> None:
    paths = []

    async def download(
        path: str, _headers: dict, _body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        paths.append(path)
        await respond(writer, b"abc", "text/plain")

    async with vendor(download) as url:
        source = file_parameter({"type": "document", "url": url + "/expired"}, None)
        small = file_parameter(
            {"type": "document", "url": url + "/small"},
            DifyPluginEnv(MAX_INPUT_FRAME_BYTES=2),
        )
        params = sync_parameters({"one": source, "many": [source, small], "query": "q"})
        assert params["query"] == "q"
        one = params["one"]
        assert isinstance(one, InputFile)
        assert one.model_dump(exclude_unset=True) == source.model_dump(
            exclude_unset=True
        )
        one.url = url + "/ok"
        assert await run_sync(one.read) == await source.read() == b"abc"
        assert one.model_dump(mode="json", exclude_unset=True) == {
            "type": "document",
            "url": url + "/ok",
        }
        same, limited = params["many"]
        assert isinstance(same, InputFile)
        assert await run_sync(same.read) == b"abc"
        with pytest.raises(ValueError, match="byte limit"):
            await run_sync(limited.read)
        direct = InputFile(type=FileType.DOCUMENT, url=url + "/direct")
        assert await run_sync(direct.read) == b"abc"
        assert paths == ["/ok", "/small", "/direct"]


async def test_upload_uses_the_signed_url_and_returns_the_receipt() -> None:
    receipt = {
        "id": "id",
        "name": "a.txt",
        "size": 3,
        "extension": "txt",
        "mime_type": "text/plain",
    }

    async def store(
        _path: str, _headers: dict, body: bytes, writer: asyncio.StreamWriter
    ) -> None:
        assert b"\r\nabc\r\n" in body
        await respond(writer, json.dumps(receipt).encode(), "application/json", 201)

    async with vendor(store) as url:
        with daemon({"url": url}) as (native, calls):
            file = sync_session(native).file
            assert isinstance(file, File)
            saved = await run_sync(file.upload, "a.txt", b"abc", "text/plain")
            assert saved.to_app_parameter()["tool_file_id"] == "id"
            assert calls == [
                ("upload_file", {"filename": "a.txt", "mimetype": "text/plain"})
            ]

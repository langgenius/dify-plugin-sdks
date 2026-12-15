from __future__ import annotations

import asyncio
import gc
from collections.abc import AsyncGenerator

import pytest

from dify_plugin_async import InvokeError, Session
from dify_plugin_async import model as model_module
from dify_plugin_async.model import (
    AssistantMessage,
    Delta,
    LargeLanguageModel,
    LLMRequest,
    LLMResultChunk,
    ModelProvider,
    stream_model_errors,
)
from dify_plugin_async.model_actions import Models
from dify_plugin_async.model_modal import TTSModel, TTSRequest
from dify_plugin_async.model_schema import ModelProviderSchema, ModelType

from .sessions import action_session

pytestmark = pytest.mark.anyio


class _TimingLLM(LargeLanguageModel):
    async def _invoke(
        self, request: LLMRequest
    ) -> AsyncGenerator[LLMResultChunk, None]:
        for index in range(2):
            await asyncio.sleep(0)
            yield LLMResultChunk(
                model=request.model,
                delta=Delta(
                    index=index,
                    message=AssistantMessage(content=str(self.started_at)),
                ),
            )

    def stream(self) -> AsyncGenerator[LLMResultChunk, None]:
        return self.invoke(
            model="m",
            credentials={},
            prompt_messages=[],
            model_parameters={},
            tools=None,
            stop=None,
            stream=True,
            user_id="u",
        )


async def test_zero_timestamp_is_preserved_across_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timestamps = iter([0.0, 10.0])
    monkeypatch.setattr(model_module, "perf_counter", lambda: next(timestamps))
    assert [chunk.delta.message.content async for chunk in _TimingLLM().stream()] == [
        "0.0",
        "0.0",
    ]


@pytest.mark.parametrize("resume_in_child", [False, True])
async def test_interleaved_invocations_keep_their_own_start_times(
    monkeypatch: pytest.MonkeyPatch, resume_in_child: bool
) -> None:
    timestamps = iter([10.0, 20.0])
    monkeypatch.setattr(model_module, "perf_counter", lambda: next(timestamps))
    llm = _TimingLLM()
    first, second = llm.stream(), llm.stream()
    assert (await anext(first)).delta.message.content == "10.0"
    assert (await anext(second)).delta.message.content == "20.0"
    if resume_in_child:
        resumed = await asyncio.create_task(anext(first))
        await asyncio.create_task(first.aclose())
    else:
        resumed = await anext(first)
        await first.aclose()
    assert resumed.delta.message.content == "10.0"
    assert (await anext(second)).delta.message.content == "20.0"
    await second.aclose()


async def test_abandoned_stream_restores_start_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(model_module, "perf_counter", lambda: 50.0)
    llm = _TimingLLM()
    abandoned = llm.stream()
    assert (await anext(abandoned)).delta.message.content == "50.0"
    del abandoned
    gc.collect()
    assert llm.started_at == pytest.approx(0.0)


def test_reset_model_start_time() -> None:
    llm = _TimingLLM()
    llm.started_at = 123.0
    assert llm.started_at == pytest.approx(123.0)
    llm.started_at = 0
    assert llm.started_at == pytest.approx(0.0)


async def test_nested_models_and_child_tasks_isolate_start_times() -> None:
    m1 = _TimingLLM()
    m2 = _TimingLLM()
    with m1.invoke_errors(started=11.0), m2.invoke_errors(started=22.0):
        assert m1.started_at == pytest.approx(11.0)
        assert m2.started_at == pytest.approx(22.0)

        async def child() -> float:
            await asyncio.sleep(0)
            with m1.invoke_errors():
                m1.started_at = 999.0
                return m1.started_at

        assert await asyncio.create_task(child()) == pytest.approx(999.0)
        assert m1.started_at == pytest.approx(11.0)


async def test_child_task_cannot_reuse_a_finished_invocations_start_time() -> None:
    m1 = _TimingLLM()
    parent_exited = asyncio.Event()
    with m1.invoke_errors(started=15.0):
        with m1.invoke_errors():
            assert m1.started_at == pytest.approx(15.0)
            m1.started_at = 42.0
        assert m1.started_at == pytest.approx(42.0)

        async def outliving_child() -> float:
            await parent_exited.wait()
            return m1.started_at

        lingering = asyncio.create_task(outliving_child())
    parent_exited.set()
    assert await lingering == pytest.approx(0.0)


async def test_start_time_stays_local_to_the_thread_or_async_task() -> None:
    llm = _TimingLLM()

    def in_worker() -> tuple[float, float]:
        async def inside_loop() -> float:
            await asyncio.sleep(0)
            return llm.started_at

        copied = llm.started_at
        with llm.invoke_errors(started=44.0):
            return copied, asyncio.run(inside_loop())

    with llm.invoke_errors(started=15.0):
        assert await asyncio.to_thread(in_worker) == pytest.approx((0.0, 0.0))
        assert llm.started_at == pytest.approx(15.0)
    assert llm.started_at == pytest.approx(0.0)


async def test_failed_iteration_preserves_timestamp_for_cleanup() -> None:
    m1 = _TimingLLM()
    seen_in_aclose: list[float] = []

    class UpdatingIter:
        def __aiter__(self) -> UpdatingIter:
            return self

        async def __anext__(self) -> int:
            await asyncio.sleep(0)
            m1.started_at = 88.5
            msg = "step boom"
            raise ValueError(msg)

        async def aclose(self) -> None:
            await asyncio.sleep(0)
            seen_in_aclose.append(m1.started_at)

    with pytest.raises(InvokeError, match="step boom"):
        async for _ in stream_model_errors(m1, UpdatingIter):
            pass
    assert seen_in_aclose == [pytest.approx(88.5)]


@pytest.fixture
def timed_models(monkeypatch: pytest.MonkeyPatch) -> tuple[Models, Session]:
    llm = _TimingLLM()

    class TimingTTS(TTSModel):
        async def _invoke(self, request: TTSRequest) -> AsyncGenerator[bytes, None]:
            del request
            await asyncio.sleep(0)
            yield f"{self.started_at}".encode()

    class StubProvider(ModelProvider):
        async def validate_provider_credentials(self, credentials: dict) -> None:
            del credentials

    schema = ModelProviderSchema.model_validate({
        "provider": "p",
        "label": {"en_US": "P"},
        "supported_model_types": ["llm", "tts"],
        "configurate_methods": ["predefined-model"],
        "extra": {"python": {"provider_source": "p.py", "model_sources": []}},
    })
    models = Models()
    models.providers["p"] = StubProvider(
        schema, {ModelType.LLM: lambda: llm, ModelType.TTS: TimingTTS}
    )
    session = action_session("s")

    monkeypatch.setattr(model_module, "perf_counter", lambda: 77.0)
    return models, session


async def test_llm_dispatch_uses_invocation_start_time(
    timed_models: tuple[Models, Session],
) -> None:
    models, session = timed_models
    llm_frames = [
        f
        async for f in models.dispatch(
            session,
            {
                "action": "invoke_llm",
                "provider": "p",
                "user_id": "u",
                "credentials": {},
                "model_type": "llm",
                "model": "m",
                "prompt_messages": [],
                "model_parameters": {},
                "tools": None,
                "stop": None,
                "stream": True,
            },
        )
    ]
    assert [f["delta"]["message"]["content"] for f in llm_frames] == ["77.0", "77.0"]


async def test_tts_dispatch_uses_invocation_start_time(
    timed_models: tuple[Models, Session],
) -> None:
    models, session = timed_models
    tts_frames = [
        f
        async for f in models.dispatch(
            session,
            {
                "action": "invoke_tts",
                "provider": "p",
                "user_id": "u",
                "credentials": {},
                "model_type": "tts",
                "model": "m",
                "content_text": "hi",
                "voice": "v",
                "tenant_id": "t",
            },
        )
    ]
    assert bytes.fromhex(tts_frames[0]["result"]) == b"77.0"

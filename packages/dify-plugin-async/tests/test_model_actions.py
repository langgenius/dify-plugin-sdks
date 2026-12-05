import os
import sys
import wave
from io import BytesIO
from pathlib import Path

import pytest

from .acceptance.forward_actions import prepare
from .acceptance.forward_stdio import invoke, plugin_process

RELEASE = os.getenv("DIFY_TEST_RELEASE_PYTHON")


@pytest.mark.anyio
async def test_speech_request_accepts_workflow_audio_at_upload_limit(
    tmp_path: Path,
) -> None:
    plugin = tmp_path / "contract"
    prepare(plugin, native=True)
    with (plugin / "models/implementations.py").open("a", encoding="utf-8") as source:
        source.write("""
import tracemalloc
tracemalloc.start()

class RecordingSize(ContractSpeechToText):
    async def _invoke(self, model, credentials, file, user=None):
        return f"{file.seek(0, 2)} {tracemalloc.get_traced_memory()[0]}"
""")
    size = 50 * 1024 * 1024
    with BytesIO() as audio:
        with wave.open(audio, "wb") as recording:
            recording.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
            recording.writeframes(bytes(size - 44))  # PCM WAV header is 44 bytes.
        request = {
            "type": "model",
            "action": "invoke_speech2text",
            "provider": "contract_models",
            "model_type": "speech2text",
            "model": "echo",
            "user_id": "editor",
            "credentials": {},
            "file": audio.getvalue().hex(),
        }
    async with plugin_process(Path(sys.executable), plugin) as (child, _):
        warm, _ = await invoke(child, {**request, "file": ""}, "warm")
        _, baseline = map(int, warm["data"]["result"].split())
        stream, end = await invoke(child, request, "recording")
        received, allocated = map(int, stream["data"]["result"].split())
        assert (stream["type"], received) == ("stream", size)
        assert end == {"type": "end", "data": {}}
        # The hook owns a seekable file. Its caller can release the 100 MiB hex string.
        assert allocated - baseline < size


@pytest.mark.anyio
@pytest.mark.parametrize(
    "native",
    [True, *([False] if RELEASE else [])],
    ids=lambda native: "async" if native else "0.11.1",
)
async def test_model_polling_across_stateless_requests(
    tmp_path: Path, native: bool
) -> None:
    plugin = tmp_path / "contract"
    prepare(plugin, native=native)
    python = Path(sys.executable if native else str(RELEASE))
    request = {
        "type": "model",
        "provider": "contract_models",
        "user_id": "editor",
        "model_type": "llm",
        "model": "echo",
        "credentials": {"api_key": "valid"},
    }
    async with plugin_process(python, plugin) as (child, _):
        submit = {
            **request,
            "action": "start_polling",
            "model_parameters": {},
            "prompt_messages": [{"role": "user", "content": "你好"}],
            "tools": None,
            "stop": None,
            "json_schema": {"type": "object"},
        }
        running, end = await invoke(child, submit, "submit")
        assert end == {"type": "end", "data": {}}
        state = running["data"]["plugin_state"]
        assert running["data"]["status"] == "running"
        assert state == {
            "model": "echo",
            "content": "你好",
            "json_schema": {"type": "object"},
        }
        check = {**request, "action": "check_polling"}
        failed, _ = await invoke(
            child, {**check, "plugin_state": {"unrecognized": True}}, "bad-state"
        )
        assert failed["data"]["error_type"] == "InvokeError"
        assert failed["data"]["args"]["description"] == "[models] Error: 'content'"
        completed, end = await invoke(
            child, {**check, "plugin_state": state}, "complete"
        )
        assert completed["data"]["status"] == "succeeded"
        assert completed["data"]["result"]["message"]["content"] == "你好"
        assert end == {"type": "end", "data": {}}
        unavailable, _ = await invoke(
            child, {**submit, "model": "unsupported"}, "no-polling"
        )
        assert unavailable["data"]["error_type"] == "ValueError"
        assert "does not support polling" in unavailable["data"]["message"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "native",
    [True, *([False] if RELEASE else [])],
    ids=lambda native: "async" if native else "0.11.1",
)
async def test_token_hook_receives_typed_media_and_tools(
    tmp_path: Path, native: bool
) -> None:
    plugin = tmp_path / "contract"
    prepare(plugin, native=native)
    parent = "EchoLLM" if native else "ContractLLM"
    modifier = "async " if native else ""
    with (plugin / "models/implementations.py").open("a", encoding="utf-8") as source:
        source.write(f"""
class InspectPrompt({parent}):
    {modifier}def get_num_tokens(self, model, credentials, prompt_messages, tools):
        text, image = prompt_messages[0].content
        assert text.type.value == 'text' and image.detail.value == 'low'
        assert image.data == 'data:image/png;base64,YQ=='
        call = prompt_messages[1].tool_calls[0]
        assert call.id == '7' and call.function.name == tools[0].name
        return len(text.data) + len(call.function.name)
""")
    request = {
        "type": "model",
        "action": "get_llm_num_tokens",
        "provider": "contract_models",
        "model": "echo",
        "model_type": "llm",
        "user_id": "editor",
        "credentials": {},
        "tools": [{"name": "hello", "description": "tool", "parameters": {}}],
        "prompt_messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "data": "你好"},
                    {
                        "type": "image",
                        "format": "png",
                        "mime_type": "image/png",
                        "base64_data": "YQ==",
                    },
                ],
            },
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": 7,
                        "type": "function",
                        "function": {"name": "hello", "arguments": "{}"},
                    }
                ],
            },
        ],
    }
    python = Path(sys.executable if native else str(RELEASE))
    async with plugin_process(python, plugin) as (child, _):
        answer, end = await invoke(child, request, "nested")
        assert answer == {"type": "stream", "data": {"num_tokens": 7}}
        assert end == {"type": "end", "data": {}}

import asyncio
import base64
import shutil
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from pydantic import ValidationError

from dify_plugin_async import (
    CredentialType,
    ToolInvocation,
    ToolMessage,
    ToolRuntime,
)
from dify_plugin_async.frames import FrameBudget, encode_frame, session_message
from dify_plugin_async.registration import Registration

from .conftest import PLUGIN, _run_plugin
from .tool_action_plugin import Catalog
from .wire import call, results, send


@pytest.fixture
async def catalog(
    tmp_path: Path, request: pytest.FixtureRequest
) -> AsyncIterator[asyncio.subprocess.Process]:
    fixture = tmp_path / "tool"
    shutil.copytree(
        PLUGIN / "tool", fixture, ignore=shutil.ignore_patterns("__pycache__")
    )
    shutil.copyfile(
        Path(__file__).with_name("tool_action_plugin.py"), fixture / "actions.py"
    )
    async with _run_plugin("tool", request, root=tmp_path) as child:
        yield child


async def _action(
    child: asyncio.subprocess.Process,
    session: str,
    action: str,
    **fields: object,
) -> dict:
    frame = call(session)
    frame["data"]["action"] = action
    frame["data"].update(fields)
    await send(child, frame)
    first, end = (await results(child, session))[session]
    assert end == {"type": "end", "data": {}}
    return first


def test_declared_abstract_tool_cannot_fall_back_to_an_imported_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shutil.copytree(PLUGIN / "tool", tmp_path, dirs_exist_ok=True)
    for path in (tmp_path / "lookup.yaml", tmp_path / "provider.yaml"):
        path.write_text(path.read_text().replace("actions.py", "incomplete.py"))
    (tmp_path / "shared_implementation.py").write_text(
        "from dify_plugin_async import Tool\n"
        "class Shared(Tool):\n"
        "    async def _invoke(self, params):\n"
        "        yield self.create_text_message('shared')\n"
    )
    (tmp_path / "incomplete.py").write_text(
        "from abc import abstractmethod\n"
        "from dify_plugin_async import ToolProvider\n"
        "from shared_implementation import Shared\n"
        "class Provider(ToolProvider): pass\n"
        "class Incomplete(Shared):\n"
        "    @abstractmethod\n"
        "    def service(self): ...\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(tmp_path)
    with pytest.raises(ValueError, match="found 0"):
        Registration()


@pytest.mark.anyio
@pytest.mark.parametrize("reexport", [True, False])
async def test_tool_works_with_optional_validation_and_shared_implementation(
    tmp_path: Path, request: pytest.FixtureRequest, reexport: bool
) -> None:
    fixture = tmp_path / "tool"
    shutil.copytree(
        PLUGIN / "tool", fixture, ignore=shutil.ignore_patterns("__pycache__")
    )
    (fixture / "shared.py").write_text(
        "from dify_plugin_async import Tool, ToolProvider\n"
        "class Provider(ToolProvider): pass\n"
        "class SharedTool(Tool):\n"
        "    async def _invoke(self, parameters):\n"
        "        yield self.create_text_message('shared')\n"
    )
    bindings = "from shared import Provider, SharedTool\n"
    if not reexport:
        bindings += (
            "class LocalTool(SharedTool):\n"
            "    async def _invoke(self, parameters):\n"
            "        yield self.create_text_message('local')\n"
        )
    (fixture / "actions.py").write_text(bindings)
    async with _run_plugin("tool", request, root=tmp_path) as child:
        failed = await _action(child, "validation", "validate_tool_credentials")
        assert failed["type"] == "error"
        assert failed["data"]["error_type"] == "NotImplementedError"
        call_result = await _action(child, "following", "invoke_tool")
        assert call_result["type"] == "stream"
        assert call_result["data"]["message"]["text"] == (
            "shared" if reexport else "local"
        )


@pytest.mark.anyio
async def test_catalog_query_uses_request_context_and_recovers(
    catalog: asyncio.subprocess.Process,
) -> None:
    first = await _action(
        catalog,
        "unavailable",
        "get_tool_runtime_parameters",
        credentials={"offline": True},
    )
    assert first["type"] == "error"
    assert (first["data"]["error_type"], first["data"]["message"]) == (
        "LookupError",
        "catalog unavailable",
    )
    first = await _action(
        catalog,
        "fresh",
        "get_tool_runtime_parameters",
        credentials={"catalog": "Places"},
    )
    assert first["type"] == "stream"
    (parameter,) = first["data"]["parameters"]
    assert parameter["label"] == {
        "en_US": "Places",
        "zh_Hans": "地区",
        "ja_JP": "Places",
        "pt_BR": "Places",
    }
    assert set(parameter["human_description"].values()) == {"user/fresh"}
    assert parameter["default"] == ["capital"]
    assert parameter["multiple"] is True
    assert parameter["show_on"] == parameter["reset_on_change"] == []
    assert parameter["auto_generate"] is parameter["llm_description"] is None
    (option,) = parameter["options"]
    assert option["icon"] is None
    assert option["show_on"] == []
    assert set(option["label"].values()) == {"Capital"}


def test_credentials_from_python_use_the_same_enum_as_daemon_requests() -> None:
    assert (
        Catalog.from_credentials({}).runtime.credential_type is CredentialType.API_KEY
    )
    runtime = ToolRuntime({}, "oauth2", None, None)  # ty: ignore[invalid-argument-type]
    assert runtime.credential_type is CredentialType.OAUTH


def test_plugin_provider_is_only_valid_in_agent_descriptions() -> None:
    with pytest.raises(ValidationError, match="provider_type"):
        ToolInvocation.model_validate({
            "provider_type": "plugin",
            "provider": "acme/search",
            "tool_name": "lookup",
            "parameters": {},
        })


@pytest.mark.anyio
async def test_tool_receives_the_credential_enum(
    catalog: asyncio.subprocess.Process,
) -> None:
    for fields, member, value in (
        ({}, "API_KEY", "api-key"),
        ({"credential_type": "api-key"}, "API_KEY", "api-key"),
        ({"credential_type": "oauth2"}, "OAUTH", "oauth2"),
        ({"credential_type": "unauthorized"}, "UNAUTHORIZED", "unauthorized"),
    ):
        result = await _action(
            catalog,
            "credential",
            "invoke_tool",
            tool_parameters={"inspect_credentials": True},
            **fields,
        )
        assert result["type"] == "stream"
        assert result["data"]["message"]["json_object"] == [member, value]


@pytest.mark.anyio
async def test_provider_result_format_and_recovery(
    catalog: asyncio.subprocess.Process,
) -> None:
    action = "validate_tool_credentials"
    for credentials, expected, credential_type in [
        ({}, {"status": "valid", "reason_code": None, "retryable": False}, "api_key"),
        (
            {"revoked": True},
            {
                "status": "invalid",
                "reason_code": "credential_revoked",
                "retryable": False,
            },
            "oauth2",
        ),
        (
            {"busy": True},
            {
                "status": "temporarily_unavailable",
                "reason_code": None,
                "retryable": True,
            },
            "api_key",
        ),
    ]:
        first = await _action(
            catalog,
            "details",
            action,
            credentials=credentials,
            result_format="detailed",
            credential_type=credential_type,
        )
        assert first == {"type": "stream", "data": expected}
        legacy = await _action(catalog, "legacy", action, credentials=credentials)
        if expected["status"] == "valid":
            assert legacy == {"type": "stream", "data": {"result": True}}
        else:
            assert legacy["type"] == "error"
            assert (
                legacy["data"]["error_type"] == "ToolProviderCredentialValidationError"
            )
            assert legacy["data"]["message"] == (
                expected["reason_code"] or expected["status"]
            )
    broken = await _action(catalog, "malformed", action, result_format="detailed")
    assert broken["type"] == "error"
    assert broken["data"]["error_type"] == "ValidationError"
    result = await _action(
        catalog, "recovered", "invoke_tool", tool_parameters={"echo": "healthy"}
    )
    assert result["data"] == {
        "type": "text",
        "message": {"text": "healthy"},
        "meta": None,
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("action", "fields", "message"),
    [
        (
            "get_tool_runtime_parameters",
            {},
            "Tool `lookup` does not implement runtime parameters",
        ),
        ("invoke_tool", {"provider": "missing"}, "Provider `missing` not found"),
        (
            "invoke_tool",
            {"tool": "unknown"},
            "Tool `unknown` not found for provider `store`",
        ),
    ],
)
async def test_unknown_tool_targets_return_one_error_and_end(
    process: asyncio.subprocess.Process, action: str, fields: dict, message: str
) -> None:
    first = await _action(process, "static", action, **fields)
    assert first["type"] == "error"
    assert first["data"]["error_type"] == "ValueError"
    assert first["data"]["message"] == message


@pytest.mark.anyio
async def test_datasource_credentials_use_the_boolean_result(
    drive_process: asyncio.subprocess.Process,
) -> None:
    result = await _action(
        drive_process,
        "drive",
        "validate_datasource_credentials",
        type="datasource",
        provider="drive",
        credential_type="api_key",
        result_format="detailed",
    )
    assert result == {"type": "stream", "data": {"result": True}}


@pytest.mark.anyio
async def test_file_and_tool_selector_parameters_on_the_wire(
    catalog: asyncio.subprocess.Process,
) -> None:
    selector = {
        "dify_model_identity": "__dify__tool_selector__",
        "provider_id": "example/calendar",
        "tool_name": "book",
        "tool_description": "Book a date",
        "tool_configuration": {},
        "tool_parameters": {
            "uploads": {
                "name": "uploads",
                "type": "system-files",
                "required": True,
                "description": "Attachments",
            },
            "when": {
                "name": "when",
                "type": "date-range",
                "required": True,
                "description": "Period",
            },
            "where": {
                "name": "where",
                "type": "select",
                "required": False,
                "description": "Area",
                "options": [{"value": 1, "label": {"en_US": "One"}}],
            },
        },
    }
    file = {
        "dify_model_identity": "__dify__file__",
        "type": "document",
        "url": "/asset",
        "filename": "report",
    }
    prompt = {
        "name": "book",
        "description": "Book a date",
        "parameters": {
            "type": "object",
            "required": ["when"],
            "properties": {
                "when": {
                    "type": "object",
                    "description": "Period",
                    "properties": {
                        "start": {"type": "string"},
                        "end": {"type": "string"},
                    },
                },
                "where": {"type": "string", "description": "Area", "enum": ["1"]},
            },
        },
    }
    bad = await _action(
        catalog,
        "bad",
        "invoke_tool",
        tool_parameters={
            "selected": {"dify_model_identity": "__dify__tool_selector__"}
        },
    )
    assert bad["data"]["error_type"] == "ValidationError"
    inputs = {
        "selector": selector,
        "selectors": [selector, selector],
        "file": file,
        "files": [file, file],
        "mixed": [file, selector],
        "nested": [[file]],
        "mapping": {"file": file},
        "empty": [],
    }
    first = await _action(catalog, "parsed", "invoke_tool", tool_parameters=inputs)
    assert first["type"] == "stream"
    assert first["data"]["message"]["json_object"] == {
        **inputs,
        "selector": prompt,
        "selectors": [prompt, prompt],
        "file": {"file": "report"},
        "files": [{"file": "report"}, {"file": "report"}],
    }


@pytest.mark.anyio
async def test_tool_chunks_a_plain_invoke_message(
    catalog: asyncio.subprocess.Process,
) -> None:
    await send(catalog, call("blob", generic_blob=True))
    data, final, end = (await results(catalog, "blob"))["blob"]
    assert data["data"]["type"] == final["data"]["type"] == "blob_chunk"
    part = data["data"]["message"]
    assert base64.b64decode(part["blob"]) == b"\x00\xff"
    assert final["data"]["message"] == {**part, "sequence": 1, "blob": "", "end": True}
    assert end["type"] == "end"


def test_blob_chunk_framing_adapts_to_custom_limits_and_sequence_width() -> None:
    # Custom 8 KiB limit: 5,959 bytes and 20,000 bytes must both fit every frame.
    for size in (5959, 20_000):
        raw = (bytes(range(256)) * (size // 256 + 1))[:size]
        budget = FrameBudget("blob-session", 8192)
        frames = list(
            budget.message_frames(
                ToolMessage(type="blob", message=raw, meta={"name": "f.bin"}),
            )
        )
        assert frames[-1]["message"]["end"] is True
        assert all(
            len(encode_frame(session_message(budget.session_id, "stream", frame)))
            <= 8192
            for frame in frames
        )
        rebuilt = b"".join(
            base64.b64decode(frame["message"]["blob"]) for frame in frames
        )
        assert rebuilt == raw

    # Sequence digit carry (9 -> 10) with tight meta must still fit every frame.
    budget = FrameBudget("blob-session", 512)
    meta = {"pad": "m" * 240}
    raw = b"x" * 1200
    frames = list(
        budget.message_frames(ToolMessage(type="blob", message=raw, meta=meta))
    )
    assert len(frames) > 11
    assert frames[-1]["message"]["end"] is True
    assert all(
        len(encode_frame(session_message(budget.session_id, "stream", frame))) <= 512
        for frame in frames
    )
    assert (
        b"".join(base64.b64decode(frame["message"]["blob"]) for frame in frames) == raw
    )

    # Empty blob fits when end=True fits, and huge meta fails before frame 0.
    empty_frames = list(
        FrameBudget("blob-session", 512).message_frames(
            ToolMessage(type="blob", message=b"")
        )
    )
    assert len(empty_frames) == 1
    assert empty_frames[0]["message"]["end"] is True
    with pytest.raises(ValueError, match="Output exceeds the configured frame limit"):
        list(
            FrameBudget("blob-session", 300).message_frames(
                ToolMessage(type="blob", message=b"abc", meta={"pad": "m" * 250}),
            )
        )

    # Raw bytes in dict are preserved; valid multiline base64 decodes; invalid fails.
    for raw, expected in ((b"test", b"test"), ("YQ==\n", b"a")):
        parsed = ToolMessage(type="blob", message={"blob": raw}).message
        assert isinstance(parsed, ToolMessage.BlobMessage)
        assert parsed.blob == expected
    with pytest.raises(ValidationError):
        ToolMessage(type="blob", message={"blob": "abcd!"})

    # Malformed blob_chunk cannot bypass validation via BlobMessage fallback.
    for bad_chunk in (
        {"id": "c1", "sequence": "bad", "total_length": 2, "blob": "AP8=", "end": True},
        {"blob": "AP8="},
        b"raw",
    ):
        with pytest.raises(ValidationError):
            ToolMessage.model_validate({"type": "blob_chunk", "message": bad_chunk})

    # Empty blob with huge meta exceeds the configured output frame limit.
    with pytest.raises(ValueError, match="Output exceeds the configured frame limit"):
        list(
            FrameBudget("blob-session", 200).message_frames(
                ToolMessage(type="blob", message=b"", meta={"pad": "m" * 200}),
            )
        )

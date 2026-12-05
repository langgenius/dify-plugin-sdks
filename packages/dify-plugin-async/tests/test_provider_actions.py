import asyncio
import os
import shutil
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import yaml

from .acceptance.forward_actions import prepare
from .acceptance.forward_stdio import invoke, plugin_process
from .conftest import PLUGIN

pytestmark = pytest.mark.anyio


def _provider_plugin(directory: Path, *, native: bool) -> None:
    prepare(directory, native=native)
    manifest = yaml.safe_load((directory / "manifest.yaml").read_text())
    declaration = yaml.safe_load((directory / "provider/contract.yaml").read_text())
    declaration["extra"]["python"]["source"] = "probe.py"
    declaration["oauth_schema"] = {}
    shutil.copyfile(PLUGIN / "provider_probe.py", directory / "probe.py")
    constructor = directory / "triggers/constructor.py"
    constructor.rename(constructor.with_name("base.py"))
    constructor.write_text(
        "from triggers import base\n"
        "from probe import TriggerProbe\n"
        "class ContractConstructor(TriggerProbe, base.ContractConstructor): pass\n"
    )
    tool = yaml.safe_load((directory / "tools/echo.yaml").read_text())
    tool["extra"]["python"]["source"] = "probe.py"
    (directory / "tools/echo.yaml").write_text(yaml.safe_dump(tool))
    tools = []
    for name in ("catalog", "documents", "events"):
        declaration["identity"]["name"] = name
        path = f"provider/{name}.yaml"
        (directory / path).write_text(yaml.safe_dump(declaration))
        tools.append(path)

    datasource = yaml.safe_load((directory / "datasources/documents.yaml").read_text())
    datasources = []
    for name in ("source", "documents", "events"):
        datasource["identity"]["name"] = name
        path = f"datasources/{name}.yaml"
        (directory / path).write_text(yaml.safe_dump(datasource))
        datasources.append(path)
    manifest["plugins"] = {
        "tools": tools,
        "triggers": ["triggers/events.yaml"],
        "datasources": datasources,
    }
    (directory / "manifest.yaml").write_text(yaml.safe_dump(manifest))


@pytest.fixture(
    params=["async", *(["0.11.1"] if os.getenv("DIFY_TEST_RELEASE_PYTHON") else [])]
)
async def provider(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[asyncio.subprocess.Process]:
    native = request.param == "async"
    monkeypatch.setenv("DIFY_TEST_PROVIDER_SDK", request.param)
    directory = tmp_path / "plugin"
    _provider_plugin(directory, native=native)
    python = Path(sys.executable if native else os.environ["DIFY_TEST_RELEASE_PYTHON"])
    async with plugin_process(python, directory) as (process, _):
        yield process


async def _call(
    process: asyncio.subprocess.Process,
    kind: str,
    action: str,
    provider: str,
    **data: object,
) -> dict:
    request = {
        "type": kind,
        "action": action,
        "user_id": "user",
        "provider": provider,
        **data,
    }
    frame, end = await invoke(process, request, "session")
    assert end == {"type": "end", "data": {}}
    return frame


async def test_oauth_provider_priority_callback_and_recovery(
    provider: asyncio.subprocess.Process,
) -> None:
    callback = (
        b"GET /callback?code=a%2Bb&code=c&expiry=0 HTTP/1.1\r\nHost: local\r\n\r\n"
    ).hex()
    options = {
        "redirect_uri": "https://host/return",
        "system_credentials": {"client_id": "example"},
    }
    result = await _call(
        provider, "oauth", "get_authorization_url", "catalog", **options
    )
    assert result == {
        "type": "stream",
        "data": {"authorization_url": "https://host/return?client=example"},
    }

    account = {"access_token": "token-a+b", "refresh_token": "refresh"}
    tool = {
        "redirect": "https://host/return",
        "client": "example",
        "codes": ["a+b", "c"],
    }
    for name, metadata, credentials, expiry in [
        (
            "events",
            {},
            {
                "redirect": "https://host/return",
                "client": "example",
                "credential_type": "unauthorized",
                "stored": None,
            },
            -1,
        ),
        ("documents", {}, tool, 0),
        (
            "source",
            {
                "avatar_url": "https://provider.invalid/avatar.png",
                "name": "Contract account",
            },
            account,
            -1,
        ),
    ]:
        result = await _call(
            provider,
            "oauth",
            "get_credentials",
            name,
            **options,
            raw_http_request=callback,
        )
        assert result == {
            "type": "stream",
            "data": {
                "metadata": metadata,
                "credentials": credentials,
                "expires_at": expiry,
            },
        }

    for expiry in (0, None):
        result = await _call(
            provider,
            "oauth",
            "refresh_credentials",
            "events",
            **options,
            credentials={"expiry": expiry},
        )
        assert result == {
            "type": "stream",
            "data": {
                "credentials": {"redirect": "https://host/return", "client": "example"},
                "expires_at": expiry,
            },
        }
    result = await _call(
        provider, "oauth", "get_credentials", "missing", **options, raw_http_request="0"
    )
    assert (
        result["type"],
        result["data"]["error_type"],
        result["data"]["message"],
    ) == ("error", "ValueError", "Provider `missing` does not support OAuth")
    result = await _call(
        provider, "oauth", "get_credentials", "catalog", **options, raw_http_request="0"
    )
    assert (
        result["type"],
        result["data"]["error_type"],
        result["data"]["message"],
    ) == ("error", "Error", "Odd-length string")
    result = await _call(
        provider,
        "oauth",
        "refresh_credentials",
        "catalog",
        **options,
        credentials={"old": 1},
    )
    assert result == {
        "type": "stream",
        "data": {
            "credentials": {
                "old": 1,
                "client": "example",
                "redirect": "https://host/return",
            },
            "expires_at": -1,
        },
    }
    result = await _call(
        provider, "oauth", "revoke_credentials", "catalog", credentials={"old": 1}
    )
    assert result == {
        "type": "stream",
        "data": {"status": "revoked", "reason_code": None, "retryable": False},
    }


async def test_dynamic_parameter_event_priority_and_tool_runtime(
    provider: asyncio.subprocess.Process,
) -> None:
    options = {
        "credentials": {"catalog": "items"},
        "credential_type": "oauth2",
        "parameter": "field",
    }
    for name, action, value, label in [
        ("catalog", "echo", "42", "user/session/api-key/items/field"),
        ("events", "echo", "echo", "field"),
        ("events", "provider", "echo", "field"),
    ]:
        result = await _call(
            provider,
            "dynamic_parameter",
            "fetch_parameter_options",
            name,
            **options,
            provider_action=action,
        )
        assert result == {
            "type": "stream",
            "data": {
                "options": [
                    {
                        "value": value,
                        "label": dict.fromkeys(
                            ["en_US", "zh_Hans", "ja_JP", "pt_BR"], label
                        ),
                        "icon": None,
                    }
                ]
            },
        }
    for action, error in [
        ("absent", "Cannot find the target to fetch parameter options"),
        ("provider", "Trigger provider `catalog` not found"),
    ]:
        result = await _call(
            provider,
            "dynamic_parameter",
            "fetch_parameter_options",
            "catalog",
            **options,
            provider_action=action,
        )
        assert (
            result["type"],
            result["data"]["error_type"],
            result["data"]["message"],
        ) == ("error", "ValueError", error)

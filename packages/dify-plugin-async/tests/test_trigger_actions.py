import asyncio
import os
import shutil
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import yaml

from dify_plugin_async.trigger import Triggers

from .acceptance.forward_stdio import invoke, plugin_process

CONTRACT = (
    Path(__file__).resolve().parents[3] / "tests/fixtures/plugins/contract_plugin"
)
PROBE = Path(__file__).with_name("trigger_probe_plugin.py")
SUBSCRIPTION = {
    "endpoint": "https://callback.invalid/你好",
    "properties": {"ticket": 7},
}
BODY = b"ping\x00\xfe"
REQUEST = (
    b"POST /%E4%BD%A0%E5%A5%BD?state=a%2Bb&tag=one&tag=two HTTP/1.1\r\n"
    b"Host: localhost\r\nContent-Type: application/octet-stream\r\n"
    b"Content-Length: 6\r\n\r\n" + BODY
).hex()

RELEASE_IMPORTS = """from __future__ import annotations
from datetime import date
from werkzeug import Request, Response
from dify_plugin.entities.trigger import (
    EventDispatch, Subscription, UnsubscribeResult, Variables,
)
from dify_plugin.errors.trigger import (
    EventIgnoreError, TriggerProviderCredentialValidationError, TriggerValidationError,
)
from dify_plugin.interfaces.trigger import (
    Event, Trigger, TriggerSubscriptionConstructor,
)
"""


@pytest.fixture(
    params=["async", "release"] if os.getenv("DIFY_TEST_RELEASE_PYTHON") else ["async"]
)
async def webhook(
    tmp_path: Path, request: pytest.FixtureRequest
) -> AsyncIterator[asyncio.subprocess.Process]:
    shutil.copytree(CONTRACT / "_assets", tmp_path / "_assets")
    manifest = yaml.safe_load((CONTRACT / "manifest.yaml").read_text())
    manifest["plugins"] = {"triggers": ["events.yaml"]}
    (tmp_path / "manifest.yaml").write_text(yaml.safe_dump(manifest))
    source = {"python": {"source": "webhook.py"}}
    provider = yaml.safe_load((CONTRACT / "triggers/events.yaml").read_text())
    provider.update(extra=source, events=["event.yaml"])
    (tmp_path / "events.yaml").write_text(yaml.safe_dump(provider))
    event = yaml.safe_load((CONTRACT / "triggers/echo.yaml").read_text())
    event["extra"] = source
    (tmp_path / "event.yaml").write_text(yaml.safe_dump(event))
    probe = PROBE.read_text()
    if request.param == "release":
        # Run the same webhook with synchronous hooks in the released SDK.
        probe = RELEASE_IMPORTS + probe[probe.index("def context(") :].replace(
            "async def ", "def "
        )
        main = (
            "from dify_plugin import DifyPluginEnv, Plugin\n"
            "Plugin(DifyPluginEnv(HEARTBEAT_INTERVAL=60)).run()\n"
        )
        python = Path(os.environ["DIFY_TEST_RELEASE_PYTHON"])
    else:
        main = "from dify_plugin_async import Plugin\nPlugin().run()\n"
        python = Path(sys.executable)
    (tmp_path / "webhook.py").write_text(probe)
    (tmp_path / "main.py").write_text(main)
    async with plugin_process(python, tmp_path) as (process, _):
        yield process


async def _call(
    process: asyncio.subprocess.Process,
    action: str,
    session: str,
    *,
    error: tuple[str, str] | None = None,
    **fields: object,
) -> dict:
    frames = await invoke(
        process,
        {
            "type": "trigger",
            "action": action,
            "user_id": "dify",
            "provider": "events",
            "credentials": {"account": session},
            **fields,
        },
        session,
    )
    assert [frame["type"] for frame in frames] == [
        "error" if error else "stream",
        "end",
    ]
    data = frames[0]["data"]
    if error:
        assert (data["error_type"], data["message"]) == error
    return data


@pytest.mark.anyio
async def test_webhook_http_bytes_and_event_cancellation(
    webhook: asyncio.subprocess.Process,
) -> None:
    dispatch: dict = {
        "raw_http_request": REQUEST,
        "subscription": SUBSCRIPTION,
        "credential_type": None,
        "credentials": None,
    }
    await _call(
        webhook,
        "dispatch_trigger_event",
        "bad-hook",
        **{
            **dispatch,
            "subscription": {**SUBSCRIPTION, "properties": {"reject": True}},
        },
        error=("TriggerValidationError", "invalid webhook"),
    )
    result = await _call(webhook, "dispatch_trigger_event", "manual", **dispatch)
    assert result == {
        "events": ["first", "second"],
        "user_id": "a+b",
        "payload": {
            "day": "2026-01-02",
            "runtime": {
                "session": "manual",
                "credential_type": "unauthorized",
                "credentials": None,
            },
            "path": "/你好",
            "tag": ["one", "two"],
            "properties": {"ticket": 7},
        },
        "response": (
            b"HTTP/1.1 207 \r\nSet-Cookie: a=1\r\nSet-Cookie: b=2\r\n"
            b"X-Trace: one\r\nX-Trace: two\r\n"
            b"Content-Type: application/octet-stream\r\n"
            b"Content-Length: 8\r\n\r\n\x00\xff" + BODY
        ).hex(),
    }
    event: dict = {
        "raw_http_request": REQUEST,
        "subscription": SUBSCRIPTION,
        "event": "echo",
    }
    await _call(
        webhook,
        "invoke_trigger_event",
        "miss",
        **{**event, "event": "missing"},
        parameters={},
        error=("ValueError", "Event `missing` not found in provider `events`"),
    )
    await _call(
        webhook,
        "invoke_trigger_event",
        "failed",
        **event,
        parameters={"error": True},
        error=("ValueError", "event failed"),
    )
    ignored = await _call(
        webhook,
        "invoke_trigger_event",
        "filtered",
        **event,
        parameters={"ignore": True},
    )
    assert ignored == {"variables": {}, "cancelled": True}
    recovered = await _call(
        webhook, "invoke_trigger_event", "following", **event, parameters={"filter": 1}
    )
    assert recovered == {
        "cancelled": False,
        "variables": {
            "day": "2026-01-02",
            "runtime": {
                "session": "following",
                "credential_type": "api-key",
                "credentials": {"account": "following"},
            },
            "subscription": {**SUBSCRIPTION, "expires_at": -1, "parameters": None},
            "parameters": {"filter": 1},
            "payload": {},
            "body": BODY.hex(),
        },
    }


@pytest.mark.anyio
async def test_subscription_lifecycle_uses_each_requests_credentials(
    webhook: asyncio.subprocess.Process,
) -> None:
    await _call(
        webhook,
        "validate_trigger_credentials",
        "bad",
        error=("TriggerProviderCredentialValidationError", "key rejected"),
    )
    assert await _call(
        webhook,
        "validate_trigger_credentials",
        "valid",
        credentials={"valid": True},
        credential_type="oauth2",
    ) == {"result": True}
    created = await _call(
        webhook,
        "subscribe_trigger",
        "create",
        credential_type="oauth2",
        endpoint=SUBSCRIPTION["endpoint"],
        parameters={"filter": "中文"},
    )
    subscription = {
        "expires_at": -1,
        "endpoint": SUBSCRIPTION["endpoint"],
        "parameters": {"filter": "中文"},
        "properties": {
            "session": "create",
            "credential_type": "oauth2",
            "credentials": {"account": "create"},
        },
    }
    assert created == {"subscription": subscription}
    refreshed = await _call(
        webhook,
        "refresh_trigger",
        "refresh",
        credential_type="api-key",
        subscription=created["subscription"],
    )
    assert refreshed == {
        "subscription": {
            **subscription,
            "expires_at": 1234,
            "properties": {
                **subscription["properties"],
                "refresh": {
                    "session": "refresh",
                    "credential_type": "api-key",
                    "credentials": {"account": "refresh"},
                },
            },
        }
    }
    assert await _call(
        webhook,
        "unsubscribe_trigger",
        "delete",
        credential_type="api-key",
        subscription=refreshed["subscription"],
        credentials={"remove": False},
    ) == {"subscription": {"success": False, "message": None}}


def test_constructor_discovery_and_ambiguous_reexport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(tmp_path)
    shutil.copyfile(PROBE, tmp_path / "webhook_implementations.py")
    (tmp_path / "provider_only.py").write_text(
        "from webhook_implementations import Webhook\n"
    )
    entry = {
        "identity": {"name": "manual"},
        "extra": {"python": {"source": "provider_only.py"}},
    }
    triggers = Triggers()
    triggers.load(entry)
    assert triggers.providers["manual"].constructor is None

    declared = {"extra": {"python": {"source": "webhook_implementations.py"}}}
    triggers.load({
        **entry,
        "identity": {"name": "external"},
        "subscription_constructor": declared,
    })
    constructor = triggers.providers["external"].constructor
    assert constructor is not None
    assert constructor.__name__ == "WebhookSubscriptions"
    embedded = {
        **entry,
        "identity": {"name": "embedded"},
        "extra": declared["extra"],
        "subscription_constructor": {"extra": {"python": {"source": "unused.py"}}},
    }
    triggers.load(embedded)
    assert (
        triggers.providers["embedded"].constructor
        is triggers.providers["external"].constructor
    )

    with pytest.raises(ValueError, match="declared but no implementation"):
        triggers.load({
            **entry,
            "identity": {"name": "empty"},
            "subscription_constructor": {},
        })
    (tmp_path / "ambiguous.py").write_text(
        "from webhook_implementations import Webhook, WebhookSubscriptions\n"
        "class Another(WebhookSubscriptions): pass\n"
    )
    with pytest.raises(ValueError, match="Multiple TriggerSubscriptionConstructor"):
        triggers.load({
            **entry,
            "identity": {"name": "ambiguous"},
            "extra": {"python": {"source": "ambiguous.py"}},
        })
    assert set(triggers.providers) == {"manual", "external", "embedded"}

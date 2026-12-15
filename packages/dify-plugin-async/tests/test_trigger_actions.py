import asyncio
import os
import shutil
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
import yaml
from werkzeug import Request, Response

from dify_plugin_async import trigger as trigger_module
from dify_plugin_async.trigger import EventDispatch, Subscription, Trigger, Triggers

from .acceptance.forward_stdio import invoke, plugin_process
from .sessions import action_session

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
    b"Content-Length: 6\r\n" + "X-Title: café中文\r\n\r\n".encode() + BODY
).hex()

RELEASE_IMPORTS = """from __future__ import annotations
from datetime import date
from werkzeug import Request, Response
from dify_plugin.entities.trigger import (
    EventDispatch, Subscription, UnsubscribeResult, Variables,
)
from dify_plugin.errors.trigger import (
    EventIgnoreError, SubscriptionError, TriggerProviderCredentialValidationError,
    TriggerValidationError,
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
            "title": "café中文",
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
            "title": "café中文",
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
    await _call(
        webhook,
        "subscribe_trigger",
        "busy",
        credential_type="oauth2",
        endpoint=SUBSCRIPTION["endpoint"],
        parameters={"busy": True},
        error=("SubscriptionError", "retry later"),
    )
    created = await _call(
        webhook,
        "subscribe_trigger",
        "create",
        credential_type="oauth2",
        endpoint=SUBSCRIPTION["endpoint"],
        parameters={"filter": "中文"},
        subscription={"unexpected": "ignored"},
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
        endpoint="https://ignored.invalid",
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


@pytest.mark.anyio
async def test_constructor_discovery_and_ambiguous_reexport(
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
    with pytest.raises(ValueError, match="already registered"):
        triggers.load(entry)
    request = {
        "action": "validate_trigger_credentials",
        "provider": "manual",
        "user_id": "u",
        "credentials": {},
    }
    with pytest.raises(ValueError, match="does not define a subscription constructor"):
        await anext(triggers.dispatch(action_session("manual"), request))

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

    for constructor_config in ({}, {"extra": entry["extra"]}):
        with pytest.raises(ValueError, match="declared but no implementation"):
            triggers.load({
                **entry,
                "identity": {"name": "empty"},
                "subscription_constructor": constructor_config,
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
    (tmp_path / "event.yaml").write_text(
        yaml.safe_dump({"identity": {"name": "ping"}, **declared})
    )
    with pytest.raises(ValueError, match="Event `ping` is already registered"):
        triggers.load({
            **entry,
            "identity": {"name": "duplicate"},
            "events": ["event.yaml", "event.yaml"],
        })
    assert set(triggers.providers) == {"manual", "external", "embedded"}


@pytest.mark.anyio
async def test_dispatch_trigger_event_closes_response_on_errors() -> None:
    raw = b"POST /hook HTTP/1.1\r\nHost: local\r\nContent-Length: 0\r\n\r\n".hex()
    base_data = {
        "action": "dispatch_trigger_event",
        "provider": "p",
        "user_id": "u",
        "subscription": SUBSCRIPTION,
        "credentials": None,
        "credential_type": None,
        "raw_http_request": raw,
    }

    closed_unserializable: list[str] = []

    class UnserializableTrigger(Trigger):
        async def _dispatch_event(
            self, subscription: Subscription, request: Request
        ) -> EventDispatch:
            del subscription, request
            response = Response(b"ok")
            response.call_on_close(lambda: closed_unserializable.append("closed"))
            return EventDispatch(
                events=["e"], response=response, payload={"bad": object()}
            )

    triggers = Triggers()
    triggers.providers["p"] = trigger_module._Provider(
        UnserializableTrigger, None, {}, False
    )
    session = action_session("trig", 4096)
    with pytest.raises(ValueError, match="Unable to serialize"):
        async for _ in triggers.dispatch(session, base_data):
            pass
    assert closed_unserializable == ["closed"]

    # Oversize payload fails without iterating body and still closes response.
    body_events: list[str] = []

    class GuardedBody:
        def __iter__(self) -> Iterator[bytes]:
            body_events.append("iterated")
            yield b"ok"

    class OversizePayloadTrigger(Trigger):
        async def _dispatch_event(
            self, subscription: Subscription, request: Request
        ) -> EventDispatch:
            del subscription, request
            response = Response(GuardedBody())
            response.call_on_close(lambda: body_events.append("closed"))
            return EventDispatch(
                events=["e"], response=response, payload={"big": "x" * 1000}
            )

    triggers.providers["p"] = trigger_module._Provider(
        OversizePayloadTrigger, None, {}, False
    )
    session = action_session("trig", 512)
    with pytest.raises(ValueError, match="Output exceeds the configured frame limit"):
        async for _ in triggers.dispatch(session, base_data):
            pass
    assert body_events == ["closed"]

    # Payload + response combined exceeding limit fails cleanly and closes response.
    combined_closed: list[str] = []

    class CombinedOversizeTrigger(Trigger):
        async def _dispatch_event(
            self, subscription: Subscription, request: Request
        ) -> EventDispatch:
            del subscription, request
            response = Response(b"x" * 200)
            response.call_on_close(lambda: combined_closed.append("closed"))
            return EventDispatch(
                events=["e"], response=response, payload={"note": "a" * 150}
            )

    triggers.providers["p"] = trigger_module._Provider(
        CombinedOversizeTrigger, None, {}, False
    )
    with pytest.raises(ValueError, match="Output exceeds the configured frame limit"):
        async for _ in triggers.dispatch(session, base_data):
            pass
    assert combined_closed == ["closed"]

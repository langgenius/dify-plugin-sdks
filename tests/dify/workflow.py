"""Compare published storage workflows through the Dify console and service API."""

import base64
import json
import os
import re
import sys
from uuid import UUID, uuid4

import httpx2
import yaml


def workflow(provider: str, operation: str) -> dict:
    fields = ["key", "value"] if operation == "write" else ["key"]
    result = "json" if operation == "write" else "text"
    start = {
        "type": "start",
        "variables": [
            {
                "variable": name,
                "label": name,
                "type": "paragraph",
                "required": True,
                "max_length": 512,
            }
            for name in fields
        ],
    }
    tool = {
        "type": "tool",
        "tool_node_version": "2",
        "provider_type": "builtin",
        "provider_id": provider,
        "provider_name": provider,
        "tool_name": "lookup",
        "tool_label": "Lookup",
        "tool_configurations": {},
        "tool_parameters": {
            name: {"type": "variable", "value": ["start", name]} for name in fields
        },
    }
    end = {
        "type": "end",
        "outputs": [
            {
                "variable": "result",
                "value_selector": ["lookup", result],
                "value_type": "array[object]" if operation == "write" else "string",
            }
        ],
    }
    nodes = [
        {
            "id": name,
            "type": "custom",
            "position": {"x": 300 * index, "y": 0},
            "data": {"title": name, **data},
        }
        for index, (name, data) in enumerate((
            ("start", start),
            ("lookup", tool),
            ("end", end),
        ))
    ]
    edges = [
        {
            "id": f"{left}-{right}",
            "source": left,
            "sourceHandle": "source",
            "target": right,
            "targetHandle": "target",
            "type": "custom",
        }
        for left, right in (("start", "lookup"), ("lookup", "end"))
    ]
    return {
        "kind": "app",
        "version": "0.7.0",
        "dependencies": [],
        "app": {
            "name": f"SDK {provider} {operation}",
            "mode": "workflow",
            "icon": "🧪",
            "icon_background": "#FFFFFF",
        },
        "workflow": {
            "graph": {"nodes": nodes, "edges": edges},
            "features": {},
            "environment_variables": [],
            "conversation_variables": [],
        },
    }


def login(console: httpx2.Client) -> None:
    response = console.post(
        "/console/api/login",
        json={
            "email": os.environ["SETUP_EMAIL"],
            "password": base64.b64encode(
                os.environ["SETUP_PASSWORD"].encode()
            ).decode(),
        },
    )
    response.raise_for_status()
    assert response.json()["result"] == "success"
    console.headers["X-CSRF-Token"] = next(
        cookie.value
        for cookie in console.cookies.jar
        if cookie.name.removeprefix("__Host-") == "csrf_token"
    )


def publish(console: httpx2.Client, provider: str, operation: str) -> str:
    imported = console.post(
        "/console/api/apps/imports",
        json={
            "mode": "yaml-content",
            "yaml_content": yaml.safe_dump(
                workflow(provider, operation), allow_unicode=True
            ),
        },
    )
    imported.raise_for_status()
    app = imported.json()
    assert app["status"] == "completed", app
    path = f"/console/api/apps/{app['app_id']}"
    published = console.post(path + "/workflows/publish", json={})
    published.raise_for_status()
    assert published.json()["result"] == "success"
    key = console.post(path + "/api-keys", json={})
    key.raise_for_status()
    return key.json()["token"]


def run(api: httpx2.Client, token: str, mode: str, inputs: dict) -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    with api.stream(
        "POST",
        "/v1/workflows/run",
        headers=headers,
        json={"inputs": inputs, "user": "sdk-contract-user", "response_mode": mode},
    ) as response:
        response.raise_for_status()
        if mode == "blocking":
            assert "application/json" in response.headers["content-type"]
            events = [json.loads(response.read())]
        else:
            assert "text/event-stream" in response.headers["content-type"]
            frames = [
                json.loads(line.removeprefix("data:"))
                for line in response.iter_lines()
                if line.startswith("data:")
            ]
            events = [frame for frame in frames if frame["event"] != "ping"]
            assert events[0]["event"] == "workflow_started", events
            assert events[-1]["event"] == "workflow_finished", events[-1]
    frame = events[-1]
    run_id = UUID(frame["workflow_run_id"])
    assert UUID(frame["data"]["id"]) == run_id
    assert all(event["workflow_run_id"] == str(run_id) for event in events)
    assert all(event["task_id"] == frame["task_id"] for event in events)
    detail = api.get(f"/v1/workflows/run/{run_id}", headers=headers)
    detail.raise_for_status()
    saved = detail.json()
    data = frame["data"]
    assert saved["id"] == str(run_id)
    assert isinstance(saved["inputs"], str)
    saved_inputs = json.loads(saved["inputs"])
    assert all(saved_inputs[key] == value for key, value in inputs.items())
    assert saved_inputs["sys.workflow_run_id"] == str(run_id)
    assert saved["status"] == data["status"]
    assert saved["outputs"] == (data["outputs"] or {})
    assert saved["error"] == data["error"]
    return {"frames": events, "persisted": saved}


def check_result(action: str, data: dict, value: str) -> None:
    if action == "missing":
        assert data["status"] == "failed", data
        assert "error type: Exception, error details: load data failed" in data["error"]
        assert not data["outputs"]
        return
    assert data["status"] == "succeeded", data
    assert data["error"] is None
    if action == "read":
        assert data["outputs"] == {"result": value}
        return
    (receipt,) = data["outputs"]["result"]
    assert set(receipt) == {"user_id"}
    UUID(receipt["user_id"])


def exercise(console: httpx2.Client, api: httpx2.Client, sdk: str, keys: dict) -> list:
    value = '插件 SDK\n{"text":"é"}'
    provider = f"sdk_tests/{sdk}/store"
    read = publish(console, provider, "read")
    write = publish(console, provider, "write")
    rows = []
    for mode, key in keys.items():
        for action, token, inputs in (
            ("missing", read, {"key": key}),
            ("write", write, {"key": key, "value": value}),
            ("read", read, {"key": key}),
        ):
            record = run(api, token, mode, inputs)
            check_result(action, record["frames"][-1]["data"], value)
            rows.append({"mode": mode, "action": action, **record})
    return rows


def comparable(rows: list, sdk: str) -> list:
    ids = {}

    def alias(value: str) -> str:
        return ids.setdefault(UUID(value), f"id-{len(ids)}")

    def visit(value: object, key: str = "") -> object:
        if isinstance(value, dict):
            return {k: visit(value[k], k) for k in sorted(value)}
        if isinstance(value, list):
            return [visit(item) for item in value]
        if key in {"created_at", "finished_at", "sys.timestamp", "elapsed_time"}:
            assert type(value) in {float, int}
            assert value >= 0
            return type(value).__name__
        if isinstance(value, str):
            if key == "inputs":
                value = visit(json.loads(value))
            elif key in {
                "id",
                "task_id",
                "user_id",
                "workflow_id",
                "workflow_run_id",
                "sys.app_id",
                "sys.workflow_id",
                "sys.workflow_run_id",
            }:
                value = alias(value)
            elif key == "text" and value.startswith("- {'user_id': "):
                value = re.sub(r"[0-9a-f-]{36}", lambda m: alias(m.group()), value)
            elif key in {"error", "provider_id"}:
                value = value.replace(f"sdk_tests/{sdk}/store", "<provider>")
        return value

    return [visit(row) for row in rows]


def compare(base_url: str) -> dict:
    keys = {mode: "sdk-" + uuid4().hex for mode in ("blocking", "streaming")}
    with (
        httpx2.Client(base_url=base_url, timeout=60, trust_env=False) as console,
        httpx2.Client(base_url=base_url, timeout=90, trust_env=False) as api,
    ):
        login(console)
        observed = {
            sdk: exercise(console, api, sdk, keys)
            for sdk in ("sync_tool", "async_tool")
        }
    expected, actual = (comparable(rows, sdk) for sdk, rows in observed.items())
    for left, right in zip(expected, actual, strict=True):
        assert left == right, (left, right)
    return observed


if __name__ == "__main__":
    sys.stdout.write(
        json.dumps(compare(os.environ["API_URL"]), ensure_ascii=False) + "\n"
    )

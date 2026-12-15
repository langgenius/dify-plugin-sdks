"""Check the Dify Tool inner API and reverse storage in two workspaces."""

import argparse
import json
import os
import struct
import sys
from uuid import UUID, uuid4

import httpx2

_HEADER = struct.Struct("<BBHI6x")


def invoke(
    client: httpx2.Client,
    tenant: str,
    subject: str,
    parameters: dict,
    *,
    provider: str = "sdk_tests/async_tool/store",
    tool: str = "lookup",
) -> list[dict]:
    response = client.post(
        "/inner/api/invoke/tool",
        json={
            "tenant_id": tenant,
            "user_id": subject,
            "tool_type": "builtin",
            "provider": provider,
            "tool": tool,
            "tool_parameters": parameters,
        },
    )
    response.raise_for_status()
    body = response.content
    frames = []
    offset = 0
    while offset < len(body):
        magic, reserved, header_size, payload_size = _HEADER.unpack_from(body, offset)
        assert (magic, reserved, header_size) == (0xF, 0, 10)
        start = offset + _HEADER.size
        offset = start + payload_size
        assert offset <= len(body)
        frames.append(json.loads(body[start:offset]))
    return frames


def check(client: httpx2.Client, tenants: list[str]) -> dict:
    left, right = tenants
    assert left != right
    subject = f"sdk-tool-{uuid4().hex}"
    key = f"test-{uuid4().hex}"

    def write(tenant: str, user: str, value: str) -> str:
        (frame,) = invoke(client, tenant, user, {"key": key, "value": value})
        assert not frame["error"], frame
        assert frame["data"]["type"] == "json", frame
        return str(UUID(frame["data"]["message"]["json_object"]["user_id"]))

    def read(tenant: str, user: str, value: str) -> None:
        (frame,) = invoke(client, tenant, user, {"key": key})
        assert not frame["error"], frame
        assert frame["data"]["type"] == "text", frame
        assert frame["data"]["message"]["text"] == value

    left_user = write(left, subject, "left")
    (missing,) = invoke(client, right, subject, {"key": key})
    assert missing["data"] is None, missing
    assert "load data failed" in missing["error"], missing
    right_user = write(right, subject, "right")
    assert right_user != left_user
    assert write(left, subject, "left") == left_user
    read(left, left_user, "left")
    read(right, right_user, "right")
    second_user = write(left, f"{subject}-second", "same-workspace")
    assert second_user != left_user
    read(left, left_user, "same-workspace")
    read(right, right_user, "right")
    (invalid_model,) = invoke(
        client,
        left,
        left_user,
        {"model": True, "model_provider": "sdk_tests/missing/missing"},
    )
    assert invalid_model["data"] is None, invalid_model
    assert "does not exist" in invalid_model["error"], invalid_model
    read(left, left_user, "same-workspace")
    return {
        "subject": subject,
        "key": key,
        "left_user": left_user,
        "right_user": right_user,
        "second_user": second_user,
    }


def check_model(
    client: httpx2.Client, tenant: str, provider: str, name: str, expected: str
) -> dict:
    subject = f"sdk-model-{uuid4().hex}"
    parameters: dict[str, str | bool] = {
        "model": True,
        "model_provider": provider,
        "model_name": name,
    }
    (buffered,) = invoke(client, tenant, subject, parameters)
    assert not buffered["error"], buffered
    result = buffered["data"]["message"]["json_object"]
    assert result["model"] == name
    assert result["message"]["content"] == expected
    assert result["usage"]["total_tokens"] > 0
    chunks = invoke(client, tenant, subject, {**parameters, "stream": True})
    assert chunks
    assert all(not chunk["error"] for chunk in chunks), chunks
    assert "".join(chunk["data"]["message"]["text"] for chunk in chunks) == expected
    return {
        "provider": provider,
        "model": name,
        "usage": result["usage"],
        "stream_messages": len(chunks),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tenants", nargs=2, type=UUID)
    parser.add_argument(
        "--model",
        nargs=4,
        metavar=("TENANT", "PROVIDER", "MODEL", "EXPECTED_TEXT"),
        help="Check a Tool calling a configured model in buffered and streaming modes.",
    )
    args = parser.parse_args()
    with httpx2.Client(
        base_url=os.environ["API_URL"],
        headers={"X-Inner-Api-Key": os.environ["INNER_API_KEY_FOR_PLUGIN"]},
        timeout=60,
        trust_env=False,
    ) as http:
        result = check(http, [str(tenant) for tenant in args.tenants])
        if args.model:
            result["model"] = check_model(http, *args.model)
        sys.stdout.write(json.dumps(result) + "\n")

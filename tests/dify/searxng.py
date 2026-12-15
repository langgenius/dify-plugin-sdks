"""Compare three installed SearXNG archives using Dify's product client."""

import argparse
import json
import os
import sys
from collections.abc import Callable
from uuid import UUID, uuid4

import httpx2
from core.plugin.entities.plugin_daemon import CredentialType
from core.plugin.impl.exc import PluginInvokeError
from core.plugin.impl.tool import PluginToolManager
from tool import invoke as invoke_inner

_PROVIDER = "langgenius/searxng/searxng"


def check(tenant: str, vendor: str, *, traceback_expected: bool) -> dict:
    manager = PluginToolManager()
    subject = str(uuid4())

    def validate(path: str) -> bool:
        return manager.validate_provider_credentials(
            tenant, subject, _PROVIDER, {"searxng_base_url": vendor + path}
        )

    def search(path: str, parameters: dict) -> list[dict]:
        return [
            message.model_dump(mode="json")
            for message in manager.invoke(
                tenant,
                subject,
                _PROVIDER,
                "searxng_search",
                {"searxng_base_url": vendor + path},
                CredentialType.API_KEY,
                parameters,
            )
        ]

    def expect_error(operation: Callable[[], object], kind: str, method: str) -> None:
        try:
            operation()
        except PluginInvokeError as error:
            details = json.loads(error.description)
            assert details["error_type"] == kind, details
            assert details["message"] == "Error 403: Access denied by fixture", details
            trace = details["args"].get("traceback")
            if traceback_expected:
                assert isinstance(trace, str), details
                assert method in trace, details
            else:
                assert trace is None, details
        else:
            msg = f"Expected {kind} from SearXNG"
            raise AssertionError(msg)

    schema = manager.fetch_tool_provider(tenant, _PROVIDER).declaration.model_dump(
        mode="json"
    )
    assert schema["identity"]["name"] == _PROVIDER
    assert [p["name"] for p in schema["tools"][0]["parameters"]] == [
        "query",
        "search_type",
        "time_range",
    ]
    assert validate("/search")
    expect_error(
        lambda: validate("/deny"),
        "ToolProviderCredentialValidationError",
        "validate_credentials",
    )
    query = "red + 蓝"
    for path, options, expected in [
        ("/search", {}, {"categories": ["general"], "time_range": ["day"]}),
        (
            "/subpath/search",
            {"search_type": "videos", "time_range": "week"},
            {"categories": ["videos"], "time_range": ["week"]},
        ),
        ("/search", {"time_range": None}, {"categories": ["general"]}),
        ("/redirect", {}, {"categories": ["general"], "time_range": ["day"]}),
        (
            "/instance/search?instance=local",
            {},
            {"categories": ["general"], "time_range": ["day"], "instance": ["local"]},
        ),
    ]:
        frames = search(path, {"query": query, **options})
        assert [frame["type"] for frame in frames] == ["json", "json"]
        items = [frame["message"]["json_object"] for frame in frames]
        assert items == [
            {"title": title, "params": {"format": ["json"], "q": [query], **expected}}
            for title in ("One", "二")
        ]
    (empty,) = search("/search", {"query": "empty"})
    assert empty["type"] == "text"
    assert (
        empty["message"]["text"]
        == "No results found, get response: b'{\"results\": []}'"
    )
    expect_error(
        lambda: search("/search", {"query": "unavailable"}), "Exception", "_invoke"
    )
    return schema


def check_stored_credentials(client: httpx2.Client, tenant: str) -> None:
    subject = str(uuid4())

    def search(parameters: dict) -> list[dict]:
        return invoke_inner(
            client,
            tenant,
            subject,
            parameters,
            provider=_PROVIDER,
            tool="searxng_search",
        )

    frames = search({
        "query": "货运 + 航空",
        "search_type": "videos",
        "time_range": "week",
    })
    assert [f["data"]["type"] for f in frames] == ["json", "json"]
    items = [f["data"]["message"]["json_object"] for f in frames]
    assert [item["title"] for item in items] == ["One", "二"]
    assert all(
        item["params"]
        == {
            "q": ["货运 + 航空"],
            "format": ["json"],
            "categories": ["videos"],
            "time_range": ["week"],
            "instance": ["local"],
        }
        for item in items
    )
    (empty,) = search({"query": "empty"})
    assert empty["data"]["type"] == "text"
    (denied,) = search({"query": "unavailable"})
    assert denied["data"] is None
    assert "Access denied by fixture" in denied["error"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("vendor", help="Loopback URL seen by the plugin daemon")
    parser.add_argument(
        "--stored-credentials",
        action="store_true",
        help="Exercise Dify's inner HTTP API using the saved SearXNG instance URL",
    )
    parser.add_argument(
        "tenants",
        nargs=3,
        type=UUID,
        metavar="TENANT",
        help="Signed 0.9.0, released 0.11.1 and candidate workspaces in order",
    )
    args = parser.parse_args()
    signed, current, candidate = [
        check(str(t), args.vendor.rstrip("/"), traceback_expected=i > 0)
        for i, t in enumerate(args.tenants)
    ]
    assert signed == current == candidate
    if args.stored_credentials:
        with httpx2.Client(
            base_url=os.environ["API_URL"],
            headers={"X-Inner-Api-Key": os.environ["INNER_API_KEY_FOR_PLUGIN"]},
            trust_env=False,
            timeout=60,
        ) as client:
            for tenant in args.tenants:
                check_stored_credentials(client, str(tenant))
    sys.stdout.write("SearXNG passed the three installation checks.\n")

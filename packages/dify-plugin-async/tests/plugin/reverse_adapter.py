"""Two equivalent Tools for replaying daemon messages into installed SDK wheels."""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator, Generator
from contextlib import aclosing, closing
from datetime import date
from decimal import Decimal

from pydantic import BaseModel


def _invocations(tool: Tool, params: dict) -> Generator:
    session = tool.session
    if "model" in params:
        args = dict(params["model"])
        model = session.model.llm
        if RELEASE:
            args["prompt_messages"] = [
                ensure_prompt_message(m) for m in args["prompt_messages"]
            ]
            if args["tools"] is not None:
                args["tools"] = [PromptMessageTool(**t) for t in args["tools"]]
            if "structured_output_schema" in args:
                model = session.model.llm_structured_output
        if "selector" in params:
            args["tools"] = [
                ToolSelector.model_validate(params["selector"]).to_prompt_message()
            ]
        yield model.invoke, args
    elif "storage" in params:
        for operation in params["storage"]:
            args = {"key": "文件/状态"}
            if operation == "set":
                args["val"] = b"\x00\xff"
            yield getattr(session.storage, operation), args
    elif "files" in params:
        yield (
            session.tool.invoke_builtin_tool,
            {
                "provider": "acme/search",
                "tool_name": "lookup",
                "parameters": {
                    "source": {"files": params["files"], "tool": params["selection"]},
                    "date": date(2026, 12, 3),
                    "amount": Decimal("2.50"),
                    "score": float("nan"),
                },
            },
        )
    elif "tool_calls" in params:
        for operation in params["tool_calls"]:
            args = dict(operation)
            method = args.pop("method")
            if method == "invoke":
                args["provider_type"] = ToolProviderType.value_of(args["provider_type"])
            yield getattr(session.tool, method), args
    else:
        yield (
            session.file.upload,
            {"filename": "test.txt", "content": b"abc", "mimetype": "text/plain"},
        )


def _value(result: object) -> object:
    if isinstance(result, bytes):
        return result.hex()
    if isinstance(result, BaseModel):
        return result.model_dump(mode="json")
    return result


RELEASE = os.environ["DIFY_REVERSE_SDK"] == "0.11.1"

if RELEASE:
    from dify_plugin import Tool, ToolProvider
    from dify_plugin.entities.model.message import (
        PromptMessageTool,
        ensure_prompt_message,
    )
    from dify_plugin.entities.tool import ToolProviderType, ToolSelector

    class Provider(ToolProvider):
        def _validate_credentials(self, credentials: dict) -> None:
            pass

    class Lookup(Tool):
        def _invoke(self, tool_parameters: dict) -> Generator:
            for fn, args in _invocations(self, tool_parameters):
                try:
                    result = fn(**args)
                except Exception as exc:
                    if not tool_parameters.get("recover"):
                        raise
                    yield self.create_json_message({
                        "error": type(exc).__name__,
                        "message": str(exc),
                    })
                    continue
                if not isinstance(result, Generator):
                    yield self.create_json_message({"value": _value(result)})
                    continue
                with closing(result) as chunks:
                    for chunk in chunks:
                        yield self.create_json_message(_value(chunk))
                        if tool_parameters.get("first_only"):
                            break

else:
    from dify_plugin_async import Tool, ToolProvider, ToolProviderType
    from dify_plugin_async.tool_schema import ToolSelector

    class Provider(ToolProvider):
        async def validate_credentials(self, credentials: dict) -> None:
            pass

    class Lookup(Tool):
        async def _invoke(self, tool_parameters: dict) -> AsyncGenerator:
            for fn, args in _invocations(self, tool_parameters):
                try:
                    result = await fn(**args)
                except Exception as exc:
                    if not tool_parameters.get("recover"):
                        raise
                    yield self.create_json_message({
                        "error": type(exc).__name__,
                        "message": str(exc),
                    })
                    continue
                if not isinstance(result, AsyncGenerator):
                    yield self.create_json_message({"value": _value(result)})
                    continue
                async with aclosing(result) as chunks:
                    async for chunk in chunks:
                        yield self.create_json_message(_value(chunk))  # ruff: ignore[yield-in-context-manager-in-async-generator]
                        if tool_parameters.get("first_only"):
                            break

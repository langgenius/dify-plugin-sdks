"""Two equivalent Tools for replaying daemon messages into installed SDK wheels."""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import AbstractAsyncContextManager, closing
from datetime import date
from decimal import Decimal
from functools import partial

from pydantic import BaseModel


def _invocations(tool: Lookup, params: dict) -> Generator[Callable[[], object]]:
    if "model" in params:
        args = dict(params["model"])
        if "selector" in params:
            args["tools"] = [
                ToolSelector.model_validate(params["selector"]).to_prompt_message()
            ]
        yield partial(tool.call_model, args)
    elif "storage" in params:
        for operation in params["storage"]:
            args: dict = {"key": "文件/状态"}
            if operation == "set":
                args["val"] = b"\x00\xff"
            yield partial(getattr(tool.session.storage, operation), **args)
    elif "files" in params:
        yield partial(
            tool.call_tool,
            {
                "provider_type": "builtin",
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
    elif "selectors" in params:
        for selector in params["selectors"]:
            yield partial(
                tool.call_tool,
                {
                    "provider_type": "builtin",
                    "provider": selector.provider_id,
                    "tool_name": selector.tool_name,
                    "parameters": selector.tool_configuration,
                    "credential_id": selector.credential_id,
                },
            )
    elif "tool_calls" in params:
        for operation in params["tool_calls"]:
            yield partial(tool.call_tool, operation)
    else:
        yield partial(
            tool.session.file.upload,
            filename="test.txt",
            content=b"abc",
            mimetype="text/plain",
        )


def _value(result: object) -> object:
    if isinstance(result, bytes):
        return result.hex()
    if isinstance(result, BaseModel):
        return result.model_dump(mode="json")
    return result


if os.environ["DIFY_REVERSE_SDK"] == "0.11.1":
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
        def call_model(self, args: dict) -> object:
            model = self.session.model.llm
            if "structured_output_schema" in args:
                model = self.session.model.llm_structured_output
            args["prompt_messages"] = [
                ensure_prompt_message(m) for m in args["prompt_messages"]
            ]
            if args["tools"] is not None:
                args["tools"] = [
                    PromptMessageTool.model_validate(t) for t in args["tools"]
                ]
            return model.invoke(**args)

        def call_tool(self, args: dict) -> object:
            args = args.copy()
            kind = args.pop("provider_type")
            client = self.session.tool
            if kind in {"builtin", "workflow", "api"} and "credential_id" not in args:
                return getattr(client, f"invoke_{kind}_tool")(**args)
            return client.invoke(provider_type=ToolProviderType.value_of(kind), **args)

        def _invoke(self, tool_parameters: dict) -> Generator:
            for invoke in _invocations(self, tool_parameters):
                try:
                    result = invoke()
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
                        yield self.create_json_message(chunk.model_dump(mode="json"))
                        if tool_parameters.get("first_only"):
                            break

else:
    from dify_plugin_async import (
        LLMInvocation,
        Tool,
        ToolInvocation,
        ToolProvider,
        ToolSelector,
    )

    class Provider(ToolProvider):
        async def validate_credentials(self, credentials: dict) -> None:
            pass

    class Lookup(Tool):
        def call_model(self, args: dict) -> object:
            model = self.session.model.llm
            method = model.stream if args.pop("stream", True) else model.complete
            args["config"] = args.pop("model_config")
            return method(LLMInvocation.model_validate(args))

        def call_tool(self, args: dict) -> object:
            return self.session.tool.stream(ToolInvocation.model_validate(args))

        async def _invoke(self, tool_parameters: dict) -> AsyncGenerator:
            for invoke in _invocations(self, tool_parameters):
                try:
                    result = invoke()
                    if isinstance(result, Awaitable):
                        result = await result
                except Exception as exc:
                    if not tool_parameters.get("recover"):
                        raise
                    yield self.create_json_message({
                        "error": type(exc).__name__,
                        "message": str(exc),
                    })
                    continue
                if not isinstance(result, AbstractAsyncContextManager):
                    yield self.create_json_message({"value": _value(result)})
                    continue
                async with result as chunks:
                    async for chunk in chunks:
                        yield self.create_json_message(chunk.model_dump(mode="json"))  # ruff: ignore[yield-in-context-manager-in-async-generator]
                        if tool_parameters.get("first_only"):
                            break

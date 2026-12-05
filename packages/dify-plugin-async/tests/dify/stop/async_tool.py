import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path
from urllib.parse import quote

import httpx2

from dify_plugin_async import Plugin, Tool, ToolMessage, ToolProvider

VENDOR_URL = Path("vendor.txt").read_text(encoding="utf-8").strip()


class Provider(ToolProvider):
    async def validate_credentials(self, credentials: dict) -> None:
        pass


class Lookup(Tool):
    async def _invoke(self, tool_parameters: dict) -> AsyncGenerator[ToolMessage]:
        key = tool_parameters["key"]
        if key.startswith("slow-"):
            url = VENDOR_URL + "/" + quote(key, safe="")
            async with (
                httpx2.AsyncClient(trust_env=False, timeout=60) as client,
                client.stream("GET", url) as response,
            ):
                response.raise_for_status()
                async for line in response.aiter_lines():
                    # The SDK closes this iterator when its session ends.
                    yield self.create_text_message(line)  # ruff: ignore[yield-in-context-manager-in-async-generator]
        elif key.startswith(("load-", "long-")):
            for index in range(5):
                await asyncio.sleep(0.4 if key.startswith("long-") else 0.025)
                yield self.create_text_message(f"{key}:{index}")
        else:
            yield self.create_text_message(key)


if __name__ == "__main__":
    Plugin().run()

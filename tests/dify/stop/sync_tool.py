import time
from collections.abc import Generator
from pathlib import Path
from urllib.parse import quote

from dify_plugin import DifyPluginEnv, Plugin, Tool, ToolProvider
from dify_plugin.entities.tool import ToolInvokeMessage

# Load the released SDK's gevent patches before Requests imports urllib3.
# isort: split
import requests

VENDOR_URL = Path("vendor.txt").read_text(encoding="utf-8").strip()


class Provider(ToolProvider):
    def _validate_credentials(self, credentials: dict) -> None:
        pass


class Lookup(Tool):
    def _invoke(self, tool_parameters: dict) -> Generator[ToolInvokeMessage]:
        key = tool_parameters["key"]
        if key.startswith("slow-"):
            url = VENDOR_URL + "/" + quote(key, safe="")
            with requests.Session() as client:
                client.trust_env = False
                with client.get(url, stream=True, timeout=60) as response:
                    response.raise_for_status()
                    for line in response.iter_lines(chunk_size=1):
                        yield self.create_text_message(line.decode())
        elif key.startswith(("load-", "long-")):
            for index in range(5):
                time.sleep(0.4 if key.startswith("long-") else 0.025)
                yield self.create_text_message(f"{key}:{index}")
        else:
            yield self.create_text_message(key)


if __name__ == "__main__":
    Plugin(DifyPluginEnv()).run()

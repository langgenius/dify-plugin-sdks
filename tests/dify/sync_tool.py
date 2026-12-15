"""Reference plugin for Dify workflow tests, packaged with the released SDK."""

from collections.abc import Generator

from dify_plugin import DifyPluginEnv, Plugin, Tool, ToolProvider
from dify_plugin.entities.tool import ToolInvokeMessage


class Provider(ToolProvider):
    def _validate_credentials(self, credentials: dict) -> None:
        pass


class Lookup(Tool):
    def _invoke(self, tool_parameters: dict) -> Generator[ToolInvokeMessage]:
        if "echo" in tool_parameters:
            yield self.create_text_message(tool_parameters["echo"])
        elif "key" in tool_parameters:
            key = tool_parameters["key"]
            if "value" in tool_parameters:
                self.session.storage.set(key, tool_parameters["value"].encode())
                yield self.create_json_message({"user_id": self.runtime.user_id})
            else:
                yield self.create_text_message(self.session.storage.get(key).decode())
        else:
            msg = "Provide a storage key or a tool operation"
            raise ValueError(msg)


if __name__ == "__main__":
    Plugin(DifyPluginEnv()).run()

from collections.abc import Iterator

from dify_plugin_sdk import AgentInvokeMessage
from dify_plugin_sdk.sync import AgentStrategy


class EchoAgent(AgentStrategy):
    def _invoke(self, parameters: dict) -> Iterator[AgentInvokeMessage]:
        yield self.create_text_message(parameters["message"])

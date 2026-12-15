from collections.abc import Iterator
from pathlib import Path

import yaml

from dify_plugin_sdk import ToolMessage, ToolParameter
from dify_plugin_sdk.sync import Tool


class EchoTool(Tool):
    def _invoke(self, tool_parameters: dict) -> Iterator[ToolMessage]:
        message = tool_parameters["message"]
        yield self.create_text_message(message)
        yield self.create_json_message({"echo": message})

    def _get_runtime_parameters(self) -> list[ToolParameter]:
        spec = yaml.safe_load(Path(__file__).with_suffix(".yaml").read_text())
        message, wait = spec["parameters"]
        description = "Synchronize test invocations."
        wait["human_description"] = {"en_US": description}
        wait["llm_description"] = description
        return [ToolParameter.model_validate(item) for item in (message, wait)]

from collections.abc import AsyncGenerator

from dify_plugin_async import Tool, ToolMessage, ToolParameter


class EchoTool(Tool):
    async def _invoke(self, tool_parameters: dict) -> AsyncGenerator[ToolMessage]:
        message = tool_parameters["message"]
        yield self.create_text_message(message)
        yield self.create_json_message({"echo": message})

    async def _get_runtime_parameters(self) -> list[ToolParameter]:
        return [
            ToolParameter.model_validate({
                "name": name,
                "type": kind,
                "form": "llm",
                "label": {"en_US": label},
                "human_description": {"en_US": description},
                "llm_description": description,
                "required": required,
            })
            for name, kind, label, description, required in (
                ("message", "string", "Message", "Message to return.", True),
                (
                    "wait_for_peer",
                    "boolean",
                    "Wait for another invocation",
                    "Synchronize test invocations.",
                    False,
                ),
            )
        ]

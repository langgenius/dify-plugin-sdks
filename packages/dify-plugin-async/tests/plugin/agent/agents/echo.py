from collections.abc import AsyncGenerator
from contextlib import aclosing

from dify_plugin_async import Tool, ToolInvokeMessage
from dify_plugin_async.agent import (
    AgentInvokeMessage,
    AgentModelConfig,
    AgentStrategy,
    ToolEntity,
    ToolInvokeMeta,
)
from dify_plugin_async.model import Usage
from dify_plugin_async.model_schema import LLMModelConfig


class LocalFile(Tool):
    async def _invoke(
        self, tool_parameters: dict
    ) -> AsyncGenerator[ToolInvokeMessage, None]:
        yield self.create_blob_message(
            b"z" * tool_parameters["size"], {"filename": "report.pdf"}
        )


class EchoAgent(AgentStrategy):
    async def _invoke(
        self, parameters: dict
    ) -> AsyncGenerator[AgentInvokeMessage | ToolInvokeMessage, None]:
        match parameters.get("op"):
            case "runtime":
                tool = parameters["tools"][0]
                yield self.create_json_message({
                    "user": self.runtime.user_id,
                    "session": self.session.session_id,
                    "tool": tool.to_prompt_message().model_dump(mode="json"),
                    "file": parameters["file"].filename,
                    "files": [item.filename for item in parameters["files"]],
                    "mixed": parameters["mixed"],
                })
            case "blob":
                yield self.create_blob_message(
                    b"\xff" * parameters["size"], {"file_name": "data"}
                )
            case "local-file":
                async with aclosing(
                    LocalFile.from_credentials({}).invoke(parameters)
                ) as output:
                    async for message in output:
                        yield message
            case "tool-replies":
                async with aclosing(
                    await self.session.tool.invoke_builtin_tool("lookup", "echo", {})
                ) as output:
                    async for message in output:
                        if isinstance(message.message, message.TextMessage):
                            yield self.create_json_message([
                                message.type.value,
                                message.message.text,
                            ])
                        elif isinstance(message.message, message.JsonMessage):
                            yield self.create_json_message([
                                message.type.value,
                                message.message.json_object,
                            ])
            case "helpers":
                tool = ToolEntity.model_validate(parameters["tool"])
                prompt = self._init_prompt_tools([tool])[0]
                self.update_prompt_message_tool(tool, prompt)
                model = AgentModelConfig.model_validate(parameters["model"])
                await self.recalc_llm_max_tokens(
                    model.entity, model.history_prompt_messages, model.completion_params
                )
                usage = Usage.empty()
                usage.prompt_tokens = usage.total_tokens = 7
                totals = {"usage": None}
                self.increase_usage(totals, usage)
                self.increase_usage(totals, usage)
                parent = self.create_log_message(
                    "fetch", {}, status=AgentInvokeMessage.LogMessage.LogStatus.START
                )
                child = self.create_log_message("lookup", {}, parent=parent)
                field = tool.parameters[0]
                yield self.create_json_message({
                    "log": [
                        parent.message.status.value,
                        child.message.parent_id == parent.message.id,
                    ],
                    "field": [
                        field.form.value,
                        field.form is field.ToolParameterForm.LLM,
                        field.type is field.ToolParameterType.FILE,
                    ],
                    "prompt": prompt.model_dump(mode="json"),
                    "params": model.completion_params,
                    "history": [
                        [message.role.value, message.get_text_content()]
                        for message in model.history_prompt_messages
                    ],
                    "tokens": [usage.total_tokens, totals["usage"].total_tokens],
                    "meta": ToolInvokeMeta.error_instance("failed").to_dict(),
                })
            case "callback":
                model = AgentModelConfig.model_validate(parameters["model"])
                config = (
                    model
                    if parameters["use_agent_config"]
                    else LLMModelConfig(**model.model_dump(mode="json"))
                )
                answer = await self.session.model.llm.invoke(
                    config, model.history_prompt_messages, stream=False
                )
                yield self.create_text_message(answer.message.get_text_content())
            case "failure":
                yield self.create_text_message("partial")
                msg = "agent denied"
                raise PermissionError(msg)
            case "empty":
                return
            case _:
                yield self.create_text_message(parameters["message"])

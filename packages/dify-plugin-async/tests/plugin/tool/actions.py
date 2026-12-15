from collections.abc import AsyncGenerator, Callable

from dify_plugin_async import (
    LLMInvocation,
    LLMModelConfig,
    Tool,
    ToolMessage,
    ToolProvider,
    UserPromptMessage,
    get_current_session,
)

cancel_request: Callable[[str], bool] | None = None


class Provider(ToolProvider):
    async def validate_credentials(self, credentials: dict) -> None:
        pass


class Lookup(Tool):
    async def _invoke(self, tool_parameters: dict) -> AsyncGenerator[ToolMessage, None]:
        assert get_current_session() is self.session
        if target := tool_parameters.get("cancel"):
            assert cancel_request is not None
            yield self.create_json_message({"cancelled": cancel_request(target)})
        elif tool_parameters.get("model"):
            request = LLMInvocation(
                config=LLMModelConfig(
                    model=tool_parameters.get("model_name", "test"),
                    provider=tool_parameters.get("model_provider", "local"),
                    mode="chat",
                ),
                prompt_messages=[UserPromptMessage(content="Hello")],
            )
            if tool_parameters.get("stream"):
                async with self.session.model.llm.stream(request) as chunks:
                    async for chunk in chunks:
                        yield self.create_text_message(
                            chunk.delta.message.get_text_content()
                        )
            else:
                response = await self.session.model.llm.complete(request)
                yield self.create_json_message(response.model_dump(mode="json"))
        elif "file" in tool_parameters:
            data = await tool_parameters["file"].read()
            uploaded = await self.session.file.upload("notes.txt", data, "text/plain")
            yield self.create_json_message(uploaded.to_app_parameter())
        elif "echo" in tool_parameters:
            yield self.create_text_message(tool_parameters["echo"])
        elif "blob" in tool_parameters:
            yield self.create_blob_message(bytes(tool_parameters["blob"]))
        elif "key" in tool_parameters:
            key = tool_parameters["key"]
            if "value" in tool_parameters:
                await self.session.storage.set(key, tool_parameters["value"].encode())
                yield self.create_json_message({"user_id": self.session.user_id})
            else:
                value = await self.session.storage.get(key)
                yield self.create_text_message(value.decode())
        else:
            msg = "Provide a storage key or a tool operation"
            raise ValueError(msg)

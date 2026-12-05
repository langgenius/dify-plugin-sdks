from dify_plugin_async import ModelProvider, OpenAICompatibleLLM


class Chat(OpenAICompatibleLLM):
    """Use the HTTP implementation shipped in the SDK."""


class Provider(ModelProvider):
    async def validate_provider_credentials(self, credentials: dict) -> None:
        model = self.get_model_instance("llm")
        await model.validate_credentials(
            self.get_provider_schema().models[0].model, credentials
        )

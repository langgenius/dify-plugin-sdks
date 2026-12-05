from dify_plugin_async.model import ModelProvider


class ContractModelProvider(ModelProvider):
    async def validate_provider_credentials(self, credentials: dict) -> None:
        if credentials.get("api_key") != "valid":
            msg = "invalid credentials"
            raise ValueError(msg)

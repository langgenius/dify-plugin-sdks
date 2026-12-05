from dify_plugin_async import ToolProvider


class ContractProvider(ToolProvider):
    async def validate_credentials(self, credentials: dict) -> None:
        if credentials.get("api_key") != "valid":
            msg = "invalid credentials"
            raise ValueError(msg)

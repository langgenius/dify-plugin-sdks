from dify_plugin_sdk.sync import ModelProvider


class ContractModelProvider(ModelProvider):
    def validate_provider_credentials(self, credentials: dict) -> None:
        assert credentials["api_key"] == "valid"

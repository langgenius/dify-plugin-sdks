from dify_plugin_sdk.sync import ToolProvider


class ContractProvider(ToolProvider):
    def validate_credentials(self, credentials: dict) -> None:
        assert credentials["api_key"] == "valid"

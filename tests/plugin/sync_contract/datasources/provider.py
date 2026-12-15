from dify_plugin_sdk.sync import DatasourceProvider


class ContractDatasourceProvider(DatasourceProvider):
    def _validate_credentials(self, credentials: dict) -> None:
        assert credentials["api_key"] == "valid"

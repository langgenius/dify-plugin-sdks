from collections.abc import AsyncGenerator

from dify_plugin_async import (
    CredentialCheckResult,
    InputFile,
    InvokeMessage,
    Tool,
    ToolParameter,
    ToolProvider,
    ToolSelector,
)


class Provider(ToolProvider):
    async def _validate_credentials(
        self, credentials: dict
    ) -> CredentialCheckResult | None:
        if credentials.get("revoked"):
            return CredentialCheckResult(
                status="invalid", reason_code="credential_revoked", retryable=False
            )
        if credentials.get("busy"):
            return CredentialCheckResult(
                status="temporarily_unavailable", reason_code=None, retryable=True
            )
        return None


def _inspect(value: object) -> object:
    if isinstance(value, InputFile):
        return {"file": value.filename}
    if isinstance(value, ToolSelector):
        return value.to_prompt_message().model_dump(mode="json")
    if isinstance(value, list):
        return [_inspect(item) for item in value]
    return value


class Catalog(Tool):
    async def _invoke(
        self, tool_parameters: dict
    ) -> AsyncGenerator[InvokeMessage, None]:
        if tool_parameters.get("generic_blob"):
            yield InvokeMessage(type="blob", message=b"\x00\xff")
        elif tool_parameters.get("inspect_credentials"):
            kind = self.runtime.credential_type
            yield self.create_json_message([kind.name, kind.value])
        elif "echo" in tool_parameters:
            yield self.create_text_message(tool_parameters["echo"])
        else:
            yield self.create_json_message({
                name: _inspect(value) for name, value in tool_parameters.items()
            })

    async def _get_runtime_parameters(self) -> list[ToolParameter]:
        if self.runtime.credentials.get("offline"):
            msg = "catalog unavailable"
            raise LookupError(msg)
        return [
            ToolParameter.model_validate({
                "name": "location",
                "label": {
                    "en_US": self.runtime.credentials["catalog"],
                    "zh_Hans": "地区",
                },
                "human_description": {
                    "en_US": f"{self.runtime.user_id}/{self.runtime.session_id}"
                },
                "type": "select",
                "form": "llm",
                "multiple": True,
                "default": ["capital"],
                "options": [{"value": "capital", "label": {"en_US": "Capital"}}],
            })
        ]

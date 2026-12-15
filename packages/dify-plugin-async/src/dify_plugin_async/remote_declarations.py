"""Provider declarations and assets sent during TCP registration."""

from base64 import b64encode
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any

from pydantic import AliasChoices, BaseModel, BeforeValidator, Field

from .i18n import I18nObject
from .model_actions import Models
from .model_schema import _ResetOnChange
from .tool_actions import Tools
from .tool_schema import (
    ParameterOption,
    ToolParameter,
    _AutoGenerate,
    _Template,
    _ToolOption,
)


class _ConfigOption(BaseModel):
    value: str
    label: I18nObject


class _Config(BaseModel):
    name: str
    type: str
    scope: str | None = None
    required: bool = False
    default: Any = None
    options: list[_ConfigOption] | None = None
    multiple: bool | None = False
    label: I18nObject
    help: I18nObject | None = None
    url: str | None = None
    placeholder: I18nObject | None = None
    reset_on_change: _ResetOnChange = None


def _named_fields(value: object) -> object:
    if isinstance(value, dict):
        return [{**field, "name": name} for name, field in value.items()]
    return value


_Fields = Annotated[list[_Config], BeforeValidator(_named_fields)]


class _OAuth(BaseModel):
    client_schema: _Fields = Field(default_factory=list)
    credentials_schema: _Fields = Field(default_factory=list)


class _Identity(BaseModel):
    author: str
    name: str
    label: I18nObject


class _ProviderIdentity(_Identity):
    description: I18nObject
    icon: str
    tags: list[str] = Field(default_factory=list)


class _ProviderIdentityWithDarkIcon(_ProviderIdentity):
    icon_dark: str | None = None


class _Parameter(BaseModel):
    name: str
    label: I18nObject
    type: str
    auto_generate: _AutoGenerate | None = None
    template: _Template | None = None
    scope: str | None = None
    required: bool | None = False
    default: Any = None
    min: float | int | None = None
    max: float | int | None = None
    precision: int | None = None


class _EventParameter(_Parameter):
    multiple: bool | None = False
    options: list[ParameterOption] | None = None
    description: I18nObject | None = None


class _StrategyParameter(_Parameter):
    help: I18nObject | None = None
    options: list[_ToolOption] | None = None
    reset_on_change: _ResetOnChange = None


class _DatasourceParameter(_Parameter):
    placeholder: I18nObject | None = None
    options: list[ParameterOption] = Field(default_factory=list)
    description: I18nObject
    reset_on_change: _ResetOnChange = None


class _ToolDescription(BaseModel):
    human: I18nObject
    llm: str


class _Source(BaseModel):
    source: str


class _Extra(BaseModel):
    python: _Source


class _Member[Identity, Parameter, Description](BaseModel):
    identity: Identity
    parameters: Annotated[
        list[Parameter], BeforeValidator(lambda v: [] if v is None else v)
    ] = Field(default_factory=list)
    description: Description
    extra: _Extra
    output_schema: dict | None = None


class _Tool(_Member[_Identity, ToolParameter, _ToolDescription]):
    has_runtime_parameters: bool = False


class _Strategy(_Member[_Identity, _StrategyParameter, I18nObject]):
    has_runtime_parameters: bool = False
    features: list[str] = Field(default_factory=list)


class _DatasourceIdentity(_Identity):
    icon: str | None = None


class _Datasource(_Member[_DatasourceIdentity, _DatasourceParameter, I18nObject]):
    output_schema: dict | None = Field(default_factory=dict)


class _ToolProvider(BaseModel):
    identity: _ProviderIdentityWithDarkIcon
    credentials_schema: _Fields = Field(
        default_factory=list,
        validation_alias=AliasChoices("credentials_schema", "credentials_for_provider"),
    )
    oauth_schema: _OAuth | None = None
    tools: list[_Tool]
    extra: _Extra


class _StrategyProvider(BaseModel):
    identity: _ProviderIdentityWithDarkIcon
    strategies: list[_Strategy]


class _DatasourceProvider(BaseModel):
    identity: _ProviderIdentity
    credentials_schema: _Fields = Field(default_factory=list)
    oauth_schema: _OAuth | None = None
    provider_type: str
    datasources: list[_Datasource]
    extra: _Extra


class _Constructor(BaseModel):
    parameters: list[_EventParameter] = Field(default_factory=list)
    credentials_schema: _Fields = Field(default_factory=list)
    oauth_schema: _OAuth | None = None
    extra: _Extra | None = None


class _TriggerProvider(BaseModel):
    identity: _ProviderIdentityWithDarkIcon
    subscription_schema: _Fields = Field(default_factory=list)
    subscription_constructor: _Constructor | None = None
    events: list[_Member[_Identity, _EventParameter, I18nObject]]
    extra: _Extra


class _Endpoint(BaseModel):
    path: str
    method: str
    hidden: bool = False
    extra: _Extra


class _Endpoints(BaseModel):
    settings: _Fields = Field(default_factory=list)
    endpoints: list[_Endpoint]


_PROVIDERS: dict[str, type[BaseModel]] = {
    "tool": _ToolProvider,
    "agent_strategy": _StrategyProvider,
    "datasource": _DatasourceProvider,
    "trigger": _TriggerProvider,
    "endpoint": _Endpoints,
}


def provider_declaration(
    kind: str, entry: dict[str, Any], tools: Tools, models: Models
) -> dict[str, Any]:
    if kind == "model":
        return models.providers[entry["provider"]].provider_schema.model_dump(
            mode="json"
        )
    provider = _PROVIDERS[kind].model_validate(entry)
    if isinstance(provider, _ToolProvider):
        for tool in provider.tools:
            cls = tools._tool_type(provider.identity.name, tool.identity.name)  # ruff: ignore[private-member-access]
            tool.has_runtime_parameters = cls.has_runtime_parameters()
    return provider.model_dump(mode="json")


def asset_messages(directory: Path) -> Iterator[dict[str, Any]]:
    if directory.is_symlink():
        msg = "The plugin _assets directory cannot be a symlink"
        raise ValueError(msg)
    for path in directory.iterdir():
        source = path.resolve()
        if not source.is_relative_to(directory):
            msg = f"Plugin asset symlink escapes _assets: {path}"
            raise ValueError(msg)
        if source.is_file():
            with source.open("rb") as file:
                while chunk := file.read(8192):
                    yield {
                        "type": "asset_chunk",
                        "data": {
                            "filename": path.name,
                            "data": b64encode(chunk).decode(),
                            "end": not file.peek(1),
                        },
                    }

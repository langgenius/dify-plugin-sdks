from collections.abc import Mapping
from decimal import Decimal
from enum import Enum, StrEnum
from typing import Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    field_validator,
    model_validator,
)

from .i18n import I18nObject


class CredentialType(StrEnum):
    API_KEY = "api-key"
    OAUTH = "oauth2"
    UNAUTHORIZED = "unauthorized"


type AuthReasonCode = Literal[
    "credential_invalid",
    "credential_expired",
    "credential_revoked",
    "provider_timeout",
    "provider_network_error",
    "provider_rate_limited",
    "provider_unavailable",
]


class CredentialCheckResult(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    status: Literal["valid", "invalid", "temporarily_unavailable", "unsupported"]
    reason_code: AuthReasonCode | None
    retryable: StrictBool


class _Condition(BaseModel):
    variable: str
    value: str


class ParameterOption(BaseModel):
    value: str
    label: I18nObject
    icon: str | None = None

    @field_validator("value", mode="before")
    @classmethod
    def string_value(cls, value: object) -> str:
        return str(value)


class _ToolOption(ParameterOption):
    show_on: list[_Condition] = Field(default_factory=list)


class _AutoGenerate(BaseModel):
    type: Literal["prompt_instruction"]


class _Template(BaseModel):
    enabled: bool


type _ParameterValue = (
    str | bool | int | float | Decimal | list[object] | dict[str, object] | None
)


class ToolParameter(BaseModel):
    """A tool input returned by a runtime parameter lookup."""

    class ToolParameterType(StrEnum):
        STRING = "string"
        NUMBER = "number"
        BOOLEAN = "boolean"
        SELECT = "select"
        SECRET_INPUT = "secret-input"  # ruff: ignore[hardcoded-password-string]
        FILE = "file"
        FILES = "files"
        SYSTEM_FILES = "system-files"
        MODEL_SELECTOR = "model-selector"
        APP_SELECTOR = "app-selector"
        CHECKBOX = "checkbox"
        ANY = "any"
        OBJECT = "object"
        ARRAY = "array"
        DYNAMIC_SELECT = "dynamic-select"
        DATE = "date"
        DATE_RANGE = "date-range"

        @property
        def is_file(self) -> bool:
            return self in {self.FILE, self.FILES, self.SYSTEM_FILES}

        def to_prompt_schema(
            self,
            description: str,
            *,
            options: list[_ToolOption] | None = None,
            multiple: bool = False,
            input_schema: Mapping[str, object] | None = None,
        ) -> dict[str, object]:
            selection = self in {self.SELECT, self.DYNAMIC_SELECT}
            schema: dict[str, object]
            if multiple and selection:
                schema = {"type": "string"}
            elif input_schema is not None:
                schema = dict(input_schema)
            elif self == self.DATE_RANGE:
                schema = {
                    "type": "object",
                    "description": description,
                    "properties": {
                        "start": {"type": "string"},
                        "end": {"type": "string"},
                    },
                }
            else:
                kind = (
                    "string"
                    if selection
                    or self in {self.SECRET_INPUT, self.DATE, self.CHECKBOX}
                    else self.value
                )
                schema = {"type": kind, "description": description}
            if options and self is not self.DYNAMIC_SELECT:
                schema = {**schema, "enum": [option.value for option in options]}
            if multiple and selection:
                return {"type": "array", "items": schema, "description": description}
            return schema

    class ToolParameterForm(Enum):
        SCHEMA = "schema"
        FORM = "form"
        LLM = "llm"

    model_config = ConfigDict(hide_input_in_errors=True, extra="allow")
    name: str
    label: I18nObject
    human_description: I18nObject | None = None
    type: ToolParameterType
    auto_generate: _AutoGenerate | None = None
    template: _Template | None = None
    scope: str | None = None
    form: ToolParameterForm
    llm_description: str | None = None
    required: bool | None = False
    multiple: bool = False
    default: _ParameterValue = None
    min: float | int | None = None
    max: float | int | None = None
    precision: int | None = None
    options: list[_ToolOption] | None = None
    input_schema: dict[str, object] | None = None
    show_on: list[_Condition] = Field(default_factory=list)
    reset_on_change: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_selection(self) -> Self:
        if self.type in {"select", "dynamic-select"}:
            if (
                self.default is not None
                and isinstance(self.default, list) != self.multiple
            ):
                msg = "default must be a list exactly when multiple is true"
                raise ValueError(msg)
        elif self.multiple:
            msg = "multiple is only valid for select and dynamic-select parameters"
            raise ValueError(msg)
        return self


ToolParameterType = ToolParameter.ToolParameterType
ToolParameterForm = ToolParameter.ToolParameterForm


class ToolChoice(BaseModel):
    """Explicit function selection in a daemon model request."""

    model_config = ConfigDict(hide_input_in_errors=True)
    mode: Literal["auto", "none", "required", "tool"]
    name: str | None = Field(default=None, exclude_if=lambda name: not name)

    @model_validator(mode="after")
    def require_tool_name(self) -> Self:
        if self.mode == "tool" and not (self.name and self.name.strip()):
            msg = "A named tool choice requires a nonempty name"
            raise ValueError(msg)
        return self


class PromptMessageTool(BaseModel):
    name: str
    description: str
    parameters: dict[str, Any]


class _SelectedParameter(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str
    type: ToolParameterType
    required: bool
    description: str
    default: _ParameterValue = None
    multiple: bool = Field(default=False, exclude_if=lambda value: not value)
    options: list[_ToolOption] | None = None


class ToolSelector(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    provider_id: str
    credential_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    tool_name: str
    tool_description: str
    tool_configuration: dict[str, Any]
    tool_parameters: dict[str, _SelectedParameter]

    def to_prompt_message(self) -> PromptMessageTool:
        properties = {}
        required = []
        for name, parameter in self.tool_parameters.items():
            if parameter.type.is_file:
                continue
            properties[name] = parameter.type.to_prompt_schema(
                parameter.description,
                options=parameter.options,
                multiple=parameter.multiple,
            )
            if parameter.required:
                required.append(name)
        return PromptMessageTool(
            name=self.tool_name,
            description=self.tool_description,
            parameters={
                "type": "object",
                "properties": properties,
                "required": required,
            },
        )

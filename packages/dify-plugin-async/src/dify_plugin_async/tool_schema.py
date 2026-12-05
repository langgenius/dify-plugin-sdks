from enum import Enum, StrEnum
from typing import Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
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
        MODEL_SELECTOR = "model-selector"
        APP_SELECTOR = "app-selector"
        CHECKBOX = "checkbox"
        ANY = "any"
        OBJECT = "object"
        ARRAY = "array"
        DYNAMIC_SELECT = "dynamic-select"
        DATE = "date"
        DATE_RANGE = "date-range"

        def to_prompt_schema(self, description: str) -> dict:
            if self == self.DATE_RANGE:
                return {
                    "type": "object",
                    "description": description,
                    "properties": {
                        "start": {"type": "string"},
                        "end": {"type": "string"},
                    },
                }
            kind = (
                "string"
                if self in {self.SELECT, self.SECRET_INPUT, self.DATE}
                else self.value
            )
            return {"type": kind, "description": description}

    class ToolParameterForm(Enum):
        SCHEMA = "schema"
        FORM = "form"
        LLM = "llm"

    model_config = ConfigDict(hide_input_in_errors=True)
    name: str
    label: I18nObject
    human_description: I18nObject
    type: ToolParameterType
    auto_generate: _AutoGenerate | None = None
    template: _Template | None = None
    scope: str | None = None
    form: ToolParameterForm
    llm_description: str | None = None
    required: bool | None = False
    multiple: bool = False
    default: JsonValue = None
    min: float | int | None = None
    max: float | int | None = None
    precision: int | None = None
    options: list[_ToolOption] | None = None
    input_schema: dict | None = None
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


class PromptMessageTool(BaseModel):
    name: str
    description: str
    parameters: dict


class _SelectedParameter(BaseModel):
    name: str
    type: ToolParameterType
    required: bool
    description: str
    default: int | float | str | None = None
    options: list[_ToolOption] | None = None


class ToolSelector(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    provider_id: str
    tool_name: str
    tool_description: str
    tool_configuration: dict
    tool_parameters: dict[str, _SelectedParameter]

    def to_prompt_message(self) -> PromptMessageTool:
        properties = {}
        required = []
        for name, parameter in self.tool_parameters.items():
            schema = parameter.type.to_prompt_schema(parameter.description)
            if parameter.options:
                schema["enum"] = [option.value for option in parameter.options]
            properties[name] = schema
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

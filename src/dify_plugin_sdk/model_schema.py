import json
import operator
from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum, StrEnum
from importlib.resources import files
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .i18n import I18nObject

# Model YAML can name a published template and override its individual fields.
_TEMPLATES = json.loads(
    files(__package__).joinpath("model_templates.json").read_text(encoding="utf-8")
)


class ModelType(Enum):
    LLM = "llm"
    TEXT_EMBEDDING = "text-embedding"
    RERANK = "rerank"
    SPEECH2TEXT = "speech2text"
    MODERATION = "moderation"
    TTS = "tts"
    TEXT2IMG = "text2img"


class LLMModelConfig(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    provider: str
    model: str
    model_type: ModelType = ModelType.LLM
    mode: str
    completion_params: dict[str, Any] = Field(default_factory=dict)


class LLMMode(Enum):
    COMPLETION = "completion"
    CHAT = "chat"

    @classmethod
    def value_of(cls, value: str) -> Self:
        return cls(value)


class ParameterType(StrEnum):
    FLOAT = "float"
    INT = "int"
    STRING = "string"
    BOOLEAN = "boolean"
    TEXT = "text"


class ModelPropertyKey(StrEnum):
    MODE = "mode"
    CONTEXT_SIZE = "context_size"
    MAX_CHUNKS = "max_chunks"
    FILE_UPLOAD_LIMIT = "file_upload_limit"
    SUPPORTED_FILE_EXTENSIONS = "supported_file_extensions"
    MAX_CHARACTERS_PER_CHUNK = "max_characters_per_chunk"
    DEFAULT_VOICE = "default_voice"
    VOICES = "voices"
    WORD_LIMIT = "word_limit"
    AUDIO_TYPE = "audio_type"
    MAX_WORKERS = "max_workers"


class ModelFeature(StrEnum):
    TOOL_CALL = "tool-call"
    MULTI_TOOL_CALL = "multi-tool-call"
    AGENT_THOUGHT = "agent-thought"
    VISION = "vision"
    STREAM_TOOL_CALL = "stream-tool-call"
    DOCUMENT = "document"
    VIDEO = "video"
    AUDIO = "audio"
    STRUCTURED_OUTPUT = "structured-output"
    POLLING = "polling"


class FetchFrom(StrEnum):
    PREDEFINED_MODEL = "predefined-model"
    CUSTOMIZABLE_MODEL = "customizable-model"


class PriceType(Enum):
    INPUT = "input"
    OUTPUT = "output"


class ModelPricing(BaseModel):
    input: Decimal = Field(allow_inf_nan=False)
    output: Decimal | None = Field(None, allow_inf_nan=False)
    unit: Decimal = Field(allow_inf_nan=False)
    currency: str


class PriceInfo(BaseModel):
    unit_price: Decimal
    unit: Decimal
    total_amount: Decimal
    currency: str

    @classmethod
    def from_pricing(
        cls,
        pricing: ModelPricing | Mapping[str, object] | None,
        price_type: PriceType,
        tokens: int,
    ) -> Self:
        if pricing is not None:
            rates = ModelPricing.model_validate(pricing)
            unit_price = {
                PriceType.INPUT: rates.input,
                PriceType.OUTPUT: rates.output,
            }.get(price_type)
            if unit_price is not None:
                total = (tokens * unit_price * rates.unit).quantize(
                    Decimal("0.0000001"), rounding=ROUND_HALF_UP
                )
                return cls(
                    unit_price=unit_price,
                    unit=rates.unit,
                    total_amount=total,
                    currency=rates.currency,
                )
        zero = Decimal("0.0")
        return cls(unit_price=zero, unit=zero, total_amount=zero, currency="USD")


def numeric_parameter(
    name: str, en: str, zh: str, **overrides: float
) -> dict[str, object]:
    # Setting use_template would replace explicit zeroes in customizable schemas.
    template = _TEMPLATES[name]
    return {
        "name": name,
        "type": template["type"],
        "label": template["label"].copy(),
        "help": {"en_US": en, "zh_Hans": zh},
        "min": template["min"],
        "max": template["max"],
        **overrides,
    }


class ParameterRule(BaseModel):
    name: str
    use_template: str | None = None
    label: I18nObject
    type: ParameterType
    help: I18nObject | None = None
    required: bool = False
    default: object = None
    min: float | None = None
    max: float | None = None
    precision: int | None = None
    options: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def apply_template(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        template_name = value.get("use_template")
        template = (
            _TEMPLATES.get(template_name, {}) if isinstance(template_name, str) else {}
        )
        rule = {**template, **value}
        if not rule.get("label") and isinstance(name := rule.get("name"), str):
            rule["label"] = {"en_US": name}
        return rule


class ModelSchema(BaseModel):
    model: str
    label: I18nObject
    model_type: ModelType
    features: list[ModelFeature] | None = None
    fetch_from: FetchFrom = FetchFrom.PREDEFINED_MODEL
    model_properties: dict[ModelPropertyKey, Any]
    deprecated: bool = False
    parameter_rules: list[ParameterRule] = Field(default_factory=list)
    pricing: ModelPricing | None = None

    @model_validator(mode="before")
    @classmethod
    def default_label(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        if not value.get("label") and isinstance(model := value.get("model"), str):
            return {**value, "label": {"en_US": model}}
        return value

    def customizable_schema(self) -> Self:
        result = self.model_copy(deep=True)
        for rule in result.parameter_rules:
            template = _TEMPLATES.get(rule.use_template, {})
            for field in ("min", "max", "default", "precision", "required"):
                if not getattr(rule, field) and field in template:
                    setattr(rule, field, template[field])
            if help_text := template.get("help"):
                if rule.help is None:
                    rule.help = I18nObject.model_validate(help_text)
                else:
                    if not rule.help.en_us:
                        rule.help.en_us = help_text["en_US"]
                    if not rule.help.zh_hans and "zh_Hans" in help_text:
                        rule.help.zh_hans = help_text["zh_Hans"]
        return result


class _ModelField(BaseModel):
    label: I18nObject
    placeholder: I18nObject | None = None


class _FormCondition(BaseModel):
    variable: str
    value: str


class _FormOption(BaseModel):
    label: I18nObject
    value: str
    show_on: list[_FormCondition] = Field(default_factory=list)


_ResetOnChange = Annotated[
    list[Annotated[str, Field(min_length=1, max_length=1023)]] | None,
    Field(max_length=16, exclude_if=operator.not_),
]


class _CredentialField(_ModelField):
    variable: str
    type: Literal["text-input", "secret-input", "select", "radio", "switch"]
    required: bool = True
    default: str | None = None
    options: list[_FormOption] | None = None
    help: I18nObject | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    url: str | None = Field(default=None, exclude_if=lambda value: value is None)
    max_length: int = 0
    show_on: list[_FormCondition] = Field(default_factory=list)
    reset_on_change: _ResetOnChange = None


class _ProviderCredentials(BaseModel):
    credential_form_schemas: list[_CredentialField]


class _ModelCredentials(_ProviderCredentials):
    model: _ModelField


class _ProviderHelp(BaseModel):
    title: I18nObject
    url: I18nObject


class _ModelPositions(BaseModel):
    llm: list[str] | None = Field(default_factory=list)
    text_embedding: list[str] | None = Field(default_factory=list)
    rerank: list[str] | None = Field(default_factory=list)
    tts: list[str] | None = Field(default_factory=list)
    speech2text: list[str] | None = Field(default_factory=list)
    moderation: list[str] | None = Field(default_factory=list)


class _PythonSources(BaseModel):
    provider_source: str
    model_sources: list[str] = Field(default_factory=list)


class _ProviderExtra(BaseModel):
    python: _PythonSources


class ModelProviderSchema(BaseModel):
    provider: str
    label: I18nObject
    description: I18nObject | None = None
    icon_small: I18nObject | None = None
    icon_large: I18nObject | None = None
    icon_small_dark: I18nObject | None = None
    icon_large_dark: I18nObject | None = None
    background: str | None = None
    help: _ProviderHelp | None = None
    supported_model_types: list[ModelType]
    configurate_methods: list[Literal["predefined-model", "customizable-model"]]
    models: list[ModelSchema] = Field(default_factory=list)
    provider_credential_schema: _ProviderCredentials | None = None
    model_credential_schema: _ModelCredentials | None = None
    position: _ModelPositions | None = None
    extra: _ProviderExtra

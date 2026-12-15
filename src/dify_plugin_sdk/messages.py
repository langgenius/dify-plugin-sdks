from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    model_validator,
)


class PromptMessageContentType(StrEnum):
    TEXT = "text"
    IMAGE = "image"
    AUDIO = "audio"
    VIDEO = "video"
    DOCUMENT = "document"


class PromptMessageContent(BaseModel):
    opaque_body: JsonValue = None


class TextPromptMessageContent(PromptMessageContent):
    type: Literal[PromptMessageContentType.TEXT] = PromptMessageContentType.TEXT
    data: str


class MultiModalPromptMessageContent(PromptMessageContent):
    format: str
    mime_type: str
    base64_data: str = ""
    url: str = ""
    filename: str = ""

    @property
    def data(self) -> str:
        return self.url or f"data:{self.mime_type};base64,{self.base64_data}"


class ImagePromptMessageContent(MultiModalPromptMessageContent):
    class DETAIL(StrEnum):
        LOW = "low"
        HIGH = "high"

    type: Literal[PromptMessageContentType.IMAGE] = PromptMessageContentType.IMAGE
    detail: DETAIL = DETAIL.LOW


class AudioPromptMessageContent(MultiModalPromptMessageContent):
    type: Literal[PromptMessageContentType.AUDIO] = PromptMessageContentType.AUDIO


class VideoPromptMessageContent(MultiModalPromptMessageContent):
    type: Literal[PromptMessageContentType.VIDEO] = PromptMessageContentType.VIDEO


class DocumentPromptMessageContent(MultiModalPromptMessageContent):
    type: Literal[PromptMessageContentType.DOCUMENT] = PromptMessageContentType.DOCUMENT


type ContentPart = Annotated[
    TextPromptMessageContent
    | ImagePromptMessageContent
    | AudioPromptMessageContent
    | VideoPromptMessageContent
    | DocumentPromptMessageContent,
    Field(discriminator="type"),
]


class PromptMessageRole(StrEnum):
    USER = "user"
    SYSTEM = "system"
    DEVELOPER = "developer"
    TOOL = "tool"
    ASSISTANT = "assistant"


class PromptMessage(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    role: PromptMessageRole = Field(frozen=True)
    content: str | list[ContentPart] | None = None
    name: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _require_role_fields(cls, value: object) -> object:
        if cls is PromptMessage and isinstance(value, Mapping):
            role = value.get("role")
            if role == PromptMessageRole.TOOL:
                msg = "Use ToolPromptMessage to provide tool_call_id"
                raise ValueError(msg)
            if role == PromptMessageRole.ASSISTANT and (
                "tool_calls" in value or "opaque_body" in value
            ):
                msg = "Use AssistantMessage to provide tool_calls or opaque_body"
                raise ValueError(msg)
        return value

    def is_empty(self) -> bool:
        return not self.content

    def get_text_content(self) -> str:
        if isinstance(self.content, str):
            return self.content
        return "".join(
            part.data
            for part in self.content or []
            if isinstance(part, TextPromptMessageContent)
        )


class UserPromptMessage(PromptMessage):
    role: Literal[PromptMessageRole.USER] = Field(PromptMessageRole.USER, frozen=True)


class SystemPromptMessage(PromptMessage):
    role: Literal[PromptMessageRole.SYSTEM] = Field(
        PromptMessageRole.SYSTEM, frozen=True
    )


class DeveloperPromptMessage(PromptMessage):
    role: Literal[PromptMessageRole.DEVELOPER] = Field(
        PromptMessageRole.DEVELOPER, frozen=True
    )


type _NullableString = Annotated[
    str, BeforeValidator(lambda value: "" if value is None else value)
]


class AssistantMessage(PromptMessage):
    class ToolCall(BaseModel):
        class ToolCallFunction(BaseModel):
            name: _NullableString
            arguments: _NullableString

        id: Annotated[
            str, BeforeValidator(lambda value: "" if value is None else str(value))
        ]
        type: _NullableString
        function: ToolCallFunction

    role: Literal[PromptMessageRole.ASSISTANT] = Field(
        PromptMessageRole.ASSISTANT, frozen=True
    )
    tool_calls: Annotated[
        list[ToolCall], BeforeValidator(lambda value: [] if value is None else value)
    ] = Field(default_factory=list)
    opaque_body: JsonValue = None

    def is_empty(self) -> bool:
        return super().is_empty() and not self.tool_calls and self.opaque_body is None


AssistantPromptMessage = AssistantMessage


class ToolPromptMessage(PromptMessage):
    role: Literal[PromptMessageRole.TOOL] = Field(PromptMessageRole.TOOL, frozen=True)
    tool_call_id: str

    def is_empty(self) -> bool:
        return super().is_empty() and not self.tool_call_id


type RolePromptMessage = Annotated[
    UserPromptMessage
    | SystemPromptMessage
    | DeveloperPromptMessage
    | AssistantMessage
    | ToolPromptMessage,
    Field(discriminator="role"),
]
_PROMPT_MESSAGE = TypeAdapter(
    RolePromptMessage, config=ConfigDict(hide_input_in_errors=True)
)


def parse_prompt_message(value: Mapping[str, object] | PromptMessage) -> PromptMessage:
    if type(value) is PromptMessage and value.role == PromptMessageRole.ASSISTANT:
        # Omitting tool_calls becomes null after the daemon's Go round trip.
        return AssistantMessage(content=value.content, name=value.name)
    if isinstance(value, PromptMessage):
        return value
    if not isinstance(value, Mapping):
        msg = "prompt message must be a PromptMessage or a Mapping"
        raise TypeError(msg)
    return _PROMPT_MESSAGE.validate_python(value)


type ParsedPromptMessage = Annotated[
    RolePromptMessage | PromptMessage, BeforeValidator(parse_prompt_message)
]

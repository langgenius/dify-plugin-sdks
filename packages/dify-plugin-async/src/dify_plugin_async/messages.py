from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, JsonValue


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
    role: PromptMessageRole
    content: str | list[ContentPart] | None = None
    name: str | None = None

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
    role: PromptMessageRole = PromptMessageRole.USER


class SystemPromptMessage(PromptMessage):
    role: PromptMessageRole = PromptMessageRole.SYSTEM


class DeveloperPromptMessage(PromptMessage):
    role: PromptMessageRole = PromptMessageRole.DEVELOPER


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

    role: PromptMessageRole = PromptMessageRole.ASSISTANT
    tool_calls: list[ToolCall] = Field(default_factory=list)
    opaque_body: JsonValue = None

    def is_empty(self) -> bool:
        return super().is_empty() and not self.tool_calls and self.opaque_body is None


AssistantPromptMessage = AssistantMessage


class ToolPromptMessage(PromptMessage):
    role: PromptMessageRole = PromptMessageRole.TOOL
    tool_call_id: str

    def is_empty(self) -> bool:
        return super().is_empty() and not self.tool_call_id


_PROMPT_ROLES = {
    "assistant": AssistantMessage,
    "user": UserPromptMessage,
    "system": SystemPromptMessage,
    "developer": DeveloperPromptMessage,
    "tool": ToolPromptMessage,
}


def parse_prompt_message(value: Mapping | PromptMessage) -> PromptMessage:
    if isinstance(value, PromptMessage):
        return value
    if not isinstance(value, Mapping):
        msg = "prompt message must be a PromptMessage or a Mapping"
        raise TypeError(msg)
    role = value.get("role")
    model = (
        _PROMPT_ROLES.get(role, PromptMessage)
        if isinstance(role, str)
        else PromptMessage
    )
    return model.model_validate(value)


def prompt_message(value: Mapping | PromptMessage) -> dict:
    return parse_prompt_message(value).model_dump(mode="json")

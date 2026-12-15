"""Reverse calls to Dify apps and standalone workflow nodes."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from .invoke_message import validated_replies
from .model_schema import LLMMode

if TYPE_CHECKING:
    from .session import Session


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class AppInvocation(_Input):
    """Supply a query for chat apps. Dify selects the app mode by ID."""

    app_id: str = Field(min_length=1)
    inputs: dict[str, Any]
    query: str | None = Field(default=None, min_length=1)
    conversation_id: str | None = None
    user: str | None = None

    @model_validator(mode="after")
    def check_conversation(self) -> Self:
        if self.conversation_id is not None and self.query is None:
            msg = "A conversation ID requires a chat query"
            raise ValueError(msg)
        return self

    def to_payload(self, mode: Literal["streaming", "blocking"]) -> dict[str, Any]:
        exclude = {"query", "conversation_id"} if self.query is None else None
        return self.model_dump(mode="json", exclude=exclude) | {"response_mode": mode}


class NodeModelConfig(_Input):
    provider: str = Field(min_length=1)
    name: str = Field(min_length=1)
    mode: LLMMode = LLMMode.CHAT
    completion_params: dict[str, JsonValue] = Field(default_factory=dict)


class ParameterConfig(_Input):
    name: str = Field(min_length=1)
    type: Literal[
        "string",
        "number",
        "bool",
        "select",
        "array[string]",
        "array[number]",
        "array[object]",
    ]
    options: list[str] = Field(default_factory=list)
    description: str = ""
    required: bool = False


class ClassConfig(_Input):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)


class _NodeInvocation(_Input):
    model: NodeModelConfig
    query: str = Field(min_length=1)
    instruction: str = ""


class ParameterExtractorInvocation(_NodeInvocation):
    parameters: list[ParameterConfig]


class QuestionClassifierInvocation(_NodeInvocation):
    classes: list[ClassConfig]


class NodeResponse(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    process_data: dict[str, Any]
    inputs: dict[str, Any]
    outputs: dict[str, Any]


def _require_response[T](result: T | None, message: str = "No response") -> T:
    if result is None:
        raise Exception(message)
    return result


@dataclass(slots=True)
class AppInvocations:
    _session: Session

    def stream(
        self, request: AppInvocation
    ) -> aclosing[AsyncGenerator[dict[str, Any], None]]:
        return aclosing(self._session.invoke("app", request.to_payload("streaming")))

    async def complete(self, request: AppInvocation) -> dict[str, Any]:
        response = await self._session.first("app", request.to_payload("blocking"))
        return _require_response(response, "No response from app")

    async def fetch_app(self, app_id: str) -> dict[str, Any]:
        response = await self._session.first("fetch_app", {"app_id": app_id})
        return _require_response(response)


@dataclass(slots=True)
class WorkflowNodeInvocations:
    _session: Session

    async def parameter_extractor(
        self, request: ParameterExtractorInvocation
    ) -> NodeResponse:
        return await self._invoke("node_parameter_extractor", request)

    async def question_classifier(
        self, request: QuestionClassifierInvocation
    ) -> NodeResponse:
        return await self._invoke("node_question_classifier", request)

    async def _invoke(self, kind: str, request: _NodeInvocation) -> NodeResponse:
        replies = validated_replies(
            self._session, kind, request.model_dump(mode="json"), NodeResponse
        )
        async with aclosing(replies):
            return _require_response(
                await anext(replies, None),
                f"No response from workflow {kind.replace('_', ' ')}",
            )

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .declarations import load_members
from .i18n import I18nObject
from .invoke_message import InvokeMessage
from .messages import ParsedPromptMessage, PromptMessage, parse_prompt_message
from .model_schema import LLMModelConfig, ModelSchema, ParameterRule
from .session import Session
from .tool import ToolLike, ToolProvider
from .tool_invocations import ToolProviderType
from .tool_schema import (
    CredentialType,
    PromptMessageTool,
    ToolParameter,
    ToolParameterType,
)
from .usage import count_text_tokens
from .workers import closing_stream, run_blocking

logger = logging.getLogger(__name__)


class AgentInvokeMessage(InvokeMessage):
    """A strategy message, with inline binary data."""


@dataclass(frozen=True, slots=True)
class AgentRuntime:
    user_id: str | None


class AgentProvider(ToolProvider):
    async def validate_credentials(self, credentials: dict[str, Any]) -> None:
        pass


class AgentToolIdentity(BaseModel):
    author: str
    name: str
    label: I18nObject
    provider: str


class _Description(BaseModel):
    human: I18nObject
    llm: str


class ToolEntity(BaseModel):
    identity: AgentToolIdentity
    parameters: list[ToolParameter] = Field(default_factory=list)
    description: _Description | None = None
    output_schema: dict[str, object] | None = None
    credential_id: str | None = None
    credential_type: CredentialType | None = None
    has_runtime_parameters: bool = False
    # Dify can describe plugins here even though the daemon cannot invoke that type.
    provider_type: ToolProviderType | Literal["plugin"] = ToolProviderType.BUILT_IN
    runtime_parameters: dict[str, Any] = Field(default_factory=dict)

    @field_validator("parameters", mode="before")
    @classmethod
    def default_parameters(cls, value: object) -> object:
        return value or []


class AgentModelConfig(LLMModelConfig):
    entity: ModelSchema | None = None
    history_prompt_messages: list[ParsedPromptMessage] = Field(default_factory=list)


class AgentScratchpadUnit(BaseModel):
    class Action(BaseModel):
        action_name: str
        action_input: dict[str, object] | str

        def to_dict(self) -> dict[str, object]:
            return {"action": self.action_name, "action_input": self.action_input}

    agent_response: str | None = ""
    thought: str | None = ""
    action_str: str | None = ""
    observation: str | None = ""
    action: Action | None = None

    def is_final(self) -> bool:
        return (
            self.action is not None
            and self.action.action_name.lower() == "final answer"
        )


class ToolInvokeMeta(BaseModel):
    time_cost: float
    error: str | None = None
    tool_config: dict[str, object] | None = None

    @classmethod
    def empty(cls) -> Self:
        return cls(time_cost=0, tool_config={})

    @classmethod
    def error_instance(cls, error: str) -> Self:
        return cls(time_cost=0, error=error, tool_config={})

    def to_dict(self) -> dict[str, object]:
        return self.model_dump()


class _AgentStrategyBase[S](ToolLike[AgentInvokeMessage]):
    response_type = AgentInvokeMessage

    def __init__(self, runtime: AgentRuntime, session: S) -> None:
        self.runtime = runtime
        self.session = session

    @staticmethod
    def _max_token_rules(model_entity: ModelSchema) -> list[ParameterRule]:
        return [
            rule
            for rule in model_entity.parameter_rules
            if rule.name == "max_tokens" or rule.use_template == "max_tokens"
        ]

    @staticmethod
    def _cap_max_tokens(
        parameters: dict[str, Any], rules: list[ParameterRule], remaining: int
    ) -> None:
        rule = rules[-1]
        requested = (
            parameters.get(rule.name) or parameters.get(rule.use_template or "") or 0
        )
        if requested > remaining:
            for rule in rules:
                parameters[rule.name] = max(remaining, 16)

    @staticmethod
    def _get_num_tokens_by_gpt2(
        prompt_messages: Sequence[PromptMessage | Mapping[str, object]],
    ) -> int:
        text = " ".join(
            content
            for message in prompt_messages
            if (content := parse_prompt_message(message).get_text_content())
        )
        return count_text_tokens(text)

    def _init_prompt_tools(
        self, tools: list[ToolEntity] | None
    ) -> list[PromptMessageTool]:
        result = []
        for tool in tools or []:
            try:
                result.append(self._convert_tool_to_prompt_message_tool(tool))
            except Exception:
                logger.warning(
                    "Dropping tool %r from prompt: conversion failed",
                    getattr(getattr(tool, "identity", None), "name", "<unknown>"),
                    exc_info=True,
                )
        return result

    def _convert_tool_to_prompt_message_tool(
        self, tool: ToolEntity
    ) -> PromptMessageTool:
        prompt = PromptMessageTool(
            name=tool.identity.name,
            description=tool.description.llm if tool.description else "",
            parameters={"type": "object", "properties": {}, "required": []},
        )
        return self.update_prompt_message_tool(tool, prompt)

    @staticmethod
    def update_prompt_message_tool(
        tool: ToolEntity, prompt_tool: PromptMessageTool
    ) -> PromptMessageTool:
        for param in tool.parameters:
            if (
                param.form is not ToolParameter.ToolParameterForm.LLM
                or param.type.is_file
            ):
                continue
            prompt_tool.parameters["properties"][param.name] = (
                param.type.to_prompt_schema(
                    param.llm_description or "",
                    options=param.options
                    if param.type is ToolParameterType.SELECT
                    else None,
                    multiple=param.multiple,
                    input_schema=param.input_schema,
                )
            )
            required = prompt_tool.parameters["required"]
            if param.required and param.name not in required:
                required.append(param.name)
        return prompt_tool


class AgentStrategy(_AgentStrategyBase[Session], ABC):
    @abstractmethod
    def _invoke(
        self, parameters: dict[str, Any]
    ) -> AsyncGenerator[InvokeMessage, None]: ...

    def invoke(self, parameters: dict[str, Any]) -> AsyncGenerator[InvokeMessage, None]:
        return self._invoke(self._convert_parameters(parameters, self.session.config))

    async def recalc_llm_max_tokens(
        self,
        model_entity: ModelSchema,
        prompt_messages: Sequence[PromptMessage | Mapping[str, object]],
        parameters: dict[str, Any],
    ) -> int | None:
        limit = model_entity.model_properties.get("context_size")
        if limit is None:
            return -1
        if rules := self._max_token_rules(model_entity):
            tokens = await run_blocking(
                lambda: self._get_num_tokens_by_gpt2(prompt_messages)
            )
            self._cap_max_tokens(parameters, rules, limit - tokens)
        return None


class AgentInvokeRequest(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    user_id: str
    agent_strategy_provider: str
    agent_strategy: str
    agent_strategy_params: dict[str, Any]


class Agents:
    def __init__(self) -> None:
        self.providers: dict[str, dict[str, type[AgentStrategy]]] = {}

    def load(self, entry: dict[str, Any]) -> str:
        provider = entry["identity"]["name"]
        self.providers[provider] = load_members(entry, "strategies", AgentStrategy)
        return provider

    async def dispatch(
        self, session: Session, data: dict[str, Any]
    ) -> AsyncGenerator[dict[str, Any], None]:
        if data.get("action") != "invoke_agent_strategy":
            return
        request = AgentInvokeRequest.model_validate(data)
        provider, name = request.agent_strategy_provider, request.agent_strategy
        strategy = self.providers.get(provider, {}).get(name)
        if strategy is None:
            msg = f"Agent `{name}` not found for provider `{provider}`"
            raise ValueError(msg)
        agent = strategy(AgentRuntime(request.user_id), session)
        offsets: dict[str, int] = {}
        async with closing_stream(
            agent.invoke(request.agent_strategy_params)
        ) as outputs:
            async for output in outputs:
                for frame in session.frames.agent_frames(output, offsets):
                    yield frame
                    del frame
                del output

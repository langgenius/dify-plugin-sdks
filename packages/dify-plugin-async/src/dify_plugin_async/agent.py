from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Self

import tiktoken
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .declarations import declaration, implementation
from .i18n import I18nObject
from .invoke_message import InvokeMessage
from .messages import PromptMessage, parse_prompt_message
from .model import Usage
from .model_schema import LLMModelConfig, ModelSchema
from .tool import ToolLike, ToolProvider
from .tool_invocations import ToolProviderType
from .tool_schema import (
    CredentialType,
    PromptMessageTool,
    ToolParameter,
    ToolParameterType,
)
from .workers import run_blocking

if TYPE_CHECKING:
    from .session import Session

logger = logging.getLogger(__name__)


class AgentInvokeMessage(InvokeMessage):
    """A strategy message, with inline binary data."""


@dataclass(frozen=True, slots=True)
class AgentRuntime:
    user_id: str | None


class AgentProvider(ToolProvider):
    async def validate_credentials(self, credentials: dict) -> None:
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
    output_schema: dict | None = None
    credential_id: str | None = None
    credential_type: CredentialType | None = None
    has_runtime_parameters: bool = False
    provider_type: ToolProviderType = ToolProviderType.BUILT_IN
    runtime_parameters: dict = Field(default_factory=dict)

    @field_validator("parameters", mode="before")
    @classmethod
    def default_parameters(cls, value: object) -> object:
        return value or []


class AgentModelConfig(LLMModelConfig):
    entity: ModelSchema | None = None
    history_prompt_messages: list[PromptMessage] = Field(default_factory=list)

    @field_validator("history_prompt_messages", mode="before")
    @classmethod
    def normalize_history(cls, value: object) -> list[PromptMessage]:
        if not isinstance(value, list):
            msg = "prompt_messages must be a list"
            raise TypeError(msg)
        return [parse_prompt_message(item) for item in value]


class AgentScratchpadUnit(BaseModel):
    class Action(BaseModel):
        action_name: str
        action_input: dict | str

        def to_dict(self) -> dict:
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
    tool_config: dict | None = None

    @classmethod
    def empty(cls) -> Self:
        return cls(time_cost=0, tool_config={})

    @classmethod
    def error_instance(cls, error: str) -> Self:
        return cls(time_cost=0, error=error, tool_config={})

    def to_dict(self) -> dict:
        return self.model_dump()


class AgentStrategy(ToolLike[AgentInvokeMessage], ABC):
    response_type = AgentInvokeMessage

    def __init__(self, runtime: AgentRuntime, session: Session) -> None:
        self.runtime = runtime
        self.session = session

    @abstractmethod
    def _invoke(self, parameters: dict) -> AsyncGenerator[InvokeMessage, None]: ...

    def invoke(self, parameters: dict) -> AsyncGenerator[InvokeMessage, None]:
        return self._invoke(
            self._convert_parameters(parameters, self.session.config.HTTPX_TIMEOUT)
        )

    @staticmethod
    def increase_usage(
        final_llm_usage_dict: dict[str, Usage | None], usage: Usage
    ) -> None:
        total = final_llm_usage_dict["usage"]
        if total is None:
            final_llm_usage_dict["usage"] = usage.model_copy()
            return
        total.prompt_tokens += usage.prompt_tokens
        total.completion_tokens += usage.completion_tokens
        total.total_tokens += usage.total_tokens
        total.prompt_price += usage.prompt_price
        total.completion_price += usage.completion_price
        total.total_price += usage.total_price

    async def recalc_llm_max_tokens(
        self,
        model_entity: ModelSchema,
        prompt_messages: Sequence[PromptMessage | Mapping],
        parameters: dict,
    ) -> int | None:
        limit = model_entity.model_properties.get("context_size")
        if limit is None:
            return -1
        rules = [
            rule
            for rule in model_entity.parameter_rules
            if rule.name == "max_tokens" or rule.use_template == "max_tokens"
        ]
        if rules:
            rule = rules[-1]
            requested = (
                parameters.get(rule.name)
                or parameters.get(rule.use_template or "")
                or 0
            )
            tokens = await run_blocking(
                lambda: self._get_num_tokens_by_gpt2(prompt_messages)
            )
            if tokens + requested > limit:
                for rule in rules:
                    parameters[rule.name] = max(limit - tokens, 16)
        return None

    @staticmethod
    def _get_num_tokens_by_gpt2(
        prompt_messages: Sequence[PromptMessage | Mapping],
    ) -> int:
        text = " ".join(
            content
            for message in prompt_messages
            if (content := parse_prompt_message(message).get_text_content())
        )
        return len(tiktoken.get_encoding("gpt2").encode_ordinary(text))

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
            if param.form is not ToolParameter.ToolParameterForm.LLM or param.type in {
                ToolParameterType.FILE,
                ToolParameterType.FILES,
            }:
                continue
            schema = (
                dict(param.input_schema)
                if param.input_schema is not None
                else param.type.to_prompt_schema(param.llm_description or "")
            )
            if param.type == ToolParameterType.SELECT and param.options:
                schema["enum"] = [option.value for option in param.options]
            prompt_tool.parameters["properties"][param.name] = schema
            required = prompt_tool.parameters["required"]
            if param.required and param.name not in required:
                required.append(param.name)
        return prompt_tool


class AgentInvokeRequest(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    user_id: str
    agent_strategy_provider: str
    agent_strategy: str
    agent_strategy_params: dict


class Agents:
    def __init__(self) -> None:
        self.providers: dict[str, dict[str, type[AgentStrategy]]] = {}

    def load(self, entry: dict) -> str:
        provider = entry["identity"]["name"]
        strategies = {}
        for path in entry.get("strategies", []):
            spec = declaration(path)
            name = spec["identity"]["name"]
            strategies[name] = implementation(
                [spec["extra"]["python"]["source"]], AgentStrategy
            )
        self.providers[provider] = strategies
        return provider

    async def dispatch(
        self, session: Session, data: dict
    ) -> AsyncGenerator[dict, None]:
        if data.get("action") != "invoke_agent_strategy":
            return
        request = AgentInvokeRequest.model_validate(data)
        provider, name = request.agent_strategy_provider, request.agent_strategy
        strategy = self.providers.get(provider, {}).get(name)
        if strategy is None:
            msg = f"Agent `{name}` not found for provider `{provider}`"
            raise ValueError(msg)
        agent = strategy(AgentRuntime(request.user_id), session)
        async with aclosing(agent.invoke(request.agent_strategy_params)) as outputs:
            async for output in outputs:
                for frame in output.frames():
                    yield frame

from abc import abstractmethod
from collections.abc import AsyncGenerator, Iterator, Mapping, Sequence
from functools import cached_property
from typing import Any

from ..agent import AgentProvider as AsyncAgentProvider
from ..agent import AgentStrategy as AsyncAgentStrategy
from ..agent import _AgentStrategyBase
from ..declarations import SyncPlugin
from ..invoke_message import InvokeMessage
from ..messages import PromptMessage
from ..model_schema import ModelSchema
from ._bridge import run_sync, stream_sync
from .oauth import OAuthAdapter
from .session import Session, sync_parameters, sync_session
from .tool import ToolProvider


class AgentProvider(ToolProvider):
    def validate_credentials(self, credentials: dict[str, Any]) -> None:
        pass

    @classmethod
    def _as_async(cls) -> type[AsyncAgentProvider]:
        class Adapter(OAuthAdapter[AgentProvider], AsyncAgentProvider):
            @cached_property
            def _sync(self) -> AgentProvider:
                return cls()

            async def validate_credentials(self, credentials: dict[str, Any]) -> None:
                await run_sync(lambda: self._sync.validate_credentials(credentials))

        return Adapter


class AgentStrategy(_AgentStrategyBase[Session], SyncPlugin):
    @abstractmethod
    def _invoke(self, parameters: dict[str, Any]) -> Iterator[InvokeMessage]: ...

    def invoke(self, parameters: dict[str, Any]) -> Iterator[InvokeMessage]:
        values = self._convert_parameters(parameters, self.session.config)
        return self._invoke(sync_parameters(values))

    def recalc_llm_max_tokens(
        self,
        model_entity: ModelSchema,
        prompt_messages: Sequence[PromptMessage | Mapping[str, object]],
        parameters: dict[str, Any],
    ) -> int | None:
        limit = model_entity.model_properties.get("context_size")
        if limit is None:
            return -1
        if rules := self._max_token_rules(model_entity):
            tokens = self._get_num_tokens_by_gpt2(prompt_messages)
            self._cap_max_tokens(parameters, rules, limit - tokens)
        return None

    @classmethod
    def _as_async(cls) -> type[AsyncAgentStrategy]:
        class Adapter(AsyncAgentStrategy):
            def _invoke(
                self, parameters: dict[str, Any]
            ) -> AsyncGenerator[InvokeMessage, None]:
                return stream_sync(
                    lambda: cls(self.runtime, sync_session(self.session)).invoke(
                        parameters
                    )
                )

            invoke = _invoke

        return Adapter

import time
from collections.abc import AsyncGenerator, Callable, Generator, Iterator
from pathlib import Path
from typing import Any

from .agent import Agents
from .datasource_actions import Datasources
from .declarations import declaration
from .endpoint import Endpoints
from .manifest import Manifest
from .model_actions import Models
from .provider_actions import ProviderActions
from .session import Session
from .tool_actions import Tools
from .trigger import Triggers

type Dispatcher = Callable[
    [Session, dict[str, Any]], AsyncGenerator[dict[str, Any], None]
]


class Registration:
    def __init__(self) -> None:
        self._assets = Path.cwd() / "_assets"
        self.manifest = Manifest.model_validate(declaration("manifest.yaml"))
        self.tools = Tools()
        self.models = Models()
        self.datasources = Datasources()
        self.triggers = Triggers()
        self.agents = Agents()
        self.endpoints = Endpoints()
        providers = ProviderActions(self.triggers, self.tools, self.datasources)
        self._dispatchers: dict[str, Dispatcher] = {
            "oauth": providers.oauth,
            "dynamic_parameter": providers.dynamic_parameter,
        }
        self._installed: list[str] = []
        self._entries: dict[str, list[dict[str, Any]]] = {}
        paths = self.manifest.plugins
        for kind, registry, sources, members, label in (
            ("tool", self.tools, paths.tools, "tools", "tool"),
            ("model", self.models, paths.models, None, "model"),
            ("endpoint", self.endpoints, paths.endpoints, "endpoints", "endpoint"),
            (
                "agent_strategy",
                self.agents,
                paths.agent_strategies,
                "strategies",
                "agent",
            ),
            ("datasource", self.datasources, paths.datasources, "datasources", None),
            ("trigger", self.triggers, paths.triggers, "events", "trigger provider"),
        ):
            self._dispatchers[kind] = registry.dispatch
            for path in sources:
                entry = declaration(path)
                if members:
                    entry[members] = [
                        item
                        if kind == "endpoint" and isinstance(item, dict)
                        else declaration(item)
                        for item in entry.get(members, [])
                    ]
                name = registry.load(entry)
                self._entries.setdefault(kind, []).append(entry)
                if label is not None:
                    self._installed.append(f"Installed {label}: {name}")

    def startup_messages(self) -> Iterator[dict[str, Any]]:
        yield self.manifest.model_dump(mode="json")
        for message in self._installed:
            yield {
                "event": "log",
                "data": {
                    "level": "INFO",
                    "message": message,
                    "timestamp": time.time(),
                },
            }

    def remote_messages(self, key: str) -> Generator[dict[str, Any], None, None]:
        from . import remote_declarations  # ruff: ignore[import-outside-top-level]

        yield {"type": "handshake", "data": {"key": key}}
        yield {
            "type": "manifest_declaration",
            "data": self.manifest.model_dump(mode="json"),
        }
        for kind, entries in self._entries.items():
            yield {
                "type": f"{kind}_declaration",
                "data": [
                    remote_declarations.provider_declaration(
                        kind, entry, self.tools, self.models
                    )
                    for entry in entries
                ],
            }
        yield from remote_declarations.asset_messages(self._assets)
        yield {"type": "end", "data": {}}

    def dispatch(
        self, session: Session, data: dict[str, Any]
    ) -> AsyncGenerator[dict[str, Any], None] | None:
        kind = data.get("type")
        handler = self._dispatchers.get(kind) if isinstance(kind, str) else None
        return handler(session, data) if handler is not None else None

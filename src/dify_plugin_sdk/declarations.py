import inspect
from abc import ABC, abstractmethod
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any, Literal, cast

import yaml
from pydantic import BaseModel, ConfigDict

_SYNC_NAMESPACE = f"{__package__}.sync."


class SyncPlugin(ABC):
    """Expose a synchronous implementation to the existing async dispatchers."""

    @classmethod
    @abstractmethod
    def _as_async(cls) -> type: ...

    @classmethod
    def as_async(cls) -> type:
        # Check SDK hooks only. Plugins may have their own unrelated async helpers.
        for base in cls.__mro__:
            if base.__module__.startswith(_SYNC_NAMESPACE):
                for name in vars(base):
                    hook = getattr(cls, name)
                    if inspect.iscoroutinefunction(hook) or inspect.isasyncgenfunction(
                        hook
                    ):
                        msg = f"{cls.__qualname__}.{name} must be synchronous"
                        raise TypeError(msg)
        adapter = cls._as_async()
        adapter.__module__ = cls.__module__
        adapter.__name__ = cls.__name__
        adapter.__qualname__ = cls.__qualname__
        return adapter


def resolve_plugin_path(
    raw: object, *, error_prefix: str = "Invalid plugin path"
) -> Path:
    if not isinstance(raw, str):
        msg = f"{error_prefix}: {raw!r}"
        raise TypeError(msg)
    path = Path(raw)
    if (
        not raw
        or "\x00" in raw
        or path.is_absolute()
        or path.drive
        or ".." in path.parts
    ):
        msg = f"{error_prefix}: {raw}"
        raise ValueError(msg)
    base = Path.cwd().resolve()
    resolved = (base / path).resolve()
    if not resolved.is_relative_to(base):
        msg = f"Plugin path escapes plugin root: {raw}"
        raise ValueError(msg)
    return resolved


def declaration(path: str) -> dict[str, Any]:
    resolved = resolve_plugin_path(path)
    with resolved.open(encoding="utf-8") as stream:
        data = yaml.safe_load(stream)
    if not isinstance(data, dict):
        msg = f"Expected a declaration in {path}"
        raise TypeError(msg)
    return data


def implementations[T](
    source: str, base: type[T], *, include_imported: bool = False
) -> list[type[T]]:
    resolved = resolve_plugin_path(source, error_prefix="Invalid plugin source path")
    path = Path(source)
    if path.suffix != ".py":
        msg = f"Invalid plugin source path: {source}"
        raise ValueError(msg)
    if not resolved.is_file():
        msg = f"Plugin source file not found: {source}"
        raise FileNotFoundError(msg)
    module = import_module(".".join(path.with_suffix("").parts))
    if not module.__file__ or Path(module.__file__).resolve() != resolved:
        msg = f"Imported module does not match {source}"
        raise ImportError(msg)
    classes: list[tuple[type, type[T]]] = []
    for obj in dict.fromkeys(v for v in vars(module).values() if isinstance(v, type)):
        candidate = obj
        if issubclass(obj, SyncPlugin):
            if "_as_async" in obj.__abstractmethods__ or obj.__module__.startswith(
                _SYNC_NAMESPACE
            ):
                continue
            candidate = obj.as_async()
        if candidate is not base and issubclass(candidate, base):
            classes.append((obj, candidate))
    local = [pair for pair in classes if pair[0].__module__ == module.__name__]
    candidates = classes if include_imported else (local or classes)
    return [adapter for cls, adapter in candidates if not inspect.isabstract(cls)]


def implementation[T](source: str, base: type[T]) -> type[T]:
    classes = implementations(source, base)
    if len(classes) != 1:
        msg = f"Expected one {base.__name__} in {source}, found {len(classes)}"
        raise ValueError(msg)
    return classes[0]


class ProviderRequest(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    provider: str
    user_id: str


class ProviderCall(ProviderRequest):
    credentials: dict[str, Any]


def load_members[T](
    entry: dict[str, Any],
    paths_key: Literal["tools", "datasources", "events", "strategies"],
    base: type[T],
    *,
    reject_duplicates: bool = False,
) -> dict[str, type[T]]:
    members: dict[str, type[T]] = {}
    for path in entry.get(paths_key, []):
        spec = path if isinstance(path, dict) else declaration(path)
        name = spec["identity"]["name"]
        if reject_duplicates and name in members:
            provider = entry["identity"]["name"]
            msg = (
                f"{base.__name__} `{name}` is already registered for "
                f"provider `{provider}`"
            )
            raise ValueError(msg)
        members[name] = implementation(spec["extra"]["python"]["source"], base)
    return members


@dataclass(slots=True)
class _Provider[P, T]:
    provider: type[P]
    base: type[T]
    members: dict[str, type[T]]
    oauth: bool


class ProviderRegistry[P, T]:
    def __init__(self) -> None:
        self._providers: dict[str, _Provider[P, T]] = {}

    def _register(
        self,
        entry: dict[str, Any],
        paths_key: Literal["tools", "datasources"],
        provider_base: type[P],
        base: type[T],
    ) -> str:
        name = entry["identity"]["name"]
        self._providers[name] = _Provider(
            implementation(entry["extra"]["python"]["source"], provider_base),
            base,
            load_members(entry, paths_key, base),
            entry.get("oauth_schema") is not None,
        )
        return name

    def _member[M](self, provider: str, name: str, base: type[M]) -> type[M] | None:
        entry = self._providers.get(provider)
        if entry is None or entry.base is not base:
            return None
        return cast("type[M] | None", entry.members.get(name))

    def oauth_provider(self, provider: str) -> P | None:
        entry = self._providers.get(provider)
        return entry.provider() if entry and entry.oauth else None

import inspect
from importlib import import_module
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict


def declaration(path: str) -> dict:
    with Path(path).open(encoding="utf-8") as stream:
        data = yaml.safe_load(stream)
    if not isinstance(data, dict):
        msg = f"Expected a declaration in {path}"
        raise TypeError(msg)
    return data


def implementations[T](
    source: str, base: type[T], *, include_imported: bool = False
) -> list[type[T]]:
    path = Path(source)
    if path.suffix != ".py" or path.is_absolute() or ".." in path.parts:
        msg = f"Invalid plugin source path: {source}"
        raise ValueError(msg)
    module = import_module(".".join(path.with_suffix("").parts))
    if not module.__file__ or Path(module.__file__).resolve() != path.resolve():
        msg = f"Imported module does not match {source}"
        raise ImportError(msg)
    classes = [
        obj
        for obj in vars(module).values()
        if isinstance(obj, type) and obj is not base and issubclass(obj, base)
    ]
    local = [cls for cls in classes if cls.__module__ == module.__name__]
    candidates = classes if include_imported else (local or classes)
    return [cls for cls in candidates if not inspect.isabstract(cls)]


def implementation[T](sources: list[str], base: type[T]) -> type[T]:
    classes = [cls for source in sources for cls in implementations(source, base)]
    if len(classes) != 1:
        msg = f"Expected one {base.__name__} in {sources}, found {len(classes)}"
        raise ValueError(msg)
    return classes[0]


class ProviderCall(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    provider: str
    user_id: str
    credentials: dict


def load_provider[T, P](
    entry: dict, paths_key: str, provider_base: type[P], base: type[T]
) -> tuple[type[P], dict[str, type[T]]]:
    provider_class = implementation([entry["extra"]["python"]["source"]], provider_base)
    members = {}
    for path in entry.get(paths_key, []):
        spec = declaration(path)
        members[spec["identity"]["name"]] = implementation(
            [spec["extra"]["python"]["source"]], base
        )
    return provider_class, members

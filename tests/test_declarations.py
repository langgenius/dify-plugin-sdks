from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from dify_plugin_sdk import ModelProvider, Tool
from dify_plugin_sdk.datasource_actions import Datasources
from dify_plugin_sdk.declarations import declaration, implementation, implementations
from dify_plugin_sdk.manifest import Manifest, Meta
from dify_plugin_sdk.model import AIModel
from dify_plugin_sdk.model_schema import ModelType
from dify_plugin_sdk.tool_schema import ToolParameter


@pytest.fixture
def plugin_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "plugin"
    root.mkdir()
    monkeypatch.chdir(root)
    return root


def test_declaration_requires_a_mapping(plugin_root: Path) -> None:
    bad_yaml = plugin_root / "list.yaml"
    bad_yaml.write_text("- item\n", encoding="utf-8")
    with pytest.raises(TypeError, match="Expected a declaration"):
        declaration("list.yaml")


def test_unknown_datasource_type_fails_before_loading_plugin_code() -> None:
    with pytest.raises(
        ValueError, match="Unsupported datasource provider type: unknown"
    ):
        Datasources().load({"provider_type": "unknown"})


@pytest.mark.parametrize(
    "path", ["", "../escape.yaml", "/absolute.yaml", "bad\x00.yaml"]
)
def test_declaration_rejects_invalid_paths(path: str) -> None:
    with pytest.raises(ValueError, match="Invalid plugin path"):
        declaration(path)


def test_declaration_rejects_non_string_paths() -> None:
    with pytest.raises(TypeError, match="Invalid plugin path"):
        declaration(123)  # ty: ignore[invalid-argument-type]


def test_declaration_rejects_symlinks_outside_the_plugin(plugin_root: Path) -> None:
    outside = plugin_root.parent / "outside.yaml"
    outside.write_text("a: 1\n", encoding="utf-8")
    (plugin_root / "link.yaml").symlink_to(outside)
    with pytest.raises(ValueError, match="escapes plugin root"):
        declaration("link.yaml")


@pytest.mark.parametrize(
    "source", ["../escape.py", "/abs/path.py", "not_python.txt", "bad\x00.py"]
)
def test_implementations_require_a_local_python_path(source: str) -> None:
    with pytest.raises(ValueError, match="Invalid plugin source path"):
        implementations(source, object)


@pytest.mark.usefixtures("plugin_root")
def test_missing_source_cannot_import_a_module_with_the_same_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    load_module = Mock()
    monkeypatch.setattr("dify_plugin_sdk.declarations.import_module", load_module)
    with pytest.raises(FileNotFoundError, match=r"json\.py"):
        implementations("json.py", object)
    load_module.assert_not_called()


def test_imported_module_must_match_the_declared_file(
    plugin_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (plugin_root / "local_mod.py").write_text("", encoding="utf-8")
    fake_mod = SimpleNamespace(__file__="/other/place.py")
    monkeypatch.setattr(
        "dify_plugin_sdk.declarations.import_module", lambda _name: fake_mod
    )
    with pytest.raises(ImportError, match="Imported module does not match"):
        implementations("local_mod.py", object)


def test_implementation_requires_one_class(
    plugin_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_file = plugin_root / "empty_mod.py"
    empty_file.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(
        "dify_plugin_sdk.declarations.import_module",
        lambda _name: SimpleNamespace(__file__=str(empty_file), x=1),
    )
    with pytest.raises(ValueError, match="Expected one"):
        implementation("empty_mod.py", AIModel)


def test_aliases_of_one_implementation_are_accepted(
    plugin_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _SingleModel(AIModel):
        model_type = ModelType.LLM

    alias_file = plugin_root / "alias_mod.py"
    alias_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        "dify_plugin_sdk.declarations.import_module",
        lambda _name: SimpleNamespace(
            __file__=str(alias_file),
            __name__="alias_mod",
            First=_SingleModel,
            Second=_SingleModel,
        ),
    )
    assert implementation("alias_mod.py", AIModel) is _SingleModel


def test_minimum_dify_version_requires_a_valid_version() -> None:
    meta = {
        "version": "0.0.1",
        "arch": ["amd64"],
        "runner": {"language": "python", "version": "3.12", "entrypoint": "main"},
    }
    for version in (None, "1.2.0"):
        parsed = Meta.model_validate({**meta, "minimum_dify_version": version})
        assert parsed.minimum_dify_version == version
    for version in ("not-a-version", "0.3.7-fix1"):
        with pytest.raises(ValidationError, match="minimum_dify_version"):
            Meta.model_validate({**meta, "minimum_dify_version": version})


@pytest.mark.parametrize("version", ["not-a-version", "0.3.7-中文"])
def test_manifest_rejects_invalid_plugin_versions(version: str) -> None:
    with pytest.raises(ValidationError) as error:
        Manifest.model_validate({
            "version": version,
            "type": "plugin",
            "author": "a",
            "name": "n",
            "description": {"en_US": "d"},
            "icon": "i.svg",
            "label": {"en_US": "l"},
            "created_at": "2026-01-01T00:00:00Z",
            "resource": {"memory": 1},
            "plugins": {},
            "meta": {
                "version": "0.0.1",
                "arch": ["amd64"],
                "runner": {
                    "language": "python",
                    "version": "3.12",
                    "entrypoint": "main",
                },
            },
        })
    assert [e["loc"] for e in error.value.errors()] == [("version",)]


@pytest.mark.parametrize(
    "settings",
    [
        {"type": "select", "multiple": True, "default": "one"},
        {"type": "select", "multiple": False, "default": ["one"]},
        {"type": "string", "multiple": True},
    ],
)
def test_tool_defaults_must_match_the_selection_mode(settings: dict) -> None:
    with pytest.raises(ValidationError):
        ToolParameter.model_validate({
            "name": "p",
            "label": {"en_US": "P"},
            "human_description": {"en_US": "P"},
            "form": "form",
            **settings,
        })


def test_abstract_local_sync_tool_cannot_fall_back_to_an_import(
    plugin_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(plugin_root))
    (plugin_root / "sync_imported.py").write_text(
        "from dify_plugin_sdk import sync\n"
        "class Imported(sync.Tool):\n"
        "    def _invoke(self, tool_parameters): return iter(())\n",
        encoding="utf-8",
    )
    (plugin_root / "sync_local.py").write_text(
        "from dify_plugin_sdk import sync\n"
        "from sync_imported import Imported\n"
        "class Incomplete(sync.Tool): pass\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=r"Expected one Tool .* found 0"):
        implementation("sync_local.py", Tool)


def test_sync_registration_rejects_async_validation(
    plugin_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(plugin_root))
    (plugin_root / "sync_validator.py").write_text(
        "from dify_plugin_sdk import sync\n"
        "class Provider(sync.ModelProvider):\n"
        "    async def validate_provider_credentials(self, credentials):\n"
        "        raise ValueError\n",
        encoding="utf-8",
    )
    with pytest.raises(TypeError, match=r"Provider.validate_provider_credentials"):
        implementation("sync_validator.py", ModelProvider)

import base64
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from dify_plugin_async.registration import Registration
from dify_plugin_async.remote_declarations import asset_messages

from .acceptance.forward_actions import prepare


def test_remote_registration_reuses_loaded_declarations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "plugin"
    prepare(root, native=True)
    monkeypatch.chdir(root)
    monkeypatch.syspath_prepend(root)
    token = {"type": "secret-input", "label": {"en_US": "Token"}}
    secret = {
        "type": "secret-input",
        "label": {"en_US": "Secret"},
        "reset_on_change": ["token"],
    }
    fields = {"token": token, "secret": secret}
    for path in (root / "agents/echo.yaml", root / "datasources/drive_echo.yaml"):
        member = yaml.safe_load(path.read_text())
        member["parameters"] = [
            {**field, "name": name, "description": field["label"]}
            for name, field in fields.items()
        ]
        path.write_text(yaml.safe_dump(member))
    models = root / "models/provider.yaml"
    provider = yaml.safe_load(models.read_text())
    provider["models"]["llm"]["predefined"].append("models/_position.yaml")
    provider["provider_credential_schema"] = {
        "credential_form_schemas": [
            {**token, "variable": "token", "reset_on_change": None},
            {
                **secret,
                "variable": "secret",
                "help": {"en_US": "Copy the secret"},
                "url": "https://example.com/credentials",
            },
        ]
    }
    models.write_text(yaml.safe_dump(provider))
    Path("models/_position.yaml").write_text("[echo]", encoding="utf-8")
    events = root / "triggers/events.yaml"
    trigger = yaml.safe_load(events.read_text())
    trigger["subscription_constructor"]["credentials_schema"] = fields
    events.write_text(yaml.safe_dump(trigger, sort_keys=False))
    with patch.dict(sys.modules):
        registration = Registration()
    monkeypatch.chdir(tmp_path)
    for source in root.rglob("*.yaml"):
        source.unlink()

    messages = list(registration.remote_messages("first"))
    assert messages[0] == {"type": "handshake", "data": {"key": "first"}}
    assert messages[1] == {
        "type": "manifest_declaration",
        "data": next(registration.startup_messages()),
    }
    assert [frame["type"] for frame in messages[2:]] == [
        "tool_declaration",
        "model_declaration",
        "endpoint_declaration",
        "agent_strategy_declaration",
        "datasource_declaration",
        "trigger_declaration",
        "asset_chunk",
        "end",
    ]
    tool, model, endpoint, agent, datasource, trigger = (
        frame["data"][0] for frame in messages[2:8]
    )
    assert tool["credentials_schema"][0]["name"] == "api_key"
    assert tool["tools"][0]["has_runtime_parameters"] is True
    assert model["position"]["llm"] == ["echo"]
    assert [m["model_type"] for m in model["models"]] == model["supported_model_types"]
    assert endpoint["endpoints"][0]["path"] == "/echo/<item>"
    assert agent["strategies"][0]["identity"]["name"] == "echo"
    assert datasource["datasources"][0]["parameters"] == []
    assert datasource["oauth_schema"]["credentials_schema"][0]["name"] == "access_token"
    credentials = trigger["subscription_constructor"]["credentials_schema"]
    assert [field["name"] for field in credentials] == ["token", "secret"]
    form = model["provider_credential_schema"]["credential_form_schemas"]
    assert form[0]["options"] is None
    assert {"help", "url"}.isdisjoint(form[0])
    assert form[1]["help"]["en_US"] == "Copy the secret"
    assert form[1]["url"] == "https://example.com/credentials"
    drive = messages[6]["data"][-1]
    for parent, dependent in (
        credentials,
        form,
        agent["strategies"][0]["parameters"],
        drive["datasources"][0]["parameters"],
    ):
        assert "reset_on_change" not in parent
        assert dependent["reset_on_change"] == ["token"]
    assert trigger["events"][0]["output_schema"]["type"] == "object"
    assert messages[-1] == {"type": "end", "data": {}}
    assert list(registration.remote_messages("next"))[1:] == messages[1:]


@pytest.mark.parametrize("size", [8192, 8193])
def test_remote_assets_end_on_the_last_nonempty_chunk(
    tmp_path: Path, size: int
) -> None:
    assets = tmp_path / "_assets"
    assets.mkdir()
    (assets / "empty").touch()
    (assets / "subdir").mkdir()
    data = bytes(range(256)) * 32 + b"!" * (size - 8192)
    (assets / "file").write_bytes(data)
    chunks = [frame["data"] for frame in asset_messages(assets)]
    assert [chunk["end"] for chunk in chunks] == (
        [True] if size == 8192 else [False, True]
    )
    assert all(chunk["filename"] == "file" for chunk in chunks)
    assert b"".join(base64.b64decode(chunk["data"]) for chunk in chunks) == data


@pytest.mark.parametrize("link_directory", [False, True])
def test_remote_assets_reject_symlinks(tmp_path: Path, link_directory: bool) -> None:
    assets = tmp_path / "_assets"
    if link_directory:
        assets.symlink_to(tmp_path, target_is_directory=True)
    else:
        assets.mkdir()
        (assets / "secret").symlink_to(tmp_path / ".env")
    with pytest.raises(ValueError, match="symlink"):
        list(asset_messages(assets))

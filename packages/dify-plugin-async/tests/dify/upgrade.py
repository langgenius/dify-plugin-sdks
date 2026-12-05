"""Prepare and exercise a same-ID Tool upgrade and rollback in a test workspace."""

import argparse
import hashlib
import json
import os
import secrets
import sys
import time
import tomllib
from pathlib import Path
from uuid import UUID, uuid4
from zipfile import ZipFile

import httpx2
import sqlalchemy as sa
import yaml
from app_factory import create_app
from core.plugin.entities.plugin_daemon import CredentialType
from core.plugin.impl.plugin import PluginInstaller
from enums.account import TenantAccountRole
from extensions.ext_database import db
from install import install
from models.account import TenantAccountJoin
from models.tools import BuiltinToolProvider
from services.tools.builtin_tools_manage_service import BuiltinToolManageService
from tool import invoke

_PLUGIN = "sdk_tests/runtime_upgrade"
_PROVIDER = _PLUGIN + "/store"


def prepare(destination: Path, sync: Path, native: Path) -> None:
    for label, archive, version, distribution, module in (
        ("sync", sync, "0.1.0", "dify-plugin", "dify_plugin"),
        ("native", native, "0.2.0", "dify-plugin-async", "dify_plugin_async"),
    ):
        stage = destination / label
        stage.mkdir(parents=True)
        with ZipFile(archive) as package:
            package.extractall(stage)
        manifest = yaml.safe_load((stage / "manifest.yaml").read_text())
        manifest.update(author="sdk_tests", name="runtime_upgrade", version=version)
        provider = yaml.safe_load((stage / "provider.yaml").read_text())
        provider["tools"].append("inspect.yaml")
        provider["credentials_for_provider"] = {
            "token": {
                "type": "secret-input",
                "required": True,
                "label": {"en_US": "Test token"},
            }
        }
        probe = yaml.safe_load((stage / "lookup.yaml").read_text())
        probe["identity"].update(
            name="inspect", label={"en_US": "SDK and credential check"}
        )
        probe.update(parameters=[], extra={"python": {"source": "inspection.py"}})
        for filename, doc in [
            ("manifest.yaml", manifest),
            ("provider.yaml", provider),
            ("inspect.yaml", probe),
        ]:
            (stage / filename).write_text(
                yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
            )
        async_prefix = "async " if label == "native" else ""
        (stage / "inspection.py").write_text(f"""from hashlib import sha256
from importlib.metadata import version

from {module} import Tool


class Inspection(Tool):
    {async_prefix}def _invoke(self, tool_parameters: dict):
        token = self.runtime.credentials["token"]
        yield self.create_json_message({{
            "sdk": Tool.__module__.split(".")[0],
            "version": version("{distribution}"),
            "token_digest": sha256(token.encode()).hexdigest(),
        }})
""")


def credential(tenant: str, token: str) -> str:
    owner = db.session.scalar(
        sa.select(TenantAccountJoin.account_id).where(
            TenantAccountJoin.tenant_id == tenant,
            TenantAccountJoin.role == TenantAccountRole.OWNER,
        )
    )
    assert owner, "Provide a test workspace with an initialized owner"
    query = sa.select(BuiltinToolProvider.id).where(
        BuiltinToolProvider.tenant_id == tenant,
        BuiltinToolProvider.provider == _PROVIDER,
        BuiltinToolProvider.name == "Upgrade check",
    )
    identifier = db.session.scalar(query)
    if identifier:
        BuiltinToolManageService.update_builtin_tool_provider(
            user_id=owner,
            tenant_id=tenant,
            provider=_PROVIDER,
            credential_id=identifier,
            credentials={"token": token},
            name="Upgrade check",
        )
    else:
        BuiltinToolManageService.add_builtin_tool_provider(
            user_id=owner,
            tenant_id=tenant,
            provider=_PROVIDER,
            api_type=CredentialType.API_KEY,
            credentials={"token": token},
            name="Upgrade check",
        )
    return str(db.session.scalars(query).one())


def check(tenant: str, sync: Path, native: Path, client: httpx2.Client) -> dict:
    archives = [sync, native, sync]
    token = secrets.token_urlsafe(24)
    digest = hashlib.sha256(token.encode()).hexdigest()
    user = str(uuid4())
    old_key, new_key = "sync-" + uuid4().hex, "async-" + uuid4().hex
    stages = []
    credential_id = ""
    installer = PluginInstaller()
    with ZipFile(native) as package:
        lock = tomllib.loads(package.read("uv.lock").decode())
    native_version = next(
        p["version"] for p in lock["package"] if p["name"] == "dify-plugin-async"
    )

    def result(tool: str, params: dict) -> dict:
        (frame,) = invoke(client, tenant, user, params, provider=_PROVIDER, tool=tool)
        assert not frame["error"], frame
        return frame["data"]["message"]

    for index, archive in enumerate(archives):
        install(tenant, [archive])
        if index == 0:
            credential_id = credential(tenant, token)
        rows = (
            db.session
            .execute(
                sa.select(BuiltinToolProvider.id).where(
                    BuiltinToolProvider.tenant_id == tenant,
                    BuiltinToolProvider.provider == _PROVIDER,
                )
            )
            .scalars()
            .all()
        )
        assert rows == [credential_id], rows
        (current,) = (
            p.plugin_unique_identifier
            for p in installer.list_plugins(tenant)
            if p.plugin_id == _PLUGIN
        )
        started = time.monotonic()
        not_ready = 0
        while True:
            (frame,) = invoke(
                client, tenant, user, {}, provider=_PROVIDER, tool="inspect"
            )
            if not frame["error"]:
                receipt = frame["data"]["message"]["json_object"]
                break
            assert "PluginDaemonInternalServerError" in frame["error"], frame
            assert time.monotonic() - started < 90, frame
            not_ready += 1
            time.sleep(1)
        ready_seconds = round(time.monotonic() - started, 3)
        expected = (
            ("dify_plugin_async", native_version)
            if index == 1
            else ("dify_plugin", "0.11.1")
        )
        assert (receipt["sdk"], receipt["version"]) == expected, receipt
        assert receipt["token_digest"] == digest, receipt
        if index == 0:
            result("lookup", {"key": old_key, "value": "sync value"})
        assert result("lookup", {"key": old_key})["text"] == "sync value"
        if index == 1:
            result("lookup", {"key": new_key, "value": "native value"})
        if index > 0:
            assert result("lookup", {"key": new_key})["text"] == "native value"
        stages.append({
            "identifier": current,
            "sdk": receipt["sdk"],
            "version": receipt["version"],
            "not_ready_responses": not_ready,
            "seconds_until_receipt": ready_seconds,
        })
    assert stages[0]["identifier"] == stages[-1]["identifier"]
    assert stages[0]["identifier"] != stages[1]["identifier"]
    return {
        "stages": stages,
        "credential_id": credential_id,
        "storage_keys": [old_key, new_key],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("prepare")
    make.add_argument("destination", type=Path)
    run = commands.add_parser("check")
    run.add_argument("tenant", type=UUID)
    for command in (make, run):
        command.add_argument("sync", type=Path)
        command.add_argument("native", type=Path)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args.destination, args.sync, args.native)
    else:
        app = create_app()[1]
        with (
            app.app_context(),
            httpx2.Client(
                base_url=os.environ["API_URL"],
                headers={"X-Inner-Api-Key": os.environ["INNER_API_KEY_FOR_PLUGIN"]},
                trust_env=False,
                timeout=60,
            ) as http,
        ):
            sys.stdout.write(
                json.dumps(check(str(args.tenant), args.sync, args.native, http)) + "\n"
            )

"""Install local archives through Dify's product client in a test workspace."""

import argparse
import sys
import time
from pathlib import Path
from uuid import UUID

from core.plugin.entities.plugin import PluginInstallationSource
from core.plugin.entities.plugin_daemon import (
    PluginInstallTaskStartResponse,
    PluginInstallTaskStatus,
)
from core.plugin.impl.plugin import PluginInstaller
from core.plugin.plugin_service import PluginService
from dify_app import DifyApp
from extensions import ext_redis


def wait(tenant: str, started: PluginInstallTaskStartResponse) -> None:
    if started.all_installed:
        PluginService.invalidate_plugin_model_providers_cache(tenant)
        return
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        status = PluginService.fetch_install_task(tenant, started.task_id)
        if status.status == PluginInstallTaskStatus.Success:
            return
        if status.status == PluginInstallTaskStatus.Failed:
            raise RuntimeError(status.model_dump_json())
        time.sleep(1)
    msg = f"Plugin installation {started.task_id} did not finish"
    raise TimeoutError(msg)


def install(tenant: str, archives: list[Path]) -> None:
    # The product task service invalidates provider metadata in the tenant's Redis.
    ext_redis.init_app(DifyApp(__name__))
    installer = PluginInstaller()
    active = {
        plugin.plugin_id: plugin.plugin_unique_identifier
        for plugin in installer.list_plugins(tenant)
    }
    identifiers = []
    for archive in archives:
        identifier = installer.upload_pkg(
            tenant, archive.read_bytes()
        ).unique_identifier
        identifiers.append(identifier)
        plugin_id = identifier.partition(":")[0]
        previous = active.get(plugin_id)
        if previous == identifier:
            continue
        source = PluginInstallationSource.Package
        meta = {"filename": archive.name}
        if previous:
            started = installer.upgrade_plugin(
                tenant, previous, identifier, source, meta
            )
        else:
            started = installer.install_from_identifiers(
                tenant, [identifier], source, [meta]
            )
        wait(tenant, started)
        active[plugin_id] = identifier
    installed = {
        plugin.plugin_unique_identifier for plugin in installer.list_plugins(tenant)
    }
    assert set(identifiers) <= installed, (identifiers, installed)
    sys.stdout.write("\n".join(identifiers) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tenant", type=UUID)
    parser.add_argument("archives", nargs="+", type=Path)
    args = parser.parse_args()
    install(str(args.tenant), args.archives)

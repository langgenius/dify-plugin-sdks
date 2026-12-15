import asyncio
import os
import shutil
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import yaml

from .acceptance.forward_stdio import invoke, plugin_process
from .conftest import PLUGIN

pytestmark = pytest.mark.anyio
CONTRACT = (
    Path(__file__).resolve().parents[3] / "tests/fixtures/plugins/contract_plugin"
)
RELEASE = os.environ.get("DIFY_TEST_RELEASE_PYTHON")
CRAWL = "invoke_website_datasource_get_crawl"
PAGES = "invoke_online_document_datasource_get_pages"
CONTENT = "invoke_online_document_datasource_get_page_content"
BROWSE = "invoke_online_drive_browse_files"
DOWNLOAD = "invoke_online_drive_download_file"
END = {"type": "end", "data": {}}


@pytest.fixture(params=["async", *(["release"] if RELEASE else [])])
async def datasource_plugin(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[asyncio.subprocess.Process]:
    source = CONTRACT / "datasources"
    datasources = tmp_path / "datasources"
    shutil.copytree(source, datasources, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(CONTRACT / "_assets", tmp_path / "_assets")
    manifest = yaml.safe_load((CONTRACT / "manifest.yaml").read_text())
    manifest["plugins"] = {"datasources": manifest["plugins"]["datasources"]}
    (tmp_path / "manifest.yaml").write_text(yaml.safe_dump(manifest))
    if request.param == "async":
        shutil.copytree(
            PLUGIN / "contract/datasources",
            datasources,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        main = "from dify_plugin_async import Plugin\nPlugin().run()\n"
        python = Path(sys.executable)
    else:
        assert RELEASE is not None
        python = Path(RELEASE)
        main = (
            "from importlib.metadata import version\n"
            "from dify_plugin import Plugin, DifyPluginEnv\n"
            "assert version('dify-plugin') == '0.11.1'\nPlugin(DifyPluginEnv()).run()\n"
        )
    (tmp_path / "main.py").write_text(main)
    shutil.copyfile(PLUGIN / "datasource_probe.py", datasources / "probe.py")
    for provider in ("documents", "drive"):
        probe = yaml.safe_load((source / f"{provider}_echo.yaml").read_text())
        probe["identity"]["name"] = "probe"
        probe["extra"]["python"]["source"] = "datasources/probe.py"
        (datasources / f"{provider}_probe.yaml").write_text(yaml.safe_dump(probe))
        config = yaml.safe_load((source / f"{provider}.yaml").read_text())
        config["datasources"].append(f"datasources/{provider}_probe.yaml")
        (datasources / f"{provider}.yaml").write_text(yaml.safe_dump(config))
    async with plugin_process(python, tmp_path) as (process, _):
        yield process


def call(action: str, provider: str, **fields: object) -> dict:
    return {
        "type": "datasource",
        "action": action,
        "provider": provider,
        "datasource": "echo",
        "user_id": "甲",
        "credentials": {"api_key": "valid"},
        **fields,
    }


def failure(frames: list[dict], name: str, detail: str) -> list[dict]:
    *stream, error, end = frames
    assert end == END
    assert all(frame["type"] == "stream" for frame in stream)
    assert error["type"] == "error"
    assert error["data"]["error_type"] == name
    assert detail in error["data"]["message"]
    return stream


async def test_credential_errors_allow_retry(
    datasource_plugin: asyncio.subprocess.Process,
) -> None:
    validate = "validate_datasource_credentials"
    for request, detail in [
        (call(validate, "absent"), "Datasource provider absent not found"),
        (call(validate, "documents", credentials={}), "invalid credentials"),
    ]:
        assert not failure(
            await invoke(datasource_plugin, request, "invalid"), "ValueError", detail
        )
    assert await invoke(datasource_plugin, call(validate, "documents"), "retry") == [
        {"type": "stream", "data": {"result": True}},
        END,
    ]


async def test_crawl_errors_and_drive_pagination(
    datasource_plugin: asyncio.subprocess.Process,
) -> None:
    crawl = call(CRAWL, "website", datasource_parameters={"fail": True})
    progress = failure(
        await invoke(datasource_plugin, crawl, "crawl"), "ValueError", "crawl failed"
    )
    assert progress == [
        {
            "type": "stream",
            "data": {
                "result": {
                    "status": "processing",
                    "web_info_list": [],
                    "total": 1,
                    "completed": 0,
                }
            },
        }
    ]
    other = call(CRAWL, "documents", datasource_parameters={})
    assert not failure(
        await invoke(datasource_plugin, other, "wrong-kind"),
        "ValueError",
        "Website crawl datasource echo not found for provider documents",
    )
    request = {"prefix": None, "bucket": "folder"}
    first, end = await invoke(
        datasource_plugin, call(BROWSE, "drive", request=request), "first"
    )
    assert end == END
    (first_bucket,) = first["data"]["result"]
    assert first_bucket["is_truncated"] is True
    assert first_bucket["files"] == [
        {
            "id": "file",
            "name": "example.txt",
            "size": 4,
            "type": "file",
            "remote_metadata": {"etag": '"v1"'},
        }
    ]
    request["next_page_parameters"] = first_bucket["next_page_parameters"]
    last, end = await invoke(
        datasource_plugin, call(BROWSE, "drive", request=request), "next"
    )
    assert end == END
    (last_bucket,) = last["data"]["result"]
    assert last_bucket["files"][0]["id"] == "last-file"
    assert (last_bucket["is_truncated"], last_bucket["next_page_parameters"]) == (
        False,
        None,
    )
    broken = call(DOWNLOAD, "drive", request={"id": "broken"})
    assert failure(
        await invoke(datasource_plugin, broken, "broken"),
        "ValueError",
        "download interrupted",
    ) == [
        {
            "type": "stream",
            "data": {
                "type": "blob",
                "message": {"blob": "ZGF0YQ=="},
                "meta": {"mime_type": "text/plain", "file_name": "example.txt"},
            },
        }
    ]
    download = call(DOWNLOAD, "drive", datasource="probe", request={"id": "文件"})
    assert await invoke(datasource_plugin, download, "records") == [
        {
            "type": "stream",
            "data": {"type": "text", "message": {"text": "文件"}, "meta": None},
        },
        {"type": "stream", "data": {"bucket": None, "id": "文件"}},
        END,
    ]


async def test_document_runtime_inline_blob_and_failure_order(
    datasource_plugin: asyncio.subprocess.Process,
) -> None:
    params = {"n": 9_007_199_254_740_995, "options": [None, False, "字"]}
    data = call(PAGES, "documents", datasource="probe", datasource_parameters=params)
    assert await invoke(datasource_plugin, data, "list") == [
        {
            "type": "stream",
            "data": {
                "result": [],
                "parameters": params,
                "user_id": "甲",
                "session_id": "list",
                "credentials": {"api_key": "valid"},
            },
        },
        END,
    ]
    page = {"workspace_id": "资料", "page_id": "00ff", "type": "document"}
    data = call(CONTENT, "documents", datasource="probe", page={**page, "extra": 1})
    blob = {
        "type": "stream",
        "data": {
            "type": "blob",
            "message": {"blob": "AP8="},
            "meta": {"file_name": "内容.bin", "workspace": "资料"},
        },
    }
    assert await invoke(datasource_plugin, data, "binary") == [
        blob,
        {
            "type": "stream",
            "data": {"type": "json", "message": {"json_object": page}, "meta": None},
        },
        {
            "type": "stream",
            "data": {"type": "text", "message": {"text": "00ff"}, "meta": None},
        },
        END,
    ]
    data["page"] = {**page, "type": "broken"}
    assert failure(
        await invoke(datasource_plugin, data, "broken"),
        "ValueError",
        "content interrupted",
    ) == [blob]
    data["page"] = {**page, "page_id": "denied"}
    assert not failure(
        await invoke(datasource_plugin, data, "denied"),
        "DatasourceCredentialValidationError",
        "credential expired",
    )
    data.update(provider="absent", page={"page_id": "x", "type": "document"})
    assert not failure(
        await invoke(datasource_plugin, data, "invalid"),
        "ValidationError",
        "page.workspace_id",
    )
    data.update(provider="documents", page={**page, "page_id": "empty"})
    assert await invoke(datasource_plugin, data, "empty") == [END]

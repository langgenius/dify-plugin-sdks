"""Run Drive downloads through a disposable Dify API and worker.

Run with the Dify API's own Python and database configuration. API_URL must
point at that deployment. The optional Google run expects google_drive_vendor.py.
"""

import argparse
import json
import logging
import os
import sys
from importlib.util import find_spec
from time import monotonic, sleep
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from app_factory import create_app
from core.datasource.datasource_manager import DatasourceManager
from core.plugin.impl.exc import PluginInvokeError
from core.tools.tool_file_manager import ToolFileManager
from core.workflow.nodes.datasource.entities import OnlineDriveDownloadFileParam
from extensions.ext_database import db
from flask import g
from graphon.runtime.variable_pool import VariablePool
from models.account import Account, TenantAccountJoin
from models.dataset import Dataset, Pipeline
from models.enums import ApiTokenType, DatasetRuntimeMode
from models.model import ApiToken
from models.oauth import DatasourceProvider
from models.provider_ids import DatasourceProviderID
from models.tools import ToolFile
from models.workflow import Workflow, WorkflowNodeExecutionModel
from sqlalchemy import func, select

LEGACY_SERVICE = find_spec("services.datasource_provider_service") is not None
if LEGACY_SERVICE:
    from services.dataset_api_key_service import bind_datasets
    from services.datasource_provider_service import DatasourceProviderService
else:
    from extensions.ext_application_services import application_services
    from repositories.knowledge.dataset_api_key_bindings import bind_datasets


MIB = 1024**2


def create_pipeline(
    tenant: str, owner: str, provider: DatasourceProviderID, datasource: str
) -> tuple[Dataset, ApiToken]:
    source = {
        "type": "datasource",
        "title": "Drive",
        "plugin_id": provider.plugin_id,
        "provider_name": provider.provider_name,
        "provider_type": "online_drive",
        "datasource_name": datasource,
    }
    end = {
        "type": "end",
        "title": "End",
        "outputs": [
            {
                "variable": "file",
                "value_selector": ["drive", "file"],
                "value_type": "file",
            }
        ],
    }
    graph = {
        "nodes": [
            {"id": node, "type": "custom", "data": data}
            for node, data in (("drive", source), ("end", end))
        ],
        "edges": [
            {
                "id": "drive-end",
                "source": "drive",
                "target": "end",
                "sourceHandle": "source",
                "targetHandle": "target",
            }
        ],
    }
    pipeline = Pipeline(
        tenant_id=tenant,
        name=f"SDK Drive {uuid4()}",
        description="",
        created_by=owner,
        is_published=True,
    )
    db.session.add(pipeline)
    db.session.flush()
    dataset = Dataset(
        tenant_id=tenant,
        name=pipeline.name,
        created_by=owner,
        pipeline_id=pipeline.id,
        runtime_mode=DatasetRuntimeMode.RAG_PIPELINE,
        indexing_technique="economy",
        chunk_structure="text_model",
        enable_api=True,
    )
    for version in ("draft", "1"):
        workflow = Workflow.new(
            tenant_id=tenant,
            app_id=pipeline.id,
            type="rag-pipeline",
            version=version,
            graph=json.dumps(graph),
            features="{}",
            created_by=owner,
            environment_variables=[],
            conversation_variables=[],
            rag_pipeline_variables=[],
        )
        db.session.add(workflow)
        if version != "draft":
            pipeline.workflow_id = workflow.id
    token = ApiToken(
        type=ApiTokenType.DATASET,
        tenant_id=tenant,
        token=ApiToken.generate_api_key("dataset-", 32, session=db.session),
    )
    db.session.add_all([dataset, token])
    db.session.flush()
    bind_datasets(db.session, token.id, [dataset.id])
    db.session.commit()
    return dataset, token


def invoke(
    api: httpx.Client,
    dataset: Dataset,
    token: str,
    credential_id: str,
    size: int,
    *,
    published: bool,
    expected: str,
) -> tuple[str, int, str]:
    owner = dataset.created_by
    node = WorkflowNodeExecutionModel
    executions = select(node).where(
        node.tenant_id == dataset.tenant_id,
        node.app_id == dataset.pipeline_id,
        node.node_id == "drive",
    )
    previous = set(db.session.scalars(executions.with_only_columns(node.id)))
    files = (
        select(func.count())
        .select_from(ToolFile)
        .where(
            ToolFile.tenant_id == dataset.tenant_id,
            ToolFile.user_id == owner,
            ToolFile.name == "data.bin",
            ToolFile.size == size,
        )
    )
    before = db.session.scalar(files)
    response = api.post(
        f"/v1/datasets/{dataset.id}/pipeline/run",
        headers={"Authorization": "Bearer " + token},
        json={
            "inputs": {},
            "datasource_type": "online_drive",
            "datasource_info_list": [
                {
                    "id": str(size),
                    "type": "file",
                    "bucket": owner,
                    "name": "data.bin",
                    "credential_id": credential_id,
                }
            ],
            "start_node_id": "drive",
            "is_published": published,
            "response_mode": "blocking",
        },
    )
    response.raise_for_status()
    payload = response.json()
    if published:
        assert payload["batch"], payload
        assert len(payload["documents"]) == 1, payload
    else:
        executions = executions.where(
            node.workflow_run_id == payload["workflow_run_id"]
        )
    deadline = monotonic() + 60
    while monotonic() < deadline:
        db.session.expire_all()
        result = db.session.scalars(
            executions.where(
                node.id.not_in(previous), node.status.in_(("failed", "succeeded"))
            )
        ).one_or_none()
        if result is not None:
            break
        sleep(0.25)
    else:
        message = "The Drive node did not finish in the Dify worker"
        raise TimeoutError(message)

    output = (result.outputs_dict or {}).get("file")
    if expected == "credential_error":
        assert result.status == "failed", result.error
        assert 'invalid input syntax for type uuid: ""' in result.error, result.error
        assert "datasource_providers.id" in result.error, result.error
        assert output is None
        assert db.session.scalar(files) == before
    elif expected == "error":
        assert result.status == "failed", result.error
        assert "consumer has not enabled chunks" in result.error, result.error
        assert output is None
        assert db.session.scalar(files) == before
    elif expected == "null":
        assert result.status == "succeeded", result.error
        assert result.outputs_dict["file"] is None
        assert db.session.scalar(files) == before
    else:
        assert result.status == "succeeded", result.error
        assert output
        record = db.session.get(ToolFile, output["related_id"])
        assert (output["size"], output["filename"], output["mime_type"]) == (
            size,
            record.name,
            record.mimetype,
        )
        verify_download(api, record, dataset.tenant_id, owner, size)
    return ("worker" if published else "draft", size, expected)


def verify_download(
    api: httpx.Client, record: ToolFile, tenant: str, owner: str, size: int
) -> None:
    assert (
        record.tenant_id,
        record.user_id,
        record.size,
        record.name,
        record.mimetype,
    ) == (tenant, owner, size, "data.bin", "application/octet-stream")
    file_url = urlsplit(ToolFileManager.sign_file(record.id, ".bin"))
    response = api.get(file_url.path + "?" + file_url.query)
    response.raise_for_status()
    assert response.content == (bytes(range(256)) * (size // 256 + 1))[:size]


def check_consumer(
    api: httpx.Client,
    dataset: Dataset,
    provider: DatasourceProviderID,
    datasource: str,
    credentials: dict,
    size: int,
    expected: str,
) -> tuple[str, int, str]:
    """Run the 1.18/1.19 consumer with the credential chosen for this file."""
    tenant, owner = dataset.tenant_id, dataset.created_by
    count = (
        select(func.count())
        .select_from(ToolFile)
        .where(
            ToolFile.tenant_id == tenant,
            ToolFile.user_id == owner,
            ToolFile.name == "data.bin",
            ToolFile.size == size,
        )
    )
    before = db.session.scalar(count)
    events = DatasourceManager.stream_node_events(
        node_id="drive",
        user_id=owner,
        datasource_name=datasource,
        datasource_type="online_drive",
        provider_id=str(provider),
        tenant_id=tenant,
        credentials=credentials,
        parameters_for_log={},
        datasource_info={},
        variable_pool=VariablePool(),
        online_drive_request=OnlineDriveDownloadFileParam(id=str(size), bucket=owner),
    )
    try:
        *_, completed = events
    except PluginInvokeError as exc:
        result = exc
    else:
        result = completed.node_run_result.outputs["file"]
    if isinstance(result, PluginInvokeError):
        assert expected == "error", str(result)
        assert "consumer has not enabled chunks" in str(result)
        assert db.session.scalar(count) == before
    else:
        file = result
        if expected == "null":
            assert file is None
            assert db.session.scalar(count) == before
        else:
            assert expected == "file"
            record = db.session.scalars(
                select(ToolFile).where(
                    ToolFile.tenant_id == tenant, ToolFile.file_key == file.storage_key
                )
            ).one()
            verify_download(api, record, tenant, owner, size)
    return ("consumer", size, expected)


def credential_id(tenant: str, name: str) -> str:
    return db.session.scalars(
        select(DatasourceProvider.id).where(
            DatasourceProvider.tenant_id == tenant, DatasourceProvider.name == name
        )
    ).one()


def compare(
    tenant: str, release: str, *, google_fixture: bool
) -> list[tuple[str, int, str]]:
    providers = (
        DatasourceProviderService()
        if LEGACY_SERVICE
        else application_services().data_sources.providers
    )
    owner = db.session.scalars(
        select(TenantAccountJoin.account_id).where(
            TenantAccountJoin.tenant_id == tenant, TenantAccountJoin.role == "owner"
        )
    ).one()
    g._login_user = db.session.get(Account, owner)
    old = release != "1.20.0"
    drops_credential = release in {"1.18.0", "1.19.0"}
    chunk_result = "null" if old else "file"
    if google_fixture:
        provider = DatasourceProviderID("langgenius/google_drive/google_drive")
        datasource = "google_drive"
        name = f"SDK Drive {uuid4()}"
        providers.add_datasource_oauth_provider(
            name,
            tenant,
            provider,
            None,
            -1,
            {"access_token": "fixture-only"},
            user_id=owner,
        )
        google_credential = credential_id(tenant, name)
        cases = [
            (str(google_credential), size, "file" if size <= 3 * MIB else chunk_result)
            for size in (1024, 3 * MIB, 3 * MIB + 1, 7 * MIB)
        ]
    else:
        provider = DatasourceProviderID("sdk_tests/async_drive/drive")
        datasource = "files"
        credentials = {}
        for chunks in (False, True):
            name = f"SDK Drive {uuid4()}"
            providers.add_datasource_api_key_provider(
                name, tenant, provider, {"chunks": chunks}
            )
            credentials[chunks] = credential_id(tenant, name)
        cases = [
            (credentials[False], 1024, "file"),
            (credentials[False], 3 * MIB + 1, "file"),
            (credentials[False], 7 * MIB, "error"),
            (credentials[True], 7 * MIB, chunk_result),
        ]
    dataset, token = create_pipeline(tenant, owner, provider, datasource)
    results = []
    try:
        with httpx.Client(
            base_url=os.environ["API_URL"],
            trust_env=False,
            timeout=60,
        ) as api:
            for published in (False, True):
                for credential, size, expected in cases:
                    # Older Pipeline versions discard the per-file credential.
                    if release == "1.17.1":
                        providers.set_default_datasource_provider(
                            tenant, provider, credential
                        )
                    results.append(
                        invoke(
                            api,
                            dataset,
                            token.token,
                            credential,
                            size,
                            published=published,
                            expected="credential_error"
                            if drops_credential
                            else expected,
                        )
                    )
                    if drops_credential and not published:
                        creds = providers.get_datasource_credentials(
                            tenant,
                            provider.provider_name,
                            provider.plugin_id,
                            credential,
                        )
                        results.append(
                            check_consumer(
                                api,
                                dataset,
                                provider,
                                datasource,
                                creds,
                                size,
                                expected,
                            )
                        )
    finally:
        db.session.delete(token)
        db.session.commit()
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "tenant", type=UUID, help="Disposable workspace with the Drive plugin installed"
    )
    parser.add_argument("release", choices=("1.17.1", "1.18.0", "1.19.0", "1.20.0"))
    parser.add_argument("--google-fixture", action="store_true")
    args = parser.parse_args()
    _, app = create_app()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    with app.test_request_context():
        sys.stdout.write(
            json.dumps(
                compare(
                    str(args.tenant), args.release, google_fixture=args.google_fixture
                )
            )
            + "\n"
        )

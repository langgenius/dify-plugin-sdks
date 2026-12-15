from __future__ import annotations

import inspect
from collections.abc import AsyncGenerator, Generator

from datasources import documents, drive

NATIVE = inspect.iscoroutinefunction(documents.ContractDocuments.get_pages)
if NATIVE:
    from dify_plugin_async.datasource import (
        DatasourceCredentialValidationError,
        GetOnlineDocumentPageContentRequest,
    )
    from dify_plugin_async.drive import OnlineDriveDownloadFileRequest
else:
    from dify_plugin.entities.datasource import (
        GetOnlineDocumentPageContentRequest,
        OnlineDriveDownloadFileRequest,
    )
    from dify_plugin.errors.tool import DatasourceCredentialValidationError


def pages(owner: documents.ContractDocuments, parameters: dict) -> dict:
    return {
        "result": [],
        "parameters": parameters,
        "credentials": owner.runtime.credentials,
        "user_id": owner.runtime.user_id,
        "session_id": owner.runtime.session_id,
    }


def content(
    owner: documents.ContractDocuments, page: GetOnlineDocumentPageContentRequest
) -> Generator:
    if page.page_id == "empty":
        return
    if page.page_id == "denied":
        msg = "credential expired"
        raise DatasourceCredentialValidationError(msg)
    yield owner.create_blob_message(
        bytes.fromhex(page.page_id),
        {"file_name": "内容.bin", "workspace": page.workspace_id},
    )
    if page.type == "broken":
        msg = "content interrupted"
        raise ValueError(msg)
    yield owner.create_json_message(page.model_dump())
    yield {"type": "text", "message": {"text": page.page_id}, "meta": None}


class Probe(documents.ContractDocuments):
    if NATIVE:

        async def _get_pages(self, datasource_parameters: dict) -> dict:
            return pages(self, datasource_parameters)

        async def _get_content(
            self, page: GetOnlineDocumentPageContentRequest
        ) -> AsyncGenerator:
            for message in content(self, page):
                yield message

    else:
        _get_pages = pages
        _get_content = content


class DriveProbe(drive.ContractDrive):
    @staticmethod
    def records(request: OnlineDriveDownloadFileRequest) -> Generator:
        yield {"type": "text", "message": {"text": request.id}, "meta": None}
        yield request

    if NATIVE:

        async def _download_file(
            self, request: OnlineDriveDownloadFileRequest
        ) -> AsyncGenerator:
            for record in self.records(request):
                yield record

    else:

        def _download_file(self, request: OnlineDriveDownloadFileRequest) -> Generator:
            return self.records(request)

from collections.abc import AsyncGenerator
from typing import Any

from pydantic import BaseModel

from dify_plugin_async import (
    DatasourceMessage,
    DatasourceProvider,
    OnlineDriveBrowseFilesRequest,
    OnlineDriveDatasource,
    OnlineDriveDownloadFileRequest,
)


class Provider(DatasourceProvider):
    async def validate_credentials(self, credentials: dict[str, Any]) -> None:
        pass


class Page(BaseModel):
    files: list[dict[str, Any]]
    next_page_parameters: dict[str, Any] | None = None


class Drive(OnlineDriveDatasource):
    async def browse_files(
        self, request: OnlineDriveBrowseFilesRequest
    ) -> dict[str, Any] | Page:
        match request.prefix:
            case "empty":
                return None  # ty: ignore[invalid-explicit-return]  # Invalid plugin output.
            case "model":
                return Page(files=[])
            case _:
                return {
                    "result": [
                        {"files": [], "next_page_parameters": request.model_dump()}
                    ]
                }

    async def download_file(
        self, request: OnlineDriveDownloadFileRequest
    ) -> AsyncGenerator[DatasourceMessage, None]:
        yield self.create_json_message(request.model_dump())

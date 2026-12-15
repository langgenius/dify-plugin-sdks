from collections.abc import AsyncGenerator
from typing import Any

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


class Drive(OnlineDriveDatasource):
    @property
    def accepts_download_chunks(self) -> bool:
        return self.runtime.credentials.get("chunks") is True

    async def browse_files(
        self, request: OnlineDriveBrowseFilesRequest
    ) -> dict[str, Any]:
        del request
        owner = self.session.user_id
        return {
            "result": [{"bucket": owner, "files": [], "is_truncated": False}]
            if owner is not None
            else []
        }

    async def download_file(
        self, request: OnlineDriveDownloadFileRequest
    ) -> AsyncGenerator[DatasourceMessage | dict[str, Any], None]:
        if request.bucket is not None and request.bucket != self.session.user_id:
            msg = "This bucket belongs to a different user"
            raise PermissionError(msg)
        if "record" in self.runtime.credentials:
            yield self.runtime.credentials["record"]
            return
        size = int(request.id)
        content = (bytes(range(256)) * (size // 256 + 1))[:size]
        yield self.create_blob_message(
            content,
            {"mime_type": "application/octet-stream", "file_name": "data.bin"},
        )

from collections.abc import AsyncGenerator

from dify_plugin_async import (
    DatasourceMessage,
    DatasourceProvider,
    OnlineDriveDatasource,
)


class Provider(DatasourceProvider):
    async def validate_credentials(self, credentials: dict) -> None:
        pass


class Drive(OnlineDriveDatasource):
    @property
    def accepts_download_chunks(self) -> bool:
        return self.credentials.get("chunks") is True

    async def browse_files(self, _request: dict) -> dict:
        owner = self.session.user_id
        return {
            "result": [{"bucket": owner, "files": [], "is_truncated": False}]
            if owner is not None
            else []
        }

    async def download_file(
        self, request: dict
    ) -> AsyncGenerator[DatasourceMessage, None]:
        if (
            bucket := request.get("bucket")
        ) is not None and bucket != self.session.user_id:
            msg = "This bucket belongs to a different user"
            raise PermissionError(msg)
        size = int(request["id"])
        content = (bytes(range(256)) * (size // 256 + 1))[:size]
        yield self.create_blob_message(
            content,
            {"mime_type": "application/octet-stream", "file_name": "data.bin"},
        )

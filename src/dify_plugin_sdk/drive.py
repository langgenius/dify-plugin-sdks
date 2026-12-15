from collections.abc import AsyncGenerator
from typing import Any, TypedDict

from pydantic import BaseModel

from .datasource import Datasource, DatasourceMessage, DatasourceProvider
from .tool import ToolLike

type _DriveMessage = dict[str, Any] | BaseModel

__all__ = [
    "DatasourceProvider",
    "OnlineDriveBrowseFilesRequest",
    "OnlineDriveBrowseFilesResponse",
    "OnlineDriveChecksum",
    "OnlineDriveDatasource",
    "OnlineDriveDownloadFileRequest",
    "OnlineDriveFile",
    "OnlineDriveFileBucket",
    "OnlineDriveRemoteMetadata",
]


class OnlineDriveChecksum(TypedDict):
    algorithm: str
    value: str


class OnlineDriveRemoteMetadata(TypedDict, total=False):
    version_id: str
    etag: str
    checksum: OnlineDriveChecksum
    modified_time: str


class OnlineDriveFile(BaseModel):
    id: str
    name: str
    size: int
    type: str
    remote_metadata: OnlineDriveRemoteMetadata | None = None


class OnlineDriveFileBucket(BaseModel):
    bucket: str | None = None
    files: list[OnlineDriveFile]
    is_truncated: bool
    next_page_parameters: dict[str, Any] | None = None


class OnlineDriveBrowseFilesResponse(BaseModel):
    result: list[OnlineDriveFileBucket]


class OnlineDriveBrowseFilesRequest(BaseModel):
    bucket: str | None = None
    prefix: str | None
    max_keys: int = 20
    next_page_parameters: dict[str, Any] | None = None


class OnlineDriveDownloadFileRequest(BaseModel):
    bucket: str | None = None
    id: str


class OnlineDriveDatasource(Datasource, ToolLike[DatasourceMessage]):
    response_type = DatasourceMessage

    @property
    def accepts_download_chunks(self) -> bool:
        """Override when the deployment has confirmed its Pipeline can rebuild files."""
        return False

    async def browse_files(
        self, request: OnlineDriveBrowseFilesRequest
    ) -> _DriveMessage:
        return await self._browse_files(request)

    async def _browse_files(
        self, request: OnlineDriveBrowseFilesRequest
    ) -> OnlineDriveBrowseFilesResponse:
        msg = "This method should be implemented by a subclass"
        raise NotImplementedError(msg)

    def download_file(
        self, request: OnlineDriveDownloadFileRequest
    ) -> AsyncGenerator[_DriveMessage, None]:
        return self._download_file(request)

    def _download_file(
        self, request: OnlineDriveDownloadFileRequest
    ) -> AsyncGenerator[_DriveMessage, None]:
        msg = "This method should be implemented by a subclass"
        raise NotImplementedError(msg)

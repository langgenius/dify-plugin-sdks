from collections.abc import AsyncGenerator

from dify_plugin_async.datasource import DatasourceMessage
from dify_plugin_async.drive import (
    OnlineDriveBrowseFilesRequest,
    OnlineDriveBrowseFilesResponse,
    OnlineDriveDatasource,
    OnlineDriveDownloadFileRequest,
    OnlineDriveFile,
    OnlineDriveFileBucket,
)


class ContractDrive(OnlineDriveDatasource):
    async def _browse_files(
        self, request: OnlineDriveBrowseFilesRequest
    ) -> OnlineDriveBrowseFilesResponse:
        if request.prefix == "empty":
            return OnlineDriveBrowseFilesResponse(result=[])
        last = bool(request.next_page_parameters)
        file = OnlineDriveFile(
            id="last-file" if last else "file",
            name="example.txt",
            size=4,
            type="file",
            remote_metadata={"etag": '"v1"'},
        )
        bucket = OnlineDriveFileBucket(
            bucket=request.bucket,
            files=[file],
            is_truncated=not last,
            next_page_parameters=None if last else {"cursor": "next"},
        )
        return OnlineDriveBrowseFilesResponse(result=[bucket])

    async def _download_file(
        self, request: OnlineDriveDownloadFileRequest
    ) -> AsyncGenerator[DatasourceMessage, None]:
        yield self.create_blob_message(
            b"data", {"mime_type": "text/plain", "file_name": "example.txt"}
        )
        if request.id == "broken":
            msg = "download interrupted"
            raise ValueError(msg)

from collections.abc import Iterator

from dify_plugin_sdk import (
    DatasourceMessage,
    OnlineDriveBrowseFilesRequest,
    OnlineDriveBrowseFilesResponse,
    OnlineDriveDownloadFileRequest,
    OnlineDriveFile,
    OnlineDriveFileBucket,
)
from dify_plugin_sdk.sync import OnlineDriveDatasource


class ContractDrive(OnlineDriveDatasource):
    def _browse_files(
        self, request: OnlineDriveBrowseFilesRequest
    ) -> OnlineDriveBrowseFilesResponse:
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

    def _download_file(
        self, request: OnlineDriveDownloadFileRequest
    ) -> Iterator[DatasourceMessage]:
        assert request.id == "file"
        yield self.create_blob_message(
            b"data", {"mime_type": "text/plain", "file_name": "example.txt"}
        )

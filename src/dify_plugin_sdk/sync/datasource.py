from abc import abstractmethod
from collections.abc import AsyncGenerator, Iterator
from dataclasses import dataclass
from functools import cached_property
from typing import Any

from .. import datasource, drive
from ..datasource import (
    DatasourceGetPagesResponse,
    DatasourceMessage,
    DatasourceRuntime,
    GetOnlineDocumentPageContentRequest,
    WebsiteCrawlMessage,
)
from ..declarations import SyncPlugin
from ..drive import (
    OnlineDriveBrowseFilesRequest,
    OnlineDriveBrowseFilesResponse,
    OnlineDriveDownloadFileRequest,
    _DriveMessage,
)
from ..invoke_message import InvokeMessage
from ..tool import ToolLike
from ._bridge import run_sync, stream_sync
from .oauth import OAuthAdapter, OAuthProvider
from .session import Session, sync_session


class DatasourceProvider(OAuthProvider, SyncPlugin):
    _oauth_kind = "datasource"

    def validate_credentials(self, credentials: dict[str, Any]) -> None:
        return self._validate_credentials(credentials)

    def _validate_credentials(self, credentials: dict[str, Any]) -> None:
        msg = "This method should be implemented by a subclass"
        raise NotImplementedError(msg)

    @classmethod
    def _as_async(cls) -> type[datasource.DatasourceProvider]:
        class Adapter(OAuthAdapter[DatasourceProvider], datasource.DatasourceProvider):
            @cached_property
            def _sync(self) -> DatasourceProvider:
                return cls()

            async def _validate_credentials(self, credentials: dict[str, Any]) -> None:
                await run_sync(lambda: self._sync.validate_credentials(credentials))

        return Adapter


@dataclass(eq=False, repr=False, slots=True)
class Datasource(SyncPlugin):
    runtime: DatasourceRuntime
    session: Session


class WebsiteCrawlDatasource(Datasource):
    create_crawl_message = staticmethod(
        datasource.WebsiteCrawlDatasource.create_crawl_message
    )

    def website_crawl(
        self, datasource_parameters: dict[str, Any]
    ) -> Iterator[WebsiteCrawlMessage]:
        return self._get_website_crawl(datasource_parameters)

    @abstractmethod
    def _get_website_crawl(
        self, datasource_parameters: dict[str, Any]
    ) -> Iterator[WebsiteCrawlMessage]: ...

    @classmethod
    def _as_async(cls) -> type[datasource.WebsiteCrawlDatasource]:
        class Adapter(datasource.WebsiteCrawlDatasource):
            def _get_website_crawl(
                self, datasource_parameters: dict[str, Any]
            ) -> AsyncGenerator[WebsiteCrawlMessage, None]:
                return stream_sync(
                    lambda: cls(self.runtime, sync_session(self.session)).website_crawl(
                        datasource_parameters
                    )
                )

        return Adapter


class OnlineDocumentDatasource(Datasource, ToolLike[DatasourceMessage]):
    response_type = DatasourceMessage

    def get_pages(
        self, datasource_parameters: dict[str, Any]
    ) -> DatasourceGetPagesResponse:
        return self._get_pages(datasource_parameters)

    @abstractmethod
    def _get_pages(
        self, datasource_parameters: dict[str, Any]
    ) -> DatasourceGetPagesResponse: ...

    def get_content(
        self, page: GetOnlineDocumentPageContentRequest
    ) -> Iterator[InvokeMessage]:
        return self._get_content(page)

    @abstractmethod
    def _get_content(
        self, page: GetOnlineDocumentPageContentRequest
    ) -> Iterator[InvokeMessage]: ...

    @classmethod
    def _as_async(cls) -> type[datasource.OnlineDocumentDatasource]:
        class Adapter(datasource.OnlineDocumentDatasource):
            @cached_property
            def _sync(self) -> OnlineDocumentDatasource:
                return cls(self.runtime, sync_session(self.session))

            async def _get_pages(
                self, datasource_parameters: dict[str, Any]
            ) -> DatasourceGetPagesResponse:
                return await run_sync(
                    lambda: self._sync.get_pages(datasource_parameters)
                )

            def _get_content(
                self, page: GetOnlineDocumentPageContentRequest
            ) -> AsyncGenerator[InvokeMessage, None]:
                return stream_sync(lambda: self._sync.get_content(page))

        return Adapter


class OnlineDriveDatasource(Datasource, ToolLike[DatasourceMessage]):
    response_type = DatasourceMessage

    @property
    def accepts_download_chunks(self) -> bool:
        """Override when the deployment has confirmed its Pipeline can rebuild files."""
        return False

    def browse_files(self, request: OnlineDriveBrowseFilesRequest) -> _DriveMessage:
        return self._browse_files(request)

    def _browse_files(
        self, request: OnlineDriveBrowseFilesRequest
    ) -> OnlineDriveBrowseFilesResponse:
        msg = "This method should be implemented by a subclass"
        raise NotImplementedError(msg)

    def download_file(
        self, request: OnlineDriveDownloadFileRequest
    ) -> Iterator[_DriveMessage]:
        return self._download_file(request)

    def _download_file(
        self, request: OnlineDriveDownloadFileRequest
    ) -> Iterator[_DriveMessage]:
        msg = "This method should be implemented by a subclass"
        raise NotImplementedError(msg)

    @classmethod
    def _as_async(cls) -> type[drive.OnlineDriveDatasource]:
        class Adapter(drive.OnlineDriveDatasource):
            _chunks = False

            @cached_property
            def _sync(self) -> OnlineDriveDatasource:
                return cls(self.runtime, sync_session(self.session))

            @property
            def accepts_download_chunks(self) -> bool:
                return self._chunks

            async def browse_files(
                self, request: OnlineDriveBrowseFilesRequest
            ) -> _DriveMessage:
                return await run_sync(lambda: self._sync.browse_files(request))

            def _download_file(
                self, request: OnlineDriveDownloadFileRequest
            ) -> AsyncGenerator[_DriveMessage, None]:
                def download() -> Iterator[_DriveMessage]:
                    files = self._sync.download_file(request)
                    try:
                        for file in files:
                            # The property may need a synchronous reverse call too.
                            self._chunks = self._sync.accepts_download_chunks
                            yield file
                            del file
                    finally:
                        if callable(close := getattr(files, "close", None)):
                            close()

                return stream_sync(download)

        return Adapter

from collections.abc import AsyncGenerator, Iterator
from contextlib import aclosing
from dataclasses import dataclass
from typing import cast

from pydantic import BaseModel, ConfigDict, TypeAdapter

from .datasource import (
    DatasourceProvider,
    DatasourceRuntime,
    GetOnlineDocumentPageContentRequest,
    OnlineDocumentDatasource,
    WebsiteCrawlDatasource,
)
from .declarations import ProviderCall, load_provider
from .drive import (
    OnlineDriveBrowseFilesRequest,
    OnlineDriveDatasource,
    OnlineDriveDownloadFileRequest,
)
from .invoke_message import InvokeMessage
from .session import Session

_INLINE_DOWNLOAD_BYTES = 3 * 1024 * 1024
_OBJECT = TypeAdapter(dict, config=ConfigDict(hide_input_in_errors=True))


class _DatasourceCall(ProviderCall):
    datasource: str

    def runtime(self, session: Session) -> DatasourceRuntime:
        return DatasourceRuntime(
            credentials=self.credentials,
            user_id=self.user_id,
            session_id=session.session_id,
        )


class DatasourceCrawlWebsiteRequest(_DatasourceCall):
    datasource_parameters: dict


class DatasourceGetPagesRequest(_DatasourceCall):
    datasource_parameters: dict


class DatasourceGetPageContentRequest(_DatasourceCall):
    page: GetOnlineDocumentPageContentRequest


class DatasourceOnlineDriveBrowseFilesRequest(_DatasourceCall):
    request: OnlineDriveBrowseFilesRequest


class DatasourceOnlineDriveDownloadFileRequest(_DatasourceCall):
    request: OnlineDriveDownloadFileRequest


def _response(value: object) -> dict:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    return _OBJECT.validate_python(value)


def _download(drive: OnlineDriveDatasource, file: object, limit: int) -> Iterator[dict]:
    if not isinstance(file, InvokeMessage):
        yield _response(file)
        return
    blob = (
        file.message.blob
        if isinstance(file.message, InvokeMessage.BlobMessage)
        else None
    )
    chunked = (
        isinstance(blob, bytes)
        and len(blob) > _INLINE_DOWNLOAD_BYTES
        and drive.accepts_download_chunks
    )
    if (
        not chunked
        and isinstance(blob, bytes)
        and (size := 4 * ((len(blob) + 2) // 3)) > limit
    ):
        if len(blob) > _INLINE_DOWNLOAD_BYTES:
            msg = "Download exceeds one frame and the consumer has not enabled chunks"
        else:
            msg = (
                f"Download content requires {size} bytes in base64, "
                f"exceeding the {limit}-byte output frame limit"
            )
        raise ValueError(msg)
    yield from file.frames(chunked=chunked)


type _Datasource = (
    WebsiteCrawlDatasource | OnlineDocumentDatasource | OnlineDriveDatasource
)
_TYPES: dict[str, type[_Datasource]] = {
    "website_crawl": WebsiteCrawlDatasource,
    "online_document": OnlineDocumentDatasource,
    "online_drive": OnlineDriveDatasource,
}


@dataclass
class _Provider:
    provider: type[DatasourceProvider]
    base: type[_Datasource]
    datasources: dict[str, type[_Datasource]]
    oauth: bool


class Datasources:
    def __init__(self) -> None:
        self._providers: dict[str, _Provider] = {}

    def load(self, entry: dict) -> None:
        kind = entry["provider_type"]
        base = _TYPES.get(kind)
        if base is None:
            msg = f"Unsupported datasource provider type: {kind}"
            raise ValueError(msg)
        provider, datasources = load_provider(
            entry, "datasources", DatasourceProvider, base
        )
        self._providers[entry["identity"]["name"]] = _Provider(
            provider, base, datasources, entry.get("oauth_schema") is not None
        )

    def _implementation[T](
        self, request: _DatasourceCall, base: type[T], kind: str
    ) -> type[T]:
        provider = self._providers.get(request.provider)
        if provider and provider.base is base:
            cls = provider.datasources.get(request.datasource)
            if cls is not None:
                return cast("type[T]", cls)
        msg = (
            f"{kind} datasource {request.datasource} not found "
            f"for provider {request.provider}"
        )
        raise ValueError(msg)

    def oauth_provider(self, provider: str) -> DatasourceProvider | None:
        entry = self._providers.get(provider)
        return entry.provider() if entry and entry.oauth else None

    async def dispatch(
        self, session: Session, data: dict
    ) -> AsyncGenerator[dict, None]:
        match data.get("action"):
            case "validate_datasource_credentials":
                call = ProviderCall.model_validate(data)
                provider = self._providers.get(call.provider)
                if provider is None:
                    msg = f"Datasource provider {call.provider} not found"
                    raise ValueError(msg)
                await provider.provider().validate_credentials(call.credentials)
                yield {"result": True}
            case "invoke_website_datasource_get_crawl":
                crawl = DatasourceCrawlWebsiteRequest.model_validate(data)
                cls = self._implementation(
                    crawl, WebsiteCrawlDatasource, "Website crawl"
                )
                website = cls(crawl.runtime(session), session)
                async with aclosing(
                    website.website_crawl(crawl.datasource_parameters)
                ) as messages:
                    async for message in messages:
                        yield _response(message)
            case "invoke_online_document_datasource_get_pages":
                pages = DatasourceGetPagesRequest.model_validate(data)
                cls = self._implementation(
                    pages, OnlineDocumentDatasource, "Online document"
                )
                document = cls(pages.runtime(session), session)
                yield _response(await document.get_pages(pages.datasource_parameters))
            case "invoke_online_document_datasource_get_page_content":
                content = DatasourceGetPageContentRequest.model_validate(data)
                cls = self._implementation(
                    content, OnlineDocumentDatasource, "Online document"
                )
                document = cls(content.runtime(session), session)
                async with aclosing(document.get_content(content.page)) as messages:
                    async for message in messages:
                        if isinstance(message, InvokeMessage):
                            for frame in message.frames():
                                yield frame
                        else:
                            yield _response(message)
            case "invoke_online_drive_browse_files":
                browse = DatasourceOnlineDriveBrowseFilesRequest.model_validate(data)
                cls = self._implementation(
                    browse, OnlineDriveDatasource, "Online drive"
                )
                drive = cls(browse.credentials, session)
                yield _response(await drive.browse_files(browse.request.model_dump()))
            case "invoke_online_drive_download_file":
                download = DatasourceOnlineDriveDownloadFileRequest.model_validate(data)
                cls = self._implementation(
                    download, OnlineDriveDatasource, "Online drive"
                )
                drive = cls(download.credentials, session)
                async with aclosing(
                    drive.download_file(download.request.model_dump())
                ) as files:
                    async for file in files:
                        for frame in _download(
                            drive, file, session.config.MAX_OUTPUT_FRAME_BYTES
                        ):
                            yield frame

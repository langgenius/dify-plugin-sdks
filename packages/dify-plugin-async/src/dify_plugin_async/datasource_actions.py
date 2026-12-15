from collections.abc import AsyncGenerator, Iterator
from typing import Any

from pydantic import BaseModel, ConfigDict, TypeAdapter
from pydantic_core import to_jsonable_python

from .datasource import (
    Datasource,
    DatasourceProvider,
    DatasourceRuntime,
    GetOnlineDocumentPageContentRequest,
    OnlineDocumentDatasource,
    WebsiteCrawlDatasource,
)
from .declarations import ProviderCall, ProviderRegistry
from .drive import (
    OnlineDriveBrowseFilesRequest,
    OnlineDriveDatasource,
    OnlineDriveDownloadFileRequest,
)
from .errors import frame_limit_error
from .frames import max_base64_raw
from .invoke_message import InvokeMessage
from .session import Session
from .workers import closing_stream

_INLINE_DOWNLOAD_BYTES = 3 * 1024 * 1024
_OBJECT = TypeAdapter(dict[str, Any], config=ConfigDict(hide_input_in_errors=True))


class _DatasourceCall(ProviderCall):
    datasource: str


class DatasourceParametersRequest(_DatasourceCall):
    datasource_parameters: dict[str, Any]


class DatasourceGetPageContentRequest(_DatasourceCall):
    page: GetOnlineDocumentPageContentRequest


class DatasourceOnlineDriveBrowseFilesRequest(_DatasourceCall):
    request: OnlineDriveBrowseFilesRequest


class DatasourceOnlineDriveDownloadFileRequest(_DatasourceCall):
    request: OnlineDriveDownloadFileRequest


def _response(value: object) -> dict[str, Any]:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    return value if isinstance(value, dict) else _OBJECT.validate_python(value)


def _download(drive: OnlineDriveDatasource, file: object) -> Iterator[dict[str, Any]]:
    if isinstance(file, InvokeMessage) and file.type is InvokeMessage.MessageType.BLOB:
        payload = InvokeMessage.BlobMessage.model_validate(file.message)
        inline = file.model_dump(mode="json", exclude={"message"})
        body = payload.model_dump(mode="json", exclude={"blob"})
    else:
        # Match the wire keys and type without serializing raw blob bytes as UTF-8.
        inline = _OBJECT.validate_python(_response(file))
        if "type" in inline:
            inline["type"] = to_jsonable_python(inline["type"])
        kind = inline.get("type")
        if not isinstance(kind, str) or kind not in {"blob", "blob_chunk"}:
            yield inline
            return
        if kind == "blob_chunk" and drive.accepts_download_chunks is not True:
            msg = "Download returned blob_chunk but the consumer has not enabled chunks"
            raise ValueError(msg)
        body = _OBJECT.validate_python(_response(inline.get("message")))
        if kind == "blob_chunk":
            inline["message"] = body
            chunk = InvokeMessage.model_validate(inline)
            body.update(chunk.model_dump(mode="json", include={"message"})["message"])
            yield inline
            return
        payload = InvokeMessage.BlobMessage.model_validate(body)
        file = InvokeMessage(
            type=InvokeMessage.MessageType.BLOB,
            message=payload,
            meta=inline.get("meta"),
        )
    # Size the same metadata and extension fields that will go over the wire.
    inline.update(type="blob", message=body)
    body["blob"] = ""
    blob = payload.blob
    remaining = drive.session.frames.remaining(inline)
    max_inline = max_base64_raw(remaining)
    if drive.accepts_download_chunks is True and len(blob) > min(
        _INLINE_DOWNLOAD_BYTES, max_inline
    ):
        yield from drive.session.frames.message_frames(file, chunked=True)
        return
    if len(blob) > max_inline:
        limit = drive.session.config.MAX_OUTPUT_FRAME_BYTES
        if len(blob) > _INLINE_DOWNLOAD_BYTES:
            msg = "Download exceeds one frame and the consumer has not enabled chunks"
            raise ValueError(msg)
        size = 4 * ((len(blob) + 2) // 3)
        if size > limit:
            msg = (
                f"Download content requires {size} bytes in base64, "
                f"exceeding the {limit}-byte output frame limit"
            )
            raise ValueError(msg)
        raise frame_limit_error(limit - remaining + size, limit)
    body.update(payload.model_dump(mode="json", include={"blob"}))
    yield inline


_TYPES: dict[str, type[Datasource]] = {
    "website_crawl": WebsiteCrawlDatasource,
    "online_document": OnlineDocumentDatasource,
    "online_drive": OnlineDriveDatasource,
}


class Datasources(ProviderRegistry[DatasourceProvider, Datasource]):
    def load(self, entry: dict[str, Any]) -> str:
        kind = entry["provider_type"]
        base = _TYPES.get(kind)
        if base is None:
            msg = f"Unsupported datasource provider type: {kind}"
            raise ValueError(msg)
        return self._register(entry, "datasources", DatasourceProvider, base)

    def _datasource[T: Datasource](
        self, session: Session, request: _DatasourceCall, base: type[T], kind: str
    ) -> T:
        cls = self._member(request.provider, request.datasource, base)
        if cls is None:
            msg = (
                f"{kind} datasource {request.datasource} not found "
                f"for provider {request.provider}"
            )
            raise ValueError(msg)
        return cls(
            DatasourceRuntime(request.credentials, request.user_id, session.session_id),
            session,
        )

    async def dispatch(
        self, session: Session, data: dict[str, Any]
    ) -> AsyncGenerator[dict[str, Any], None]:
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
                crawl = DatasourceParametersRequest.model_validate(data)
                website = self._datasource(
                    session, crawl, WebsiteCrawlDatasource, "Website crawl"
                )
                async with closing_stream(
                    website.website_crawl(crawl.datasource_parameters)
                ) as messages:
                    async for message in messages:
                        yield _response(message)
                        del message
            case "invoke_online_document_datasource_get_pages":
                pages = DatasourceParametersRequest.model_validate(data)
                document = self._datasource(
                    session, pages, OnlineDocumentDatasource, "Online document"
                )
                yield _response(await document.get_pages(pages.datasource_parameters))
            case "invoke_online_document_datasource_get_page_content":
                content = DatasourceGetPageContentRequest.model_validate(data)
                document = self._datasource(
                    session, content, OnlineDocumentDatasource, "Online document"
                )
                async with closing_stream(
                    document.get_content(content.page)
                ) as messages:
                    async for message in messages:
                        if isinstance(message, InvokeMessage):
                            for frame in session.frames.message_frames(message):
                                yield frame
                                del frame
                        else:
                            yield _response(message)
                        del message
            case "invoke_online_drive_browse_files":
                browse = DatasourceOnlineDriveBrowseFilesRequest.model_validate(data)
                drive = self._datasource(
                    session, browse, OnlineDriveDatasource, "Online drive"
                )
                yield _response(await drive.browse_files(browse.request))
            case "invoke_online_drive_download_file":
                download = DatasourceOnlineDriveDownloadFileRequest.model_validate(data)
                drive = self._datasource(
                    session, download, OnlineDriveDatasource, "Online drive"
                )
                async with closing_stream(
                    drive.download_file(download.request)
                ) as files:
                    async for file in files:
                        for frame in _download(drive, file):
                            yield frame
                            del frame
                        del file

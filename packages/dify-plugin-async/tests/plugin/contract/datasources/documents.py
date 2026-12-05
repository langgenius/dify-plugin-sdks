from collections.abc import AsyncGenerator

from dify_plugin_async.datasource import (
    DatasourceGetPagesResponse,
    DatasourceMessage,
    GetOnlineDocumentPageContentRequest,
    OnlineDocumentDatasource,
    OnlineDocumentInfo,
    OnlineDocumentPage,
)


class ContractDocuments(OnlineDocumentDatasource):
    async def _get_pages(
        self, datasource_parameters: dict
    ) -> DatasourceGetPagesResponse:
        if datasource_parameters.get("empty"):
            return DatasourceGetPagesResponse(result=[])
        page = OnlineDocumentPage(
            page_id="page",
            page_name="Example",
            type="page",
            last_edited_time="2026-01-01T00:00:00Z",
        )
        workspace = OnlineDocumentInfo(
            workspace_id="workspace",
            workspace_name="Documents",
            workspace_icon="",
            total=1,
            pages=[page],
        )
        return DatasourceGetPagesResponse(result=[workspace])

    async def _get_content(
        self, page: GetOnlineDocumentPageContentRequest
    ) -> AsyncGenerator[DatasourceMessage, None]:
        if page.page_id == "missing":
            msg = "page not found"
            raise ValueError(msg)
        yield self.create_variable_message("content", "page content")
        yield self.create_variable_message("page_id", page.page_id)
        yield self.create_variable_message("workspace_id", page.workspace_id)

from collections.abc import Iterator

from dify_plugin_sdk import (
    DatasourceGetPagesResponse,
    DatasourceMessage,
    GetOnlineDocumentPageContentRequest,
    OnlineDocumentInfo,
    OnlineDocumentPage,
)
from dify_plugin_sdk.sync import OnlineDocumentDatasource


class ContractDocuments(OnlineDocumentDatasource):
    def _get_pages(self, datasource_parameters: dict) -> DatasourceGetPagesResponse:
        assert datasource_parameters["limit"] == 0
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

    def _get_content(
        self, page: GetOnlineDocumentPageContentRequest
    ) -> Iterator[DatasourceMessage]:
        yield self.create_variable_message("content", "page content")
        yield self.create_variable_message("page_id", page.page_id)
        yield self.create_variable_message("workspace_id", page.workspace_id)

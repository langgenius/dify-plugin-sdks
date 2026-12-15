from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field

from .invoke_message import InvokeMessage
from .oauth import OAuthProvider
from .session import Session
from .tool import ToolLike


class DatasourceMessage(InvokeMessage):
    """A datasource content or file message."""


@dataclass(frozen=True, slots=True, repr=False)
class DatasourceRuntime:
    credentials: dict[str, Any]
    user_id: str | None
    session_id: str | None


class DatasourceCredentialValidationError(Exception):
    """Report a datasource credential failure to Dify."""


class DatasourceProvider(OAuthProvider):
    _oauth_kind = "datasource"

    async def validate_credentials(self, credentials: dict[str, Any]) -> None:
        await self._validate_credentials(credentials)

    async def _validate_credentials(self, credentials: dict[str, Any]) -> None:
        msg = "This method should be implemented by a subclass"
        raise NotImplementedError(msg)


class WebSiteInfoDetail(BaseModel):
    source_url: str
    content: str
    title: str
    description: str


class WebSiteInfo(BaseModel):
    status: str | None
    web_info_list: list[WebSiteInfoDetail] | None = Field(default_factory=list)
    total: int | None = 0
    completed: int | None = 0


class WebsiteCrawlMessage(BaseModel):
    result: WebSiteInfo


class OnlineDocumentPage(BaseModel):
    page_id: str
    page_name: str
    page_icon: dict[str, Any] | None = None
    type: str
    last_edited_time: str
    parent_id: str | None = None


class OnlineDocumentInfo(BaseModel):
    workspace_id: str
    workspace_name: str
    workspace_icon: str
    total: int
    pages: list[OnlineDocumentPage]


class DatasourceGetPagesResponse(BaseModel):
    result: list[OnlineDocumentInfo]


class GetOnlineDocumentPageContentRequest(BaseModel):
    workspace_id: str
    page_id: str
    type: str


@dataclass(eq=False, repr=False, slots=True)
class Datasource:
    runtime: DatasourceRuntime
    session: Session


class WebsiteCrawlDatasource(Datasource, ABC):
    @staticmethod
    def create_crawl_message(website_info: WebSiteInfo) -> WebsiteCrawlMessage:
        return WebsiteCrawlMessage(result=website_info)

    def website_crawl(
        self, datasource_parameters: dict[str, Any]
    ) -> AsyncGenerator[WebsiteCrawlMessage, None]:
        return self._get_website_crawl(datasource_parameters)

    @abstractmethod
    def _get_website_crawl(
        self, datasource_parameters: dict[str, Any]
    ) -> AsyncGenerator[WebsiteCrawlMessage, None]: ...


class OnlineDocumentDatasource(Datasource, ToolLike[DatasourceMessage], ABC):
    response_type = DatasourceMessage

    async def get_pages(
        self, datasource_parameters: dict[str, Any]
    ) -> DatasourceGetPagesResponse:
        return await self._get_pages(datasource_parameters)

    @abstractmethod
    async def _get_pages(
        self, datasource_parameters: dict[str, Any]
    ) -> DatasourceGetPagesResponse: ...

    def get_content(
        self, page: GetOnlineDocumentPageContentRequest
    ) -> AsyncGenerator[InvokeMessage, None]:
        return self._get_content(page)

    @abstractmethod
    def _get_content(
        self, page: GetOnlineDocumentPageContentRequest
    ) -> AsyncGenerator[InvokeMessage, None]: ...

from collections.abc import AsyncGenerator

from dify_plugin_async.datasource import (
    WebsiteCrawlDatasource,
    WebsiteCrawlMessage,
    WebSiteInfo,
    WebSiteInfoDetail,
)


class ContractWebsite(WebsiteCrawlDatasource):
    async def _get_website_crawl(
        self, datasource_parameters: dict
    ) -> AsyncGenerator[WebsiteCrawlMessage, None]:
        yield self.create_crawl_message(WebSiteInfo(status="processing", total=1))
        if datasource_parameters.get("fail"):
            msg = "crawl failed"
            raise ValueError(msg)
        page = WebSiteInfoDetail(
            source_url=datasource_parameters["url"],
            content="page content",
            title="Example",
            description="Local test page",
        )
        yield self.create_crawl_message(
            WebSiteInfo(status="completed", total=1, completed=1, web_info_list=[page])
        )

from collections.abc import Iterator

from dify_plugin_sdk import WebsiteCrawlMessage, WebSiteInfo, WebSiteInfoDetail
from dify_plugin_sdk.sync import WebsiteCrawlDatasource


class ContractWebsite(WebsiteCrawlDatasource):
    def _get_website_crawl(
        self, datasource_parameters: dict
    ) -> Iterator[WebsiteCrawlMessage]:
        yield self.create_crawl_message(WebSiteInfo(status="processing", total=1))
        page = WebSiteInfoDetail(
            source_url=datasource_parameters["url"],
            content="page content",
            title="Example",
            description="Local test page",
        )
        yield self.create_crawl_message(
            WebSiteInfo(status="completed", total=1, completed=1, web_info_list=[page])
        )

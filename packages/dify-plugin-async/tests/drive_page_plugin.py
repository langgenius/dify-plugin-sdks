from collections.abc import AsyncGenerator

from pydantic import BaseModel

from dify_plugin_async import DatasourceProvider, OnlineDriveDatasource, ToolMessage


class Provider(DatasourceProvider):
    async def validate_credentials(self, credentials: dict) -> None:
        pass


class Page(BaseModel):
    files: list[dict]
    next_page_parameters: dict | None = None


class Drive(OnlineDriveDatasource):
    async def browse_files(self, request: dict) -> dict | BaseModel | None:
        match request["prefix"]:
            case "empty":
                return None
            case "model":
                return Page(files=[])
            case _:
                return {"result": [{"files": [], "next_page_parameters": request}]}

    async def download_file(self, request: dict) -> AsyncGenerator[ToolMessage, None]:
        yield ToolMessage("json", {"json_object": request})

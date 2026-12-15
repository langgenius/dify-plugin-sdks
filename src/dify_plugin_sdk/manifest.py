import datetime as dt
import re
from typing import Literal

from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, Field, field_validator

from .i18n import I18nObject


class Permission(BaseModel):
    enabled: bool | None = False


class ModelPermission(Permission):
    llm: bool | None = False
    text_embedding: bool | None = False
    rerank: bool | None = False
    tts: bool | None = False
    speech2text: bool | None = False
    moderation: bool | None = False


class StoragePermission(Permission):
    size: int = Field(default=1024**2, ge=1024, le=1024**3)


class Permissions(BaseModel):
    tool: Permission | None = None
    model: ModelPermission | None = None
    node: Permission | None = None
    endpoint: Permission | None = None
    app: Permission | None = None
    storage: StoragePermission | None = None


class Resources(BaseModel):
    memory: int
    permission: Permissions | None = None


class PluginPaths(BaseModel):
    tools: list[str] = Field(default_factory=list)
    models: list[str] = Field(default_factory=list)
    endpoints: list[str] = Field(default_factory=list)
    agent_strategies: list[str] = Field(default_factory=list)
    datasources: list[str] = Field(default_factory=list)
    triggers: list[str] = Field(default_factory=list)


class Runner(BaseModel):
    language: Literal["python"]
    version: str
    entrypoint: str


class Meta(BaseModel):
    version: str
    arch: list[Literal["amd64", "arm64"]]
    runner: Runner
    minimum_dify_version: str | None = None

    @field_validator("minimum_dify_version")
    @classmethod
    def minimum_version(cls, version: str | None) -> str | None:
        if version is not None:
            Version(version)
        return version


class Manifest(BaseModel):
    version: str
    type: Literal["plugin"]
    author: str | None = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    name: str = Field(pattern=r"^[a-z0-9_-]{1,128}$")
    repo: str | None = None
    description: I18nObject
    icon: str
    icon_dark: str | None = None
    label: I18nObject
    created_at: dt.datetime
    resource: Resources
    plugins: PluginPaths
    meta: Meta

    @field_validator("version")
    @classmethod
    def plugin_version(cls, version: str) -> str:
        try:
            Version(version)
        except InvalidVersion:
            if not re.fullmatch(
                r"[0-9]{1,4}(?:\.[0-9]{1,4}){2}-\w{1,16}", version, re.ASCII
            ):
                raise
        return version

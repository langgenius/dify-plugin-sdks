from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class I18nObject(BaseModel):
    model_config = ConfigDict(serialize_by_alias=True, populate_by_name=True)
    zh_hans: str | None = Field(None, alias="zh_Hans")
    pt_br: str | None = Field(None, alias="pt_BR")
    ja_jp: str | None = Field(None, alias="ja_JP")
    en_us: str = Field(alias="en_US")

    @model_validator(mode="after")
    def fill_translations(self) -> Self:
        self.zh_hans = self.zh_hans or self.en_us
        self.pt_br = self.pt_br or self.en_us
        self.ja_jp = self.ja_jp or self.en_us
        return self

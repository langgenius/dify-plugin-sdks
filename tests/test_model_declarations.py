import asyncio
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import ValidationError

from dify_plugin_sdk import (
    InvokeError,
    LargeLanguageModel,
    LLMPollingResult,
    LLMPollingStatus,
    RerankModel,
    TextEmbeddingModel,
)
from dify_plugin_sdk.model_actions import Models
from dify_plugin_sdk.model_schema import (
    ModelPricing,
    ModelSchema,
    ModelType,
    ParameterRule,
)


@pytest.fixture
def catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict]:
    root = tmp_path / "plugin"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.syspath_prepend(root)
    source = root / "catalog_provider.py"
    source.write_text(
        """
from dify_plugin_sdk import LargeLanguageModel, ModelProvider
from dify_plugin_sdk import RerankModel, TextEmbeddingModel

class Provider(ModelProvider):
    async def validate_provider_credentials(self, credentials): pass

class PollingLLM(LargeLanguageModel):
    async def _start_polling(self, request): pass
    async def _check_polling(self, request): pass

class ImageRanker(RerankModel):
    async def _invoke_multimodal(self, request): pass

class ImageEmbedding(TextEmbeddingModel):
    async def _invoke_multimodal(self, request): pass
""",
        encoding="utf-8",
    )
    yield {
        "provider": "catalog",
        "label": {"en_US": "Catalog"},
        "supported_model_types": ["llm", "rerank", "text-embedding"],
        "configurate_methods": ["predefined-model"],
        "extra": {
            "python": {"provider_source": source.name, "model_sources": [source.name]}
        },
    }
    sys.modules.pop(source.stem, None)


@pytest.mark.parametrize("pattern", ["", "/abs/*.yaml", "../outside.yaml"])
def test_rejects_empty_or_external_model_globs(catalog: dict, pattern: str) -> None:
    with pytest.raises(ValueError, match="Invalid model glob pattern"):
        Models().load({**catalog, "models": {"llm": {"predefined": [pattern]}}})


def test_model_glob_requires_text(catalog: dict) -> None:
    with pytest.raises(TypeError, match="models should be a glob path list"):
        Models().load({**catalog, "models": ["*.yaml"]})
    with pytest.raises(TypeError, match="glob pattern must be a string"):
        Models().load({**catalog, "models": {"llm": {"predefined": [123]}}})


def test_model_symlink_cannot_leave_plugin_directory(
    catalog: dict, tmp_path: Path
) -> None:
    outside = tmp_path / "outside.yaml"
    outside.write_text("model: bad\n", encoding="utf-8")
    Path("escape.yaml").symlink_to(outside)
    with pytest.raises(ValueError, match="escapes plugin root"):
        Models().load({**catalog, "models": {"llm": {"predefined": ["*.yaml"]}}})


def test_empty_position_file_preserves_sorted_model_order(catalog: dict) -> None:
    Path("_position.yaml").touch()
    for name in ("b", "a"):
        Path(f"{name}.yaml").write_text(
            f"model: {name}\nmodel_type: llm\nmodel_properties: {{}}\n",
            encoding="utf-8",
        )
    registry = Models()
    registry.load({**catalog, "models": {"llm": {"predefined": ["*.yaml"]}}})
    declared = asyncio.run(registry.providers["catalog"].models(ModelType.LLM))
    assert [model.model for model in declared] == ["a", "b"]


@pytest.mark.anyio
async def test_null_catalogs_allow_polling_and_multimodal_models(catalog: dict) -> None:
    registry = Models()
    registry.load({**catalog, "models": {"llm": None, "tts": {"predefined": None}}})
    provider = registry.providers["catalog"]
    assert await provider.models(ModelType.TTS) == []
    llm = provider.get_model_instance(ModelType.LLM)
    ranker = provider.get_model_instance(ModelType.RERANK)
    embedding = provider.get_model_instance(ModelType.TEXT_EMBEDDING)
    assert isinstance(llm, LargeLanguageModel)
    assert llm.predefined_models() == []
    assert isinstance(ranker, RerankModel)
    assert isinstance(embedding, TextEmbeddingModel)

    # A loaded provider can still lack the corresponding text operations.
    with pytest.raises(InvokeError) as error:
        await anext(
            llm.invoke(
                model="m", credentials={}, prompt_messages=[], model_parameters={}
            )
        )
    assert isinstance(error.value.__cause__, NotImplementedError)
    with pytest.raises(InvokeError) as error:
        await ranker.invoke(model="m", credentials={}, query="q", docs=["d"])
    assert isinstance(error.value.__cause__, NotImplementedError)
    with pytest.raises(InvokeError) as error:
        await embedding.invoke(model="m", credentials={}, texts=["t"])
    assert isinstance(error.value.__cause__, NotImplementedError)


def test_schema_fills_missing_translations_and_keeps_user_help() -> None:
    schema = ModelSchema.model_validate({
        "model": "m",
        "model_type": "llm",
        "model_properties": {},
        "parameter_rules": [
            {"name": "temperature", "use_template": "temperature", "help": None},
            {
                "name": "top_p",
                "use_template": "top_p",
                "help": {"en_US": "", "zh_Hans": ""},
            },
            {
                "name": "max_tokens",
                "use_template": "max_tokens",
                "help": {"en_US": "custom en", "zh_Hans": "自定义"},
            },
        ],
    })
    temperature, top_p, max_tokens = schema.customizable_schema().parameter_rules
    for rule in (temperature, top_p):
        assert rule.help is not None
        assert rule.help.en_us
        assert rule.help.zh_hans
        assert rule.help.zh_hans != rule.help.en_us
        assert not rule.help.zh_hans.isascii()
    assert max_tokens.help is not None
    assert max_tokens.help.en_us == "custom en"
    assert max_tokens.help.zh_hans == "自定义"


@pytest.mark.parametrize(
    ("schema", "value"),
    [
        (ParameterRule, "not-a-mapping"),
        (ParameterRule, {"name": 123, "use_template": 456}),
        (ModelSchema, "not-a-mapping"),
        (ModelSchema, {"model": 123, "model_type": "llm", "model_properties": {}}),
    ],
)
def test_rejects_invalid_model_and_parameter_declarations(
    schema: type[ParameterRule | ModelSchema], value: object
) -> None:
    with pytest.raises(ValidationError):
        schema.model_validate(value)


@pytest.mark.parametrize("price", [float("nan"), float("inf")])
def test_declared_prices_must_be_finite(price: float) -> None:
    with pytest.raises(ValidationError):
        ModelPricing.model_validate({
            "input": price,
            "output": 1,
            "unit": 0.001,
            "currency": "USD",
        })


@pytest.mark.parametrize(
    ("status", "field"),
    [
        (LLMPollingStatus.RUNNING, "plugin_state"),
        (LLMPollingStatus.SUCCEEDED, "result"),
        (LLMPollingStatus.FAILED, "error"),
    ],
)
def test_polling_requires_the_value_for_its_status(
    status: LLMPollingStatus, field: str
) -> None:
    with pytest.raises(ValidationError, match=rf"{field} is required"):
        LLMPollingResult(status=status)

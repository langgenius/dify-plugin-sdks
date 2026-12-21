import pytest
import yaml
from pydantic import ValidationError

from dify_plugin.entities import I18nObject


def test_french_translation_round_trips_with_public_locale_names() -> None:
    label = I18nObject(en_us="Weather", fr_fr="Météo")
    expected = {
        "zh_Hans": "Weather",
        "en_US": "Weather",
        "pt_BR": "Weather",
        "ja_JP": "Weather",
        "fr_FR": "Météo",
    }

    assert label.to_dict() == expected
    assert label.model_dump() == expected
    assert I18nObject.model_validate(expected) == label


@pytest.mark.parametrize("translation", [{}, {"fr_FR": None}, {"fr_FR": ""}])
def test_french_falls_back_to_english(translation: dict[str, str | None]) -> None:
    label = I18nObject.model_validate({
        "en_US": "Weather",
        "pt_BR": "Clima",
        **translation,
    })

    assert label.fr_fr == "Weather"
    assert label.pt_br == "Clima"


def test_french_translation_still_requires_english() -> None:
    with pytest.raises(ValidationError, match="en_US"):
        I18nObject.model_validate({"fr_FR": "Météo"})


@pytest.mark.parametrize("text", ["On", "2026"])
def test_ambiguous_yaml_translations_require_quotes(text: str) -> None:
    with pytest.raises(ValidationError, match="fr_FR"):
        I18nObject.model_validate(yaml.safe_load(f"en_US: Label\nfr_FR: {text}"))

    quoted = yaml.safe_load(f'en_US: Label\nfr_FR: "{text}"')
    assert I18nObject.model_validate(quoted).fr_fr == text

import yaml

from dify_plugin.entities import I18nObject
from dify_plugin.entities.tool import ToolParameter


def test_fr_fr_is_read_from_its_public_alias() -> None:
    label = I18nObject.model_validate({"en_US": "Weather", "fr_FR": "Météo"})

    assert label.fr_fr == "Météo"


def test_fr_fr_can_be_set_by_field_name() -> None:
    label = I18nObject(en_us="Weather", fr_fr="Météo")

    assert label.fr_fr == "Météo"


def test_fr_fr_falls_back_to_en_us() -> None:
    label = I18nObject.model_validate({"en_US": "Weather", "pt_BR": "Clima"})

    assert label.fr_fr == "Weather"
    assert label.pt_br == "Clima"


def test_empty_fr_fr_falls_back_to_en_us() -> None:
    label = I18nObject.model_validate({"en_US": "Weather", "fr_FR": ""})

    assert label.fr_fr == "Weather"


def test_fr_fr_serializes_with_its_public_alias() -> None:
    label = I18nObject.model_validate({"en_US": "Weather", "fr_FR": "Météo"})

    dumped = label.model_dump()

    assert dumped["fr_FR"] == "Météo"
    assert "fr_fr" not in dumped
    assert I18nObject.model_validate(dumped) == label


def test_to_dict_includes_fr_fr() -> None:
    label = I18nObject.model_validate({"en_US": "Weather", "fr_FR": "Météo"})

    assert label.to_dict() == {
        "zh_Hans": "Weather",
        "en_US": "Weather",
        "pt_BR": "Weather",
        "ja_JP": "Weather",
        "fr_FR": "Météo",
    }


def test_fr_fr_survives_yaml_declaration_round_trip() -> None:
    source = """
name: city
type: string
form: llm
required: true
label:
  en_US: City
  fr_FR: Ville
human_description:
  en_US: The city to look up.
  fr_FR: La ville à rechercher.
"""
    parameter = ToolParameter.model_validate(yaml.safe_load(source))

    assert parameter.label.fr_fr == "Ville"
    assert parameter.human_description is not None
    assert parameter.human_description.fr_fr == "La ville à rechercher."

    reloaded = ToolParameter.model_validate(parameter.model_dump(mode="json"))
    assert reloaded.label.fr_fr == "Ville"

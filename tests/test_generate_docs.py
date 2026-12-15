from scripts.generate_docs import schema_reference


def test_schemas_include_manifest_and_serialized_names() -> None:
    reference = schema_reference()
    assert "## Manifest\n" in reference
    assert "## Permissions\n" in reference
    assert "## Runner\n" in reference
    assert "| `en_US` | `str` | Yes |" in reference
    assert "## CredentialType\n" in reference

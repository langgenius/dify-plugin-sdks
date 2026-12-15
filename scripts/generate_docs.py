"""Generate the public model reference and the MkDocs landing page."""

import inspect
import re
from enum import Enum
from pathlib import Path

from pydantic import BaseModel

import dify_plugin_sdk as sdk
from dify_plugin_sdk import manifest

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / ".mkdocs/docs"
REPO = "https://github.com/langgenius/dify-plugin-sdks"


def schema_reference() -> str:
    lines = ["# Dify Plugin SDK schemas", ""]
    public = {name: getattr(sdk, name) for name in sdk.__all__}
    public.update(
        (name, cls)
        for name, cls in inspect.getmembers(manifest, inspect.isclass)
        if cls.__module__ == manifest.__name__
    )
    for name, model in sorted(public.items()):
        if not inspect.isclass(model):
            continue
        if issubclass(model, Enum):
            values = ", ".join(f"`{member.value}`" for member in model)
            lines.extend((f"## {name}", "", values, ""))
            continue
        if not issubclass(model, BaseModel):
            continue
        lines.extend((
            f"## {name}",
            "",
            "| Field | Type | Required |",
            "| --- | --- | --- |",
        ))
        for key, field in model.model_fields.items():
            annotation = inspect.formatannotation(field.annotation)
            annotation = re.sub(
                r"\b(?:dify_plugin_sdk\.\w+|typing|collections.abc)\.", "", annotation
            )
            annotation = annotation.replace("|", r"\|")
            required = "Yes" if field.is_required() else "No"
            field_name = field.serialization_alias or field.alias or key
            lines.append(f"| `{field_name}` | `{annotation}` | {required} |")
        lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    DOCS.mkdir(parents=True, exist_ok=True)
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    index = re.sub(r"\]\((?!https?://|#)", f"]({REPO}/blob/main/", readme)
    (DOCS / "index.md").write_text(index, encoding="utf-8")
    (DOCS / "schema.md").write_text(schema_reference(), encoding="utf-8")

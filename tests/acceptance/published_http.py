"""Call the released SDK in its own interpreter for the TLS comparison."""

import json
import sys
from itertools import starmap

from dify_plugin.file.file import File
from dify_plugin.interfaces.model.openai_compatible.llm import (
    OAICompatLargeLanguageModel,
)


def invoke(kind: str, url: str) -> str:
    try:
        if kind == "file":
            return File(type="document", url=url).blob.hex()
        OAICompatLargeLanguageModel([]).validate_credentials(
            "fixture", {"mode": "chat", "endpoint_url": url, "api_key": "test"}
        )
    except Exception as exc:
        error = type(exc).__name__
        if (response := getattr(exc, "response", None)) is not None:
            return f"{error} {response.status_code}"
        return error
    return "valid"


if __name__ == "__main__":
    json.dump(list(starmap(invoke, json.load(sys.stdin))), sys.stdout)

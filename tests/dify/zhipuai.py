"""Check the signed Zhipu AI archive with Dify's model client and plugin daemon."""

import argparse
import json
import sys
from uuid import UUID, uuid4

from core.plugin.impl.model import PluginModelClient
from graphon.model_runtime.entities.message_entities import UserPromptMessage
from graphon.model_runtime.errors.validate import CredentialsValidateFailedError

IDENTIFIER = (
    "langgenius/zhipuai:0.0.37@"
    "eba58f6a6c69a8071b6d2a31fc622f409c2b7a50efdd0702e2d78df7243c3468"
)


def check(tenant: str) -> dict:
    manager = PluginModelClient()
    provider = {
        "tenant_id": tenant,
        "user_id": str(uuid4()),
        "plugin_id": "langgenius/zhipuai",
        "provider": "zhipuai",
        "plugin_unique_identifier": IDENTIFIER,
    }
    model = {"model": "glm-5-turbo", "model_type": "llm", "credentials": {}}
    schema = manager.get_model_schema(**provider, **model)
    assert schema is not None
    assert schema.model_properties["context_size"] == 204800
    expected = {
        "Hello world": 6,
        "Hello world, count my tokens.": 11,
        "你好\N{FULLWIDTH COMMA}世界": 16,
    }
    counts = {
        prompt: manager.get_llm_num_tokens(
            **provider, **model, prompt_messages=[UserPromptMessage(content=prompt)]
        )
        for prompt in expected
    }
    assert counts == expected, counts
    try:
        manager.validate_provider_credentials(**provider, credentials={})
    except CredentialsValidateFailedError as exc:
        rejection = str(exc)
        assert "api_key not provided" in rejection, rejection
    else:
        msg = "Zhipu AI accepted empty credentials"
        raise AssertionError(msg)
    return {
        "identifier": IDENTIFIER,
        "context_size": schema.model_properties["context_size"],
        "tokens": counts,
        "credential_error": rejection,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tenant", type=UUID)
    args = parser.parse_args()
    sys.stdout.write(json.dumps(check(str(args.tenant)), ensure_ascii=False) + "\n")

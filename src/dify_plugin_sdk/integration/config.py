import os
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import]

from packaging.version import InvalidVersion, Version
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_CLI_NAMES = (
    "dify",
    "dify.exe",
    "dify-plugin",
    "dify-plugin.exe",
    "dify-plugin-darwin-amd64",
    "dify-plugin-darwin-arm64",
    "dify-plugin-linux-amd64",
    "dify-plugin-linux-arm64",
    "dify-plugin-windows-amd64.exe",
    "dify-plugin-windows-arm64.exe",
)


def find_dify_cli_path() -> str | None:
    if configured := os.getenv("DIFY_CLI_PATH"):
        return configured
    for name in _CLI_NAMES:
        if path := shutil.which(name):
            return path
    return None


class IntegrationConfig(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", hide_input_in_errors=True
    )

    dify_cli_path: str = ""

    @field_validator("dify_cli_path")
    @classmethod
    def validate_dify_cli_path(cls, value: str) -> str:
        path = value or find_dify_cli_path()
        if not path:
            msg = "dify cli not found. Set DIFY_CLI_PATH or install it on PATH."
            raise ValueError(msg)

        output = subprocess.check_output([path, "version"], text=True)  # ruff: ignore[subprocess-without-shell-equals-true]
        try:
            version = Version(output)
        except InvalidVersion as error:
            msg = "dify cli version is not valid"
            raise ValueError(msg) from error
        if version < Version("0.1.0"):
            msg = "dify cli version must be at least 0.1.0 to support plugin run"
            raise ValueError(msg)
        return path

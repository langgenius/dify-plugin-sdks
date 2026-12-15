from typing import Literal, Self

from pydantic import Field, PositiveFloat, PositiveInt, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class DifyPluginEnv(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", frozen=True, hide_input_in_errors=True
    )

    INSTALL_METHOD: Literal["local", "remote", "serverless"] = "local"
    REMOTE_INSTALL_URL: str | None = None
    REMOTE_INSTALL_HOST: str = "localhost"
    REMOTE_INSTALL_PORT: int = Field(default=5003, ge=1, le=65535)
    REMOTE_INSTALL_KEY: str | None = Field(default=None, repr=False)
    SERVERLESS_HOST: str = "0.0.0.0"  # ruff: ignore[hardcoded-bind-all-interfaces]
    SERVERLESS_PORT: int = Field(default=8080, ge=1, le=65535)
    DIFY_PLUGIN_DAEMON_URL: str = "http://localhost:5002"
    MAX_WORKER: PositiveInt = 1000
    MAX_INVOCATION_TIMEOUT: PositiveFloat = 250
    HEARTBEAT_INTERVAL: PositiveFloat = 10
    HTTPX_TIMEOUT: PositiveFloat = 5
    MAX_REQUEST_TIMEOUT: PositiveFloat = 300
    MAX_MODEL_RESPONSE_BYTES: PositiveInt = 16 * 1024 * 1024
    MAX_INPUT_FRAME_BYTES: PositiveInt = 128 * 1024 * 1024
    MAX_ACTIVE_REQUEST_BYTES: PositiveInt = 512 * 1024 * 1024
    MAX_OUTPUT_FRAME_BYTES: PositiveInt = 5 * 1024 * 1024
    MAX_SESSION_BUFFER_BYTES: PositiveInt = 8 * 1024 * 1024
    MAX_BUFFER_BYTES: PositiveInt = 64 * 1024 * 1024
    MAX_PENDING_INVOCATIONS: PositiveInt = 64
    SHUTDOWN_TIMEOUT: PositiveFloat = 5

    @model_validator(mode="after")
    def check_remote_key(self) -> Self:
        if self.INSTALL_METHOD == "remote" and not self.REMOTE_INSTALL_KEY:
            msg = "Remote installation requires REMOTE_INSTALL_KEY"
            raise ValueError(msg)
        return self

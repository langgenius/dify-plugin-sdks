from typing import Literal

from pydantic import PositiveFloat, PositiveInt
from pydantic_settings import BaseSettings, SettingsConfigDict


class DifyPluginEnv(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", frozen=True)

    INSTALL_METHOD: Literal["local"] = "local"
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

import asyncio
import os
import sys
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx2
import pytest
import tiktoken

from dify_plugin_async import openai_compatible

from .vendor import USAGE
from .wire import startup

PLUGIN = Path(__file__).parent / "plugin"


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse]
def _isolated_http_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "netrc",
        "requests_ca_bundle",
        "curl_ca_bundle",
        "ssl_cert_file",
        "ssl_cert_dir",
    ):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    # An unset NETRC falls back to the developer's home directory.
    monkeypatch.setenv("NETRC", os.devnull)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def byte_encoding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        tiktoken, "get_encoding", lambda _: SimpleNamespace(encode_ordinary=str.encode)
    )


@pytest.fixture
def offline_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    marker = "<|endoftext|>"
    encoding = tiktoken.Encoding(
        "test-bytes",
        pat_str="(?s:.+)",
        mergeable_ranks={bytes([n]): n for n in range(256)},
        special_tokens={marker: 256},
    )
    monkeypatch.setattr(tiktoken, "get_encoding", lambda _: encoding)


@pytest.fixture
def model_endpoint(monkeypatch: pytest.MonkeyPatch) -> Mock:
    handler = Mock(
        return_value=httpx2.Response(
            200, json={"choices": [{"message": {"content": "ok"}}], "usage": USAGE}
        )
    )
    monkeypatch.setattr(
        openai_compatible,
        "request_client",
        lambda **_kwargs: httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )
    return handler


@asynccontextmanager
async def _run_plugin(
    category: str,
    request: pytest.FixtureRequest,
    *,
    root: Path = PLUGIN,
    logs: tuple[str, ...] | list[str] | None = None,
) -> AsyncGenerator[asyncio.subprocess.Process, None]:
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "main",
        cwd=root / category,
        env={**os.environ, "HEARTBEAT_INTERVAL": "60", **getattr(request, "param", {})},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=5 * 1024 * 1024,
    )
    completed = False
    try:
        if logs is None:
            logs = {
                "tool": ["Installed tool: store"],
                "model": ["Installed model: local"],
            }.get(category, [])
        manifest = await startup(child, *logs)
        assert manifest["name"] == f"async_{category}"
        assert manifest["version"] == "0.3.7"
        yield child
        completed = True
    finally:
        assert child.stdin
        child.stdin.close()
        try:
            async with asyncio.timeout(5):
                await child.wait()
        except TimeoutError:
            child.kill()
            await child.wait()
            if completed:
                raise
        if completed:
            assert child.stderr
            assert child.returncode == 0, (await child.stderr.read()).decode()


@pytest.fixture
async def process(
    request: pytest.FixtureRequest,
) -> AsyncIterator[asyncio.subprocess.Process]:
    async with _run_plugin("tool", request) as child:
        yield child


@pytest.fixture
async def model_process(
    request: pytest.FixtureRequest,
) -> AsyncIterator[asyncio.subprocess.Process]:
    async with _run_plugin("model", request) as child:
        yield child


@pytest.fixture
async def drive_process(
    request: pytest.FixtureRequest,
) -> AsyncIterator[asyncio.subprocess.Process]:
    async with _run_plugin("drive", request) as child:
        yield child

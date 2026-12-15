import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
import threading
import time
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Self

import pytest
from pydantic import BaseModel, RootModel, ValidationError

from dify_plugin_sdk.integration import (
    IntegrationConfig,
    PluginRunner,
    PluginStoppedError,
    run,
)
from dify_plugin_sdk.model_actions import RerankCall
from dify_plugin_sdk.tool_actions import ToolInvokeRequest


@pytest.fixture
def config(tmp_path: Path) -> IntegrationConfig:
    cli = tmp_path / "dify-plugin"
    source = Path(__file__).parents[1] / "fixtures" / "plugin_cli.py"
    cli.write_text(f"#!{sys.executable}\n" + source.read_text())
    cli.chmod(0o700)
    return IntegrationConfig(dify_cli_path=str(cli), _env_file=None)


class Payload(BaseModel):
    value: str


def _invoke(runner: PluginRunner, value: str = "hello") -> Generator[Payload]:
    return runner.invoke(
        "tool", "invoke_tool", payload=Payload(value=value), response_type=Payload
    )


def _assert_stopped(process: subprocess.Popen[bytes]) -> None:
    assert process.returncode is not None
    assert process.stdin
    assert process.stdin.closed
    assert process.stdout
    assert process.stdout.closed


@pytest.mark.parametrize("scenario", ["echo", "mixed", "stderr", "stderr-error"])
def test_runner_reads_local_cli_protocol(
    config: IntegrationConfig, scenario: str
) -> None:
    with PluginRunner(config, "fixture.difypkg", ["--scenario", scenario]) as runner:
        assert list(_invoke(runner, "你好")) == [Payload(value="你好")]
    _assert_stopped(runner.process)
    assert not runner._reader.is_alive()


@pytest.mark.parametrize(
    ("access_type", "access_action", "payload_type", "payload"),
    [
        (
            "tool",
            "invoke_tool",
            ToolInvokeRequest,
            {
                "user_id": "tool-user",
                "provider": "json_process",
                "tool": "parse",
                "credentials": {"api_key": "tool-key"},
                "credential_type": "api-key",
                "tool_parameters": {
                    "content": '{"message":"你好"}',
                    "ensure_ascii": False,
                    "limit": 0,
                },
            },
        ),
        (
            "model",
            "invoke_rerank",
            RerankCall,
            {
                "user_id": "model-user",
                "provider": "openrouter",
                "model_type": "rerank",
                "model": "test-reranker",
                "credentials": {"api_key": "model-key"},
                "query": "capital of France",
                "docs": ["Berlin", "Paris"],
                "score_threshold": None,
                "top_n": 1,
            },
        ),
    ],
    ids=["tool", "model"],
)
def test_runner_preserves_cli_request_fields(
    config: IntegrationConfig,
    access_type: str,
    access_action: str,
    payload_type: type[BaseModel],
    payload: dict,
) -> None:
    with PluginRunner(
        config, "fixture.difypkg", ["--scenario", "record-request"]
    ) as runner:
        (response,) = runner.invoke(
            access_type,
            access_action,
            payload=payload_type.model_validate(payload),
            response_type=RootModel[dict],
        )
    wire = response.root
    assert wire.pop("invoke_id")
    assert wire == {"type": access_type, "action": access_action, "request": payload}


def test_runner_routes_interleaved_invocations(config: IntegrationConfig) -> None:
    values = ["a" * 100_000, "b" * 100_000]
    with (
        ThreadPoolExecutor(max_workers=2) as executor,
        PluginRunner(config, "fixture.difypkg", ["--scenario", "reverse"]) as runner,
    ):
        results = list(executor.map(lambda value: list(_invoke(runner, value)), values))
    assert results == [[Payload(value=value)] * 2 for value in values]


def test_context_exit_unblocks_pending_workers(config: IntegrationConfig) -> None:
    with (
        ThreadPoolExecutor(max_workers=2) as executor,
        PluginRunner(
            config, "fixture.difypkg", ["--scenario", "no-response"]
        ) as runner,
    ):
        streams = [_invoke(runner, text) for text in ("a", "b")]
        assert [next(stream).value for stream in streams] == ["a", "b"]
        pending = [executor.submit(next, stream) for stream in streams]
    for result in pending:
        with pytest.raises(PluginStoppedError):
            result.result()
    assert not runner._pending
    _assert_stopped(runner.process)


def test_child_exit_unblocks_pending_invocation(config: IntegrationConfig) -> None:
    with (
        PluginRunner(
            config, "fixture.difypkg", ["--scenario", "exit-on-invoke"]
        ) as runner,
        pytest.raises(PluginStoppedError),
    ):
        list(_invoke(runner))
    _assert_stopped(runner.process)


def test_closed_input_unblocks_other_calls(config: IntegrationConfig) -> None:
    with PluginRunner(
        config, "fixture.difypkg", ["--scenario", "closed-input"]
    ) as runner:
        first = _invoke(runner)
        assert next(first) == Payload(value="hello")
        with pytest.raises(PluginStoppedError):
            list(_invoke(runner))
        with pytest.raises(PluginStoppedError):
            next(first)
    _assert_stopped(runner.process)


def test_runner_handles_large_requests_and_closed_streams(
    config: IntegrationConfig,
) -> None:
    with PluginRunner(config, "fixture.difypkg") as runner:
        text = "消息" * 20_000
        stream = _invoke(runner, text)
        assert next(stream) == Payload(value=text)
        stream.close()
        assert not runner._pending
        assert list(_invoke(runner)) == [Payload(value="hello")]
    with pytest.raises(PluginStoppedError):
        list(_invoke(runner))


@pytest.mark.parametrize(
    ("scenario", "message"),
    [
        ("error-on-invoke", "invocation failed"),
        ("invalid-response", "Invalid response type"),
    ],
)
def test_runner_propagates_cli_errors(
    config: IntegrationConfig, scenario: str, message: str
) -> None:
    with PluginRunner(config, "fixture.difypkg", ["--scenario", scenario]) as runner:
        with pytest.raises(ValueError, match=message):
            list(_invoke(runner))
        assert not runner._pending


def test_invalid_payload_or_response_does_not_break_further_invocations(
    config: IntegrationConfig,
) -> None:
    with PluginRunner(config, "fixture.difypkg") as runner:
        with pytest.raises(ValidationError, match="action"):
            list(runner.invoke("tool", "", Payload(value="x"), Payload))
        with pytest.raises(ValidationError, match="value"):
            list(runner.invoke("tool", "invoke_tool", RootModel[dict]({}), Payload))
        assert list(_invoke(runner)) == [Payload(value="hello")]


def test_runner_cleans_packaged_source_directory(
    config: IntegrationConfig, tmp_path: Path
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    with PluginRunner(config, str(source)) as runner:
        package = Path(runner.plugin_package_path)
        assert package.read_bytes() == b"local fixture package"
        assert list(_invoke(runner)) == [Payload(value="hello")]
    assert not package.parent.exists()


@pytest.mark.parametrize(
    ("scenario", "error", "message"),
    [
        ("exit-before-ready", PluginStoppedError, None),
        ("error-before-ready", ValueError, "startup failed"),
        ("never-ready", TimeoutError, "Plugin failed to start"),
        ("reader-failure", RuntimeError, "reader start failed"),
    ],
)
def test_startup_failure_reaps_process(
    config: IntegrationConfig,
    scenario: str,
    error: type[Exception],
    message: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    processes = []

    class Process(subprocess.Popen[bytes]):
        def __enter__(self) -> Self:
            processes.append(self)
            return super().__enter__()

    def fail_start(_thread: threading.Thread) -> None:
        msg = "reader start failed"
        raise RuntimeError(msg)

    monkeypatch.setattr(subprocess, "Popen", Process)
    if scenario == "never-ready":
        monkeypatch.setattr(run, "_START_TIMEOUT", 0.1)
    if scenario == "reader-failure":
        monkeypatch.setattr(threading.Thread, "start", fail_start)
    with pytest.raises(error, match=message):
        PluginRunner(config, "fixture.difypkg", ["--scenario", scenario])
    (process,) = processes
    _assert_stopped(process)


def test_packaging_failure_removes_temporary_directory(
    config: IntegrationConfig, tmp_path: Path
) -> None:
    source = tmp_path / "fail-package"
    source.mkdir()
    with pytest.raises(subprocess.CalledProcessError):
        PluginRunner(config, str(source))
    package = Path((source / "output").read_text(encoding="utf-8"))
    assert not package.parent.exists()


def test_concurrent_context_exits_wait_for_graceful_shutdown(
    config: IntegrationConfig, tmp_path: Path
) -> None:
    gate = tmp_path / "allow-shutdown"
    runner = PluginRunner(
        config,
        str(tmp_path),
        extra_args=["--scenario", "graceful-termination", str(gate)],
    )
    package = Path(runner.plugin_package_path)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(runner.__exit__, None, None, None)
        try:
            while not gate.with_suffix(".started").exists():
                assert not first.done()
                time.sleep(0.01)
            second = executor.submit(runner.__exit__, None, None, None)
            with pytest.raises(TimeoutError):
                second.result(timeout=0.05)
            assert runner.process.poll() is None
        finally:
            gate.touch()
        first.result(timeout=2)
        second.result(timeout=2)
    assert gate.with_suffix(".completed").exists()
    _assert_stopped(runner.process)
    assert not runner._reader.is_alive()
    assert not package.parent.exists()


def test_close_kills_unresponsive_cli(
    config: IntegrationConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run, "_STOP_TIMEOUT", 0.1)
    with PluginRunner(
        config, "fixture.difypkg", ["--scenario", "ignore-termination"]
    ) as runner:
        assert list(_invoke(runner)) == [Payload(value="hello")]
    _assert_stopped(runner.process)

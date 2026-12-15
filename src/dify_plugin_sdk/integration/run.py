import logging
import subprocess  # ruff: ignore[suspicious-subprocess-import]
from collections.abc import Generator
from contextlib import AbstractContextManager, ExitStack, suppress
from pathlib import Path
from queue import SimpleQueue
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread, current_thread
from typing import IO, Any, cast
from uuid import uuid4

from pydantic import BaseModel, Field, ValidationError

from .config import IntegrationConfig

logger = logging.getLogger(__name__)
_START_TIMEOUT = 30
_STOP_TIMEOUT = 5


class PluginStoppedError(Exception):
    """The CLI stopped before the invocation completed."""


class _Request[T: BaseModel](BaseModel):
    invoke_id: str
    type: str = Field(min_length=1)
    action: str = Field(min_length=1)
    request: T


class _Response(BaseModel):
    invoke_id: str
    type: str
    response: dict[str, Any]


class PluginRunner(AbstractContextManager["PluginRunner"]):
    """Run a source directory or .difypkg with the CLI in a synchronous context."""

    def __init__(
        self,
        config: IntegrationConfig,
        plugin_package_path: str,
        extra_args: list[str] | None = None,
    ) -> None:
        self._resources = ExitStack()
        self._close_lock = Lock()
        self._write_lock = Lock()
        self._pending_lock = Lock()
        self._pending: dict[str, SimpleQueue[_Response | Exception]] = {}
        self._error: Exception | None = None
        self._ready = Event()
        self._reader = Thread(target=self._read)
        self.plugin_package_path = plugin_package_path
        cli = config.dify_cli_path
        try:  # ruff: ignore[too-many-statements-in-try-clause]
            if Path(plugin_package_path).is_dir():
                directory = self._resources.enter_context(TemporaryDirectory())
                self.plugin_package_path = str(Path(directory) / "plugin.difypkg")
                subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]
                    [
                        cli,
                        "plugin",
                        "package",
                        plugin_package_path,
                        "-o",
                        self.plugin_package_path,
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                )

            self.process = self._resources.enter_context(
                subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true]
                    [
                        cli,
                        "plugin",
                        "run",
                        self.plugin_package_path,
                        "--response-format",
                        "json",
                        *(extra_args or []),
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            )
            self._resources.callback(self._terminate)
            self._reader.start()
            if not self._ready.wait(_START_TIMEOUT):
                msg = f"Plugin failed to start within {_START_TIMEOUT} seconds"
                raise TimeoutError(msg)
            if self._error is not None:
                raise self._error
        except BaseException:
            self._close()
            raise

    def _terminate(self) -> None:
        self.process.terminate()
        try:
            self.process.wait(timeout=_STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.process.kill()

    def _close(self, error: Exception | None = None) -> None:
        with self._close_lock:
            if self._error is None:
                with self._pending_lock:
                    self._error = error or PluginStoppedError()
                    self._ready.set()
                    for queue in self._pending.values():
                        queue.put(error or PluginStoppedError())
                # Popen closes buffered stdin by retrying a failed flush.
                with suppress(BrokenPipeError):
                    self._resources.close()
        # The reader also closes on EOF, so join it outside the cleanup lock.
        if self._reader.ident is not None and current_thread() is not self._reader:
            self._reader.join()

    def __exit__(self, *_exc: object) -> None:
        self._close()

    def _read(self) -> None:
        try:
            for line in cast(IO[bytes], self.process.stdout):
                self._publish(line)
        except Exception as error:
            self._close(error)
        else:
            self._close()

    def _publish(self, line: bytes) -> None:
        try:
            message = _Response.model_validate_json(line)
        except ValidationError:
            logger.warning("Ignoring malformed CLI output")
            return
        if message.invoke_id:
            with self._pending_lock:
                if queue := self._pending.get(message.invoke_id):
                    queue.put(message)
        elif message.type == "plugin_ready":
            self._ready.set()
        elif message.type == "error":
            raise ValueError(message.response)
        elif message.type == "info":
            logger.info("%s", message.response)

    def invoke[R: BaseModel](
        self,
        access_type: str,
        access_action: str,
        payload: BaseModel,
        response_type: type[R],
    ) -> Generator[R]:
        request = _Request(
            invoke_id=uuid4().hex,
            type=access_type,
            action=access_action,
            request=payload,
        )
        data = request.model_dump_json(by_alias=True).encode() + b"\n"
        queue = SimpleQueue[_Response | Exception]()
        with self._pending_lock:
            if self._error is not None:
                raise PluginStoppedError
            self._pending[request.invoke_id] = queue
        try:
            stdin = cast(IO[bytes], self.process.stdin)
            try:
                with self._write_lock:
                    stdin.write(data)
                    stdin.flush()
            except (OSError, ValueError) as error:
                self._close()
                raise PluginStoppedError from error
            while True:
                message = queue.get()
                if isinstance(message, Exception):
                    raise message
                if message.type == "plugin_invoke_end":
                    return
                if message.type == "error":
                    raise ValueError(message.response)
                if message.type != "plugin_response":
                    msg = "Invalid response type"
                    raise ValueError(msg)
                yield response_type.model_validate(message.response)
        finally:
            with self._pending_lock:
                del self._pending[request.invoke_id]

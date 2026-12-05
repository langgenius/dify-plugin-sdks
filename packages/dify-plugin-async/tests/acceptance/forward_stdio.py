"""Exercise an installed plugin using its normal stdio entrypoint."""

import asyncio
import json
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryFile


async def _read(process: asyncio.subprocess.Process) -> dict:
    assert process.stdout
    while line := await process.stdout.readline():
        if line.strip():
            return json.loads(line)
    msg = "Plugin closed stdout before completing its response"
    raise EOFError(msg)


async def _drain_stdout(process: asyncio.subprocess.Process, *, release: bool) -> None:
    assert process.stdin
    assert process.stdout
    async with asyncio.timeout(5):
        process.stdin.close()
        await process.stdin.wait_closed()
        # The 0.11.1 heartbeat thread stays alive after EOF on stdin.
        if release and process.returncode is None:
            process.terminate()
        async for line in process.stdout:
            if line.strip():
                frame = json.loads(line)
                assert frame["event"] in {"log", "heartbeat"}, frame
        status = await process.wait()
        if not release:
            assert status == 0, f"Plugin exited with status {status}"


@asynccontextmanager
async def plugin_process(
    python: Path, directory: Path, *, release: bool | None = None
) -> AsyncGenerator[tuple[asyncio.subprocess.Process, dict]]:
    assert python.is_absolute(), python
    if release is None:
        release = str(python) == os.getenv("DIFY_TEST_RELEASE_PYTHON")
    with TemporaryFile() as errors:
        process = await asyncio.create_subprocess_exec(
            str(python),
            "-Esu",
            "main.py",
            cwd=directory,
            env={**os.environ, "INSTALL_METHOD": "local"},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=errors,
            limit=5 << 20,
        )
        try:
            manifest = await startup(process)
            yield process, manifest
            await _drain_stdout(process, release=release)
        except Exception as exc:
            errors.seek(0)
            exc.add_note(errors.read().decode(errors="replace")[-4000:])
            raise
        finally:
            if process.returncode is None:
                process.terminate()
            try:
                async with asyncio.timeout(5):
                    await process.wait()
            except TimeoutError:
                process.kill()
                await process.wait()


async def invoke(
    process: asyncio.subprocess.Process, request: dict, session_id: str
) -> list[dict]:
    assert process.stdin
    envelope = {"session_id": session_id, "event": "request", "data": request}
    process.stdin.write(json.dumps(envelope).encode() + b"\n")
    frames = []
    async with asyncio.timeout(30):
        await process.stdin.drain()
        while True:
            frame = await _read(process)
            if frame["event"] in {"log", "heartbeat"}:
                continue
            assert frame["event"] == "session", frame
            assert frame["session_id"] == session_id, frame
            frames.append(frame["data"])
            if frame["data"]["type"] == "end":
                return frames


async def startup(process: asyncio.subprocess.Process) -> dict:
    async with asyncio.timeout(30):
        manifest = await _read(process)
        assert manifest.get("type") == "plugin", manifest
        while (frame := await _read(process))["event"] != "heartbeat":
            assert frame["event"] == "log", frame
    return manifest

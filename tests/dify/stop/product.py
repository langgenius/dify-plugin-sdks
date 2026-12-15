"""Observe a published workflow, its peer and its upstream socket across public stop."""

import argparse
import asyncio
import json
import os
import sys
from dataclasses import dataclass, field
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

import httpx2

from ..workflow import login, publish


@dataclass
class Upstream:
    middle: tuple[str, ...]
    progressed: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    closed: asyncio.Event = field(default_factory=asyncio.Event)
    marks: dict = field(default_factory=dict)

    async def serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        lines = [f"{part}\n".encode() for part in ("begin", *self.middle, "end")]
        length = sum(map(len, lines))
        header = f"HTTP/1.1 200 OK\r\nContent-Length: {length}\r\n\r\n".encode()
        writer.write(header + lines[0])
        await writer.drain()
        self.marks["upstream_first_write"] = monotonic()
        eof = asyncio.create_task(reader.read(1))
        release = asyncio.create_task(self.release.wait())
        try:
            for index, line in enumerate(lines[1:-1]):
                await asyncio.sleep(1)
                writer.write(line)
                await writer.drain()
                self.marks[f"upstream_progress_{index}"] = monotonic()
            self.progressed.set()
            await asyncio.wait((eof, release), return_when=asyncio.FIRST_COMPLETED)
            if not eof.done():
                writer.write(lines[-1])
                await writer.drain()
            assert await eof == b""
            self.marks["upstream_peer_eof"] = monotonic()
            self.closed.set()
        finally:
            for task in (release, eof):
                task.cancel()
            await asyncio.gather(release, eof, return_exceptions=True)


async def sse(
    api: httpx2.AsyncClient,
    token: str,
    key: str,
    frames: list,
    marks: dict,
    first_chunk: asyncio.Event,
) -> None:
    async with api.stream(
        "POST",
        "/v1/workflows/run",
        headers={"Authorization": f"Bearer {token}"},
        json={"inputs": {"key": key}, "user": key, "response_mode": "streaming"},
    ) as response:
        response.raise_for_status()
        assert "text/event-stream" in response.headers["content-type"]
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            event = json.loads(line.removeprefix("data:"))
            if event["event"] == "ping":
                continue
            frames.append(event)
            if event["event"] in {"workflow_started", "workflow_finished"}:
                marks[event["event"]] = monotonic()
            elif event["event"] == "node_started":
                marks[f"node_started_{event['data']['node_id']}"] = monotonic()
            elif event["event"] == "text_chunk" and event["data"]["text"]:
                part = event["data"]["text"]
                marks[f"public_{part}"] = monotonic()
                if part == "begin":
                    first_chunk.set()
    marks["stream_eof"] = monotonic()


async def peer(api: httpx2.AsyncClient, token: str, key: str) -> None:
    response = await api.post(
        "/v1/workflows/run",
        headers={"Authorization": f"Bearer {token}"},
        json={"inputs": {"key": key}, "user": key, "response_mode": "blocking"},
    )
    response.raise_for_status()
    data = response.json()["data"]
    assert data["status"] == "succeeded", data
    assert data["outputs"] == {"result": key}, data


async def observe(
    api: httpx2.AsyncClient,
    token: str,
    key: str,
    upstream: Upstream,
    mode: str,
    hold: float,
) -> dict:
    marks = upstream.marks
    frames = []
    headers = {"Authorization": f"Bearer {token}"}
    marks["start"] = monotonic()
    async with asyncio.TaskGroup() as group:
        first = asyncio.Event()
        front = group.create_task(sse(api, token, key, frames, marks, first))
        ready = group.create_task(first.wait())
        try:
            await asyncio.wait((ready, front), return_when=asyncio.FIRST_COMPLETED)
            assert ready.done(), frames
            task_id = frames[0]["task_id"]
            run_id = frames[0]["workflow_run_id"]
            if mode == "stop":
                marks["stop_sent"] = monotonic()
                ack = await api.post(
                    f"/v1/workflows/tasks/{task_id}/stop",
                    headers=headers,
                    json={"user": key},
                )
                ack.raise_for_status()
                assert ack.status_code == 200
                assert ack.json() == {"result": "success"}, ack.text
                marks["stop_ack"] = monotonic()
            elif mode == "disconnect":
                marks["client_disconnect"] = monotonic()
                front.cancel()
                (result,) = await asyncio.gather(front, return_exceptions=True)
                assert isinstance(result, asyncio.CancelledError), result

            async def concurrent_peer() -> None:
                await peer(api, token, "peer-" + uuid4().hex)
                marks["peer_finished"] = monotonic()

            peer_request = group.create_task(concurrent_peer())
            await asyncio.gather(upstream.progressed.wait(), asyncio.sleep(hold))
            await peer_request
            if mode == "stop":
                await front
            interim = await api.get(f"/v1/workflows/run/{run_id}", headers=headers)
            interim.raise_for_status()
            marks["upstream_released"] = monotonic()
            early = {
                "front_ended": front.done(),
                "upstream_closed": upstream.closed.is_set(),
                "peer_completed": "peer_finished" in marks,
                "persisted_status": interim.json()["status"],
            }
        finally:
            upstream.release.set()
            ready.cancel()
    await upstream.closed.wait()
    assert frames[0]["event"] == "workflow_started", frames[0]
    assert all(
        e["task_id"] == task_id and e["workflow_run_id"] == run_id for e in frames
    )
    terminals = [e for e in frames if e["event"] == "workflow_finished"]
    while True:
        detail = await api.get(f"/v1/workflows/run/{run_id}", headers=headers)
        detail.raise_for_status()
        saved = detail.json()
        if saved["status"] != "running":
            break
        await asyncio.sleep(0.1)
    assert saved["id"] == run_id, saved
    if mode == "disconnect":
        assert not terminals, frames
    else:
        assert len(terminals) == 1, frames
        assert frames[-1] is terminals[0], frames
        result = terminals[0]["data"]
        assert saved["status"] == result["status"], (saved, result)
        assert saved["outputs"] == (result["outputs"] or {})
        assert saved["error"] == result["error"]
    if mode == "stop":
        assert saved["status"] == "stopped", saved
        assert saved["outputs"] == {}, saved
    else:
        assert saved["status"] == "succeeded", saved
        assert saved["outputs"] == {
            "result": "".join(("begin", *upstream.middle, "end"))
        }, saved
    chunks = [event["data"] for event in frames if event["event"] == "text_chunk"]
    expected = saved["outputs"]["result"] if mode == "complete" else "begin"
    assert "".join(chunk["text"] for chunk in chunks) == expected
    await peer(api, token, "after-" + uuid4().hex)
    return {
        "status": saved["status"],
        "outputs": saved["outputs"],
        "error": saved["error"],
        "chunks": chunks,
        "trace": [
            (event["event"], event["data"].get("node_id"), event["data"].get("status"))
            for event in frames
        ],
        "during_hold": early,
        "milliseconds_from_start": {
            name: round((at - marks["start"]) * 1000, 1) for name, at in marks.items()
        },
    }


async def compare(url: str, vendor: str, hold: float) -> dict:
    pending = {}

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            path = header.split(b" ", 2)[1].decode().removeprefix("/")
            upstream = pending.get(path)
            if upstream is None:
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
            else:
                await upstream.serve(reader, writer)
        finally:
            writer.close()
            await writer.wait_closed()

    endpoint = urlsplit(vendor)
    server = await asyncio.start_server(serve, endpoint.hostname, endpoint.port)
    rows = {}
    async with (
        server,
        httpx2.AsyncClient(base_url=url, timeout=60, trust_env=False) as api,
    ):
        with httpx2.Client(base_url=url, timeout=60, trust_env=False) as console:
            login(console)
            tokens = {
                name: publish(console, f"sdk_tests/{name}_stop/store", "read")
                for name in ("sync", "async")
            }
        for name, token in tokens.items():
            rows[name] = {}
            for mode in ("complete", "stop", "disconnect"):
                key = "slow-" + uuid4().hex
                pending[key] = Upstream(
                    ("part0", "part1", "part2") if mode == "complete" else ()
                )
                try:
                    async with asyncio.timeout(50):
                        row = await observe(api, token, key, pending[key], mode, hold)
                finally:
                    pending.pop(key).release.set()
                rows[name][mode] = row
    for mode in rows["sync"]:
        for field_name in ("status", "error", "outputs", "chunks", "trace"):
            assert rows["sync"][mode][field_name] == rows["async"][mode][field_name]
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("vendor_url")
    parser.add_argument("--hold", type=float, default=1)
    args = parser.parse_args()
    result = asyncio.run(compare(os.environ["API_URL"], args.vendor_url, args.hold))
    sys.stdout.write(json.dumps(result, indent=2) + "\n")

"""Compare interleaved tool streams over real plugin stdin and stdout on Linux."""

import argparse
import asyncio
import json
import os
import statistics
import sys
from collections import Counter
from pathlib import Path
from time import monotonic

from ...wire import call, receive, send


def snapshot(pid: int) -> dict:
    proc = Path(f"/proc/{pid}")
    memory = next(
        line.split()[1]
        for line in (proc / "status").read_text().splitlines()
        if line.startswith("VmRSS:")
    )
    return {"rss_kib": int(memory), "open_fds": len(list((proc / "fd").iterdir()))}


def distribution(values: list[float]) -> dict:
    quantiles = statistics.quantiles(values, n=100, method="inclusive")
    return {
        name: round(1000 * value, 2)
        for name, value in (
            ("p50_ms", statistics.median(values)),
            ("p95_ms", quantiles[94]),
            ("p99_ms", quantiles[98]),
            ("max_ms", max(values)),
        )
    }


async def exercise(
    process: asyncio.subprocess.Process, sessions: int, concurrency: int
) -> dict:
    while (await receive(process)).get("event") != "heartbeat":
        pass
    await send(process, call("warm", key="warm"))
    while (await receive(process)).get("data", {}).get("type") != "end":
        pass
    start = monotonic()
    before = snapshot(process.pid)
    submitted = 0
    long_key = "long-stream"
    live = {long_key: [start, 0]}
    long_seconds = []
    first = []
    last = []
    frames = Counter()
    inflight = peak = 0

    async def submit() -> None:
        nonlocal submitted
        key = f"load-{submitted}"
        submitted += 1
        live[key] = [monotonic(), 0]
        await send(process, call(key, key=key))

    await send(process, call(long_key, key=long_key))
    for _ in range(min(sessions, concurrency - 1)):
        await submit()
    while live:
        frame = await receive(process)
        if frame.get("event") == "heartbeat":
            continue
        key = frame["session_id"]
        received = monotonic()
        started, index = live[key]
        assert frame["event"] == "session", frame
        message = frame["data"]
        frames[message["type"]] += 1
        if message["type"] == "stream":
            assert index < 5
            assert message == {
                "type": "stream",
                "data": {
                    "type": "text",
                    "message": {"text": f"{key}:{index}"},
                    "meta": None,
                },
            }, message
            if key == long_key:
                long_seconds.append(received - started)
            if index == 0:
                if key != long_key:
                    first.append(received - started)
                inflight += 1
                peak = max(inflight, peak)
            live[key][1] += 1
        else:
            assert message == {"type": "end", "data": {}}, message
            assert index == 5
            del live[key]
            inflight -= 1
            if key != long_key:
                last.append(received - started)
            if submitted < sessions:
                await submit()
    elapsed = monotonic() - start
    await send(process, call("after-load", key="after-load"))
    followup = []
    while True:
        frame = await receive(process)
        if frame.get("event") == "heartbeat":
            continue
        assert frame["session_id"] == "after-load", frame
        followup.append(frame["data"])
        if followup[-1]["type"] == "end":
            break
    assert [item["type"] for item in followup] == ["stream", "end"]
    assert followup[0]["data"]["message"]["text"] == "after-load"
    assert peak > 1
    assert len(first) == len(last) == sessions
    assert frames == {"stream": 5 * (sessions + 1), "end": sessions + 1}
    assert len(long_seconds) == 5
    assert long_seconds[-1] > 1  # MAX_REQUEST_TIMEOUT in this stdio run.
    return {
        "short_sessions": sessions,
        "long_stream_seconds": [round(value, 3) for value in long_seconds],
        "peak_interleaved": peak,
        "frames": dict(frames),
        "seconds": round(elapsed, 3),
        "requests_per_second": round((sessions + 1) / elapsed, 2),
        "first": distribution(first),
        "end": distribution(last),
        "before": before,
        "after": snapshot(process.pid),
    }


async def probe(
    fixtures: Path, sdk: str, python: Path, sessions: int, concurrency: int
) -> dict:
    process = await asyncio.create_subprocess_exec(
        python,
        "-m",
        "actions",
        cwd=fixtures / f"{sdk}_stop",
        env={
            **os.environ,
            "MAX_WORKER": "64",
            "MAX_REQUEST_TIMEOUT": "1",
            "HEARTBEAT_INTERVAL": "90",
        },
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        report = await exercise(process, sessions, concurrency)
    finally:
        assert process.stdin
        process.stdin.close()
        try:
            async with asyncio.timeout(2):
                await process.wait()
            exit_mode = "stdin_eof"
        except TimeoutError:
            process.kill()
            await process.wait()
            exit_mode = "observer_killed_after_2s"
    if sdk == "async" and process.returncode != 0:
        msg = f"Async plugin exited with {process.returncode} ({exit_mode})"
        raise RuntimeError(msg)
    return {**report, "process_exit": exit_mode, "exit_code": process.returncode}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("release_python", type=Path)
    parser.add_argument("candidate_python", type=Path)
    parser.add_argument("--sessions", type=int, default=768)
    parser.add_argument("--concurrency", type=int, default=32)
    args = parser.parse_args()
    for name, executable in (
        ("sync", args.release_python),
        ("async", args.candidate_python),
    ):
        row = asyncio.run(
            probe(
                args.fixtures.resolve(),
                name,
                executable.absolute(),
                args.sessions,
                args.concurrency,
            )
        )
        sys.stdout.write(json.dumps({name: row}) + "\n")
        sys.stdout.flush()

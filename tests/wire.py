import asyncio
import json


async def receive(process: asyncio.subprocess.Process) -> dict:
    assert process.stdout
    async with asyncio.timeout(5):
        while line := await process.stdout.readline():
            if line.strip():
                return json.loads(line)
    msg = "Plugin process closed stdout"
    raise EOFError(msg)


async def startup(process: asyncio.subprocess.Process, *messages: str) -> dict:
    manifest = await receive(process)
    for message in messages:
        frame = await receive(process)
        timestamp = frame["data"].pop("timestamp")
        assert isinstance(timestamp, float)
        assert timestamp > 0
        assert frame == {"event": "log", "data": {"level": "INFO", "message": message}}
    assert await receive(process) == {
        "event": "heartbeat",
        "session_id": None,
        "data": {},
    }
    return manifest


async def send(process: asyncio.subprocess.Process, *frames: dict) -> None:
    assert process.stdin
    for frame in frames:
        process.stdin.write(json.dumps(frame, ensure_ascii=False).encode() + b"\n")
    await process.stdin.drain()


def call(session_id: str, **params: object) -> dict:
    return {
        "session_id": session_id,
        "event": "request",
        "data": {
            "type": "tool",
            "action": "invoke_tool",
            "user_id": "user",
            "provider": "store",
            "tool": "lookup",
            "credentials": {},
            "tool_parameters": params,
        },
    }


def reply(session_id: str, backwards_id: str, data: dict | None = None) -> dict:
    return {
        "event": "backwards_response",
        "session_id": session_id,
        "data": {
            "backwards_request_id": backwards_id,
            "event": "response" if data is not None else "end",
            "message": "",
            "data": data,
        },
    }


async def results(
    process: asyncio.subprocess.Process, *sessions: str
) -> dict[str, list[dict]]:
    output: dict[str, list[dict]] = {key: [] for key in sessions}
    ended = set()
    while len(ended) < len(sessions):
        frame = await receive(process)
        key = frame["session_id"]
        assert frame["event"] == "session"
        assert key in output
        assert key not in ended
        output[key].append(frame["data"])
        if frame["data"]["type"] == "end":
            ended.add(key)
    return output

"""Emulate the CLI JSON boundary for PluginRunner process tests."""

import json
import os
import signal
import sys
import time
from pathlib import Path
from types import FrameType
from typing import Any, TextIO


def emit(
    event: str,
    invoke_id: str = "",
    response: dict[str, Any] | None = None,
    output: TextIO = sys.stdout,
) -> None:
    output.write(
        json.dumps({"invoke_id": invoke_id, "type": event, "response": response or {}})
        + "\n"
    )
    output.flush()


def respond(request: dict[str, Any]) -> None:
    emit("plugin_response", request["invoke_id"], request["request"])
    emit("plugin_invoke_end", request["invoke_id"], {"info": "plugin invoke end"})


def main() -> None:
    if sys.argv[1:] == ["version"]:
        sys.stdout.write("0.1.0\n")
        return
    if sys.argv[1:3] == ["plugin", "package"]:
        assert sys.argv[4] == "-o"
        if Path(sys.argv[3]).name == "fail-package":
            Path(sys.argv[3], "output").write_text(sys.argv[5], encoding="utf-8")
            sys.stderr.write("package failed\n")
            raise SystemExit(1)
        Path(sys.argv[5]).write_bytes(b"local fixture package")
        return

    assert sys.argv[1:3] == ["plugin", "run"]
    assert sys.argv[4:6] == ["--response-format", "json"]
    scenario = sys.argv[7] if sys.argv[6:7] == ["--scenario"] else "echo"
    if scenario == "exit-before-ready":
        return
    if scenario == "error-before-ready":
        emit("error", response={"error": "startup failed"})
        # The runner must reap a CLI that reports an error but stays alive.
        signal.pause()
        return
    if scenario == "graceful-termination":
        gate = Path(sys.argv[8])

        def shutdown(_signal: int, _frame: FrameType | None) -> None:
            gate.with_suffix(".started").touch()
            while not gate.exists():
                time.sleep(0.01)
            gate.with_suffix(".completed").touch()
            raise SystemExit

        signal.signal(signal.SIGTERM, shutdown)
    if scenario == "never-ready":
        sys.stdin.read()
        return
    if scenario == "ignore-termination":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    emit("plugin_ready", response={"info": "plugin loaded"})
    if scenario in {"stderr", "stderr-error"}:
        event = "error" if scenario == "stderr-error" else "info"
        emit(event, response={"info": "x" * 200_000}, output=sys.stderr)

    pending = []
    for line in sys.stdin:
        request = json.loads(line)
        if scenario == "exit-on-invoke":
            return
        if scenario == "error-on-invoke":
            # The CLI emits no end frame when invocation setup fails.
            emit("error", request["invoke_id"], {"error": "invocation failed"})
        elif scenario == "record-request":
            emit("plugin_response", request["invoke_id"], request)
            emit(
                "plugin_invoke_end", request["invoke_id"], {"info": "plugin invoke end"}
            )
        elif scenario == "invalid-response":
            emit("info", request["invoke_id"])
        elif scenario == "mixed":
            sys.stdout.write("\nnot json\n")
            emit("info", response={"info": "fixture log"})
            emit("unknown")
            emit("plugin_response", "unknown-invocation", {"value": "ignored"})
            respond(request)
        elif scenario == "closed-input":
            os.close(sys.stdin.fileno())
            emit("plugin_response", request["invoke_id"], request["request"])
            signal.pause()
        elif scenario == "no-response":
            emit("plugin_response", request["invoke_id"], request["request"])
        elif scenario == "reverse":
            pending.append(request)
            if len(pending) == 2:
                for item in reversed(pending):
                    emit("plugin_response", item["invoke_id"], item["request"])
                for item in pending:
                    respond(item)
                pending.clear()
        else:
            respond(request)


if __name__ == "__main__":
    main()

import json
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest

from .acceptance.forward_stdio import invoke, plugin_process


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("duplicate", "status", "error"),
    [(False, 0, None), (True, 0, "final-action"), (False, 1, "status 1")],
)
async def test_output_after_stdin_closes(
    tmp_path: Path, status: int, error: str | None, *, duplicate: bool
) -> None:
    end = {"type": "end", "data": {}}
    frame = {"event": "session", "session_id": "final-action", "data": end}
    tail = [{"event": "log"}, {"event": "heartbeat"}]
    if duplicate:
        tail.append(frame)
    (tmp_path / "main.py").write_text(
        "import sys\n"
        'print(\'{"type":"plugin"}\')\n'
        'print(\'{"event":"heartbeat"}\')\n'
        "sys.stdin.readline()\n"
        f"print({json.dumps(frame)!r})\n"
        "sys.stdin.read()\n"
        + "".join(f"print({json.dumps(event)!r})\n" for event in tail)
        + f"sys.exit({status})\n"
    )
    check = pytest.raises(AssertionError, match=error) if error else nullcontext()
    with check:
        async with plugin_process(Path(sys.executable), tmp_path, release=False) as (
            process,
            _,
        ):
            assert await invoke(process, {}, "final-action") == [end]

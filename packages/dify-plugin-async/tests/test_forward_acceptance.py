import json
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest

from .acceptance.forward_actions import check_case, prepare, validate_cases
from .acceptance.forward_stdio import invoke, plugin_process


def test_extra_cases_cannot_replace_a_route_or_reuse_a_case_id() -> None:
    legacy = [
        {"request": {"type": kind, "action": str(i), "user_id": "test"}}
        for kind in ("tool", "model")
        for i in range(19)
    ]
    extra = {"case_id": "empty", "request": legacy[0]["request"]}
    validate_cases([*legacy, extra])
    with pytest.raises(AssertionError, match="38 routes"):
        validate_cases([*legacy[:-1], extra])
    duplicate = {"case_id": "empty", "request": legacy[1]["request"]}
    with pytest.raises(AssertionError, match="Duplicate case ID"):
        validate_cases([*legacy, extra, duplicate])


@pytest.mark.anyio
async def test_replay_checks_missing_fields_and_result_types(tmp_path: Path) -> None:
    plugin = tmp_path / "contract"
    prepare(plugin, native=True)
    request = {
        "type": "model",
        "action": "get_llm_num_tokens",
        "user_id": "test",
        "provider": "contract_models",
        "model_type": "llm",
        "model": "echo",
        "credentials": {},
    }
    case = {
        "case_id": "empty",
        "request": {**request, "prompt_messages": [], "tools": None},
        "invalid_request": {**request, "prompt_messages": []},
        "missing": ["tools"],
        "error_type": "ValidationError",
        "expected": [{"num_tokens": 0}],
        "output": [{"num_tokens": 0}],
    }
    async with plugin_process(Path(sys.executable), plugin, release=False) as (
        child,
        _,
    ):
        await check_case(child, case, record=False)
        swapped = {
            **case,
            "case_id": "swapped",
            "invalid_request": {**request, "tools": None},
        }
        with pytest.raises(AssertionError, match="prompt_messages"):
            await check_case(child, swapped, record=False)
        wrong_type = {**case, "case_id": "boolean", "expected": [{"num_tokens": False}]}
        with pytest.raises(AssertionError, match="False"):
            await check_case(child, wrong_type, record=False)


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

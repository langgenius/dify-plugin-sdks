import sys
from pathlib import Path

import pytest

from .acceptance.forward_actions import (
    cases,
    check_case,
    exercise,
    prepare,
    validate_cases,
)
from .acceptance.forward_stdio import plugin_process


@pytest.mark.anyio
async def test_sync_matches_async_forward_actions(tmp_path: Path) -> None:
    python = Path(sys.executable)
    reference = tmp_path / "async"
    candidate = tmp_path / "sync"
    prepare(reference, native=True)
    prepare(candidate, native=True, sync=True)
    requests = cases()
    validate_cases(requests)
    assert len(requests) == 40
    async with plugin_process(python, reference, release=False) as (process, _):
        for case in requests:
            await check_case(process, case, record=True)
    await exercise(python, candidate, requests, record=False)

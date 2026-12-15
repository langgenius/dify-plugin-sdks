# Workflow stop and concurrent streams

Run from the SDK repository root against a disposable Dify workspace.
The `sync_stop` fixture uses `dify-plugin==0.11.1` and `async_stop` uses the local `dify-plugin-sdk` wheel.
Set `DAEMON_REPO` to a daemon checkout, `PACKAGES` to the directory from `tests/daemon/check.py --package-dir`, and `FIXTURES` to a new directory.
Set `VENDOR_URL` to an HTTP host and port on the test host's private interface that the daemon can reach.
The probe binds that address and controls when each response line is sent.

```bash
uv run --python 3.12 python -m tests.dify.stop.prepare "$DAEMON_REPO" "$PACKAGES" "$FIXTURES" "$VENDOR_URL"
uv sync --locked --no-dev --python 3.12 --project "$FIXTURES/sync_stop"
uv sync --locked --no-dev --python 3.12 --project "$FIXTURES/async_stop"
uv run python -m tests.dify.stop.load "$FIXTURES" "$FIXTURES/sync_stop/.venv/bin/python" "$FIXTURES/async_stop/.venv/bin/python"
```

The Linux stdio probe checks every frame for 768 short tool calls and one slower call while keeping up to 32 requests in flight.
It sets `MAX_REQUEST_TIMEOUT=1` and checks that the slower stdio call delivers five chunks over two seconds.
The JSON output includes latency percentiles, throughput, memory, open file descriptors and process exit after stdin closes.

Install both generated `.difypkg` files in the same workspace using `tests/dify/install.py` in Dify's configured API environment.
Set `API_URL`, `SETUP_EMAIL` and `SETUP_PASSWORD` for the console account that owns that workspace.

```bash
uv run python -m tests.dify.stop.product "$VENDOR_URL"
```

The product probe publishes a workflow per SDK and runs each to completion, through the task stop endpoint, and through a client disconnect.
It compares public SSE order and chunk contents, the persisted run status and output, concurrent peer requests, and the time when the upstream socket receives EOF.
Observed times correspond to the selected host and workload.

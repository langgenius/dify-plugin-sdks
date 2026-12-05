# Dify product tests

The tests run Dify 1.20.0's API and Celery worker, plugin daemon 0.6.15 in local mode, PostgreSQL 15 and Redis 6.
The [Compose file](compose.yaml) pins the Linux amd64 manifest digest for each official image.
The API and worker share the same image and file storage.
The daemon installs the unsigned test archives in its own volume.
Each project has its own network, volumes, credentials and loopback ports.

## Start a workspace

Run these commands from the SDK repository root with Bash, Python 3.12+, Podman and `podman-compose` 1.6.
The volume option `:U` gives the plugin and API processes access to their dedicated storage.

```bash
suite="$PWD/packages/dify-plugin-async/tests/dify"
run_dir=$(mktemp -d)
python3 "$suite/stack.py" prepare "$run_dir/host.env"
set -a
. "$run_dir/host.env"
set +a
stack() {
    podman-compose --env-file "$run_dir/host.env" -f "$suite/compose.yaml" -p "$COMPOSE_PROJECT_NAME" "$@"
}

wait_for_stores() {
    local attempt
    for attempt in {1..90}; do
        if stack exec -T db pg_isready -h 127.0.0.1 -U postgres -d dify >/dev/null &&
           [ "$(stack exec -T redis sh -c 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli ping')" = "PONG" ]; then
            return 0
        fi
        sleep 1
    done
    return 1
}

stack up -d db redis
wait_for_stores && stack up -d daemon api worker
python3 "$suite/stack.py" bootstrap "$run_dir/host.env"
```

`prepare` creates a new mode-0600 file and refuses to overwrite an existing one.
`bootstrap` waits for database migration, creates the test administrator through the console API and can be rerun.
Keep the generated directory to resume this same project.
In a fresh shell, set `suite` and `run_dir` to their existing paths, load the file, and define `stack` and `wait_for_stores` as above.

```bash
curl --noproxy '*' -fsS "$API_URL/health"
curl --noproxy '*' -fsS "$API_URL/console/api/setup"
curl --noproxy '*' -fsS "$PLUGIN_DAEMON_URL/health/check"
stack exec -T worker celery -A celery_entrypoint.celery inspect ping --timeout=5
```

The API reports `status=ok` and version `1.20.0`.
The setup endpoint reports `step=finished` after creating the workspace.
The daemon reports `status=ok`, `platform=local` and version `14d714820d475075e15bd8dae605d61298382213`.
The worker answers `pong` through its Redis broker.
The host can connect to PostgreSQL at `$DB_HOST:$DB_PORT` and Redis at `$REDIS_HOST:$REDIS_PORT` using the credentials in `host.env`.
The API and worker use database `dify`.
The daemon migration creates `dify_plugin`.

## Install and invoke plugins

Fetch the matching Dify and daemon tags into the temporary workspace and use Go and uv to build the plugin archives.
The Python product client runs in the Dify API environment.
The SDK subprocesses run in environments created by the daemon.

```bash
git clone --depth 1 --branch 1.20.0 https://github.com/langgenius/dify.git "$run_dir/dify"
git clone --depth 1 --branch 0.6.15 https://github.com/langgenius/dify-plugin-daemon.git "$run_dir/daemon"
dify_api="$run_dir/dify/api"
uv sync --locked --no-dev --project "$dify_api"
uv run --locked --project packages/dify-plugin-async python "$suite/../daemon/check.py" \
    "$run_dir/daemon" --package-dir "$run_dir/packages"

tenant_a=$(stack exec -T db psql -XqAt -U postgres -d dify -v mail="$SETUP_EMAIL" <<'SQL'
SELECT j.tenant_id FROM tenant_account_joins j JOIN accounts a ON a.id = j.account_id
WHERE j.role = 'owner' AND a.email = :'mail' ORDER BY j.created_at LIMIT 1;
SQL
)
tenant_b=$(stack exec -T db psql -XqAt -U postgres -d dify \
    -c "INSERT INTO tenants(name) VALUES ('SDK test workspace B') RETURNING id")

PYTHONPATH="$dify_api" "$dify_api/.venv/bin/python" "$suite/install.py" "$tenant_a" \
    "$run_dir/packages/"{tool,model,drive,sync_tool}.difypkg
PYTHONPATH="$dify_api" "$dify_api/.venv/bin/python" "$suite/install.py" "$tenant_b" \
    "$run_dir/packages/tool.difypkg"
uv run --locked --project packages/dify-plugin-async python "$suite/tool.py" "$tenant_a" "$tenant_b"
uv run --locked --project packages/dify-plugin-async python "$suite/workflow.py" > "$run_dir/workflow.json"
```

The first workspace belongs to the bootstrapped administrator.
The insert creates a second workspace in the project database for the tenant isolation check.
The Tool test returns the external subject and mapped EndUser IDs.
The workflow test publishes a read app and a write app for each installed SDK in the administrator's workspace.
It saves the complete frames and run details for 12 calls to the public API, and compares event order, intermediate text, outputs and errors.
Use the recorded run IDs to inspect the same executions in PostgreSQL.
The two failed lookups per SDK each have two node rows, and each of the eight successful runs has three.

```bash
run_ids=$(jaq -r '[.[][] | .persisted.id] | join(",")' "$run_dir/workflow.json")
stack exec -T db psql -X -U postgres -d dify -v run_ids="$run_ids" <<'SQL'
SELECT r.id, r.status, r.outputs, r.error,
       array_agg(n.node_id ORDER BY n.index) AS nodes
FROM workflow_runs r JOIN workflow_node_executions n ON n.workflow_run_id = r.id
WHERE r.id = ANY(string_to_array(:'run_ids', ',')::uuid[])
GROUP BY r.id ORDER BY r.id;
SQL
```

## Additional product checks

The stdio tests can compare a local candidate to the published SDK outside the product stack.
From the SDK repository root, install the published SDK in its own environment and select its interpreter for the comparison.

```bash
release_env=$(mktemp -d)
uv venv --python 3.12 "$release_env"
uv pip install --python "$release_env/bin/python" 'dify-plugin==0.11.1'
DIFY_TEST_RELEASE_PYTHON="$release_env/bin/python" just test-async -q
```

| Entry point | Inputs | Coverage |
| --- | --- | --- |
| [zhipuai.py](zhipuai.py) | Workspace UUID with signed Zhipu AI 0.0.37 | Checks the SDK 0.11.0 archive, model schema, bilingual token estimates and credential rejection. [Reproduction steps](zhipuai.md) |
| [drive.py](drive.py) | Workspace, Google Drive fixture, and Dify API/worker | Checks signed file downloads through a published or draft Pipeline. [Drive setup](drive.md) |
| [tool.py](tool.py) | Two workspace UUIDs and optional `--model TENANT PROVIDER MODEL EXPECTED_TEXT` | Per-tenant storage and identity, plus a Tool calling a configured model in streaming and buffered modes. |
| [workflow.py](workflow.py) | Administrator credentials and `API_URL` from `host.env` | Compares public blocking and streaming calls, including a failed storage lookup and a subsequent successful write and read. |
| [upgrade.py](upgrade.py) | A separate workspace and the sync and async Tool archives | Upgrades the same plugin ID and rolls it back, checking actual SDK identity, credentials, storage and time to readiness. [Upgrade steps](upgrade.md) |
| [searxng.py](searxng.py) | Vendor URL and three workspace UUIDs containing the signed, released SDK and candidate variants | Compares typed requests and responses through Dify's product client. [searxng_vendor.py](searxng_vendor.py) takes a port and runs the controlled vendor in the daemon's network namespace. |
| [longcat.py](longcat.py) | Vendor URL and three workspace UUIDs containing the upstream, released SDK and migrated LongCat providers | Compares credentials, model selection, schemas, token estimates, results, prices and ten vendor failures. Checks the parameter rejection returned to Dify by the migrated provider in both streaming and buffered calls. |
| [stop/prepare.py](stop/prepare.py) | Daemon checkout, output directory, vendor URL | Builds the two Tool archives for stop and streaming checks. Run `python -m tests.dify.stop.prepare` from the async package directory. |
| [stop/load.py](stop/load.py) | Fixture directory, released Python, candidate Python, optional `--sessions` and `--concurrency` | Measures interleaved stdio calls to real subprocesses. |

For the optional model check, install the same Tool and the model provider in a third workspace.
Register its credentials with Dify's `ModelProviderService.create_provider_credential` and point the model at your controlled vendor.
A workspace seeded with SQL needs a Dify key pair before saving encrypted provider credentials.
Generate the pair with `libs.rsa.generate_key_pair` in the API container so that the private key lands in the shared app volume and keep its public key in the tenant record.

```bash
uv run --locked --project packages/dify-plugin-async python "$suite/tool.py" "$tenant_a" "$tenant_b" \
    --model "$tenant_c" langgenius/longcat/longcat LongCat-2.0 'hello world'
```

## Compare the official LongCat model

The builder uses the [official LongCat 1.0.2 source](https://github.com/langgenius/dify-official-plugins/tree/009711fe4a3636427dec77f8b912127a73abafbe/models/longcat).
It retains the upstream lock with `dify-plugin==0.10.2` in the first archive, pins `dify-plugin==0.11.1` for the control, and packages the supplied wheel with the [async migration](longcat.patch) for the third workspace.
Use the wheel from your release build for all candidate archives in the same run.

```bash
official="$run_dir/official-plugins"
git init -q "$official"
git -C "$official" fetch --depth 1 https://github.com/langgenius/dify-official-plugins.git \
    009711fe4a3636427dec77f8b912127a73abafbe
uv build --no-sources --wheel --out-dir "$run_dir/wheels" packages/dify-plugin-async
wheel=("$run_dir/wheels/"dify_plugin_async-*.whl)
(
    cd "$suite/../.."
    uv run --locked python -m tests.dify.longcat_packages \
        "$official" "$run_dir/daemon" "${wheel[0]}" "$run_dir/packages"
)
tenant_c=$(stack exec -T db psql -XqAt -U postgres -d dify \
    -c "INSERT INTO tenants(name) VALUES ('SDK test workspace C') RETURNING id")
product_python() {
    env -u PROJECT PYTHONPATH="$dify_api" "$dify_api/.venv/bin/python" "$@"
}
product_python "$suite/install.py" "$tenant_a" "$run_dir/packages/longcat_original.difypkg"
product_python "$suite/install.py" "$tenant_b" "$run_dir/packages/longcat_published.difypkg"
product_python "$suite/install.py" "$tenant_c" "$run_dir/packages/longcat_async.difypkg"
daemon_container=$(podman ps -q --filter "label=io.podman.compose.project=$COMPOSE_PROJECT_NAME" \
    --filter label=com.docker.compose.service=daemon)
podman cp "$suite/longcat_vendor.py" "$daemon_container:/tmp/longcat_vendor.py"
podman exec -d "$daemon_container" python3 /tmp/longcat_vendor.py 38912
product_python "$suite/longcat.py" http://127.0.0.1:38912/api/v1 "$tenant_a" "$tenant_b" "$tenant_c"
```

The daemon starts each installed plugin as a subprocess and its supplier HTTP requests go to the controlled server inside the same container.
The test checks that the SDK 0.11.1 and candidate responses agree after Dify decodes them, including parameter labels, chunk indices, finish reasons and the cost of 1,333 tokens.
When a user sends text with audio and document parts, the vendor receives the supported text and declared tool.
With only the completion count in its response, both SDKs bill 24 prompt and 2 completion tokens for USD 0.0000096 in both streaming and buffered mode.
Eleven counting cases exercise the default and explicit modes, tool declarations, tool history, mixed content and an empty user message against each SDK version's expected GPT-2 estimates.
Offline runs need the GPT-2 vocabulary in the daemon's tiktoken cache.
Both credential and schema actions also reject a request for an embedding model that the plugin does not declare.
It checks the error type and description for HTTP 401, 429 and 503, malformed JSON, malformed SSE, an unfinished stream, a text completion returned by a chat endpoint, vendor error bodies and a dropped connection.

## Stop and resume

```bash
stack stop
stack start db redis
wait_for_stores && stack start daemon api worker
```

`stop` operates on the project named in the generated environment file and preserves its database, plugin archives and app files.
Rerun the health checks after restarting.

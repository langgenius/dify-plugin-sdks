# Online Drive Pipeline acceptance

The test creates a dataset, a draft Pipeline, a published Pipeline and credentials in a disposable workspace.
It calls `POST /v1/datasets/{id}/pipeline/run` in blocking mode for the draft and follows a queued document to the worker for the published version.
It checks the persisted Drive node output, its PostgreSQL `ToolFile` and the exact bytes returned by the signed file preview.
The temporary dataset API key is revoked at the end. [Product test](drive.py)

## Run the async fixture

Start the matching Dify API, Celery worker, daemon, PostgreSQL and Redis and install `drive.difypkg` in a workspace with an owner.
The worker subscribes to `pipeline` and `priority_pipeline`.
Use the API's Python environment, database configuration, signing secret and file storage for the test process. [Product stack and installer](README.md)

With the Compose stack running, execute the following from the repository root.
Set `tenant_a` to the workspace where the plugin is installed and `release` to the Dify tag used by the API and worker.

```bash
release=1.20.0
stack exec -T api env API_URL=http://127.0.0.1:5001 PYTHONPATH=/app/api \
    /app/api/.venv/bin/python - "$tenant_a" "$release" < "$suite/drive.py"
```

For a native deployment, run `python "$suite/drive.py" "$tenant_a" "$release"` with the same environment as the running API and `API_URL` set to its local HTTP address.
The script checks the default download of 1 KiB, 3 MiB plus one byte and 7 MiB, and repeats the 7 MiB request with `chunks=true` saved through Dify's credential service.

## Run the official Google Drive sample

Use the original Marketplace archive of `langgenius/google_drive` 0.1.19, which bundles a lock on `dify-plugin` 0.11.1.
The archive has SHA-256 `f1d58194f0e4a22bfefe75f039012b2b7e9a1a8ec8c7e2bf22b82003dd6b6312`. [Marketplace archive](https://marketplace.dify.ai/api/v1/plugins/langgenius/google_drive/0.1.19/download) · [Official plugin source](https://github.com/langgenius/dify-official-plugins/tree/009711fe4a3636427dec77f8b912127a73abafbe/datasources/google_drive)

The local fixture serves the Google Drive metadata and media APIs at their original hostname using a test CA.
Start it from the repository root on an address the daemon can reach. [Google Drive fixture](google_drive_vendor.py)

```bash
uv run --locked --project packages/dify-plugin-async python "$suite/google_drive_vendor.py" \
    "$run_dir/google-drive-ca.pem" --port 18731
```

For a native daemon on the same host, set `HTTPS_PROXY=http://127.0.0.1:18731` and set `REQUESTS_CA_BUNDLE` to the absolute path of `google-drive-ca.pem` in the daemon's environment before starting it.
For a container daemon, bind the fixture to a reachable private address with `--host`, mount the test CA in the daemon container and use that address and mounted path.
Set `NO_PROXY` for the local Dify services and package registry used during installation so the fixture receives requests for `www.googleapis.com`.
Install the original `.difypkg` in the test tenant and add `--google-fixture` to the command above.
The test stores a local placeholder access token with Dify's credential service and asks the official plugin to download 1 KiB, 3 MiB, 3 MiB plus one byte and 7 MiB.
The external Google OAuth flow is outside this fixture's coverage.

## Observed behavior

| Dify and bundled daemon | Async default, 3 MiB + 1 byte | Async default, 7 MiB | Async with chunks, 7 MiB | Google Drive, 3 MiB + 1 byte and 7 MiB |
| --- | --- | --- | --- | --- |
| 1.17.1 / 0.6.10 | File returned | Explicit size error | Successful node with `file=null` | Successful node with `file=null` |
| 1.18.0 / 0.6.10 | Credential lookup failed | Credential lookup failed | Credential lookup failed | Credential lookup failed |
| 1.19.0 / 0.6.14 | Credential lookup failed | Credential lookup failed | Credential lookup failed | Credential lookup failed |
| 1.20.0 / 0.6.15 | File returned | Explicit size error | File returned | Files returned |

The 1.17.1 Pipeline drops the per-file credential ID and uses the default credential for that provider.
The test selects that credential as the default for each 1.17.1 case.
The 1.18.0 and 1.19.0 Pipeline also drops the supplied ID, and its node passes an empty string to a PostgreSQL UUID lookup.
Both SDKs fail there before the download, including for 1 KiB. [1.18 preprocessing](https://github.com/langgenius/dify/blob/1.18.0/api/core/app/apps/pipeline/pipeline_generator.py#L817) · [1.19 preprocessing](https://github.com/langgenius/dify/blob/1.19.0/api/core/app/apps/pipeline/pipeline_generator.py#L820) · [Node credential selection](https://github.com/langgenius/dify/blob/1.19.0/api/core/workflow/nodes/datasource/datasource_node.py#L112) · [Credential query](https://github.com/langgenius/dify/blob/1.19.0/api/repositories/data_source/credential_repository.py#L290)

For 1.18.0 and 1.19.0 the script also supplies the selected credential directly to the real `DatasourceManager` and follows its call through the installed plugin and daemon.
The async default returns the correct 3 MiB plus one byte file and rejects 7 MiB explicitly.
The confirmed 7 MiB async download and both larger official downloads finish with `file=null` and no `ToolFile`.
Dify 1.20.0 preserves the credential ID and reassembles complete chunks before writing the file. [1.20 Pipeline](https://github.com/langgenius/dify/blob/1.20.0/api/core/app/apps/pipeline/pipeline_generator.py#L895) · [1.20 file consumer](https://github.com/langgenius/dify/blob/1.20.0/api/core/datasource/datasource_manager.py#L185)

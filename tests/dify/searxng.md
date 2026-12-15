# Reproduce the SearXNG migration

The Marketplace archive for `langgenius/searxng` 0.0.12 pins `dify-plugin` 0.9.0 in `uv.lock`.
The plugin's Python files, YAML and assets match [the official source](https://github.com/langgenius/dify-official-plugins/tree/6cbc505258bdf3a82737fb178b0f419af05a8d5e/tools/searxng).
The two locally built archives run the plugin with the published `dify-plugin==0.11.1` and the async API of `dify-plugin-sdk` respectively.
The earlier SearXNG plugin version 0.0.9 pins SDK 0.7.4. [Historical plugin lock](https://github.com/langgenius/dify-official-plugins/blob/1545651314a906e4d4fc13b5c4ee194ba1392127/tools/searxng/uv.lock)

From the SDK repository root, build the archives with the daemon's `dify` CLI, `uv` and `curl` installed.

```bash
repo=$PWD
work=$(mktemp -d)
identifier='langgenius/searxng:0.0.12@74b2b396aed04aa41d728b611fcf16848be9118495058930bf7165a97eee1331'
curl --fail --location --get --data-urlencode "unique_identifier=$identifier" \
    --user-agent 'Dify/1.20.0' 'https://marketplace.dify.ai/api/v1/plugins/download-url' \
    --output "$work/signed.difypkg"
(cd "$work" && echo '61ab2f0367159a1c2883e052664da89cc122bbedbb8cc6d1dfc3ca20ab160896  signed.difypkg' | sha256sum --check)
dify signature verify "$work/signed.difypkg"
if [ -n "${SDK_WHEEL:-}" ]; then
    mkdir "$work/wheel"
    cp "$SDK_WHEEL" "$work/wheel/"
else
    uv build --wheel --no-sources --out-dir "$work/wheel"
fi
for variant in current candidate; do
    python -m zipfile -e "$work/signed.difypkg" "$work/$variant"
    rm "$work/$variant/.verification.dify.json"
done
(
    cd "$work/current"
    uv add --no-sync -c "$repo/tests/acceptance/release-0.11.1.txt" 'dify-plugin==0.11.1'
)
(
    cd "$work/candidate"
    git apply "$repo/tests/dify/searxng.patch"
    cp "$work"/wheel/*.whl .
    uv remove --no-sync dify-plugin requests
    uv add --no-sync 'httpx2>=2.18.0,<3' ./*.whl
)
for variant in current candidate; do
    (
        cd "$work/$variant"
        uv export --frozen --no-dev --no-emit-project --no-hashes --output-file requirements.txt >/dev/null
        dify plugin package . -o "$work/$variant.difypkg"
    )
done
```

Use a test Dify deployment with three workspaces.
Run `searxng_vendor.py 38911` inside the Linux daemon's network namespace so locally installed plugins can access `http://127.0.0.1:38911`.
The server recreates the provider's HTTP contract and includes the received search parameters in each result.

Run the installer and checks with Dify's API Python environment, its configuration and its `api` directory on `PYTHONPATH`.
The three tenant IDs designate the signed, current and candidate installations in that order.

```bash
checks="$repo/tests/dify"
"$DIFY_API_PYTHON" "$checks/install.py" "$SIGNED_TENANT" "$work/signed.difypkg"
"$DIFY_API_PYTHON" "$checks/install.py" "$CURRENT_TENANT" "$work/current.difypkg"
"$DIFY_API_PYTHON" "$checks/install.py" "$CANDIDATE_TENANT" "$work/candidate.difypkg"
"$DIFY_API_PYTHON" "$checks/searxng.py" http://127.0.0.1:38911 \
    "$SIGNED_TENANT" "$CURRENT_TENANT" "$CANDIDATE_TENANT"
```

The checks compare the complete installed provider and tool declarations, validate credentials, exercise optional values, redirects and an existing query string, and verify streamed results, empty results and provider errors.
To exercise saved credentials, set each workspace's default SearXNG base URL to `http://127.0.0.1:38911/instance/search?instance=local` through Dify's Tool settings.
Set `API_URL` and `INNER_API_KEY_FOR_PLUGIN` to the test Dify API values and add `--stored-credentials` to the check command.
This sends requests to `/inner/api/invoke/tool` using the saved provider configuration and verifies both JSON frames, the empty result and the provider error.
SDK 0.9.0 returns the boolean credential response even when given `result_format=detailed`.
SDK 0.11.1 and the candidate support the detailed status and include a traceback for plugin exceptions.

## Results before the SDK package rename

The November 27, 2026 run on Dify 1.20.0 and daemon 0.6.15 used the async wheel with SHA-256 `4ae8df5cd6a7fdeb47ee0fd03616fdf1499147c046fe9d612dec2981561fbdef`.
Its bytes in the SearXNG archive matched the wheel and its lockfile hash.
The candidate archive SHA-256 was `7e9ac031a87434cb24607cf297fcadf7e66750381c96370e52afcb4a5ff8f844`, and Dify installed `langgenius/searxng:0.0.12@e75d7906e947518e0ff79733755afed48dc374ba9b1cb4e765d6a8f84e27f16f`.
Each workspace passed nine dispatcher calls and three inner HTTP calls with saved credentials.
The candidate and SDK 0.11.1 emitted identical 975-byte startup manifests (SHA-256 `70086c8fdee123a487dfea8957742c3c350a6e806eb47cdc81a2e5b1d855f456`).
Ten stdio cases agreed on message order, payloads and error types, and both runtimes included the failing plugin method in their error tracebacks.

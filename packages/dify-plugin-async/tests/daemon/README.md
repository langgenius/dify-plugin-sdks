# Test the packaged SDK in released daemon images

Run the following from the SDK repository root on Linux/amd64 with Bash, Python 3.12+, uv, Go, a C toolchain with static libc, and Podman.
Set `daemon_repo` to a local clone or bare repository for `langgenius/dify-plugin-daemon`.
The daemon CLI packages the examples once so every image receives the same archives and SDK wheel.

```bash
set -euo pipefail
sdk=$(pwd -P)
matrix=$(mktemp -d)
daemon_repo=/path/to/dify-plugin-daemon
tags=(0.6.10 0.6.14 0.6.15)
mkdir -p "$matrix/bin"
for tag in "${tags[@]}"; do
    git -C "$daemon_repo" fetch origin "refs/tags/$tag:refs/tags/$tag"
    git -C "$daemon_repo" worktree add --detach "$matrix/$tag" "refs/tags/$tag"
done
uv run --locked --project packages/dify-plugin-async python \
    packages/dify-plugin-async/tests/daemon/check.py "$matrix/0.6.15" \
    --package-dir "$matrix/packages"
chmod a+rX "$matrix/packages" "$matrix/packages/"*.difypkg "$matrix/bin"
sha256sum "$matrix/packages/"*.difypkg

while read -r tag digest; do
    python3 - "$sdk" "$matrix" "$tag" <<'PY'
import json
import sys
from pathlib import Path

sdk, matrix, tag = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
target = matrix / tag / "internal/core/plugin_manager/async_sdk_test.go"
suite = sdk / "packages/dify-plugin-async/tests/daemon/stdio_test.go"
(matrix / f"{tag}.json").write_text(json.dumps({"Replace": {str(target): str(suite)}}))
PY
    (
        cd "$matrix/$tag"
        CGO_ENABLED=1 go test -c -overlay "$matrix/$tag.json" \
            -ldflags '-linkmode external -extldflags "-static"' \
            -o "$matrix/bin/test-$tag" ./internal/core/plugin_manager
    )
    chmod a+rx "$matrix/bin/test-$tag"
    podman run --rm --http-proxy=false --cap-drop=all --security-opt=no-new-privileges \
        -v "$matrix/packages:/accept/packages:ro" -v "$matrix/bin:/accept/bin:ro" \
        -e ASYNC_SDK_FIXTURES=/accept/packages -e ASYNC_SDK_PYTHON=/usr/bin/python3.12 \
        --entrypoint /bin/sh "docker.io/langgenius/dify-plugin-daemon@$digest" \
        -ec 'id && python3.12 --version && uv --version && exec "$@"' sh \
        "/accept/bin/test-$tag" -test.run='^TestAsyncSDKStdio$' -test.v -test.timeout=12m \
        |& tee "$matrix/image-$tag.log"
done <<'IMAGES'
0.6.10 sha256:0b8f1f1e766826352d868aaf8c9eeeee8e37a3a3b023044ed8ab0d145f853cdf
0.6.14 sha256:1fb555e231e318c9fb25f9eb67d301ecbb247e1e8835ba7b1827a23d405af448
0.6.15 sha256:fac7633fc087d1fc11fd2c788605e9104bea04f817f8200357801c37e81e18cf
IMAGES
for tag in "${tags[@]}"; do
    git -C "$daemon_repo" worktree remove "$matrix/$tag"
done
```

Each container uses its image's default user, Python and uv.
The test passes the archive to `PreparePackage`, installs the bytes returned by the daemon, waits for the plugin heartbeat and sends requests over stdio.
The default and mirror installers each have a fresh daemon working directory.
The three plugins have independent environments and share downloaded dependencies within each installer.
All six cases check that the installed SDK files match the wheel in the extracted package, that the synchronous SDK and gevent are absent, and that the Tool, model or drive call succeeds.
The model case checks the error and end frames for an unsupported model type.
The drive case checks the browse response, the error for a missing prefix and every byte of a 3 MiB plus one byte file received through the daemon's 5 MiB scanner.
The drive fixture returns a dictionary and omits `next_page_parameters`.
Both SDKs preserve that omission and return an explicit JSON null when the plugin returns a Pydantic model with that field set to its default.
The mirror case points to the public PyPI simple index to exercise the daemon's `requirements.txt` branch.
For a host run that requires an outbound proxy, set the daemon's `HTTP_PROXY`, `HTTPS_PROXY` and `NO_PROXY` variables as appropriate.
The archives and logs remain under `$matrix`.

## Compare TCP and HTTP with the released SDK

Use the `sync_tool.difypkg` and `tool.difypkg` produced above.
Open two terminals with `matrix` set to the same absolute directory.
These steps use Ncat and curl on loopback.

```bash
for plugin in sync_tool tool; do
    python3 -m zipfile -e "$matrix/packages/$plugin.difypkg" "$matrix/$plugin"
    (cd "$matrix/$plugin" && uv sync --no-dev --frozen)
done
echo '{"event":"request","session_id":"probe","data":{"type":"tool","action":"invoke_tool","provider":"store","tool":"lookup","user_id":"test","credentials":{},"tool_parameters":{"echo":"协议"}}}' > "$matrix/request.json"
```

For TCP, run `ncat -l 127.0.0.1 48542` in the first terminal.
In the second terminal, start the Tool packaged with the published `dify-plugin==0.11.1`.

```bash
(cd "$matrix/sync_tool" && INSTALL_METHOD=remote REMOTE_INSTALL_HOST=127.0.0.1 \
    REMOTE_INSTALL_PORT=48542 REMOTE_INSTALL_KEY=loopback .venv/bin/python -m actions)
```

The first terminal receives `handshake`, `manifest_declaration`, `tool_declaration`, `asset_chunk` and `end` in order.
Paste the single line from `$matrix/request.json` into the first terminal and press Enter.
The `probe` session returns a `stream` frame with the text `协议` followed by `end`.
Stop the plugin and listener with Ctrl+C.

For HTTP, start the same released Tool in the second terminal.

```bash
(cd "$matrix/sync_tool" && INSTALL_METHOD=serverless SERVERLESS_HOST=127.0.0.1 \
    SERVERLESS_PORT=48543 .venv/bin/python -m actions)
```

Run these requests in the first terminal after the server starts.
The health endpoint returns `200 OK` and the invocation returns HTTP 200 with the same two session frames.
Stop the server with Ctrl+C.

```bash
curl -si http://127.0.0.1:48543/health
curl -si -H 'Content-Type: application/json' --data-binary "@$matrix/request.json" \
    http://127.0.0.1:48543/invoke
```

The alpha SDK currently accepts only `local`.
Verify that each other mode fails during configuration and leaves stdout empty.

```bash
(
    cd "$matrix/tool"
    for mode in remote serverless; do
        if INSTALL_METHOD="$mode" REMOTE_INSTALL_HOST=127.0.0.1 REMOTE_INSTALL_PORT=48542 \
            REMOTE_INSTALL_KEY=loopback SERVERLESS_HOST=127.0.0.1 SERVERLESS_PORT=48543 \
            .venv/bin/python -m main </dev/null >"$matrix/$mode.stdout" 2>"$matrix/$mode.stderr"; then
            exit 1
        fi
        test ! -s "$matrix/$mode.stdout"
        rg -F "Input should be 'local'" "$matrix/$mode.stderr"
    done
)
```

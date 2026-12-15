# Forward actions in the released SDK and daemon

These commands run 40 cases across all 38 forward actions against the published `dify-plugin==0.11.1` and a local async SDK wheel.
For each case, both processes handle a request with missing fields followed by a valid invocation.
The comparison includes the business result of every stream frame, frame order, null fields, the error type, missing fields and the end frame.
The empty prompt case omits `tools`, then supplies `null` and checks for zero tokens.
The last page case omits `request.prefix`, then supplies `null` and checks the final file, the truncation flag and the null cursor.

From the SDK repository root, use Bash, Python 3.12 or newer and uv.

```bash
set -euo pipefail
sdk=$(pwd -P)
work=$(mktemp -d)
uv venv --python 3.12 "$work/released"
uv export --quiet --locked --no-dev --no-emit-project --no-hashes -o "$work/released.txt"
uv pip install --python "$work/released/bin/python" -c "$work/released.txt" 'dify-plugin==0.11.1'
uv build --wheel --no-sources --out-dir "$work/wheel" packages/dify-plugin-async
wheel=("$work/wheel/"*.whl)
uv venv --python 3.12 "$work/candidate"
uv export --project packages/dify-plugin-async --quiet --locked --no-dev --no-emit-project \
    --no-hashes -o "$work/candidate.txt"
uv pip install --python "$work/candidate/bin/python" -c "$work/candidate.txt" "${wheel[0]}"
(
    cd packages/dify-plugin-async
    uv run --locked python -m tests.acceptance.forward_actions record \
        "$work/released/bin/python" "$work/reference.json" "$work/released-plugin"
    uv run --locked python -m tests.acceptance.forward_actions verify \
        "$work/candidate/bin/python" "$work/reference.json" "$work/candidate-plugin"
)
```

Recording checks the registered routes and request types from the installed release against the repository's contract cases.
Each case has a unique `case_id`, and coverage counts distinct `(type, action)` pairs.
Older recordings use `type.action` as the case ID and send only `type`, `action` and `user_id` for the invalid request.
The two plugins share their manifests and provider declarations.
Verification prints the SHA-256 after checking the installed SDK files against the wheel.

For the daemon, set `daemon` to an absolute path to the official `langgenius/dify-plugin-daemon` 0.6.16 source.
The CLI creates eight archives because the daemon limits which categories can share a manifest and publishes one datasource provider per archive.
The packager seeds the fixture's lock with the SDK lock, then exports the plugin requirements.
The Go test installs every archive, checks the SDK bytes in its virtual environment, waits for the heartbeat, then sends both requests from every recorded case over stdio.
To run it inside the released Linux/amd64 image, use Go, a static C toolchain and Podman.

```bash
daemon=/absolute/path/to/dify-plugin-daemon-0.6.16
go -C "$daemon" build -o "$work/dify" ./cmd/commandline
(
    cd "$sdk/packages/dify-plugin-async"
    uv run --locked python -m tests.acceptance.forward_packages \
        "$work/dify" "${wheel[0]}" "$work/reference.json" "$work/packages"
)
python3 - "$sdk" "$work" "$daemon" <<'PY'
import json
import sys
from pathlib import Path

sdk, work, daemon = map(Path, sys.argv[1:])
source = sdk / "packages/dify-plugin-async/tests/daemon"
target = daemon / "internal/core/plugin_manager"
overlay = {str(target / f"async_sdk_{name}"): str(source / name)
           for name in ("stdio_test.go", "forward_test.go")}
(work / "overlay.json").write_text(json.dumps({"Replace": overlay}))
PY
CGO_ENABLED=1 go -C "$daemon" test -c -overlay "$work/overlay.json" \
    -ldflags '-linkmode external -extldflags "-static"' \
    -o "$work/forward-test" ./internal/core/plugin_manager
podman run --rm --cap-drop=all --security-opt=no-new-privileges \
    -v "$work/packages:/accept/packages:ro" -v "$work/forward-test:/accept/test:ro" \
    -e ASYNC_SDK_FIXTURES=/accept/packages -e ASYNC_SDK_PYTHON=/usr/bin/python3.12 \
    --entrypoint /accept/test \
    docker.io/langgenius/dify-plugin-daemon@sha256:57f3df11bdc699e1560cdc818ad54ebde72be2d22c442716c941282cd60549bf \
    -test.run='^TestAsyncSDKForwardActions$' -test.v -test.timeout=12m
```

The original 38 cases passed through the local stdio runtime in the official 0.6.10, 0.6.14, 0.6.15 and 0.6.16 Linux/amd64 images.
To repeat with an older daemon, keep the archives and reference file, point `daemon` at that release's source, regenerate the overlay and test binary, and use its published image digest. [Image digests](../daemon/README.md)
The 0.6.10 management API can initiate 37 of these actions and offers basic Tool credential validation.
Dify deployments using that daemon receive HTTP 404 from the OAuth revocation route. [0.6.10 HTTP routes](https://github.com/langgenius/dify-plugin-daemon/blob/0.6.10/internal/server/http_server.gen.go)

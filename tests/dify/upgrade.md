# Verify Tool storage and credentials across a runtime change

Use the Linux product test stack's `sync_tool.difypkg` and `tool.difypkg` and a separate test workspace with an owner and its Dify encryption key.
The two archives prepared below share the plugin ID `sdk_tests/runtime_upgrade`, provider `store`, and storage permission.
They preserve the original storage implementations and add a Tool that reports the loaded SDK, its installed distribution version and a SHA-256 digest of the workspace credential.

In the shell used for the [product tests](README.md), set `UPGRADE_TENANT` to the separate workspace ID and run these commands from the SDK repository root.

```bash
suite="$PWD/tests/dify"
work=$(mktemp -d)
go -C "$run_dir/daemon" build -o "$work/dify" ./cmd/commandline
PYTHONPATH="$dify_api" "$dify_api/.venv/bin/python" "$suite/upgrade.py" prepare "$work" \
    "$run_dir/packages/sync_tool.difypkg" "$run_dir/packages/tool.difypkg"
"$work/dify" plugin package "$work/sync" -o "$work/sync.difypkg"
"$work/dify" plugin package "$work/native" -o "$work/native.difypkg"
PYTHONPATH="$dify_api" "$dify_api/.venv/bin/python" "$suite/upgrade.py" check \
    "$UPGRADE_TENANT" "$work/sync.difypkg" "$work/native.difypkg"
```

The check installs plugin 0.1.0 with SDK 0.11.1 and writes a value via Dify's inner Tool API.
It upgrades to plugin 0.2.0 with the local `dify-plugin-sdk` wheel, reads the first value, writes a second value, and rolls back using the original 0.1.0 archive and the same upgrade API.
It then reads both values and verifies that the saved credential ID and decrypted credential digest survived both transitions.
Each stage reports the active archive identifier, the SDK loaded by the running process, the number of temporary daemon availability errors, and the time until the first successful read-only check.

## Results before the SDK package rename

On Dify 1.20.0 with daemon 0.6.15, the running Tool reported SDK 0.11.1 → 0.12.0a1 → 0.11.1, and the first and last installed archive identifiers matched.
Both storage values and the credential survived the round trip.
The final run used the wheel with SHA-256 `4ae8df5cd6a7fdeb47ee0fd03616fdf1499147c046fe9d612dec2981561fbdef` and the native archive with SHA-256 `bc7d4e31ecebf23e5a30529c4b30bc7b35dcfb389bb62a49924ca5cab5b0be98`.
Dify installed `sdk_tests/runtime_upgrade:0.2.0@7c6c0a6cab8a3df1fa18c2dc05986a2346f315fd8fc643be2f869cd3ce0ad07f` for the forward upgrade and restored `sdk_tests/runtime_upgrade:0.1.0@94ca54b8731e9d0e1de91ca630ff48a4e741a8916e974b586713ae83ddaf925a`.

After each management operation finished, the first read-only check succeeded at 0.027 seconds for the initial installation and 0.008 seconds for the forward upgrade.
After rollback, the check received 11 temporary daemon errors before the original runtime answered at 17.121 seconds.
The previous wheel (`a6763a6d7feaf5357aef9ed916a1aa9340be93b2d15ba24c1e3e28424b980b3a`) took 0.028, 0.007 and 32.250 seconds respectively, with 26 temporary errors after rollback.
An earlier run observed seven temporary errors and a 13.080 second delay after rollback.

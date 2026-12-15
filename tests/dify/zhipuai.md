# Signed Zhipu AI plugin with SDK 0.11.0

The Marketplace published Zhipu AI 0.0.37 on 2026-11-04.
The archive pins `dify-plugin==0.11.0` in `uv.lock` and `requirements.txt`.
Its Python modules, YAML declarations and lock match the official source at `3c07a600`.
[Marketplace version history](https://marketplace.dify.ai/api/v1/plugins/langgenius/zhipuai/versions) · [Official plugin source](https://github.com/langgenius/dify-official-plugins/tree/3c07a60066cf1eced0d6f18eb0ef39d67bba2392/models/zhipuai)

Start the [product stack](README.md) and fetch the two release checkouts as described there.
Run the following in that shell with `suite`, `run_dir`, `dify_api` and the `stack` function available.

```bash
identifier='langgenius/zhipuai:0.0.37@eba58f6a6c69a8071b6d2a31fc622f409c2b7a50efdd0702e2d78df7243c3468'
archive="$run_dir/zhipuai-0.0.37.difypkg"
curl --fail --location --get --data-urlencode "unique_identifier=$identifier" \
    --user-agent 'Dify/1.20.0' 'https://marketplace.dify.ai/api/v1/plugins/download-url' \
    --output "$archive"
printf '%s  %s\n' '713f413fcb60bd66234f58c2708a23befbf98334bfe05a93956980bacb09cb4e' "$archive" | sha256sum --check

(cd "$run_dir/daemon" && go build -o "$run_dir/dify-cli" ./cmd/commandline)
"$run_dir/dify-cli" signature verify "$archive"
tenant=$(stack exec -T db psql -XqAt -U postgres -d dify \
    -c "INSERT INTO tenants(name) VALUES ('Signed SDK 0.11.0 Zhipu AI') RETURNING id")
PYTHONPATH="$dify_api" "$dify_api/.venv/bin/python" "$suite/install.py" "$tenant" "$archive"

plugin_python="/app/storage/cwd/langgenius/zhipuai-0.0.37@${identifier##*@}/.venv/bin/python"
stack exec -T daemon "$plugin_python" -I -c "from importlib.metadata import version; print(version('dify-plugin'))"
PYTHONPATH="$dify_api" "$dify_api/.venv/bin/python" "$suite/zhipuai.py" "$tenant"
```

The daemon installs the original signed bytes and its plugin interpreter reports SDK `0.11.0`.
The check invokes the installed `glm-5-turbo` through Dify's `PluginModelClient` and the daemon's HTTP dispatch.
The plugin reports a context size of 204800 and counts 6 tokens for `Hello world`, 11 for `Hello world, count my tokens.` and 16 for `你好，世界`.
These values match independent GPT‑2 tokenization of the prompts with the plugin's user prefix.
Submitting empty credentials raises `CredentialsValidateFailedError` with the reason `api_key not provided`.
The checks run locally without sending a model request to Zhipu AI.

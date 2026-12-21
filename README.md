# Dify Plugin SDK

Build tools, model providers, agent strategies, HTTP endpoints, data sources, and triggers for Dify with Python 3.12 or later.

[Development guide](https://docs.dify.ai/en/develop-plugin/getting-started/getting-started-dify-plugin) · [Official examples](https://github.com/langgenius/dify-official-plugins) · [Schema reference](https://langgenius.github.io/dify-plugin-sdks/schema/) · [Releases](https://github.com/langgenius/dify-plugin-sdks/releases)

## Get started

Create a new plugin with the [Dify Plugin CLI](https://docs.dify.ai/en/develop-plugin/getting-started/cli) or install the SDK in an existing plugin's environment.

```bash
python -m pip install dify-plugin
```

Import the SDK as `dify_plugin`, for example `from dify_plugin import Tool`.

## Upgrading to SDK 0.11.2

SDK 0.11.2 requires `httpx>=0.29.0`.
Update conflicting pins and refresh your lockfile before testing and repackaging your plugin.

- **Endpoints** can set `on_client_disconnect` to `cancel` or `continue` with plugin daemon 0.6.20 or later.
- **Serverless requests** report timeout errors and support an optional `MAX_REQUEST_TOTAL_TIMEOUT` in seconds.
- **French labels** use `fr_FR` in YAML and fall back to `en_US`.

See the [compatibility guide](https://langgenius.github.io/dify-plugin-sdks/compatibility/) for dependency requirements, deployment notes, and the manifest version table.

## Contributing

Run `just dev` to set up the SDK, then `just check` and `just test` to verify changes.
See the [contributing guide](https://github.com/langgenius/dify-plugin-sdks/blob/main/CONTRIBUTING.md) for build and test instructions.

[Apache License 2.0](https://github.com/langgenius/dify-plugin-sdks/blob/main/LICENSE)

# Dify Plugin SDK

Build tools, model providers, agent strategies, HTTP endpoints, data sources, and triggers for Dify with Python 3.12 or later.

[Development guide](https://docs.dify.ai/en/develop-plugin/getting-started/getting-started-dify-plugin) · [Schema reference](https://langgenius.github.io/dify-plugin-sdks/schema/) · [Version compatibility](#manifest-version-reference) · [Releases](https://github.com/langgenius/dify-plugin-sdks/releases)

## Getting Started

Create a new plugin with the [Dify Plugin CLI](https://docs.dify.ai/en/develop-plugin/getting-started/cli) or install the SDK in an existing plugin's environment.

```bash
python -m pip install dify-plugin
```

Import the SDK as `dify_plugin`, for example `from dify_plugin import Tool`.

### Production Plugin Examples

Browse the [official plugins](https://github.com/langgenius/dify-official-plugins) or start with the [Feishu tools](https://github.com/langgenius/dify-official-plugins/tree/main/tools/feishu), [OpenAI model provider](https://github.com/langgenius/dify-official-plugins/tree/main/models/openai), or [Google Drive data source](https://github.com/langgenius/dify-official-plugins/tree/main/datasources/google_drive).

## Upgrading to SDK 0.11.2

SDK 0.11.2 requires `httpx>=0.29.0`.
Update conflicting pins and refresh your lockfile before testing and repackaging your plugin.

- **Endpoint disconnects** — With plugin daemon 0.6.20 or later, set `on_client_disconnect` to `cancel` for a stream or `continue` for a webhook that must finish.
  Omit the field to use the daemon's default policy.
- **Serverless timeouts** — `MAX_REQUEST_TIMEOUT` limits the wait for the next chunk to 300 seconds by default.
  Set `MAX_REQUEST_TOTAL_TIMEOUT` in seconds to cap the whole request, including streaming.
  The total timeout is disabled by default.
- **Session errors** — Catch `SessionNotFoundError` for a missing session or its parent `BackwardsInvocationError` for other backwards invocation failures.
  Both are available from `dify_plugin.errors`.
- **French labels** — Use `fr_FR` in YAML and `fr_fr` in Python.
  Missing translations fall back to `en_US`.
  Displaying French labels requires [support in the daemon and Dify](https://github.com/langgenius/dify-plugin-daemon/issues/866).

See the [compatibility guide](https://langgenius.github.io/dify-plugin-sdks/compatibility/) for dependency minimums, deployment requirements, and model provider changes.

## Version Management

SDK versions follow `MAJOR.MINOR.PATCH`.
Major releases introduce incompatible API changes, minor releases add features, and patches fix bugs.
Before 1.0, minor releases can also introduce breaking changes.

### For SDK Users

Use `dify-plugin~=0.11.2` to accept 0.11.x patches starting at 0.11.2.
Review the [release notes](https://github.com/langgenius/dify-plugin-sdks/releases) and test your plugin before upgrading to a new minor version.

## Manifest Version Reference

In [`manifest.yaml`](https://langgenius.github.io/dify-plugin-sdks/schema/#manifest), the top-level `version` identifies your plugin release.
Starting with SDK 0.11.1, this field accepts PEP 440 versions and daemon-compatible suffixes such as `0.3.7-fix1`.
Suffixed versions also require [Dify support](https://github.com/langgenius/dify/pull/46036).

Set the manifest schema and minimum Dify version independently of your plugin release and SDK dependency.
This excerpt shows a plugin at version 0.1.0 using schema 0.0.2 and requiring Dify 1.16.1 for multi-select tool parameters.

```yaml
version: 0.1.0
meta:
  version: 0.0.2
  minimum_dify_version: 1.16.1
```

### Meta.Version Reference

`meta.version` selects the manifest schema.

| Manifest Version | Description |
| --- | --- |
| 0.0.2 | Adds the `mcp` tool provider type. Use this schema version for plugins that accept MCP tools. |
| 0.0.1 | Initial manifest specification. |

### Meta.MinimumDifyVersion Reference

Set `meta.minimum_dify_version` to the earliest Dify release that supports all the features your plugin uses.
Test against that release and check any plugin daemon requirements in the table.

| Minimum Dify Version | SDK Version | Description |
| --- | --- | --- |
| 1.2.0 | 0.2.0 | Fetch application information. |
| 1.4.0 | 0.0.1-beta.49 | LLM multimodal output. |
| 1.4.0 | 0.3.1 | OAuth authorization URL and credential retrieval. |
| 1.5.1 | 0.4.0 | `dynamic-select` parameters. |
| 1.5.1 | 0.4.0 | LLM structured output. |
| 1.6.0 | 0.4.1 | `icon_dark` field in the manifest. |
| 1.7.0 | 0.4.2 | Tool OAuth. |
| 1.8.1 | 0.4.4 | Filename in `MultiModalPromptMessageContent`. |
| 1.9.0 | 0.5.0 | Datasource plugins. |
| 1.10.0 | 0.6.0 | Trigger plugins. |
| 1.11.0 | 0.7.0 | Multimodal reranking and embeddings. |
| 1.14.0 | 0.8.1 | Dependency and project structure cleanup. |
| 1.14.2 | 0.9.0 | LLM polling invocations. |
| 1.16.0 | 0.10.0 | Read `app_id` through `get_current_session()` during app LLM invocations. |
| 1.16.1 | 0.10.0 | `multiple: true` for tool `select` and `dynamic-select` parameters. Requires plugin daemon 0.5.0 or later. |
| Pending | 0.11.0 | Tool parameter `reset_on_change` declarations. Requires plugin daemon 0.6.11 or later and the pending [Dify integration](https://github.com/langgenius/dify/pull/43040). |
| Pending | 0.11.0 | Optional `OnlineDriveFile.remote_metadata`. Requires plugin daemon 0.6.11 or later, with Dify browse and change-detection support still pending. |

## Development

Install [uv](https://docs.astral.sh/uv/) and [just](https://github.com/casey/just), then run these commands from the SDK repository.

```bash
just dev       # Sync dependencies and install Git hooks
just fmt       # Format code
just lint      # Format code and apply lint fixes
just check     # Check the lockfile, formatting, and linting
just test      # Run SDK tests
just build     # Build the source distribution and wheel
just docs      # Generate the schema reference
```

CI tests Python 3.12 and 3.13.
See the [contributing guide](https://github.com/langgenius/dify-plugin-sdks/blob/main/CONTRIBUTING.md) for setup and integration test requirements.

## License

[Apache License 2.0](https://github.com/langgenius/dify-plugin-sdks/blob/main/LICENSE)

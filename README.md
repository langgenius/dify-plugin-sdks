# Dify Plugin SDK

The Python SDK for building Dify plugins: tools, model providers, agent strategies, HTTP extensions, datasources, and triggers.

[Plugin development guide](https://docs.dify.ai/en/develop-plugin/getting-started/getting-started-dify-plugin) · [Schema reference](https://langgenius.github.io/dify-plugin-sdks/schema/) · [Releases](https://github.com/langgenius/dify-plugin-sdks/releases)

## Getting Started

Python 3.12 or later is required.
Install the SDK in your plugin's Python environment:

```bash
python -m pip install dify-plugin
```

The package name is `dify-plugin`; Python imports use `dify_plugin`.
For a new plugin, use the [Dify Plugin CLI](https://docs.dify.ai/en/develop-plugin/getting-started/cli) to generate the project, then follow the guide to configure, run, and package it.

## Development

Install [uv](https://docs.astral.sh/uv/) and [just](https://github.com/casey/just).
You can install `just` with `uv tool install rust-just`.
Run these commands from this repository:

```bash
just dev       # Sync dependencies and install Git hooks
just fmt       # Format code
just lint      # Format code and apply lint fixes
just check     # Check the lockfile, formatting, and linting
just test      # Run SDK tests
just build     # Build source and wheel distributions
just docs      # Generate schema documentation
```

CI tests Python 3.12 and 3.13.
See [CONTRIBUTING.md](CONTRIBUTING.md) for setup details, integration test requirements, and contribution guidelines.

## Production Plugin Examples

See [langgenius/dify-official-plugins](https://github.com/langgenius/dify-official-plugins) for production plugin implementations published and used by Dify.

## Upgrading to SDK 0.11.2

SDK 0.11.2 requires `httpx>=0.29.0`.
If your plugin pins HTTPX to 0.28.x or requires `httpx<0.29`, update that constraint before upgrading.
Check any pins on `pydantic>=2.14.4`, `pydantic-settings>=2.16.4`, `PyYAML>=6.0.5`, and `packaging>=26.4` as well.
Refresh the plugin's lockfile, test the plugin, and rebuild and publish the package to deliver the update.

### Endpoint disconnects

[Plugin daemon 0.6.20](https://github.com/langgenius/dify-plugin-daemon/releases/tag/0.6.20) supports the optional `on_client_disconnect` field in endpoint YAML.
Use `cancel` for a stream that should stop when the client disconnects, or `continue` for a webhook that must finish processing.
Omit the field to use the daemon's default behavior.
The daemon applies a declared policy only when the method and path match a single unambiguous static route.
Operator overrides take precedence.

### Serverless request timeouts

`MAX_REQUEST_TIMEOUT` limits how long the SDK waits for the next response chunk (300 seconds by default).
Time spent delivering a chunk to a slow reader does not count toward this idle timeout.
`MAX_REQUEST_TOTAL_TIMEOUT` optionally limits the entire request in seconds, including time spent streaming.
It is disabled by default and accepts positive integers.
On timeout the SDK stops the cooperative plugin task and sends a session error (`RequestIdleTimeout` or `RequestTotalTimeout`) before the end message.
Treat any output received before that error as incomplete.

Malformed HTTP responses to backwards invocations raise `BackwardsInvocationError` with the HTTP status code and omit the raw body.
When the daemon reports `SessionNotFound`, the SDK raises `SessionNotFoundError`, a subclass of `BackwardsInvocationError`.
Import both exceptions from `dify_plugin.errors`.

### French plugin translations

Use `fr_FR` in plugin YAML and `fr_fr` in Python, for example `I18nObject(en_us="City", fr_fr="Ville")`.
English (`en_US`) is required and supplies the fallback when the French translation is missing, null, or empty.
The SDK now validates existing `fr_FR` values when loading a plugin.
Quote labels such as `"On"` and `"2026"` in YAML so they load as strings.
Unquoted, these values become a boolean and an integer, which prevents the plugin from loading.
Displaying French labels also requires [support in the plugin daemon and Dify](https://github.com/langgenius/dify-plugin-daemon/issues/866).

## Online Drive Downloads

Starting in SDK 0.11.1, online-drive downloads larger than 3 MiB use 8 KiB `blob_chunk` messages to avoid oversized Base64 response lines.
Deploy [Dify #46126](https://github.com/langgenius/dify/pull/46126) to the API and Pipeline workers before upgrading plugins that use chunked downloads.
Rebuild and publish the affected plugin packages with the released SDK to deliver the fix to installed plugins.

## OpenAI-Compatible Embeddings

Starting in SDK 0.11.0, `OAICompatEmbeddingModel` validates each response batch before sending the next request.
Each input must have one nonempty vector of finite numbers, with consistent dimensions across all batches.
Responses with `index` fields must cover every input in that batch exactly once using integer indices starting at zero; the SDK restores input order.
Responses without indices retain response order.
Malformed responses, including mixed index metadata, numeric strings, and booleans, raise an SDK invocation error.
This applies to plugins using the shared implementation, including GiteeAI and SiliconFlow.

## LLM Polling Support

Since SDK 0.9.0, model plugins can declare the `polling` feature and implement `_start_polling()` and `_check_polling()` to handle long-running provider jobs through separate requests.
Both methods return `LLMPollingResult` with one of three states:

- `running`: return `plugin_state` for the next check.
- `succeeded`: return the final LLM `result`.
- `failed`: return a terminal `error`.

## Blocking LLM Replay

In SDK 0.11.0, blocking `session.model.llm.invoke` and `session.model.llm_structured_output.invoke` calls preserve the last non-`None` `opaque_body` snapshot.
Empty objects, arrays, strings, zero, and false are valid snapshots; trailing chunks without a snapshot do not erase them.
String chunks are concatenated, while nonempty content arrays retain their blocks and metadata in order, including when mixed with strings.
Providers must assemble complete tool calls before emitting them, once per call, with nonempty IDs unique within the response.
Calls may arrive in separate batches or together; collectors preserve their order and the original argument strings, and reject missing or duplicate IDs.
Each usage update is a cumulative snapshot for the current model response; collectors retain the last non-`None` snapshot, including zero values, and Agents add usage across model responses.
Use `message.get_text_content()` when a consumer needs plain text, and retain the complete message when replaying a tool turn.
`AssistantPromptMessage.is_empty()` treats tool calls and any non-`None` snapshot as content.
`ToolPromptMessage.is_empty()` treats a tool call ID as content, including when the tool result is empty.
The invoking Agent/plugin, provider, daemon, and host must all preserve these fields for replay across tool turns.

## OpenAI-Compatible Completion Input

In SDK 0.11.0, the shared `OAICompatLargeLanguageModel` completion mode accepts text from the first prompt message.
Text content blocks are concatenated in order into one prompt string, including empty lists as an empty string.
Image, audio, video, or document blocks in that prompt raise an SDK invocation error before sending a request, including when mixed with text.
For multimodal input, use chat mode with a model that supports the input modality and message role.

## OpenAI-Compatible Usage Estimates

In SDK 0.11.0, streaming and non-streaming responses estimate missing usage fields with the same counters.
Provider counts, including zero, take precedence; a missing or null count is estimated independently.
Completion counts the text sent from the first prompt message, while chat counts the complete message history and the tool definitions sent with the request.
Output estimates include text and tool calls, including responses with no text content.
Tool parameter estimates include the complete JSON schema, including optional and nested fields.
Long inputs use tokenizer chunks of at most 100,000 characters instead of switching to character counts; this shared estimator also serves embedding input budgets.
Token merges across chunk boundaries remain approximate.
Embedding inputs that exceed the configured context are shortened to a measured text prefix within the estimated token budget.
Non-streaming chat replies use an empty string for absent or null text so the daemon can decode the result.
Replies without a content field must contain a parsed tool call; an unrecognized tool entry does not make an empty reply valid.
These local estimates use the SDK tokenizer and pricing configuration; they do not represent the provider's billing record.
The public `get_num_tokens()` budget for completion also counts only the first prompt message and any supplied tool definitions.

Provider overrides of `_handle_generate_response()`, `_handle_generate_stream_response()`, and `_create_final_llm_result_chunk()` must accept and forward the optional `tools` parameter in SDK 0.11.0.
Overrides of `_num_tokens_from_string()` must follow the SDK signature `(text, tools=None)`; the method does not take a model name.

## OpenAI-Compatible Streaming

In SDK 0.11.0, `OAICompatLargeLanguageModel` preserves SSE data alongside comments and unknown fields.
Responses marked `text/event-stream` ignore events without data; invalid JSON in `data` fields still raises an invocation error.
The parser handles LF, CRLF, and CR line endings within events, including with custom delimiters.
A single leading UTF-8 BOM is ignored for both default and custom delimiters.
Raw JSON objects, single-prefix multiline JSON, and final payloads without a blank-line terminator remain supported.
Explicit response charsets are respected; responses without a charset default to UTF-8.
Streams must include a non-empty `finish_reason` for the selected choice or a `[DONE]` event.
EOF without either raises an invocation error instead of returning a successful final chunk with partial text or tool calls.

## Version Management

SDK versions use `MAJOR.MINOR.PATCH`:

- Major: incompatible API or architectural changes.
- Minor: new features.
- Patch: bug fixes.

Before SDK 1.0, minor releases may include breaking changes.
Review the [release notes](https://github.com/langgenius/dify-plugin-sdks/releases) before upgrading.

### For SDK Users

Constrain your SDK dependency to the minor version you have tested while allowing patch updates.
For example, `dify-plugin~=0.11.2` allows patches in the 0.11 series starting at 0.11.2.
Review and test a new minor release before updating the constraint.

## Manifest Version Reference

Starting in SDK 0.11.1, the top-level `version` in `manifest.yaml` accepts PEP 440 versions and the daemon's version format, including suffixes such as `0.3.7-fix1`.
Dify deployments also need [Dify #46036](https://github.com/langgenius/dify/pull/46036) to accept these suffixed versions in plugin declarations.

The SDK dependency version and your plugin's top-level `version` in `manifest.yaml` are separate from these compatibility fields:

- `meta.version`: the manifest schema version, used by Dify to determine supported plugin capabilities.
- `meta.minimum_dify_version`: the earliest Dify version your plugin supports.

Set `meta.minimum_dify_version` for the features your plugin uses and test against that version.
Feature availability depends on the SDK, Dify, and the plugin daemon.
See the [manifest schema](https://langgenius.github.io/dify-plugin-sdks/schema/#manifest) for field definitions.

### Meta.Version Reference

| Manifest Version | Description |
| --- | --- |
| 0.0.2 | Adds the `mcp` tool provider type; use this schema version for plugins that accept MCP tools. |
| 0.0.1 | Initial manifest specification. |

### Meta.MinimumDifyVersion Reference

Minimum versions apply to the listed features.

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
| 1.16.1 | 0.10.0 | `multiple: true` for tool `select` and `dynamic-select` parameters; requires plugin daemon 0.5.0 or later. |
| Pending | 0.11.0 | Tool parameter `reset_on_change` declarations; requires plugin daemon 0.6.11 or later and the pending [Dify integration](https://github.com/langgenius/dify/pull/43040). |
| Pending | 0.11.0 | Optional `OnlineDriveFile.remote_metadata`; requires plugin daemon 0.6.11 or later, with Dify browse and change-detection support still pending. |

## Literal Stop Sequences

Starting in SDK 0.11.0, `LargeLanguageModel.enforce_stop_tokens` stops at the earliest literal sequence, including punctuation and backslashes.
An empty stop list or no matching sequence returns the full input.
Callers that used regex patterns must supply literal stop strings: for example, replace `r"\."` with `"."` to stop at a period.
An empty string inside the stop list still matches at the start of the input.

## License

[Apache License 2.0](LICENSE).

# SDK compatibility

## Choosing an SDK version

The SDK uses `MAJOR.MINOR.PATCH` versions for incompatible API changes, new features, and bug fixes.
Before 1.0, minor releases can also introduce breaking changes.
Use `dify-plugin~=0.11.2` to accept patches in the 0.11 series starting at 0.11.2.
Check the [release notes](https://github.com/langgenius/dify-plugin-sdks/releases) and test your plugin before changing minor versions.

## Upgrading to 0.11.2

Check your dependency constraints against the new minimums, especially if your plugin requires `httpx<0.29`.

| Package | Minimum version |
| --- | --- |
| `httpx` | 0.29.0 |
| `pydantic` | 2.14.4 |
| `pydantic-settings` | 2.16.4 |
| `PyYAML` | 6.0.5 |
| `packaging` | 26.4 |

Refresh the lockfile, test the plugin, and publish a rebuilt package so users receive the changes.

### Endpoint disconnects

[Plugin daemon 0.6.20](https://github.com/langgenius/dify-plugin-daemon/releases/tag/0.6.20) supports the optional `on_client_disconnect` field in endpoint YAML.
Use `cancel` for a stream that should stop when the client disconnects, or `continue` for a webhook that must finish processing.
Omit the field to use the daemon's default behavior.
The daemon applies a declared policy only when the method and path match a single unambiguous static route.
Operator overrides take precedence.

### Serverless timeouts and errors

| Setting | What it limits | Default |
| --- | --- | --- |
| `MAX_REQUEST_TIMEOUT` | Time waiting for the next response chunk, excluding time spent delivering a chunk to a slow reader | 300 seconds |
| `MAX_REQUEST_TOTAL_TIMEOUT` | Entire request duration, including streaming, in positive whole seconds | Disabled |

On timeout, the SDK stops the cooperative plugin task and sends `RequestIdleTimeout` or `RequestTotalTimeout` before the end message.
Treat partial output as incomplete.

Import `BackwardsInvocationError` and its subclass `SessionNotFoundError` from `dify_plugin.errors`.
Malformed HTTP responses to backwards invocations raise `BackwardsInvocationError` with the status code and omit the raw body.
A structured `SessionNotFound` response raises `SessionNotFoundError`.

### French translations

Use `fr_FR` in YAML and `fr_fr` in Python, for example `I18nObject(en_us="City", fr_fr="Ville")`.
The required `en_US` text supplies the fallback for missing, null, or empty translations.
Quote YAML labels like `"On"` and `"2026"` because the SDK rejects boolean and numeric translations when loading a plugin.
Displaying French labels also requires [support in the plugin daemon and Dify](https://github.com/langgenius/dify-plugin-daemon/issues/866).

## Upgrading from versions before 0.11.1

### Online drive downloads

SDK 0.11.1 sends downloads larger than 3 MiB as 8 KiB `blob_chunk` messages to avoid oversized Base64 response lines.
Deploy [Dify #46126](https://github.com/langgenius/dify/pull/46126) to the API and Pipeline workers before upgrading plugins that use chunked downloads.
Rebuild and publish the affected plugins to deliver the fix.

### Plugin version suffixes

Starting in SDK 0.11.1, the top-level `version` in `manifest.yaml` accepts PEP 440 versions and daemon-compatible versions such as `0.3.7-fix1`.
Dify deployments also need [Dify #46036](https://github.com/langgenius/dify/pull/46036) to accept these suffixes.

## Manifest versions

The [manifest](schema.md#manifest) records the plugin release in `version`.
Choose the compatibility fields separately from the plugin release and SDK dependency.

- `meta.version` selects the manifest schema.
  Use `0.0.2` for plugins that accept `mcp` tools.
  The initial schema is `0.0.1`.
- `meta.minimum_dify_version` specifies the earliest Dify release the plugin supports.
  Test the plugin against that release.

### Feature requirements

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

## Model plugins

### Polling

Since SDK 0.9.0, model plugins can declare the `polling` feature and implement `_start_polling()` and `_check_polling()` for long-running jobs.
Each method returns an `LLMPollingResult` with one of three states.

| State | Return value |
| --- | --- |
| `running` | `plugin_state` for the next check |
| `succeeded` | Final LLM `result` |
| `failed` | Terminal `error` |

### Replaying tool calls

Since SDK 0.11.0, blocking `session.model.llm.invoke` and `session.model.llm_structured_output.invoke` preserve the last non-`None` `opaque_body` snapshot.
Empty objects, arrays, strings, zero, and false are valid snapshots.
Trailing chunks without a snapshot leave it intact.
String chunks are concatenated, while nonempty content arrays retain their blocks and metadata in order, including when mixed with strings.

Emit each complete tool call once with a nonempty ID unique within the response.
Collectors preserve the call order and original argument strings across batches and reject missing or duplicate IDs.
Usage updates are cumulative per response.
Collectors retain the last non-`None` snapshot, including zero values, and agents add usage across responses.

Use `message.get_text_content()` for plain text and keep the complete message for replay.
The agent, provider, daemon, and host must preserve these fields across tool turns.
`AssistantPromptMessage.is_empty()` treats tool calls and non-`None` snapshots as content.
`ToolPromptMessage.is_empty()` treats a tool call ID as content even when the result is empty.

### Literal stop sequences

Since SDK 0.11.0, `LargeLanguageModel.enforce_stop_tokens` stops at the earliest literal match, including punctuation and backslashes.
Replace regex patterns such as `r"\."` with `"."` to stop at a period.
An empty list or no match returns the full input, while an empty string in the list matches at the start.

## OpenAI-compatible models in 0.11.0 and later

### Embeddings

`OAICompatEmbeddingModel` validates each response batch before sending the next request.
Return one nonempty vector of finite numbers per input, with consistent dimensions across batches.
If any result has an `index`, every result must have a unique integer index covering the batch from zero.
The SDK restores input order for indexed results and preserves response order for unindexed results.
Mixed index metadata, numeric strings, booleans, and other malformed responses raise an invocation error.
These checks apply to providers using the shared implementation, including GiteeAI and SiliconFlow.

### Completion and chat input

In completion mode, `OAICompatLargeLanguageModel` concatenates text blocks from the first prompt message in order.
An empty list becomes an empty string.
Image, audio, video, or document blocks raise an invocation error before the request, even when mixed with text.
Use chat mode with a model that supports the input modality and message role for multimodal input.

### Streaming

`OAICompatLargeLanguageModel` preserves SSE data alongside comments and unknown fields.
For `text/event-stream`, the parser ignores events without data and rejects invalid JSON in data fields.
It accepts LF, CRLF, CR, mixed delimiters, a single leading UTF-8 BOM, raw JSON objects, single-prefix multiline JSON, and final payloads without a terminating blank line.
The parser respects explicit charsets and defaults to UTF-8.
A stream must include a nonempty `finish_reason` for the selected choice or a `[DONE]` event.
Earlier EOF raises an invocation error.

### Usage estimates and provider overrides

The SDK uses provider counts, including zero, and estimates missing or null fields independently for both streaming and non-streaming responses.
Estimates use the SDK tokenizer and pricing configuration and may differ from the provider's bill.

- Completion counts the text sent from the first prompt message. The public `get_num_tokens()` budget also counts supplied tool definitions.
- Chat counts the complete message history and tool definitions, including optional and nested JSON schema fields.
- Output estimates include text and tool calls, even on responses without text.

The shared estimator tokenizes long inputs in chunks of up to 100,000 characters.
Token merges across chunk boundaries remain approximate.
Embedding inputs that exceed the context limit are shortened to a measured prefix within the estimated token budget.

Non-streaming chat replies use an empty string for absent or null text so the daemon can decode the result.
Replies without a content field require a parsed tool call.
Unrecognized tool entries cannot make an empty reply valid.

Overrides of `_handle_generate_response()`, `_handle_generate_stream_response()`, and `_create_final_llm_result_chunk()` must accept and forward the optional `tools` parameter.
Implement `_num_tokens_from_string(text, tools=None)` without a model name parameter.

# Dify Plugin SDK

Build tools, model providers, agent strategies, endpoints, datasources and triggers for Dify with Python 3.12+ on Linux.
The `dify-plugin-sdk` package provides async hooks by default and synchronous hooks in `dify_plugin_sdk.sync`.
Both APIs share the `Plugin` entrypoint, data models and asyncio runtime.

[Plugin development guide](https://docs.dify.ai/en/develop-plugin/getting-started/getting-started-dify-plugin) · [Schema reference](https://langgenius.github.io/dify-plugin-sdks/schema/) · [Releases](https://github.com/langgenius/dify-plugin-sdks/releases)

## Install from source

With [uv](https://docs.astral.sh/uv/) and [just](https://github.com/casey/just) installed, build the alpha release from the repository root.
Use your plugin's Python environment to install the wheel.

```bash
just build
python -m pip install dist/dify_plugin_sdk-*.whl
```

For plugins using the `dify-plugin` package and `dify_plugin` imports, see the [0.11.1 SDK documentation](https://github.com/langgenius/dify-plugin-sdks/blob/v0.11.1/README.md).
When migrating, update the plugin dependency, imports, hook signatures and session calls together.

## Write a plugin

Declare the entrypoint and providers in `manifest.yaml` and list each tool in its provider's YAML file.
The top-level `version` identifies your plugin release, `meta.version` selects the manifest schema and `meta.minimum_dify_version` declares the minimum Dify version.
Run the entrypoint from the plugin directory.

```python
from dify_plugin_sdk import Plugin

if __name__ == "__main__":
    Plugin().run()
```

To try the [example tool](tests/plugin/tool/), run these commands from the repository root after installing the wheel.
The process prints its manifest and exits on end of input.

```bash
cd tests/plugin/tool
printf '' | INSTALL_METHOD=local python main.py | cat
```

### Async tool

The following examples read a UTF-8 value from Dify storage.
Declare a string parameter named `key` and set `resource.permission.storage.enabled` to `true` in the manifest.
Use `await` for session calls and `yield` to stream messages.

```python
from collections.abc import AsyncGenerator
from typing import Any

from dify_plugin_sdk import Tool, ToolMessage


class Lookup(Tool):
    async def _invoke(
        self, tool_parameters: dict[str, Any]
    ) -> AsyncGenerator[ToolMessage, None]:
        value = await self.session.storage.get(tool_parameters["key"])
        yield self.create_text_message(value.decode())
```

### Synchronous tool

For a blocking client, import `Tool` from `dify_plugin_sdk.sync` and implement `_invoke` as a regular generator.
The synchronous session returns the value directly.

```python
from collections.abc import Iterator
from typing import Any

from dify_plugin_sdk import ToolMessage
from dify_plugin_sdk.sync import Tool


class Lookup(Tool):
    def _invoke(self, tool_parameters: dict[str, Any]) -> Iterator[ToolMessage]:
        value = self.session.storage.get(tool_parameters["key"])
        yield self.create_text_message(value.decode())
```

The SDK runs a synchronous tool's generator in a worker thread.
Make session calls from that thread.
Use the same import pattern for providers, models, agent strategies, endpoints, datasources and triggers.
Shared request and message types stay in `dify_plugin_sdk`.
See the same [async](tests/plugin/contract/) and [synchronous](tests/plugin/sync_contract/) plugins for all supported actions.
Cancelling a request closes its session, but a blocking call can delay cleanup until it returns.
Set timeouts on external clients and release resources in `finally` blocks or context managers.

Tools can import `CredentialType` from `dify_plugin_sdk` and compare `self.runtime.credential_type` with `CredentialType.API_KEY`, `CredentialType.OAUTH`, or `CredentialType.UNAUTHORIZED`.

### Choose a transport

The same entrypoint supports three values of `INSTALL_METHOD`.

| Mode | Configuration | Behavior |
| --- | --- | --- |
| `local` (default) | Launch through the plugin daemon. | Read requests from stdin and reserve stdout for protocol frames. |
| `remote` | Supply `REMOTE_INSTALL_KEY` and `REMOTE_INSTALL_URL=tcp://localhost:5003`, or set `REMOTE_INSTALL_HOST` and `REMOTE_INSTALL_PORT`. | Register declarations and assets on each connection. A rejected handshake requires a valid debugging key. |
| `serverless` | Set `SERVERLESS_HOST`, `SERVERLESS_PORT` and `DIFY_PLUGIN_DAEMON_URL`. | Serve `GET /health` and streaming `POST /invoke` on Uvicorn. Reverse calls use the daemon's HTTP transaction endpoint. |

Use a trusted private network for debugging and HTTP invocation.
The HTTP listener defaults to `0.0.0.0:8080` and expects the deployment to restrict access to the daemon.
Set `SERVERLESS_HOST=127.0.0.1` for local probes.
The [transport checks](tests/daemon/README.md) cover protocol behavior.
Validate the builder, entrypoint and network settings of the target serverless platform before deployment.

## Call Dify from a plugin

The following examples use the async API.
Use `complete` for an assembled answer or `stream` to process chunks as they arrive.

```python
from dify_plugin_sdk import (
    LLMInvocation,
    LLMModelConfig,
    Session,
    ToolInvocation,
    ToolProviderType,
    UserPromptMessage,
)


async def answer(session: Session, model: LLMModelConfig, question: str) -> str:
    request = LLMInvocation(
        config=model, prompt_messages=[UserPromptMessage(content=question)]
    )
    result = await session.model.llm.complete(request)
    return result.message.get_text_content()


async def first_text(session: Session, request: LLMInvocation) -> str:
    async with session.model.llm.stream(request) as chunks:
        async for chunk in chunks:
            if text := chunk.delta.message.get_text_content():
                return text
    return ""


async def lookup(session: Session, query: str) -> str:
    request = ToolInvocation(
        provider_type=ToolProviderType.BUILT_IN,
        provider="lookup",
        tool_name="search",
        parameters={"query": query},
    )
    async with session.tool.stream(request) as messages:
        async for item in messages:
            if isinstance(item.message, item.TextMessage):
                return item.message.text
    return ""
```

The first iteration starts a reverse call.
Leaving the context releases pending replies even on an early return.
In a synchronous hook, use `with session.model.llm.stream(request) as chunks` and iterate with `for chunk in chunks`.
`complete` reads through the end of the reply and retains the last nonempty `system_fingerprint`.
Set `structured_output_schema` on `LLMInvocation` for structured output.
Use `AssistantMessage` for tool calls and `ToolPromptMessage` for their results.
Dify 1.20 and 1.21 accept the tool provider types `builtin`, `workflow`, `api` and `mcp`.
When two tools use different accounts with the same provider, pass `credential_id=selector.credential_id` to preserve the user's selection.
Without an explicit ID, the SDK uses the provider credential in the session.
Dify 1.20.0 rejects reverse calls to workflow tools that contain Human Input nodes.
Use a workflow node in the parent graph when a subworkflow must pause for human input.

A workflow tool can return a `file` message with a file marker and a description in `message.meta["file"]`.
Dify 1.20 and 1.21 accept the marker on the wire but their workflow file transformer skips serialized file descriptions.
To deliver the file from an Agent or Tool, emit a blob containing the bytes you have permission to read.

### Apps, workflow nodes and models

```python
from dify_plugin_sdk import (
    AppInvocation,
    Session,
    TextEmbeddingModelConfig,
    TextEmbeddingResult,
)


async def query_app(session: Session, app_id: str, query: str) -> str:
    request = AppInvocation(app_id=app_id, inputs={}, query=query)
    result = await session.app.complete(request)
    return result["answer"]


async def embed(
    session: Session, provider: str, model: str, query: str
) -> TextEmbeddingResult:
    config = TextEmbeddingModelConfig(provider=provider, model=model)
    return await session.model.text_embedding(config, [query])
```

Use `async with session.app.stream(request) as events` for incremental replies.
App events, workflow inputs and outputs retain their application-defined JSON fields.
The [app and workflow examples](tests/test_app_invocations.py) cover `fetch_app`, `session.workflow_node.parameter_extractor` and `question_classifier`.
The [model examples](tests/test_reverse_models.py) cover summaries, embeddings, reranking, moderation, speech recognition and streaming speech synthesis.
Use `async with session.model.tts(config, text) as chunks` to consume audio bytes.
Check the target product's model routes before enabling multimodal reranking or speech recognition.
In an Agent, accumulate charges with `total = Usage.empty()` and `total.accumulate(usage)` for each model result.
Combining nonzero charges in different currencies raises `ValueError`.

## Forward actions

The [contract tests](tests/test_sync_contract.py) exercise async and synchronous handlers for all 38 forward actions registered by Dify Plugin SDK 0.11.1.
Keep the provider, event, model and route names in the plugin's YAML declarations.
The daemon selects the handler using the request's `type` and `action`.

### Migrate a model or drive plugin

The SDK owns the public model entry points.
Move provider logic into the hooks below and read arguments from one request object.
Use `await self.models(ModelType.LLM)` in an async provider and `self.models(ModelType.LLM)` in a synchronous provider.
Both include custom catalogs supplied by the model.
Synchronous providers can use the built-in OpenAI-compatible models from `dify_plugin_sdk` through `self.get_model_instance()`.

| Operation | Provider hook | Request |
| --- | --- | --- |
| Chat and text completion | `_invoke` | `LLMRequest` |
| Polling | `_start_polling`, `_check_polling` | `StartPollingRequest`, `CheckPollingRequest` |
| Embedding | `_invoke`, `_invoke_multimodal` | `EmbeddingRequest`, `MultimodalEmbeddingRequest` |
| Reranking | `_invoke`, `_invoke_multimodal` | `RerankRequest`, `MultimodalRerankRequest` |
| Speech synthesis, transcription, moderation | `_invoke` | `TTSRequest`, `SpeechRequest`, `ModerationRequest` |

Use `request.user_id` for the caller identity.
LLMs can implement the synchronous hook `def prepare_request(self, request: LLMRequest) -> None` to adapt credentials and parameters before the SDK resolves parameter defaults and pricing.
The OpenAI compatible adapter also calls this hook for credential validation and token estimation, where model parameters can be empty.
Check `request.purpose` (`"invoke"`, `"validate"` or `"count"`) when these operations need different defaults.
For example, [LongCat](tests/dify/longcat.patch) forces chat mode for provider calls and preserves the requested mode for token estimates.
An explicit daemon `tool_choice` takes precedence over model defaults.
Support for forwarding this selection through a reverse invocation depends on the Dify version.

Online Drive plugins receive `OnlineDriveBrowseFilesRequest` and `OnlineDriveDownloadFileRequest` in their respective hooks.
Read credentials through `self.runtime.credentials`.
See the [model](tests/plugin/contract/models/llm.py) and [drive](tests/plugin/drive/drive.py) examples.

### Supported actions

LLM providers receive typed prompt messages in these hooks and in `get_num_tokens`.
Use `message.role` and `message.content` to read a prompt and `schema.pricing` to read the model schema returned by `await self.get_model_schema(model, credentials)`.
The OpenAI compatible LLM, embedding, rerank, transcription and TTS adapters are also available from `dify_plugin_sdk`.

| Family | Actions | Python interfaces and examples |
| --- | ---: | --- |
| Tool | 3 | Invoke a tool, validate provider credentials, or return runtime parameters. [Tool example](tests/plugin/tool/actions.py) |
| Model | 16 | Validate credentials, get a schema or token counts, invoke an LLM or poll its job, embed or rerank text and multimodal inputs, synthesize or transcribe audio, list voices, and moderate text. [Model interfaces](src/dify_plugin_sdk/model_modal.py) · [Provider example](tests/plugin/model/models.py) |
| Datasource | 6 | Validate credentials, crawl a website, list online documents, fetch page content, browse a drive, and download a file. [Datasource example](tests/plugin/contract/datasources/documents.py) |
| Trigger | 6 | Validate credentials, dispatch a callback, invoke an event, and create, refresh, or delete a subscription. [Trigger example](tests/plugin/contract/triggers/dispatch.py) |
| OAuth | 4 | Generate an authorization URL, exchange a callback, refresh credentials, and revoke access. [Provider hooks](src/dify_plugin_sdk/oauth.py) |
| Dynamic parameter | 1 | Fetch options for a Tool, a Trigger event, or a subscription constructor. [Examples](tests/test_provider_actions.py) |
| Agent strategy | 1 | Stream strategy messages, including binary results. [Agent example](tests/plugin/agent/agents/echo.py) |
| Endpoint | 1 | Receive a Werkzeug `Request` and return a `Response` with a buffered or streaming body. [Endpoint example](tests/plugin/endpoint/handler.py) |

### Endpoint and trigger responses

The browser-facing callback for a Trigger is serialized as a full HTTP response and preserves repeated headers.
For a Trigger that compresses a large iterable body, stream the compressed bytes through `iter_encoded()`.
A custom `get_data()` that materializes the body must also fit the uncompressed bytes in the frame budget.
For streaming endpoint responses (async iterables and generators) the daemon receives the status and headers first, then each body fragment.
For HEAD requests and status codes 204, 205 and 304, Endpoints and Triggers close the response without streaming its body.
The SDK splits any fragment whose hexadecimal representation and session envelope exceed `MAX_OUTPUT_FRAME_BYTES`.
Buffered and `FileWrapper` (`send_file`) endpoints send headers and body in one frame while they fit within `MAX_OUTPUT_FRAME_BYTES` (including empty bodies when headers fit), and automatically spill over to headers followed by chunked hex frames when larger.
Multi-frame endpoint responses require `dify-plugin-daemon >= 0.6.14` (daemon `0.6.10` can drop a buffered final chunk).
If a synchronous response iterator uses a thread-bound resource such as a SQLite cursor, open and close the resource inside that iterator.
For async hooks, Werkzeug close callbacks run in the request task.
For synchronous hooks, they run on a worker with the hook's original context, so they can reset its context variables and close reverse streams.
For blocking cleanup that can run in another thread, import `call_on_close_in_worker` from `dify_plugin_sdk` and register it with `call_on_close_in_worker(response, connection.close)`.
The SDK runs these callbacks in registration order with a copy of the request context, after closing the body and before calling Werkzeug's `Response.close()`.
The request and its uploaded files stay open until cleanup finishes, including when the request is cancelled.
Use an async body's `finally` for cleanup that needs to await I/O.

### Model responses

JSON and XML output templates recognize code fences from the first nonempty text chunk and forward earlier chunks with their role, tool, or usage metadata.
The SDK snapshots the model schema per invocation so concurrent requests use their own parameter defaults and prices.
The OpenAI compatible adapter uses choice zero for both buffered and streaming responses.
When a provider reports `finish_reason="length"`, the adapter preserves partial text and withholds all tool calls from that generation.
If there is no usable text and the only output is truncated tool calls, the invocation fails.
The OpenAI-compatible adapter matches streamed tool calls by provider ID and index, including when the provider supplies them in different chunks, binding explicit keys in each batch before resolving anonymous continuations.
The final response lists calls in the order their function data first arrived.
Conflicting IDs or indexes, or ambiguous anonymous continuations when multiple tool calls remain open, cause the model invocation to fail before tool dispatch.
Split tool names are concatenated incrementally while exact repeated full-name echoes are deduplicated.
The embedding adapter requires positive context and batch sizes.
The rerank adapter accepts an empty result list, checks each document index and finite relevance score, and returns at most the requested non-negative `top_n`.
A TTS consumer should concatenate decoded audio chunks in arrival order.
Both buffered and streaming TTS responses are split automatically to fit within `MAX_OUTPUT_FRAME_BYTES`.

The OpenAI-compatible provider uses the endpoint's token counts when supplied.
It forwards the optional `system_fingerprint` in the buffered result or the final stream chunk.
For missing counts it uses the GPT-2 tokenizer in a bounded worker pool.
The SDK excludes locally generated tool call IDs from completion estimates.
Offline deployments using estimation need a populated tiktoken cache.
SDK HTTP requests use HTTPX2.
The tokenizer also brings Requests into its dependency tree.

## Runtime limits

Set `MAX_WORKER` to limit concurrent requests.
Up to eight synchronous hooks can execute at once per event loop.
A hook waiting for a reverse call or paused at `yield` keeps its thread and releases its execution slot, allowing Dify to call back into the same plugin.
Include those waiting threads when choosing `MAX_WORKER`.
Reverse replies share byte budgets per session and per connection, including incomplete HTTP replies.
The defaults are 8 MiB per session (`MAX_SESSION_BUFFER_BYTES`) and 64 MiB in total (`MAX_BUFFER_BYTES`).
Stdio and TCP apply the same limits separately to stream and invocation frames waiting for the writer.
Terminal messages can still be delivered at capacity.
For HTTP, `MAX_REQUEST_TIMEOUT` limits the time to read the input body and the idle time between response frames.
A disconnect cancels the request.
Reverse HTTP requests must fit the daemon's 6 MiB transaction reader.
An overflowing session receives an error and its retained data is released.

### Cancellation and timeouts

For stdio and TCP, `MAX_INVOCATION_TIMEOUT` limits the time to send a reverse call and the wait for each reply.
These limits cannot interrupt a blocking library call in a synchronous hook.
Call `Plugin.cancel(session_id)` from the plugin's event loop to cancel an active request in the same process.
When accepted, cancellation closes the session and wakes callers waiting for reverse replies with `SessionClosedError`.
Queued reverse calls check the session before writing and cancelled stream writes raise `asyncio.CancelledError`.
On writable stdout the request ends with `error(CancelledError)` followed by `end`, even if the plugin catches cancellation or cleanup raises another error.
Use `asyncio.TaskGroup` for concurrent subtasks inside an async handler so sibling failures cancel children promptly.

Daemon versions `0.6.10`–`0.6.16` do not forward workflow stop or timeout signals to running stdio sessions.
An earlier write may have succeeded even if its acknowledgment was lost.
Use a stable business idempotency key for external writes because workflow retries and crash replays receive new session IDs.

### Frames and files

Each stdio input line can contain up to 128 MiB before its terminating LF by default, so a 50 MiB workflow audio upload fits after hex encoding.
Tool and Agent file parameters retain their session's `HTTPX_TIMEOUT` and `MAX_INPUT_FRAME_BYTES` for downloads.
On daemon `>= 0.6.14`, set custom SDK limits (`MAX_INPUT_FRAME_BYTES`, `MAX_OUTPUT_FRAME_BYTES`, `MAX_WORKER`) in the plugin's `.env` file or `DifyPluginEnv(...)`.
Keep `MAX_OUTPUT_FRAME_BYTES` at or below the daemon's stdio scanner limit.
The default `MAX_ACTIVE_REQUEST_BYTES` is 512 MiB per stdio connection.
Each active forward request uses the byte length of its first JSON line, including the line ending, until the request ends.
A request that would exceed this budget receives a session `BufferError` followed by `end`.
The runtime continues to deliver reverse replies for active sessions.
`SHUTDOWN_TIMEOUT` bounds stalled stdout draining (a sliding window that continues while bytes keep draining) as well as transport close on exit.
When a session closes, the SDK gives explicit asynchronous HTTP body cleanup up to `SHUTDOWN_TIMEOUT` to finish in the request task.
Plugin code must cooperate with task cancellation and bound any blocking work.
Speech hooks receive a seekable temporary file, and the OpenAI compatible adapter also uses temporary storage to replay large uploads on redirects.
Allow space for both files when sizing the plugin's temporary directory.
The default stdio output limit is 5 MiB per complete frame, and Tool `blob_chunk` frames, Agent-forwarded blobs, and chunk-enabled Online Drive downloads adapt chunk size to fit the configured `MAX_OUTPUT_FRAME_BYTES` and metadata overhead.
An online drive emits a single inline blob by default (failing upfront if the encoded frame exceeds `MAX_OUTPUT_FRAME_BYTES`).
Override `OnlineDriveDatasource.accepts_download_chunks` only after confirming that the Pipeline workers can reassemble downloads (`Dify >= 1.20.0`).
When enabled, downloads larger than the smaller of 3 MiB and the configured single-frame budget are automatically chunked.

## Development

Run the SDK checks from the repository root.

```bash
just dev       # Sync dependencies and install Git hooks
just check     # Check the lockfile, formatting and linting
just test      # Run the SDK tests
just coverage  # Check line and branch coverage
just build     # Build the wheel and source distribution in dist/
just docs      # Prepare the overview and schema reference for MkDocs
```

Follow the [contributor guide](CONTRIBUTING.md#compare-with-the-released-sdk) to prepare a separate interpreter with `dify-plugin==0.11.1` and its pinned dependencies.
Run `just test-forward "$DIFY_TEST_RELEASE_PYTHON" dist/*.whl` to compare async and synchronous plugin responses with the release over stdio.
Run `just test-daemon /path/to/dify-plugin-daemon` on Linux with a daemon checkout and Go to test installation and stdio requests.
To drive the Dify CLI from a synchronous test, import `IntegrationConfig` and `PluginRunner` from `dify_plugin_sdk.integration`.
Use `with PluginRunner(IntegrationConfig(), plugin_path) as runner:` to ensure the CLI process stops when the test exits.
See the [daemon image tests](tests/daemon/README.md) and [runtime plan](docs/async-runtime-plan.md) for deployment checks and limitations.

## License

[Apache License 2.0](LICENSE)

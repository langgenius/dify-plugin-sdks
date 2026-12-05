# Dify Plugin SDK for asyncio

This alpha package runs Python 3.12+ plugins over the daemon's local stdio transport on Linux.
The runtime handles all 38 forward actions registered by Dify Plugin SDK 0.11.1.
Build the package from the repository root with `just build-async`.
The wheel and source distribution are written to `packages/dify-plugin-async/dist/`.

## Write a plugin

Declare the entrypoint, providers and tools in the usual plugin YAML files.
In the entrypoint module, start the runtime from the plugin directory.

```python
from dify_plugin_async import Plugin

if __name__ == "__main__":
    Plugin().run()
```

A Tool can await a reverse invocation and yield each message as it becomes available.
The manifest must grant the plugin storage access for this example.

```python
from collections.abc import AsyncGenerator

from dify_plugin_async import Tool, ToolMessage


class Lookup(Tool):
    async def _invoke(self, tool_parameters: dict) -> AsyncGenerator[ToolMessage, None]:
        value = await self.session.storage.get(tool_parameters["key"])
        yield self.create_text_message(value.decode())
```

Tools can import `CredentialType` from `dify_plugin_async` and compare `self.runtime.credential_type` with `CredentialType.API_KEY`, `CredentialType.OAUTH`, or `CredentialType.UNAUTHORIZED`.

For a streaming reverse LLM call, use `async with aclosing(await session.model.llm.invoke(...)) as chunks` and iterate with `async for`.
The first iteration starts the call and leaving the context releases unread replies.
With `stream=False`, the same await returns the assembled result.
The assembled result retains the last nonempty `system_fingerprint` received from Dify.
A plugin can call another tool with `async with aclosing(await session.tool.invoke_builtin_tool(...)) as messages`.
Import `aclosing` from `contextlib` and iterate over the messages with `async for`.
The same interface supports workflow and API tools, and `session.tool.invoke` accepts a `ToolProviderType`.

## Forward actions

Keep the provider, event, model and route names in the plugin's YAML declarations.
Write scalar hooks as coroutines and streaming hooks as async generators.
The daemon selects the handler using the request's `type` and `action`.
A model plugin can implement `_invoke` and, for multimodal embedding or reranking, `_invoke_multimodal`.
LLM providers receive typed prompt messages in these hooks and in `get_num_tokens`.
Use `message.role` and `message.content` to read a prompt and `schema.pricing` to read the model schema returned by `await self.get_model_schema(model, credentials)`.
The OpenAI compatible LLM, embedding, rerank, transcription and TTS adapters are also available from `dify_plugin_async`.

| Family | Actions | Python interfaces and examples |
| --- | ---: | --- |
| Tool | 3 | Invoke a tool, validate provider credentials, or return runtime parameters. [Tool example](tests/plugin/tool/) |
| Model | 16 | Validate credentials, get a schema or token counts, invoke an LLM or poll its job, embed or rerank text and multimodal inputs, synthesize or transcribe audio, list voices, and moderate text. [Model interfaces](src/dify_plugin_async/model_modal.py) · [Provider example](tests/plugin/model/) |
| Datasource | 6 | Validate credentials, crawl a website, list online documents, fetch page content, browse a drive, and download a file. [Datasource examples](tests/plugin/contract/datasources/) |
| Trigger | 6 | Validate credentials, dispatch a callback, invoke an event, and create, refresh, or delete a subscription. [Trigger example](tests/plugin/contract/triggers/) |
| OAuth | 4 | Generate an authorization URL, exchange a callback, refresh credentials, and revoke access. [Provider hooks](src/dify_plugin_async/oauth.py) |
| Dynamic parameter | 1 | Fetch options for a Tool, a Trigger event, or a subscription constructor. [Examples](tests/test_provider_actions.py) |
| Agent strategy | 1 | Stream strategy messages, including binary results. [Agent example](tests/plugin/agent/) |
| Endpoint | 1 | Receive a Werkzeug `Request` and return a `Response` with a buffered or streaming body. [Endpoint example](tests/plugin/endpoint/) |

For streaming endpoint responses the daemon receives the status and headers first, then each body fragment.
If a synchronous response iterator uses a thread-bound resource such as a SQLite cursor, open and close the resource inside that iterator.
The SDK runs Werkzeug response close callbacks in the request task, where they can reset the request's context variables.
For blocking cleanup that can run in another thread, import `call_on_close_in_worker` from `dify_plugin_async` and register it with `call_on_close_in_worker(response, connection.close)`.
The SDK runs these callbacks in registration order with a copy of the request context, after closing the body and before calling Werkzeug's `Response.close()`.
The request and its uploaded files stay open until cleanup finishes, including when the request is cancelled.
Use an async body's `finally` for cleanup that needs to await I/O.
JSON and XML output templates recognize code fences from the first nonempty text chunk and forward earlier chunks with their role, tool, or usage metadata.
A TTS consumer should concatenate decoded audio chunks in arrival order.
The upstream HTTP stream can split one audio segment across several frames.
The browser-facing callback for a Trigger is serialized as a full HTTP response and preserves repeated headers.

## Runtime limits

Set `MAX_WORKER` to limit concurrent requests.
Reverse replies share byte budgets per session and per connection.
An overflowing session receives an error and its retained data is released.
When the runtime accepts `Plugin.cancel(session_id)`, it closes that request's Session and wakes callers waiting for reverse replies.
A plugin can still release files and provider connections in `finally`.
On writable stdout the request ends with `error(CancelledError)` followed by `end`, even if the plugin catches cancellation or cleanup raises another error.
An earlier write to Dify can have taken effect if its acknowledgment was lost.

Each stdio input line can contain up to 128 MiB before its terminating LF by default, so a 50 MiB workflow audio upload fits after hex encoding.
Set `MAX_INPUT_FRAME_BYTES` in the plugin environment to choose a different limit.
The default `MAX_ACTIVE_REQUEST_BYTES` is 512 MiB per stdio connection.
Each active forward request uses the byte length of its first JSON line, including the line ending, until the request ends.
A request that would exceed this budget receives a session `BufferError` followed by `end`.
The runtime continues to deliver reverse replies for active sessions.
Speech hooks receive a seekable temporary file, and the OpenAI compatible adapter also uses temporary storage to replay large uploads on redirects.
Allow space for both files when sizing the plugin's temporary directory.
The default stdio output limit is 5 MiB per complete frame.
An online drive emits a single blob by default and reports an error if the encoded frame is too large.
Override `OnlineDriveDatasource.accepts_download_chunks` only when the deployment has confirmed that its Pipeline workers can reassemble downloads.

The OpenAI compatible provider uses the endpoint's token counts when supplied.
It also forwards the endpoint's optional `system_fingerprint` in the buffered result or the final stream chunk.
The endpoint validates model parameter ranges and any options that the provider defines.
A rejected invocation carries the provider's error back to Dify.
For missing counts it uses the GPT-2 tokenizer in a bounded worker pool.
Offline deployments using estimation need a populated tiktoken cache.
SDK HTTP requests use HTTPX2.
The tokenizer also brings Requests into its dependency tree.

## Test a distribution

Run `just test-async` for the subprocess, transport and HTTP tests.
Run `just test-async-daemon /path/to/dify-plugin-daemon` with a Linux checkout of daemon 0.6.10, 0.6.14, 0.6.15 or 0.6.16 to exercise its default and mirror installers.
The test builds the SDK wheel and packages each example, then exercises package validation, installation and stdio requests through the daemon using a temporary Go overlay.
To compare a built wheel with the published SDK over stdio, run the following from the repository root.
Use an interpreter with `dify-plugin==0.11.1` installed.
The check installs the candidate wheel in a fresh environment, records the published plugin's responses and replays the same requests against the candidate.

```bash
just build-async
just test-async-forward /path/to/published-sdk/bin/python packages/dify-plugin-async/dist/*.whl
```

The repository tracks TCP, the serverless transport and the remaining release checks in the [runtime plan](../../docs/async-runtime-plan.md).
The Linux [daemon image test](tests/daemon/README.md) installs the same archives in all three published images using their original Python and uv.

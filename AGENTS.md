# AGENTS.md

This file provides guidance for agents working with code in this repository.

## Development Commands

### Python SDK Development

**Testing:**

```bash
just test                              # Run SDK tests
just test tests/test_tool_actions.py   # Run the tool action tests
just coverage                          # Check line and branch coverage
```

**Linting and Formatting:**

```bash
just check                             # Check lockfile, formatting, and linting
just lint                              # Format and apply lint fixes
just fmt                               # Apply formatting fixes
```

**Documentation Generation:**

```bash
just docs                              # Generate the overview and schema reference
```

**Build and Environment:**

```bash
just dev                               # Sync default dev dependencies
just build                             # Build source and wheel distributions
just clean                             # Remove local build/test artifacts
```

## Project Architecture

### Repository Structure

- `pyproject.toml` defines the `dify-plugin-sdk` distribution.
- `src/dify_plugin_sdk/` contains the Python SDK.
- `tests/` contains SDK tests, plugin fixtures, and acceptance checks.

### Core SDK Architecture

The async interfaces in `dify_plugin_sdk` and synchronous interfaces in `dify_plugin_sdk.sync` share one `Plugin` runtime and the same data models.

#### Core Components (`src/dify_plugin_sdk/`)

- `plugin.py` runs the asyncio event loop, manages connections and dispatches requests.
- `session.py` manages each session and reverse calls to Dify.
- `registration.py` loads plugin declarations and handlers.
- `config.py` defines runtime settings in `DifyPluginEnv`.

#### Plugin Types

- `model.py` and `model_modal.py` define model interfaces.
- `tool.py`, `agent.py`, `endpoint.py` and `trigger.py` define tools, agent strategies, endpoints and triggers.
- `datasource.py` and `drive.py` define datasource interfaces.

#### Communication Patterns

1. `local` uses the daemon's stdio connection in `plugin.py`.
2. `remote` connects to the daemon over TCP in `remote.py`.
3. `serverless` serves HTTP in `serverless.py`.

#### Plugin Manifest System

- `manifest.yaml` declares plugin metadata, provider paths, permissions and the Python entrypoint.
- `manifest.py` validates the manifest and `declarations.py` loads plugin YAML and Python implementations.

### Key Architectural Patterns

#### Session-based Runtime

- Each plugin operation runs in a `Session` context
- Sessions provide access to invocations (model, tool, app, storage, file)
- Reverse invocations allow plugins to call Dify services

#### Multi-Modal Communication

- **Full-duplex:** Real-time bidirectional communication (Local/Remote)
- **HTTP streaming:** Newline-delimited JSON frames for serverless environments
- **Blob handling:** Chunked transfer for large binary data

#### Provider-Tool Architecture

- **Providers:** Authentication and configuration management
- **Tools:** Individual operations within a provider
- **Credentials:** OAuth and API key management with validation

## Version Management

- `[project].version` in `pyproject.toml` identifies the SDK release.
- `version` in `manifest.yaml` identifies the plugin release.
- `meta.version` identifies the manifest schema and `meta.minimum_dify_version` declares the earliest supported Dify version.

## Development Workflow

1. Implement plugin interfaces in the appropriate category
2. Run `just check` for every change
3. Run `just test` for code or SDK interface changes

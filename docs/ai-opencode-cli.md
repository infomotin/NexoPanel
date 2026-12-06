# NexoPanel AI: Provider Connectivity and the OpenCode CLI

## 1. Scope

This document describes the `/ai` → **OpenCode CLI** section and the API that
backs it. The section answers two questions:

1. *How do I connect a model provider to the coding agent?* - by pasting the
   API key of a gateway from the catalogue (OpenCode Zen, OpenRouter, NVIDIA
   NIM, OpenAI, DeepSeek, Moonshot/Kimi, SiliconFlow, DashScope/Qwen, Zhipu
   GLM, Groq, Mistral, Together, Cerebras, Gemini, xAI, GitHub Models and
   more).
2. *Where is my OpenCode CLI?* - the section shows the installed binary, the
   configuration, the connected gateways and runs the CLI directly inside the
   panel, including a coding session in the source tree of a deployed
   application.

| Area | Production path |
|---|---|
| HTTP API, request models | `backend/app/api/v1/ai.py` |
| Catalogue of connectable gateways | `backend/app/services/ai_providers.py` |
| Agent configuration, CLI runner | `backend/app/services/ai_opencode.py` |
| Provider ↔ agent binding, workspaces | `backend/app/services/ai_agent_providers.py` |
| Privileged writes to the agent environment | `backend/app/services/executor.py`, `backend/daemon/nexopanel_daemon.py` |
| ORM record | `backend/app/db/models.py` (`AIProvider.agent_config`) |
| Frontend page | `frontend/pages/ai.vue` |

The section is guarded by the existing `ai:read` / `ai:write` permissions.

## 2. How a provider is connected

```
browser ──► /ai/providers/{id}/agent/connect
               │
               ├─► app/services/ai_agent_providers.py  (validation, binding)
               │     ├─► ai_providers.build_opencode_provider()  → opencode.json entry
               │     └─► AIProvider.agent_config                  → binding in the database
               │
               ├─► daemon: write_agent_env                       → /etc/nexopanel/agent.env
               └─► systemctl restart nexopanel-opencode.service  → the agent picks the key up
```

### 2.1 The key never lands in the configuration

`opencode.json` only ever contains a reference:

```json
{
  "providers": {
    "openrouter": {
      "name": "OpenRouter",
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "https://openrouter.ai/api/v1",
        "apiKey": "{env:NEXOPANEL_AGENT_PROVIDER_OPENROUTER_API_KEY}"
      },
      "models": { "deepseek/deepseek-chat": { "...": "..." } }
    }
  }
}
```

The value itself is stored twice, both times encrypted or root-owned:

* in the panel database, encrypted with the panel master key
  (`AIProvider.api_key_encrypted`),
* in `/etc/nexopanel/agent.env` (`root:nexopanel`, mode `0640`), written by the
  privileged daemon. The daemon only accepts variables that match
  `^[A-Z][A-Z0-9_]{0,63}$` and values without newlines; the password of the
  agent server and the host/port settings are never touched.

The panel reads the environment file (it is group readable) to show whether a
key is present; it never returns the value.

### 2.2 The catalogue

`ai_providers.PROVIDER_PRESETS` is the single source of truth for the UI, the
validation and the agent configuration. A preset carries:

| Field | Meaning |
|---|---|
| `id` | Stable slug; also the provider id inside `opencode.json` |
| `label` | Name shown in the UI |
| `kind` | `openai-compatible` or `anthropic` - decides the SDK package |
| `base_url` | Default endpoint (may be overridden by the operator) |
| `models` | Default model list, registered in the agent configuration |
| `docs_url` | Where the operator gets the key |
| `tags` | `free`, `china`, `coding`, `local`, … (used by the UI filter) |
| `requires_key` | `false` for local servers such as Ollama |

The model ids and the base URL are validated before they reach the agent
configuration: a model id has to match `^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$`
and a base URL has to be an absolute `http(s)` URL without credentials, query
or fragment.

### 2.3 Switching the local model keeps the gateways

`ai_models.sync_agent_config()` rebuilds `opencode.json` whenever the active
local model changes. It reads the already connected gateways from the current
configuration (`ai_opencode.current_extra_providers()`) and writes them back,
so switching the local model never disconnects a gateway.

## 3. The direct CLI access

### 3.1 The commands

`opencode` is executed without a shell (`asyncio.create_subprocess_exec`), the
prompt is passed through stdin and the command is restricted to an allowlist:

| Command | Argument vector |
|---|---|
| `version` | `--version` |
| `help` | `--help` |
| `models` | `models --standalone` |
| `run` | `run --standalone [--model provider/model] [--agent build]` |

`--standalone` gives the invocation its own private server, so a panel run
never collides with the background service of another user.

### 3.2 The working directories

The CLI runs with the permissions of the panel worker (`nexopanel`), so it may
only work in a directory the panel manages:

* `/var/lib/nexopanel/workspace` - the agent workspace, and
* `/var/lib/nexopanel/deployments` - the deployment workspace, which holds the
  source tree of every deployed application.

The path is resolved before it is used, so a symlink cannot leave those roots,
and it has to exist. `GET /ai/agent/workspaces` lists the directories, the
source tree of every deployment among them. The changes the agent makes in a
deployment source tree are part of the next deployment, because the
orchestrator builds the release from exactly that directory.

The agent service itself is sandboxed by systemd (`ProtectSystem=strict`); the
installer grants it write access to its home, to the workspace and to the
deployment workspace.

### 3.3 The environment of the invocation

The CLI inherits the agent's environment file, so it sees the same provider
keys as the running agent. Nothing else from the panel process is passed on:
the environment is rebuilt from scratch (`PATH`, `HOME`, the XDG directories,
the locale and the agent environment file).

### 3.4 The audit trail

Every CLI run is written to the audit trail (`ai.agent.cli.run`) with the
command, the model, the agent, the working directory, the exit code and the
duration. The output itself is not stored in the audit trail.

## 4. API surface

| Method | Path | Permission | Purpose |
|---|---|---|---|
| `GET` | `/ai/providers/presets` | `ai:read` | The catalogue of connectable gateways |
| `GET` | `/ai/agent/providers` | `ai:read` | The gateways connected to the agent |
| `POST` | `/ai/providers/{id}/agent/connect` | `ai:write` | Connect a gateway with its API key |
| `POST` | `/ai/providers/{id}/agent/disconnect` | `ai:write` | Remove a gateway from the agent |
| `GET` | `/ai/agent/cli` | `ai:read` | The CLI state, the workspaces and the models |
| `GET` | `/ai/agent/workspaces` | `ai:read` | The directories the agent may work in |
| `POST` | `/ai/agent/cli/run` | `ai:write` | Run the CLI directly |

A provider that is deleted in the panel is removed from the agent as well, and
a new API key of a connected provider is pushed to the agent's environment
file.

## 5. Failure modes

| Situation | Result |
|---|---|
| The CLI is not installed | `400` - "The OpenCode CLI is not installed on this host." |
| The working directory is outside the managed roots | `400` |
| The command is not on the allowlist | `422` (request validation) |
| The model references a provider that is not connected | `400` |
| The daemon refuses the environment write | `422` - the error of the daemon |
| The CLI runs longer than the timeout | `400` - "The OpenCode CLI did not finish within the time limit." |
| The CLI writes more than 512 KiB | The output is truncated to the newest bytes |

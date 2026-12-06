# NexoPanel AI: Provider Connectivity and the OpenCode CLI

## 1. Scope

This document describes the `/ai` → **OpenCode CLI** section and the API that
backs it. The section answers three questions:

1. *How do I connect a model provider to the coding agent?* - by pasting the
   API key of a gateway from the catalogue (OpenCode Zen, OpenRouter, NVIDIA
   NIM, OpenAI, DeepSeek, Moonshot/Kimi, SiliconFlow, DashScope/Qwen, Zhipu
   GLM, Groq, Mistral, Together, Cerebras, Gemini, xAI, GitHub Models and
   more).
2. *Where is my OpenCode CLI?* - the section shows the installed binary, the
   configuration, the connected gateways and runs the CLI directly inside the
   panel, including a coding session in the source tree of a deployed
   application.
3. *Why is the agent stopped?* - the agent is a service that belongs to a
   request. It is started when a request needs it and stopped again when it
   was idle.

| Area | Production path |
|---|---|
| HTTP API, request models | `backend/app/api/v1/ai.py` |
| Catalogue of connectable gateways | `backend/app/services/ai_providers.py` |
| Agent configuration, CLI runner, lifecycle | `backend/app/services/ai_opencode.py` |
| Provider ↔ agent binding, workspaces | `backend/app/services/ai_agent_providers.py` |
| Privileged writes to the agent environment | `backend/app/services/executor.py`, `backend/daemon/nexopanel_daemon.py` |
| ORM record | `backend/app/db/models.py` (`AIProvider.agent_config`) |
| Frontend page | `frontend/pages/ai.vue` |
| Installer of the service | `scripts/install-agent.sh` |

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
| `run` | `run --standalone [--session ses_…] [--model provider/model] [--agent build]` |

`--standalone` gives the invocation its own private server, so a panel run
never collides with the background service of another user.

### 3.2 The working directories

The CLI runs with the permissions of the panel worker (`nexopanel`), so it may
only work in a directory the panel manages:

* `/var/lib/nexopanel/workspace` - the agent workspace,
* `/var/lib/nexopanel/deployments` - the deployment workspace, which holds the
  source tree of every automated deployment,
* `/srv/apps` - the isolated roots of hosted applications, and
* `/var/www` - the roots of one-click applications.

The path is resolved before it is used, so a symlink cannot leave those roots,
and it has to exist. `GET /ai/agent/workspaces` lists the directories, including
the editable source tree of every deployment and the source root of every
hosted application. The OpenCode CLI page groups these entries under **Work
path**. **Save for agent sessions** stores the selected path, model and agent
as the defaults used by agent chats.

The changes the agent makes in a deployment source tree are part of the next
deployment, because the orchestrator builds the release from exactly that
directory. Hosted applications keep their own Unix ownership; the normal Unix
permissions still apply to the files the agent changes.

The agent service itself is sandboxed by systemd (`ProtectSystem=strict`); the
installer grants its sandbox access to its home, the workspace, the deployment
workspace and the managed application roots.

### 3.3 The environment of the invocation

The CLI inherits **both** environment files of the agent:

* `/etc/nexopanel/agent.env` - the password of the agent server and the keys of
  the connected gateways, and
* `/etc/nexopanel/llm.env` - the key of the local inference engine.

The second file matters: the agent configuration references the key of the
local model as `{env:LLM_API_KEY}`, and the systemd unit loads the file. A CLI
invocation that does not see it fails with `Invalid API Key`, although the
agent itself answers. Nothing else from the panel process is passed on: the
environment is rebuilt from scratch (`PATH`, `HOME`, the XDG directories, the
locale and the two environment files).

### 3.4 The sessions

A run without a session starts a new one. A run with a session continues it,
so the agent keeps its context:

```json
POST /api/v1/ai/agent/cli/run
{
  "command": "run",
  "prompt": "And now the tests",
  "session_id": "ses_np1a2b3c4",
  "model": "nexopanel-local/qwen2.5-1.5b-instruct-q4_k_m",
  "agent": "build",
  "working_dir": "/var/lib/nexopanel/workspace"
}
```

The session id is validated (`^ses_[A-Za-z0-9_-]{1,64}$`) because it is handed
to the CLI as an argument. The console of the UI creates one with **New
session** and sends it with every following run; the id of the last run is
shown next to the exit code of the console.

### 3.5 The audit trail

Every CLI run is written to the audit trail (`ai.agent.cli.run`) with the
command, the model, the agent, the session, the working directory, the exit
code and the duration. The output itself is not stored in the audit trail.

## 4. The lifecycle of the agent

The agent is a service that belongs to a request. It is **not** running while
nothing needs it:

| Moment | What happens |
|---|---|
| The host boots | The unit is disabled - the agent stays stopped. |
| A request needs the agent (a chat in Full Agentic Mode, the self-test) | `ensure_running()` starts the unit through the privileged daemon and waits until the agent answers (at most `AI_AGENT_START_TIMEOUT` seconds). |
| The agent answers | The request is served; the answer comes from the agent itself. |
| The agent was idle for `AI_AGENT_IDLE_STOP_SECONDS` (default 15 minutes) | The panel stops the unit again. |
| The panel is restarted while the agent runs | The idle timer starts again, so the agent does not stay up forever. |

The state is visible in the UI: the card **Agentic Engine (OpenCode CLI)**
shows *Running*, *Stopped · on demand* or *Not installed*, and the OpenCode
CLI console shows the same state with a Start/Stop button.

| Setting | Default | Meaning |
|---|---|---|
| `AI_AGENT_AUTOSTART` | `true` | A request may start the agent |
| `AI_AGENT_IDLE_STOP_SECONDS` | `900` | The idle time before the agent stops |
| `AI_AGENT_START_TIMEOUT` | `60` | How long the panel waits for the agent |

An operator who wants a permanently running agent installs it with
`scripts/install-agent.sh --enable`; the unit then starts with the host and
the panel never stops it.

The unit itself is written for this model:

```ini
Restart=on-failure          # a crash is repaired, a deliberate stop stays
SuccessExitStatus=143       # SIGTERM (the stop signal) is a successful stop
TimeoutStopSec=20
```

Without `SuccessExitStatus=143` systemd reports the unit as *failed* after
every stop, because the agent ends with the status 143.

## 5. API surface

| Method | Path | Permission | Purpose |
|---|---|---|---|
| `GET` | `/ai/providers/presets` | `ai:read` | The catalogue of connectable gateways |
| `GET` | `/ai/agent/providers` | `ai:read` | The gateways connected to the agent |
| `POST` | `/ai/providers/{id}/agent/connect` | `ai:write` | Connect a gateway with its API key |
| `POST` | `/ai/providers/{id}/agent/disconnect` | `ai:write` | Remove a gateway from the agent |
| `GET` | `/ai/agent/cli` | `ai:read` | The CLI state, the service state, the workspaces and the models |
| `GET` | `/ai/agent/workspaces` | `ai:read` | The directories the agent may work in |
| `POST` | `/ai/agent/cli/run` | `ai:write` | Run the CLI directly (with an optional session) |
| `GET` | `/ai/agent` | `ai:read` | The state of the agent service |
| `POST` | `/ai/agent/control?action=start\|stop\|restart` | `ai:write` | The lifecycle of the agent service |
| `POST` | `/ai/agent/self-test` | `ai:read` | A tiny agentic task (starts the agent on demand) |

A provider that is deleted in the panel is removed from the agent as well, and
a new API key of a connected provider is pushed to the agent's environment
file.

## 6. Failure modes

| Situation | Result |
|---|---|
| The CLI is not installed | `400` - "The OpenCode CLI is not installed on this host." |
| The working directory is outside the managed roots | `400` |
| The command is not on the allowlist | `422` (request validation) |
| The model references a provider that is not connected | `400` |
| The session id is malformed | `400` - the id has to match `ses_[A-Za-z0-9_-]{1,64}` |
| The daemon refuses the environment write | `422` - the error of the daemon |
| The CLI runs longer than the timeout | `400` - "The OpenCode CLI did not finish within the time limit." |
| The CLI writes more than 512 KiB | The output is truncated to the newest bytes |
| The agent is stopped and the automatic start is disabled | The chat reports "The OpenCode agent is stopped. Start it in AI → Settings." |
| The agent does not answer within `AI_AGENT_START_TIMEOUT` | The request fails with the reason - the agent is never left half-started |

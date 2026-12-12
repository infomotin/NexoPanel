# NexoPanel AI: Provider Connectivity and the OpenCode CLI

> **Scope.** This document describes the **behaviour** of the AI section. The
> code layout lives in [`developer-guide.md`](./developer-guide.md) and the
> operator view in [`user-manual.md`](./user-manual.md).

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
  privileged daemon. The daemon only accepts provider variables that match
  `^NEXOPANEL_AGENT_PROVIDER_[A-Z0-9_]{1,48}$` and values without newlines;
  the password of the agent server and the host/port settings are never
  touched.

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
so switching the local model never disconnects a gateway. The local provider
is always registered independently of the cloud gateways. If the selected
gateway is removed, both the default model in `opencode.json` and the saved
agent model fall back to the local llama.cpp model.

## 3. The direct CLI access

### 3.1 The commands

`opencode` is executed without a shell (`asyncio.create_subprocess_exec`), the
prompt is passed through stdin and the command is restricted to an allowlist:

| Command | Argument vector |
|---|---|
| `version` | `--version` |
| `help` | `--help` |
| `models` | `models --standalone` |
| `run` | `run --standalone [--session ses_…] [--model provider/model] [--agent build] [--file path]…` |

`--standalone` gives the invocation its own private server, so a panel run
never collides with the background service of another user. The primary agent
can be `build` or `plan`; these are the two agents defined by the managed
OpenCode configuration.

A run with the local llama.cpp model receives a short instruction that keeps
the task in the selected repository and asks it to inspect files with the
available tools before changing them. Cloud-model prompts are unchanged. The
managed OpenCode configuration disables the web-search tool because the panel
does not configure a search provider; fetching an explicit URL remains
available.

### 3.2 The working directories

The CLI runs with the permissions of the panel worker (`nexopanel`), so it may
only work in a source that the panel explicitly manages:

* `/var/lib/nexopanel/workspace` - the agent workspace,
* a source tree below `/var/lib/nexopanel/deployments` that belongs to an
  automated deployment,
* an application root below `/srv/apps` that belongs to a hosted website, and
* an application root below `/var/www` that belongs to a one-click application.

The broad roots are only a boundary. The submitted path must resolve to the
exact source listed for a known deployment or application (or to the agent
workspace), so a request cannot silently move the agent to another
application below the same root. The path has to exist and a symlink cannot
leave the managed roots.

`GET /ai/agent/workspaces` lists these directories and groups them under
**Work path** in the OpenCode CLI page. **Save for agent sessions** stores the
selected path, model and agent as the defaults used by agent chats.

Deployment source trees already belong to `nexopanel`. Hosted and one-click
applications keep their own Unix owner and group. When one of these sources is
saved or used, the privileged daemon applies a POSIX ACL for `nexopanel` to
that selected source tree only. The application owner does not change, the
source does not become world-writable, dependency and cache trees are skipped,
and secret files are not granted to the agent. The following stays outside the
grant:

* the environment files (`.env`, `.env.*`) and other credential files
  (`credentials*`, `secrets.*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`,
  `wp-config.php`, `id_rsa*`, `.netrc`, `.npmrc`, `.pypirc`, …),
* the credential directories of the developer tools (`.aws`, `.ssh`,
  `.gnupg`, `.docker`, `.kube`),
* the dependency and cache trees (`node_modules`, `venv`, `.venv`, `vendor`,
  `__pycache__`, `.pytest_cache`, `.mypy_cache`, `.tox`).

Every granted directory receives the sticky bit, so the agent cannot unlink or
rename an owner-owned entry such as a secret, a dependency tree or a directory
that contains one of them; it can still edit the files and create new ones.
POSIX ACLs have no per-entry delete protection, so the sticky bit of the
whole tree is the price of that guarantee.
The `acl` package is installed with NexoPanel and is required by the agent
installer.

The daemon walks the selected source entry by entry with pinned file
descriptors and never follows a symbolic link. The ACL is applied to the
opened inode, so a file that is replaced by a link between the scan and the
update cannot redirect the grant to a file outside the source. Only the
descriptors of the current path and a small batch of files stay open, so the
grant does not depend on the file descriptor limit of the daemon. The
directories are protected before the write access is granted, and a failed
step restores the previous ACL byte by byte and the previous directory modes.

The mask of the POSIX ACL is written explicitly instead of being recalculated
by `setfacl`. The other accounts of the group class therefore keep the
effective rights they had before the grant, and the owning group of a file
does not receive more access than it had.

The changes the agent makes in a deployment source tree are part of the next
deployment, because the orchestrator builds the release from exactly that
directory. Changes in a hosted or one-click source tree are made in the live
application source selected by the operator. Agent chats revalidate the saved
source before every turn, so a source that was removed or replaced after it
was saved cannot silently redirect the agent. The validation resolves the
source in the database, so a saved application stays valid even when it is
older than the bounded work-path list of the interface. The comparison uses
the resolved path, so a source that is stored with another spelling - a
trailing slash, a relative component or a symbolic link - stays selectable.

The agent service itself is sandboxed by systemd (`ProtectSystem=strict`); the
installer grants its sandbox access to its home, the workspace, the deployment
workspace and the managed application roots. Unix permissions and the narrow
ACL still decide which application files the agent can actually change. The
panel and privileged daemon receive the same configured application roots in
their systemd drop-ins; a custom `NEXOPANEL_HOSTING_APP_ROOT` or
`NEXOPANEL_WEB_ROOT_BASE` therefore uses the same boundary in both places.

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

A run without a session starts a new one. The panel generates the id on the
server and passes it to OpenCode, which creates the session when it does not
exist yet. A later run with the same id continues that session and keeps its
context:

```json
POST /api/v1/ai/agent/cli/run
{
  "command": "run",
  "prompt": "And now the tests",
  "session_id": "ses_<server-issued-id>",
  "model": "nexopanel-local/qwen2.5-1.5b-instruct-q4_k_m",
  "agent": "build",
  "working_dir": "/var/lib/nexopanel/workspace"
}
```

The session id is signed by the panel with the master key of the installation
(`NEXOPANEL_MASTER_KEY` or the master key file). The key material is read
once and kept for the lifetime of the panel process, so a session can always
be verified. The id must match `^ses_[A-Za-z0-9_-]{1,64}$` and its signature
must verify before it is handed to the CLI as an argument. The first id is
always generated on the server; a client cannot choose an arbitrary session
of the shared agent.
**New session** clears the current id so the next run receives a fresh
server-generated one; the id of the last run is shown next to the exit code of
the console.

### 3.5 The audit trail

Every CLI attempt is written to the audit trail (`ai.agent.cli.run`) with the
command, the model, the agent, the session, the working directory, the exit
code and the duration. Rejected request fields, paths, models and sessions,
timeouts and other runtime failures are recorded with the status `failed`. The
prompt and the output itself are not stored in the audit trail.

### 3.6 Attachments

`POST /ai/agent/cli/run` accepts `attachment_ids` — the ids returned by
`POST /ai/attachments`. Only the `run` command takes them (a read-only
`models`/`help`/`version` request that carries files is refused with `400`).

The agent's own tools are bounded by its working directory, so the panel
cannot hand the CLI a path in the private attachment store. Instead the run
stages a copy:

1. a random directory below `<working-dir>/.nexopanel/attachments/` is
   created with mode `0700`, and the copies are written with mode `0600`
   under their original, sanitised names;
2. the CLI receives each staged path relative to the working directory via
   `--file`, and the prompt lists the same paths, so the agent can read them
   with its own tools;
3. the staging tree is removed when the run ends (also on a timeout or an
   error), and the empty `.nexopanel` parents are removed only if the panel
   created them.

The mode `0700` matters because the working directory may be the web root of
a site: the web server cannot walk into the staging tree while the agent
reads the upload. A prompt may consist of attachments only; the API then
substitutes "Review the attached file(s) and continue with the task."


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

`scripts/install-agent.sh` writes the unit, keeps the existing provider keys
of the agent environment and synchronizes the configured application roots
with the panel and the privileged daemon through systemd drop-ins. The panel
requires the daemon, so the installer restarts the daemon and starts the
panel again afterwards. A service that cannot be restarted is reported as an
error, so the installation never ends with a silently stopped panel.

## 5. API surface

| Method | Path | Permission | Purpose |
|---|---|---|---|
| `GET` | `/ai/providers/presets` | `ai:read` | The catalogue of connectable gateways |
| `GET` | `/ai/agent/providers` | `ai:read` | The gateways connected to the agent |
| `DELETE` | `/ai/agent/providers/{agent-id}` | `ai:write` | Remove an orphaned gateway from the agent configuration |
| `POST` | `/ai/providers/{id}/agent/connect` | `ai:write` | Connect a gateway with its API key |
| `POST` | `/ai/providers/{id}/agent/disconnect` | `ai:write` | Remove a gateway from the agent |
| `GET` | `/ai/agent/cli` | `ai:read` | The CLI state, the service state, the workspaces and the models |
| `GET` | `/ai/agent/workspaces` | `ai:read` | The directories the agent may work in |
| `POST` | `/ai/agent/cli/run` | `ai:write` | Run the CLI directly (with an optional session and `attachment_ids` for `run`) |
| `POST` | `/ai/attachments` | `ai:write` | Upload one image, PDF or text file for a prompt |
| `GET` | `/ai/attachments/{id}/download` | `ai:read` | The bytes of an attachment |
| `DELETE` | `/ai/attachments/{id}` | `ai:write` | Delete an attachment |
| `GET` | `/ai/agent` | `ai:read` | The state of the agent service |
| `POST` | `/ai/agent/control?action=start\|stop\|restart` | `ai:write` | The lifecycle of the agent service |
| `POST` | `/ai/agent/self-test` | `ai:read` | A tiny agentic task (starts the agent on demand) |

A provider that is deleted in the panel is removed from the agent as well, and
a new API key of a connected provider is pushed to the agent's environment
file. Configuration and credential writes are checked and rolled back when
possible. If the panel database cannot store a change, the agent files are
restored as well, so both sides keep the previous state; only the provider
keys of the agent environment are restored, because the other values belong
to the agent service itself. If the agent service cannot be restarted after a
change, the panel stops any stale process and reports the restart error; the
next request starts the service from the already synchronized configuration.

## 6. Failure modes

| Situation | Result |
|---|---|
| The CLI is not installed | `400` - "The OpenCode CLI is not installed on this host." |
| The working directory is outside the managed roots | `400` |
| The path is below a managed root but is not a listed application source | `400` - it has to be selected in **Work path** |
| The selected application source no longer exists | `400` - the path is marked as missing in the selector |
| The daemon cannot apply the source ACL | `400` - the grant is refused, the previous ACL is restored and the reason is returned |
| The command is not on the allowlist | `422` (request validation; the attempt is audited) |
| The model references a provider that is not connected | `400` - only a `run` validates the model; `models`, `help` and `version` stay available |
| The session id is malformed or was not issued by the panel | `400` - the id must match `ses_[A-Za-z0-9_-]{1,64}` and carry a valid server signature |
| The daemon refuses the environment write | `422` or `502` - the error of the daemon; a failed compensation is reported for manual reconciliation |
| The CLI runs longer than the timeout | `400` - "The OpenCode CLI did not finish within the time limit." |
| The local model of the agent's model is not running | Chat `502` / CLI `400` - the message names the local engine and points at AI → Settings / AI → Models; the agent is not called |
| A local model cannot be loaded when it is activated | `400` - the engine is restarted with the previous model and the failure is reported; nothing is left half-switched |
| The CLI writes more than 512 KiB | The output is truncated to the newest bytes |
| The agent is stopped and the automatic start is disabled | The chat reports "The OpenCode agent is stopped. Start it in AI → Settings." |
| The agent does not answer within `AI_AGENT_START_TIMEOUT` | The request fails with the reason - the agent is never left half-started |

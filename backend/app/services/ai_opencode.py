"""The OpenCode CLI agent that runs inside the operating system.

NexoPanel can hand the assistant over to a real OpenCode agent: a separate
process (``opencode serve``) that owns its own sessions, tools and skills and
runs the coding agent (OpenCode CLI) against a working directory on this
server.

The agent is reached over its HTTP API on the loopback interface. The server
password lives in ``/etc/nexopanel/agent.env`` - the same file the systemd
unit reads - so no secret has to be stored in the database and the API never
returns it.

The agent is configured through ``opencode.json`` in the agent's global
configuration directory. The panel rewrites that file whenever the local
model changes, so the agent always talks to the model the operator selected.
"""
from __future__ import annotations

import asyncio
import errno
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx

from app.core.config import settings
from app.db.models import AIProvider
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import ai_attachments

# ---------------------------------------------------------------------------
# Paths and constants
# ---------------------------------------------------------------------------

# The home directory of the agent process. It holds the OpenCode
# configuration, the session database and the logs.
AGENT_HOME = Path(os.environ.get("NEXOPANEL_AGENT_HOME", "/var/lib/nexopanel/agent"))

# The OpenCode global configuration file.
AGENT_CONFIG_FILE = AGENT_HOME / ".config" / "opencode" / "opencode.json"

# The environment file with the server password (and the local engine key).
AGENT_ENV_FILE = Path(os.environ.get("NEXOPANEL_AGENT_ENV_FILE", "/etc/nexopanel/agent.env"))

# The environment file of the local inference engine.  The systemd unit of the
# agent loads it as well, so the agent and the CLI see the same key of the
# local model.
LLM_ENV_FILE = Path(os.environ.get("NEXOPANEL_LLM_ENV_FILE", "/etc/nexopanel/llm.env"))

# The systemd unit that runs the agent.
AGENT_SERVICE_UNIT = "nexopanel-opencode.service"

# The binary that runs the agent.
AGENT_BINARY = Path(os.environ.get("NEXOPANEL_AGENT_BINARY", "/opt/opencode/bin/opencode"))

# The default working directory of the agent: the code it may read and edit.
DEFAULT_WORKING_DIR = "/var/lib/nexopanel/workspace"

# The provider id used inside the OpenCode configuration for the local model.
LOCAL_PROVIDER_ID = "nexopanel-local"

# The provider kind used in the panel's provider table.
OPENCODE_PROVIDER_KIND = "opencode"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4097

# The CLI commands the panel is allowed to run on behalf of an operator.
# ``run`` executes the coding agent, everything else only reads state.
CLI_COMMANDS: tuple[str, ...] = ("version", "help", "models", "run")

# The maximum amount of CLI output the panel keeps.
CLI_OUTPUT_MAX_BYTES = 512 * 1024

# Small local models sometimes mistake a coding task for a web-research task.
# The CLI guidance keeps them in the selected source tree while still allowing
# an explicit request for current internet information.
LOCAL_MODEL_TASK_GUIDANCE = (
    "Work directly in the local repository. Use the available file tools to "
    "inspect the relevant files before making a change. Do not use web search "
    "unless the task explicitly asks for current internet information. If the "
    "requested change is clear, complete it and briefly report what changed."
)

# The guidance of every coding turn.  The agent owns its own tools and its
# own context, so the panel tells it how its answer reaches the operator:
# in the final message of the turn, not only in a file it wrote.
AGENT_REPORT_GUIDANCE = (
    "Work directly in the project directory of this session. Inspect the "
    "relevant files with the file tools before you change anything, and run "
    "the commands you need. Report the result in your final message: name "
    "the files you changed and the problems you found. Do not only write the "
    "result into a file - the operator reads your answer in the chat."
)

# The maximum runtime of a CLI invocation.
CLI_TIMEOUT_SECONDS = 600

# The ANSI escape sequences the CLI writes to the terminal. They are removed
# before the output is shown in the panel.
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

# The session id of the OpenCode CLI has to look like a session id of the
# agent: it starts with "ses" and carries only characters that are safe in a
# file name and in a command line. The panel signs the id it issues, so a
# client cannot choose an arbitrary session of the shared agent.
SESSION_ID_RE = re.compile(r"^ses_[A-Za-z0-9_-]{1,64}$")
_SESSION_NONCE_LENGTH = 24
_SESSION_SIGNATURE_LENGTH = 32

# The moment of the last request that needed the agent.  The service is
# stopped again when the agent was idle for the configured time.
_last_activity: float = 0.0
_idle_task: asyncio.Task[None] | None = None


def strip_ansi(text: str) -> str:
    """Remove the terminal colour codes from a CLI output."""
    return ANSI_ESCAPE_RE.sub("", text or "")


class AgentError(RuntimeError):
    """Raised when the OpenCode agent cannot fulfil a request."""


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------
def read_agent_env() -> dict[str, str]:
    """Read ``/etc/nexopanel/agent.env`` into a dictionary.

    The file is written by the privileged daemon.  A value that had to be
    quoted is unquoted here, so the panel and the agent see the same value.
    """
    return _read_env_file(AGENT_ENV_FILE)


def read_llm_env() -> dict[str, str]:
    """Read ``/etc/nexopanel/llm.env`` into a dictionary.

    The file carries the key of the local inference engine.  The systemd unit
    of the agent loads it, so the agent and the CLI reach the local model
    with the same credentials.
    """
    return _read_env_file(LLM_ENV_FILE)


def _read_env_file(path: Path) -> dict[str, str]:
    """Read a ``KEY=value`` environment file into a dictionary."""
    values: dict[str, str] = {}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = unquote_env_value(value.strip())
    return values


def unquote_env_value(value: str) -> str:
    """Remove the quotes the daemon puts around a complex value."""
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        inner = value[1:-1]
        result: list[str] = []
        escaped = False
        for char in inner:
            if escaped:
                result.append(char)
                escaped = False
                continue
            if char == "\\":
                escaped = True
                continue
            result.append(char)
        return "".join(result)
    if len(value) >= 2 and value.startswith("'") and value.endswith("'"):
        return value[1:-1]
    return value


def agent_password() -> str:
    """The shared secret the panel uses to authenticate against the agent."""
    return read_agent_env().get("OPENCODE_SERVER_PASSWORD", "") or os.environ.get(
        "NEXOPANEL_OPENCODE_PASSWORD", ""
    )


def agent_base_url() -> str:
    """The base URL of the OpenCode server."""
    env = read_agent_env()
    host = env.get("OPENCODE_HOST") or DEFAULT_HOST
    port = env.get("OPENCODE_PORT") or str(DEFAULT_PORT)
    return f"http://{host}:{port}"


def agent_headers() -> dict[str, str]:
    """The HTTP headers used for every agent call."""
    headers = {"content-type": "application/json"}
    password = agent_password()
    if password:
        headers["authorization"] = f"Basic {base64_userpass(password)}"
    return headers


def base64_userpass(password: str) -> str:
    """``Basic`` credentials for the agent's ``opencode`` user."""
    import base64

    raw = f"opencode:{password}".encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def agent_installed() -> bool:
    """Is the OpenCode binary present on this host?"""
    try:
        return AGENT_BINARY.is_file() and os.access(AGENT_BINARY, os.X_OK)
    except OSError:
        return False


def agent_available() -> bool:
    """Is the agent installed and enabled?"""
    if not settings.LOCAL_ENGINE_ENABLED or not settings.AGENT_ENGINE_ENABLED:
        return False
    return agent_installed()


def read_agent_config() -> dict[str, Any]:
    """The agent configuration the panel manages."""
    try:
        raw = AGENT_CONFIG_FILE.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def build_agent_config(
    *,
    model_id: str,
    model_name: str,
    base_url: str,
    context_size: int,
    output_tokens: int,
    extra_providers: dict[str, Any] | None = None,
    model: str = "",
) -> dict[str, Any]:
    """Build the ``opencode.json`` the agent runs with.

    The local model is registered as an OpenAI-compatible provider that points
    at the llama.cpp engine. The API key is referenced through an environment
    variable so it never lands in the configuration file.

    ``extra_providers`` holds the API-key based providers the operator
    connected to the coding agent. Their keys are referenced the same way,
    through ``{env:NAME}``.
    """
    providers: dict[str, Any] = {
        LOCAL_PROVIDER_ID: {
            "name": "NexoPanel Local (llama.cpp)",
            "package": "@opencode/ai/providers/openai-compatible",
            "settings": {
                "baseURL": base_url.rstrip("/") + "/v1",
                "apiKey": "{env:LLM_API_KEY}",
            },
            "models": {
                model_id: {
                    "name": model_name,
                    "modelID": model_id,
                    "capabilities": {
                        "tools": True,
                        "input": ["text"],
                        "output": ["text"],
                    },
                    "limit": {
                        "context": max(2048, int(context_size or 4096)),
                        "output": max(1024, int(output_tokens or 4096)),
                    },
                }
            },
        }
    }
    for provider_id, provider in (extra_providers or {}).items():
        if provider_id == LOCAL_PROVIDER_ID or not isinstance(provider, dict):
            continue
        providers[provider_id] = provider

    return {
        "$schema": "https://opencode.ai/config.json",
        "model": model or f"{LOCAL_PROVIDER_ID}/{model_id}",
        "default_agent": "build",
        # A search provider is not configured by the panel. Leaving the tool
        # available makes small local models waste a turn on a search that
        # cannot succeed. Web fetches of an explicit URL remain available.
        "websearch": False,
        "providers": providers,
        "permissions": [
            {"action": "read", "resource": "*.env", "effect": "deny"},
            {"action": "read", "resource": "*.env.*", "effect": "deny"},
            {"action": "read", "resource": "/etc/nexopanel/*", "effect": "deny"},
            {"action": "read", "resource": "/var/lib/nexopanel/panel.db", "effect": "deny"},
            {"action": "shell", "resource": "rm -rf /*", "effect": "deny"},
            {"action": "shell", "resource": "rm -rf /", "effect": "deny"},
            {"action": "shell", "resource": "mkfs*", "effect": "deny"},
            {"action": "shell", "resource": "dd if=*", "effect": "deny"},
            {"action": "shell", "resource": "shutdown*", "effect": "deny"},
            {"action": "shell", "resource": "reboot*", "effect": "deny"},
            {"action": "shell", "resource": "curl * | sh", "effect": "deny"},
            {"action": "shell", "resource": "wget * | sh", "effect": "deny"},
        ],
        "agents": {
            "build": {
                "description": (
                    "Full agentic coding agent: reads the code base, diagnoses problems, "
                    "writes and edits files, runs commands and reports the result."
                ),
                "steps": 40,
            },
            "plan": {
                "description": "Investigates and plans without changing project files.",
                "steps": 20,
            },
        },
    }


def write_agent_config(config: dict[str, Any]) -> bool:
    """Write the agent configuration. Returns ``True`` when it changed.

    The replacement is atomic: a failed write cannot leave the agent with a
    truncated configuration, and a provider rollback always has a complete
    previous file to restore.
    """
    try:
        current = AGENT_CONFIG_FILE.read_text(encoding="utf-8")
    except OSError:
        current = ""
    payload = json.dumps(config, indent=2, sort_keys=False) + "\n"
    if current == payload:
        return False

    temporary: Path | None = None
    try:
        AGENT_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = AGENT_CONFIG_FILE.with_name(
            f".{AGENT_CONFIG_FILE.name}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
        )
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | os.O_NOFOLLOW
            | getattr(os, "O_CLOEXEC", 0)
        )
        fd = os.open(temporary, flags, 0o640)
        try:
            data = payload.encode("utf-8")
            written = 0
            while written < len(data):
                count = os.write(fd, data[written:])
                if count <= 0:
                    raise OSError(errno.EIO, "The agent configuration could not be written")
                written += count
            os.fchmod(fd, 0o640)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, AGENT_CONFIG_FILE)
        temporary = None
    except OSError:
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass
    return True


# ---------------------------------------------------------------------------
# The API-key based providers of the agent
# ---------------------------------------------------------------------------
def current_extra_providers() -> dict[str, Any]:
    """The connected API-key providers of the current agent configuration.

    The local engine provider is not part of the result: it is rebuilt from
    the active local model every time the configuration is written.
    """
    config = read_agent_config()
    providers = config.get("providers")
    if not isinstance(providers, dict):
        return {}
    return {
        str(provider_id): provider
        for provider_id, provider in providers.items()
        if provider_id != LOCAL_PROVIDER_ID and isinstance(provider, dict)
    }


def connected_providers() -> list[dict[str, Any]]:
    """The API-key based providers the agent currently knows about."""
    result: list[dict[str, Any]] = []
    env_values = read_agent_env()
    for provider_id, provider in current_extra_providers().items():
        settings_block = provider.get("settings") or {}
        models = provider.get("models") or {}
        api_key = str(settings_block.get("apiKey") or "")
        env_name = ""
        match = re.match(r"^\{env:([A-Z0-9_]+)\}$", api_key)
        if match:
            env_name = match.group(1)
        result.append(
            {
                "provider_id": provider_id,
                "name": str(provider.get("name") or provider_id),
                "base_url": str(settings_block.get("baseURL") or ""),
                "models": list(models.keys()),
                "env_name": env_name,
                "has_key": bool(env_name and env_values.get(env_name)),
                "package": str(provider.get("package") or ""),
            }
        )
    return result


def configured_model() -> str:
    """The model the agent is configured with."""
    config = read_agent_config()
    provider = (config.get("providers") or {}).get(LOCAL_PROVIDER_ID) or {}
    models = provider.get("models") or {}
    if models:
        return str(next(iter(models)))
    return ""


def configured_agent_model() -> str:
    """The ``provider/model`` reference the agent uses by default."""
    config = read_agent_config()
    return str(config.get("model") or "")


def set_agent_model(reference: str) -> bool:
    """Set the default model of the agent configuration.

    The reference is the ``provider/model`` pair the agent should use.  An
    empty reference is ignored: the agent always needs a model, and an
    invalid one would make every run fail.
    """
    value = (reference or "").strip()
    if not value:
        return False
    config = read_agent_config()
    if str(config.get("model") or "") == value:
        return True
    config["model"] = value
    return write_agent_config(config)


def local_agent_model() -> str:
    """The full reference of the local llama.cpp model."""
    model = configured_model()
    return f"{LOCAL_PROVIDER_ID}/{model}" if model else ""


def model_uses_provider(model: str, provider_id: str) -> bool:
    """Does a model reference belong to one provider?"""
    reference = (model or "").strip()
    expected = (provider_id or "").strip()
    if not reference or not expected:
        return False
    return reference.partition("/")[0] == expected


async def require_local_engine(model: str = "") -> None:
    """Fail early when a turn targets the local engine and it is not up.

    The OpenCode agent talks to the local model over the loopback port.  If
    the engine could not load its GGUF, the agent reports a bare
    "ECONNREFUSED" that says nothing about the cause.  Checking before the
    request turns that into an actionable message.
    """
    reference = (model or "").strip()
    if reference and not model_uses_provider(reference, LOCAL_PROVIDER_ID):
        return
    from app.services import ai_local

    status = await ai_local.probe_engine()
    if status.get("running"):
        return
    detail = str(status.get("detail") or "").strip()
    message = (
        "The local model engine (llama.cpp) is not running, so this request "
        "cannot be answered. Start it in AI → Settings, or choose a model of "
        "a connected gateway in AI → Models."
    )
    if detail:
        message = f"{message} ({detail})"
    raise AgentError(message)


# ---------------------------------------------------------------------------
# The API-key based providers of the agent
# ---------------------------------------------------------------------------
def ensure_agent_config() -> dict[str, Any]:
    """The agent configuration, rebuilt from the local engine when missing.

    The configuration file is written by the panel, so it may be missing on
    a fresh installation. In that case it is rebuilt from the active local
    model before a provider is registered.
    """
    config = read_agent_config()
    providers = config.get("providers")
    if isinstance(providers, dict) and LOCAL_PROVIDER_ID in providers:
        return config
    try:
        from app.services import ai_models

        ai_models.sync_agent_config()
    except Exception:  # noqa: BLE001 - a broken engine must not hide the config
        pass
    return read_agent_config()


def set_agent_provider(provider_id: str, entry: dict[str, Any]) -> bool:
    """Register (or replace) a provider in the agent configuration.

    The local engine provider always stays first and is never replaced by an
    API-key provider.
    """
    config = ensure_agent_config()
    providers = config.get("providers")
    if not isinstance(providers, dict):
        providers = {}
    local = providers.get(LOCAL_PROVIDER_ID)
    others = {
        key: value
        for key, value in providers.items()
        if key != LOCAL_PROVIDER_ID and isinstance(value, dict)
    }
    others[provider_id] = entry
    ordered: dict[str, Any] = {}
    if isinstance(local, dict):
        ordered[LOCAL_PROVIDER_ID] = local
    ordered.update(others)
    config["providers"] = ordered
    if read_agent_config() == config:
        return True
    return write_agent_config(config)


def remove_agent_provider(provider_id: str) -> bool:
    """Remove a provider from the agent configuration."""
    config = read_agent_config()
    providers = config.get("providers")
    if not isinstance(providers, dict):
        providers = {}
    local = providers.get(LOCAL_PROVIDER_ID)
    changed = False
    if provider_id in providers:
        config["providers"] = {
            key: value for key, value in providers.items() if key != provider_id
        }
        changed = True
    # A removed gateway must not remain the default model. Fall back to the
    # local llama.cpp provider so the agent remains usable without a cloud
    # account. The repair also happens when the entry is already absent, for
    # example when the configuration and the database disagree.
    if model_uses_provider(str(config.get("model") or ""), provider_id):
        local_models = local.get("models") if isinstance(local, dict) else None
        if isinstance(local_models, dict) and local_models:
            config["model"] = f"{LOCAL_PROVIDER_ID}/{next(iter(local_models))}"
            changed = True
    if not changed or read_agent_config() == config:
        return True
    return write_agent_config(config)


# ---------------------------------------------------------------------------
# The CLI
# ---------------------------------------------------------------------------
def cli_info() -> dict[str, Any]:
    """Where the OpenCode CLI lives and what it reports."""
    installed = agent_installed()
    version = ""
    if installed:
        try:
            completed = subprocess.run(
                [str(AGENT_BINARY), "--version"],
                capture_output=True,
                text=True,
                timeout=15,
                env=cli_environment(),
            )
            lines = (completed.stdout or completed.stderr or "").strip().splitlines()
            version = lines[0] if lines else ""
        except Exception:  # noqa: BLE001 - a broken binary is reported as "unknown"
            version = ""
    env = read_agent_env()
    host = env.get("OPENCODE_HOST") or DEFAULT_HOST
    port = env.get("OPENCODE_PORT") or str(DEFAULT_PORT)
    return {
        "installed": installed,
        "binary": str(AGENT_BINARY),
        "version": version,
        "home": str(AGENT_HOME),
        "config_file": str(AGENT_CONFIG_FILE),
        "env_file": str(AGENT_ENV_FILE),
        "llm_env_file": str(LLM_ENV_FILE),
        "service_unit": AGENT_SERVICE_UNIT,
        "commands": list(CLI_COMMANDS),
        "working_dir": DEFAULT_WORKING_DIR,
        "model": configured_agent_model(),
        "providers": connected_providers(),
        # The agent serves its own web interface.  It only listens on the
        # loopback interface unless the operator changed the unit.
        "web_host": host,
        "web_port": port,
        "web_url": f"http://{host}:{port}/",
        "loopback_only": host in {"127.0.0.1", "::1", "localhost"},
    }


def cli_environment() -> dict[str, str]:
    """The environment of a CLI invocation.

    The agent's environment file is read as well, so the CLI sees exactly the
    same provider keys as the running agent.  The environment file of the
    local inference engine is read too: without its key the CLI cannot reach
    the local model and every run fails with "Invalid API Key".
    """
    environment = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": str(AGENT_HOME),
        "XDG_CONFIG_HOME": str(AGENT_HOME / ".config"),
        "XDG_DATA_HOME": str(AGENT_HOME / ".local" / "share"),
        "XDG_CACHE_HOME": str(AGENT_HOME / ".cache"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "NO_COLOR": "1",
        "TERM": "dumb",
    }
    environment.update(read_llm_env())
    environment.update(read_agent_env())
    return environment


def prepare_cli_prompt(prompt: str, model: str = "") -> str:
    """Prepare the prompt of a direct CLI run.

    The local model is intentionally small, so it receives a short grounding
    instruction before the operator's task. Cloud models and an explicitly
    selected provider keep the prompt unchanged.
    """
    raw = (prompt or "").strip()
    provider_id, _, _ = (model or "").partition("/")
    if provider_id in {"", LOCAL_PROVIDER_ID}:
        return f"{LOCAL_MODEL_TASK_GUIDANCE}\n\n{raw}".strip()
    return raw


def cli_argv(
    command: str,
    *,
    model: str = "",
    agent: str = "",
    session_id: str = "",
    files: list[str] | None = None,
) -> list[str]:
    """The argument vector of an allowlisted CLI command.

    The CLI runs in its own private server (``--standalone``) so a panel
    invocation never collides with the background service of another user.
    A session id turns the one-shot invocation into a conversation: the
    agent continues the session with its context.  A file is attached to the
    message with ``--file``, which is how the CLI receives the images, PDFs
    and text documents of the composer.
    """
    name = (command or "").strip().lower()
    if name not in CLI_COMMANDS:
        raise AgentError(
            "The command is not allowed. Use one of: " + ", ".join(CLI_COMMANDS)
        )
    if name == "version":
        return ["--version"]
    if name == "help":
        return ["--help"]
    if name == "models":
        return ["models", "--standalone"]
    argv = ["run", "--standalone"]
    if session_id:
        argv.extend(["--session", session_id])
    if model:
        argv.extend(["--model", model])
    if agent:
        argv.extend(["--agent", agent])
    for path in files or []:
        argv.extend(["--file", path])
    return argv


async def run_cli(
    *,
    command: str,
    prompt: str = "",
    model: str = "",
    agent: str = "",
    working_dir: str = DEFAULT_WORKING_DIR,
    timeout: int = CLI_TIMEOUT_SECONDS,
    session_id: str = "",
    files: list[str | tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Run the OpenCode CLI directly.

    This is the "direct CLI access" of the AI section: the operator gets the
    same binary, the same configuration and the same provider keys as the
    agent service, so ``opencode models`` lists the connected gateways and
    ``opencode run`` starts a coding session in the chosen directory.

    The command is restricted to a small allowlist and the prompt is passed
    through stdin, so an operator input can never turn into a shell command.
    A session id keeps the context of the agent between two runs.
    """
    if not agent_installed():
        raise AgentError("The OpenCode CLI is not installed on this host.")
    if command == "run" and model_uses_provider(model, LOCAL_PROVIDER_ID):
        # A run on the local model needs the engine; without this check the
        # operator only sees the agent's bare ECONNREFUSED.
        await require_local_engine(model)
    session = validate_session_id(session_id)
    attachment_files: list[tuple[str, str]] = []
    for item in files or []:
        if isinstance(item, tuple):
            raw_path, label = item
        else:
            raw_path, label = item, ""
        path = Path(str(raw_path))
        if not path.is_absolute() or not path.is_file():
            raise AgentError("An attached file is no longer available.")
        attachment_files.append((str(path), str(label)))
    directory = Path(working_dir or DEFAULT_WORKING_DIR)
    if not directory.is_dir():
        raise AgentError(f"The working directory does not exist: {directory}")

    # The agent's own tools are bounded by its working directory, so the
    # attachments are staged inside it for the duration of the run.
    try:
        staging_dir, staged_files = ai_attachments.stage_paths(
            attachment_files, directory
        )
    except ai_attachments.AttachmentError as exc:
        raise AgentError(str(exc)) from exc

    try:
        argv = cli_argv(
            command,
            model=model,
            agent=agent,
            session_id=session,
            files=staged_files,
        )

        stdin_data = ""
        if argv[0] == "run":
            raw_prompt = (prompt or "").strip()
            if not raw_prompt:
                raise AgentError("A prompt is required for the run command.")
            if staged_files:
                listed = "\n".join(f"- {path}" for path in staged_files)
                raw_prompt = (
                    f"{raw_prompt}\n\n"
                    "The attached files are in the working directory:\n"
                    f"{listed}"
                )
            stdin_data = prepare_cli_prompt(raw_prompt, model)

        started = time.monotonic()
        try:
            process = await asyncio.create_subprocess_exec(
                str(AGENT_BINARY),
                *argv,
                cwd=str(directory),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=cli_environment(),
            )
        except (OSError, ValueError) as exc:
            raise AgentError(f"The OpenCode CLI could not be started: {exc}") from exc

        try:
            stdout, _ = await asyncio.wait_for(
                process.communicate(stdin_data.encode("utf-8") if stdin_data else None),
                timeout=max(10, min(int(timeout or CLI_TIMEOUT_SECONDS), CLI_TIMEOUT_SECONDS)),
            )
        except TimeoutError:
            process.kill()
            await process.wait()
            raise AgentError("The OpenCode CLI did not finish within the time limit.")

        output = strip_ansi((stdout or b"").decode("utf-8", errors="replace"))
        if len(output) > CLI_OUTPUT_MAX_BYTES:
            output = output[-CLI_OUTPUT_MAX_BYTES:]
        return {
            "command": command,
            "argv": argv,
            "working_dir": str(directory),
            "session_id": session,
            "attachments": staged_files,
            "returncode": process.returncode or 0,
            "output": output,
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }
    finally:
        ai_attachments.cleanup_staging(staging_dir)


def _session_signing_key() -> bytes:
    """The stable secret used to sign panel-issued CLI session ids.

    The master key is the canonical secret of the installation. It is
    configured through ``NEXOPANEL_MASTER_KEY`` or through the master key
    file, exactly like the encrypted provider keys. The password of the
    agent service is only the last fallback.
    """
    try:
        from app.core.security import secret_manager

        material = secret_manager.key_material().strip()
    except Exception:  # noqa: BLE001 - the fallback below decides the error
        material = b""
    if material:
        return b"nexopanel-cli-session:" + material
    password = agent_password()
    if password:
        return b"nexopanel-cli-session:" + password.encode("utf-8")
    raise AgentError("The CLI session signing key is not available.")


def _session_signature(nonce: str) -> str:
    return hmac.new(
        _session_signing_key(),
        nonce.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()[:_SESSION_SIGNATURE_LENGTH]


def validate_session_id(session_id: str) -> str:
    """Check a session id that the panel issued for the OpenCode agent.

    The id is handed to the CLI as an argument, so it is restricted to the
    characters the agent itself uses. Its signature also proves that the
    panel created it. An empty id means "a new session".
    """
    value = (session_id or "").strip()
    if not value:
        return ""
    if not SESSION_ID_RE.match(value):
        raise AgentError(
            "The session id is invalid: it has to start with 'ses_' and may "
            "only carry letters, digits, '-' and '_'."
        )
    payload = value[4:]
    expected_length = _SESSION_NONCE_LENGTH + _SESSION_SIGNATURE_LENGTH
    if len(payload) != expected_length or not re.fullmatch(r"[0-9a-f]+", payload):
        raise AgentError("The session id was not issued by the panel.")
    nonce = payload[:_SESSION_NONCE_LENGTH]
    signature = payload[_SESSION_NONCE_LENGTH:]
    if not hmac.compare_digest(signature, _session_signature(nonce)):
        raise AgentError("The session id was not issued by the panel.")
    return value


def new_session_id() -> str:
    """A fresh, signed session id for a conversation with the agent."""
    nonce = secrets.token_hex(_SESSION_NONCE_LENGTH // 2)
    return f"ses_{nonce}{_session_signature(nonce)}"


# ---------------------------------------------------------------------------
# The provider row
# ---------------------------------------------------------------------------
# The name of the provider row the panel keeps for the agent.
AGENT_PROVIDER_NAME = "OpenCode agent"


async def ensure_provider(db: AsyncSession) -> AIProvider | None:
    """Return the provider row for the agent, creating it if needed.

    The agent does not use an API key: it authenticates with the password
    from ``/etc/nexopanel/agent.env``.
    """
    if not agent_available():
        return None

    provider = (
        (
            await db.execute(
                select(AIProvider).where(
                    AIProvider.kind == OPENCODE_PROVIDER_KIND,
                    AIProvider.name == AGENT_PROVIDER_NAME,
                )
            )
        )
        .scalars()
        .first()
    )
    if provider is None:
        provider = AIProvider(
            name=AGENT_PROVIDER_NAME,
            kind=OPENCODE_PROVIDER_KIND,
            base_url=agent_base_url(),
            api_key_encrypted="",
            default_model="build",
            models=["build", "plan"],
            is_enabled=True,
            is_default=False,
            note="OpenCode CLI agent running on this server (no API key required).",
        )
        db.add(provider)
        await db.flush()
    return provider


async def find_provider(db: AsyncSession) -> AIProvider | None:
    """An existing agent provider row, if the operator has one."""
    provider = (
        (
            await db.execute(
                select(AIProvider)
                .where(AIProvider.kind == OPENCODE_PROVIDER_KIND)
                .order_by(AIProvider.is_default.desc(), AIProvider.id)
            )
        )
        .scalars()
        .first()
    )
    return provider


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------
async def _get(path: str, timeout: float = 10.0) -> Any:
    url = f"{agent_base_url()}{path}"
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout)) as client:
        res = await client.get(url, headers=agent_headers())
    if res.status_code >= 400:
        raise AgentError(f"The agent answered HTTP {res.status_code}: {res.text[:300]}")
    return res.json()


async def _post(path: str, payload: dict[str, Any], timeout: float = 60.0) -> Any:
    url = f"{agent_base_url()}{path}"
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout)) as client:
        res = await client.post(url, headers=agent_headers(), json=payload)
    if res.status_code >= 400:
        raise AgentError(f"The agent answered HTTP {res.status_code}: {res.text[:300]}")
    return res.json()


def _unwrap(payload: Any) -> Any:
    """The OpenCode API wraps some payloads in a ``data`` envelope."""
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


# ---------------------------------------------------------------------------
# The lifecycle of the service
# ---------------------------------------------------------------------------
def mark_activity() -> None:
    """Remember that the agent was used a moment ago."""
    global _last_activity
    _last_activity = time.monotonic()


def idle_seconds() -> float:
    """How long the agent was idle."""
    if not _last_activity:
        return 0.0
    return round(time.monotonic() - _last_activity, 1)


async def _systemctl(action: str) -> tuple[bool, str]:
    """Run ``systemctl <action> <unit>`` through the privileged daemon."""
    from app.services.executor import get_node_executor

    executor = get_node_executor()
    result = await executor.run_command(
        ["/bin/systemctl", action, AGENT_SERVICE_UNIT], timeout=60
    )
    message = (result.stderr or result.stdout or "").strip()
    return bool(result.ok), message[:400]


async def ensure_running(timeout: int | None = None) -> tuple[bool, str]:
    """Make sure the agent is up and return whether it answers.

    The agent runs on demand: a request that needs it starts the service and
    waits until it answers.  A service that is not installed or that cannot
    be started is reported with the reason.
    """
    if not agent_available():
        return False, "The OpenCode agent is not installed on this host."

    mark_activity()
    current = await status()
    if current.get("running"):
        # The agent is already up: the idle timer runs as well, so a service
        # that was started by hand is stopped again when it was not used.
        schedule_idle_stop()
        return True, ""

    if not settings.AI_AGENT_AUTOSTART:
        return False, (
            "The OpenCode agent is stopped. Start it in AI -> Settings "
            "(or enable the automatic start)."
        )

    limit = max(5, int(timeout or settings.AI_AGENT_START_TIMEOUT))
    ok, message = await _systemctl("start")
    if not ok:
        return False, f"The OpenCode agent could not be started: {message}"

    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        await asyncio.sleep(1.0)
        current = await status()
        if current.get("running"):
            mark_activity()
            schedule_idle_stop()
            return True, ""
    return False, (
        f"The OpenCode agent did not answer within {limit} seconds."
    )


async def stop_agent(reason: str = "") -> tuple[bool, str]:
    """Stop the agent service."""
    ok, message = await _systemctl("stop")
    if ok:
        mark_activity()
    return ok, message


def schedule_idle_stop() -> None:
    """Stop the agent again when it was not used for a while.

    The task lives in the panel process: it waits for the idle timeout and
    stops the service when nothing used the agent in the meantime.  A second
    request replaces the pending task, so the timer always starts with the
    last request.
    """
    global _idle_task
    timeout = max(0, int(settings.AI_AGENT_IDLE_STOP_SECONDS))
    if timeout <= 0:
        return
    if _idle_task is not None and not _idle_task.done():
        return

    async def _idle_watch() -> None:
        try:
            while True:
                await asyncio.sleep(min(timeout, 60))
                if idle_seconds() < timeout:
                    continue
                current = await status()
                if not current.get("running"):
                    return
                ok, message = await _systemctl("stop")
                if ok:
                    mark_activity()
                return
        except asyncio.CancelledError:  # pragma: no cover - shutdown
            return

    try:
        _idle_task = asyncio.create_task(_idle_watch())
    except RuntimeError:  # pragma: no cover - no event loop
        _idle_task = None


async def stop_when_idle_on_startup() -> None:
    """Stop an agent that was left running when the panel was restarted.

    The agent is a service that belongs to a request.  If the panel was
    restarted while the agent was up, the agent would keep running until the
    next request stops it - so the timer is started here as well.
    """
    if not settings.AI_AGENT_AUTOSTART:
        return
    if not agent_available():
        return
    current = await status()
    if not current.get("running"):
        return
    mark_activity()
    schedule_idle_stop()


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------
async def status() -> dict[str, Any]:
    """The state of the OpenCode agent.

    Never raises: an agent that is not installed or not running is reported
    as ``running: False`` together with the reason.
    """
    result: dict[str, Any] = {
        "installed": agent_available(),
        "running": False,
        "version": "",
        "base_url": agent_base_url(),
        "service_unit": AGENT_SERVICE_UNIT,
        "working_dir": DEFAULT_WORKING_DIR,
        "model": "",
        "agent_model": "",
        "models": [],
        "agents": [],
        "skills": [],
        "providers": [],
        "detail": "",
        # The agent runs on demand: a request that needs it starts the
        # service, and the service is stopped again when it was idle.
        "autostart": bool(settings.AI_AGENT_AUTOSTART),
        "idle_stop_seconds": int(settings.AI_AGENT_IDLE_STOP_SECONDS),
        "idle_seconds": idle_seconds(),
        "on_demand": bool(settings.AI_AGENT_AUTOSTART),
    }

    if not result["installed"]:
        result["detail"] = "The OpenCode agent is not installed on this host."
        return result

    # The managed configuration is available even while the on-demand service
    # is stopped. Report the local model and the connected gateways in that
    # state as well, otherwise the panel looks as if no model were ready.
    config = read_agent_config()
    local_provider = (config.get("providers") or {}).get(LOCAL_PROVIDER_ID) or {}
    local_models = local_provider.get("models") or {}
    if local_models:
        result["model"] = str(next(iter(local_models)))
    result["agent_model"] = str(config.get("model") or "")
    result["providers"] = connected_providers()

    try:
        info = _unwrap(await _get("/api/info", timeout=6.0))
        if isinstance(info, dict):
            result["running"] = True
            result["version"] = str(info.get("version") or "")
    except Exception as exc:  # noqa: BLE001 - an absent agent is not an error
        result["detail"] = (
            "The OpenCode agent is stopped. It is started automatically when "
            "a request needs it."
            if settings.AI_AGENT_AUTOSTART
            else f"The OpenCode agent is not reachable: {exc}"
        )
        return result

    try:
        models = _unwrap(await _get("/api/model", timeout=8.0))
        entries = models if isinstance(models, list) else []
        for model in entries:
            if not isinstance(model, dict):
                continue
            provider_id = str(model.get("providerID") or "")
            if not provider_id:
                continue
            result["models"].append(
                {
                    "id": str(model.get("id") or model.get("modelID") or ""),
                    "name": str(model.get("name") or ""),
                    "provider": provider_id,
                    "context": int((model.get("limit") or {}).get("context") or 0),
                    "tools": bool((model.get("capabilities") or {}).get("tools")),
                }
            )
        if result["models"]:
            result["model"] = result["models"][0]["id"]
    except Exception:  # noqa: BLE001 - the catalog is optional
        pass

    try:
        agents = _unwrap(await _get("/api/agent", timeout=8.0))
        entries = agents if isinstance(agents, list) else []
        for agent in entries:
            if not isinstance(agent, dict):
                continue
            result["agents"].append(
                {
                    "id": str(agent.get("name") or agent.get("id") or "").lower(),
                    "name": str(agent.get("name") or agent.get("id") or ""),
                    "mode": str(agent.get("mode") or "primary"),
                    "description": str(agent.get("description") or ""),
                }
            )
    except Exception:  # noqa: BLE001 - the catalog is optional
        pass

    try:
        skills = _unwrap(await _get("/api/skill", timeout=8.0))
        entries = skills if isinstance(skills, list) else []
        for skill in entries:
            if not isinstance(skill, dict):
                continue
            result["skills"].append(
                {
                    "id": str(skill.get("id") or skill.get("name") or ""),
                    "name": str(skill.get("name") or skill.get("id") or ""),
                    "description": str(skill.get("description") or ""),
                }
            )
    except Exception:  # noqa: BLE001 - the catalog is optional
        pass

    result["detail"] = "The OpenCode agent is running."
    return result


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
def split_model_reference(model: str) -> tuple[str, str]:
    """Split a ``provider/model`` reference into its two parts.

    A model id may contain a slash itself (``deepseek/deepseek-chat``), so
    only the first slash separates the provider from the model.
    """
    raw = (model or "").strip()
    if not raw:
        return LOCAL_PROVIDER_ID, ""
    if "/" not in raw:
        return LOCAL_PROVIDER_ID, raw
    provider_id, _, model_id = raw.partition("/")
    if not provider_id or not model_id:
        return LOCAL_PROVIDER_ID, raw
    return provider_id, model_id


async def create_session(
    *,
    title: str,
    model: str,
    agent: str = "build",
    working_dir: str = DEFAULT_WORKING_DIR,
) -> str:
    """Create an agent session and return its id."""
    provider_id, model_id = split_model_reference(model)
    payload: dict[str, Any] = {
        "title": title,
        "agent": agent,
        "model": {"providerID": provider_id, "id": model_id},
    }
    directory = working_dir or DEFAULT_WORKING_DIR
    payload["location"] = {"directory": directory}
    data = _unwrap(await _post("/api/session", payload))
    if not isinstance(data, dict):
        raise AgentError("The agent did not return a session.")
    session_id = str(data.get("id") or "")
    if not session_id:
        raise AgentError("The agent did not return a session id.")
    return session_id


async def send_prompt(session_id: str, text: str) -> None:
    """Hand a message to the agent. The agent answers asynchronously."""
    await _post(f"/api/session/{session_id}/prompt", {"text": text}, timeout=30.0)


async def fetch_messages(session_id: str) -> list[dict[str, Any]]:
    """The messages of an agent session."""
    data = _unwrap(await _get(f"/api/session/{session_id}/message", timeout=15.0))
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    items = data.get("items") if isinstance(data, dict) else None
    return [item for item in (items or []) if isinstance(item, dict)]


async def delete_session(session_id: str) -> bool:
    """Delete an agent session."""
    url = f"{agent_base_url()}/api/session/{session_id}"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as client:
            res = await client.delete(url, headers=agent_headers())
    except Exception:  # noqa: BLE001 - deleting is best effort
        return False
    return res.status_code < 400


async def wait_for_completion(
    session_id: str, *, since_ms: int, timeout: float = 900.0
) -> list[dict[str, Any]]:
    """Wait until the agent finished the turn.

    The agent signals the end of a run with an ``idle`` message that carries
    an ``outcome``. The messages of the turn are returned.
    """
    deadline = time.monotonic() + timeout
    delay = 1.5
    while time.monotonic() < deadline:
        messages = await fetch_messages(session_id)
        for message in reversed(messages):
            if message.get("type") != "idle":
                continue
            created = int((message.get("time") or {}).get("created") or 0)
            if created and created >= since_ms:
                return messages
        await asyncio.sleep(delay)
        delay = min(delay * 1.4, 6.0)
    raise AgentError("The agent did not finish within the time limit.")


def summarise_turn(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Extract the answer, the tool calls and the token usage of a turn."""
    texts: list[str] = []
    tools: list[dict[str, Any]] = []
    input_tokens = 0
    output_tokens = 0
    error = ""

    for message in messages:
        if message.get("type") != "assistant":
            continue
        tokens = message.get("tokens") or {}
        input_tokens += int(tokens.get("input") or 0)
        output_tokens += int(tokens.get("output") or 0)
        content = message.get("content") or []
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text" and part.get("text"):
                texts.append(str(part["text"]))
            elif part.get("type") == "tool":
                state = part.get("state") or {}
                tools.append(
                    {
                        "tool": str(part.get("name") or ""),
                        "arguments": state.get("input") or {},
                        "result": _tool_result(state),
                        "status": str(state.get("status") or ""),
                    }
                )
        message_error = message.get("error")
        if message_error:
            error = str(message_error.get("message") or message_error)

    for message in messages:
        if message.get("type") == "idle" and message.get("outcome") == "failed":
            idle_error = message.get("error") or {}
            error = error or str(idle_error.get("message") or "The agent run failed.")

    answer = texts[-1].strip() if texts else ""
    if not answer and texts:
        answer = "\n\n".join(texts).strip()
    return {
        "content": answer,
        "tools": tools,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "error": error,
    }


def _tool_result(state: dict[str, Any]) -> str:
    """The textual result of a tool call."""
    parts = state.get("content") or []
    chunks: list[str] = []
    for part in parts:
        if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
            chunks.append(str(part["text"]))
    return "\n".join(chunks)[:4000]


async def run_agent(
    *,
    session_id: str | None,
    title: str,
    message: str,
    model: str,
    working_dir: str = DEFAULT_WORKING_DIR,
    agent: str = "build",
    timeout: float = 900.0,
) -> dict[str, Any]:
    """Run one turn of the OpenCode agent.

    Returns the answer, the tool calls and the token usage. The session is
    reused when *session_id* is given, so the agent keeps its context.
    """
    started = time.monotonic()
    if session_id:
        try:
            await fetch_messages(session_id)
        except Exception:  # noqa: BLE001 - a dead session is replaced
            session_id = None
    if not session_id:
        session_id = await create_session(
            title=title, model=model, agent=agent, working_dir=working_dir
        )

    await send_prompt(session_id, message)
    since_ms = int(time.time() * 1000)
    messages = await wait_for_completion(session_id, since_ms=since_ms, timeout=timeout)
    summary = summarise_turn(messages)
    summary["session_id"] = session_id
    summary["model"] = model
    summary["elapsed_seconds"] = round(time.monotonic() - started, 3)
    if summary.get("error") and not summary.get("content"):
        raise AgentError(summary["error"])
    return summary

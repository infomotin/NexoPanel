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
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx

from app.core.config import settings
from app.db.models import AIProvider
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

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

# The maximum runtime of a CLI invocation.
CLI_TIMEOUT_SECONDS = 600

# The ANSI escape sequences the CLI writes to the terminal. They are removed
# before the output is shown in the panel.
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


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
    values: dict[str, str] = {}
    try:
        raw = AGENT_ENV_FILE.read_text(encoding="utf-8")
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
    """Write the agent configuration. Returns ``True`` when it changed."""
    try:
        current = AGENT_CONFIG_FILE.read_text(encoding="utf-8")
    except OSError:
        current = ""
    payload = json.dumps(config, indent=2, sort_keys=False) + "\n"
    if current == payload:
        return False
    try:
        AGENT_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        AGENT_CONFIG_FILE.write_text(payload, encoding="utf-8")
        os.chmod(AGENT_CONFIG_FILE, 0o640)
    except OSError:
        return False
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
                "has_key": bool(env_name and read_agent_env().get(env_name)),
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
    return write_agent_config(config)


def remove_agent_provider(provider_id: str) -> bool:
    """Remove a provider from the agent configuration."""
    config = read_agent_config()
    providers = config.get("providers")
    if not isinstance(providers, dict) or provider_id not in providers:
        return False
    remaining = {
        key: value for key, value in providers.items() if key != provider_id
    }
    config["providers"] = remaining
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
    return {
        "installed": installed,
        "binary": str(AGENT_BINARY),
        "version": version,
        "home": str(AGENT_HOME),
        "config_file": str(AGENT_CONFIG_FILE),
        "env_file": str(AGENT_ENV_FILE),
        "service_unit": AGENT_SERVICE_UNIT,
        "commands": list(CLI_COMMANDS),
        "working_dir": DEFAULT_WORKING_DIR,
        "model": configured_agent_model(),
        "providers": connected_providers(),
    }


def cli_environment() -> dict[str, str]:
    """The environment of a CLI invocation.

    The agent's environment file is read as well, so the CLI sees exactly the
    same provider keys as the running agent.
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
    environment.update(read_agent_env())
    return environment


def cli_argv(command: str, *, model: str = "", agent: str = "") -> list[str]:
    """The argument vector of an allowlisted CLI command.

    The CLI runs in its own private server (``--standalone``) so a panel
    invocation never collides with the background service of another user.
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
    if model:
        argv.extend(["--model", model])
    if agent:
        argv.extend(["--agent", agent])
    return argv


async def run_cli(
    *,
    command: str,
    prompt: str = "",
    model: str = "",
    agent: str = "",
    working_dir: str = DEFAULT_WORKING_DIR,
    timeout: int = CLI_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Run the OpenCode CLI directly.

    This is the "direct CLI access" of the AI section: the operator gets the
    same binary, the same configuration and the same provider keys as the
    agent service, so ``opencode models`` lists the connected gateways and
    ``opencode run`` starts a coding session in the chosen directory.

    The command is restricted to a small allowlist and the prompt is passed
    through stdin, so an operator input can never turn into a shell command.
    """
    if not agent_installed():
        raise AgentError("The OpenCode CLI is not installed on this host.")
    argv = cli_argv(command, model=model, agent=agent)
    directory = Path(working_dir or DEFAULT_WORKING_DIR)
    if not directory.is_dir():
        raise AgentError(f"The working directory does not exist: {directory}")

    stdin_data = ""
    if argv[0] == "run":
        stdin_data = (prompt or "").strip()
        if not stdin_data:
            raise AgentError("A prompt is required for the run command.")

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
        "returncode": process.returncode or 0,
        "output": output,
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }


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
    }

    if not result["installed"]:
        result["detail"] = "The OpenCode agent is not installed on this host."
        return result

    try:
        info = _unwrap(await _get("/api/info", timeout=6.0))
        if isinstance(info, dict):
            result["running"] = True
            result["version"] = str(info.get("version") or "")
    except Exception as exc:  # noqa: BLE001 - an absent agent is not an error
        result["detail"] = f"The OpenCode agent is not reachable: {exc}"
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

    config = read_agent_config()
    provider = (config.get("providers") or {}).get(LOCAL_PROVIDER_ID) or {}
    models_conf = provider.get("models") or {}
    if models_conf:
        first = next(iter(models_conf))
        result["model"] = first
    result["agent_model"] = str(config.get("model") or "")
    result["providers"] = connected_providers()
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

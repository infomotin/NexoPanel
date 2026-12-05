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


class AgentError(RuntimeError):
    """Raised when the OpenCode agent cannot fulfil a request."""


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------
def read_agent_env() -> dict[str, str]:
    """Read ``/etc/nexopanel/agent.env`` into a dictionary."""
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
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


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
) -> dict[str, Any]:
    """Build the ``opencode.json`` the agent runs with.

    The local model is registered as an OpenAI-compatible provider that points
    at the llama.cpp engine. The API key is referenced through an environment
    variable so it never lands in the configuration file.
    """
    return {
        "$schema": "https://opencode.ai/config.json",
        "model": f"{LOCAL_PROVIDER_ID}/{model_id}",
        "default_agent": "build",
        "providers": {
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
        },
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


def configured_model() -> str:
    """The model the agent is configured with."""
    config = read_agent_config()
    provider = (config.get("providers") or {}).get(LOCAL_PROVIDER_ID) or {}
    models = provider.get("models") or {}
    if models:
        return str(next(iter(models)))
    return ""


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
        "models": [],
        "agents": [],
        "skills": [],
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
            if provider_id != LOCAL_PROVIDER_ID:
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
    result["detail"] = "The OpenCode agent is running."
    return result


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
async def create_session(
    *,
    title: str,
    model: str,
    agent: str = "build",
    working_dir: str = DEFAULT_WORKING_DIR,
) -> str:
    """Create an agent session and return its id."""
    payload: dict[str, Any] = {
        "title": title,
        "agent": agent,
        "model": {"providerID": LOCAL_PROVIDER_ID, "id": model},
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

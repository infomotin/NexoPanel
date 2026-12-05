"""The local llama.cpp inference engine that ships with NexoPanel.

NexoPanel runs a small GGUF model locally through `llama-server` (the
OpenAI-compatible HTTP server of llama.cpp). The engine is bound to the
loopback interface and authenticated with a key that lives in
``/etc/nexopanel/llm.env`` - the same file the systemd unit reads, so there
is a single source of truth and no secret has to be stored in the database.

The panel talks to the engine through the ordinary provider machinery: the
engine is registered as a provider of kind ``local``.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import AIProvider

# The provider kind used for the built-in local engine.
LOCAL_PROVIDER_KIND = "local"

# Where the systemd unit reads its configuration from.
LLM_ENV_FILE = Path("/etc/nexopanel/llm.env")

# Where the GGUF models are stored.
LLM_MODELS_DIR = "/var/lib/nexopanel/llm/models"

# The systemd unit that runs the engine.
LLM_SERVICE_UNIT = "nexopanel-llm.service"

# Fallbacks used when the environment file is not readable.
DEFAULT_LOCAL_HOST = "127.0.0.1"
DEFAULT_LOCAL_PORT = 8091
DEFAULT_LOCAL_ALIAS = "nexopanel-local"
DEFAULT_LOCAL_MODEL = "nexopanel-local"

# The provider row the panel keeps for the built-in engine.
LOCAL_PROVIDER_NAME = "Local llama.cpp"


def read_engine_env() -> dict[str, str]:
    """Read ``/etc/nexopanel/llm.env`` into a dictionary.

    The file is a simple ``KEY=value`` list; missing or unreadable files
    yield an empty dictionary rather than an error so the panel keeps
    working when the local engine is not installed.
    """
    values: dict[str, str] = {}
    try:
        raw = LLM_ENV_FILE.read_text(encoding="utf-8")
    except OSError:
        return values
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def engine_api_key() -> str:
    """The shared secret the panel uses to authenticate against the engine."""
    env = read_engine_env()
    return env.get("LLM_API_KEY", "") or os.environ.get("NEXOPANEL_LLM_API_KEY", "")


def engine_available() -> bool:
    """Is the local engine installed and enabled on this host?

    The engine is considered installed when its environment file exists;
    ``NEXOPANEL_LOCAL_ENGINE_ENABLED`` can switch it off entirely (the test
    suite does, so it never depends on the host running a model).
    """
    if not settings.LOCAL_ENGINE_ENABLED:
        return False
    return bool(read_engine_env())


def engine_base_url() -> str:
    """The base URL of the local engine."""
    env = read_engine_env()
    host = env.get("LLM_HOST") or DEFAULT_LOCAL_HOST
    port = env.get("LLM_PORT") or str(DEFAULT_LOCAL_PORT)
    return f"http://{host}:{port}"


def engine_alias() -> str:
    """The model alias the engine publishes (the name used in API calls)."""
    env = read_engine_env()
    return env.get("LLM_ALIAS") or DEFAULT_LOCAL_ALIAS


def engine_model_path() -> str:
    """The absolute path of the GGUF file the engine was started with."""
    env = read_engine_env()
    return env.get("LLM_MODEL", "")


def engine_context_size() -> int:
    """The context window the engine was started with."""
    env = read_engine_env()
    try:
        return int(env.get("LLM_CTX_SIZE", "0"))
    except ValueError:
        return 0


def engine_threads() -> int:
    """The number of CPU threads the engine may use."""
    env = read_engine_env()
    try:
        return int(env.get("LLM_THREADS", "0"))
    except ValueError:
        return 0


def _headers() -> dict[str, str]:
    headers = {"content-type": "application/json"}
    key = engine_api_key()
    if key:
        headers["authorization"] = f"Bearer {key}"
    return headers


async def probe_engine(timeout: float = 4.0) -> dict[str, Any]:
    """Ask the local engine how it is doing.

    Never raises: an engine that is not installed or not running is reported
    as ``running: False`` together with the reason.
    """
    base_url = engine_base_url()
    result: dict[str, Any] = {
        "running": False,
        "installed": engine_available(),
        "enabled": bool(settings.LOCAL_ENGINE_ENABLED),
        "base_url": base_url,
        "alias": engine_alias(),
        "model_path": engine_model_path(),
        "context_size": engine_context_size(),
        "threads": engine_threads(),
        "service_unit": LLM_SERVICE_UNIT,
        "detail": "",
        "models": [],
        "build": "",
        "quantization": "",
        "supports_tools": False,
    }

    if not settings.LOCAL_ENGINE_ENABLED:
        result["detail"] = "The local engine is disabled in the panel configuration."
        return result

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout)) as client:
            health = await client.get(f"{base_url}/health")
            if health.status_code >= 400:
                result["detail"] = f"The local engine answered HTTP {health.status_code}."
                return result
            result["running"] = True

            props = await client.get(f"{base_url}/props", headers=_headers())
            if props.status_code < 400:
                data = props.json()
                result["build"] = str(data.get("build_info") or "")
                result["quantization"] = str(data.get("model_ftype") or "")
                result["model_path"] = str(data.get("model_path") or result["model_path"])
                result["alias"] = str(data.get("model_alias") or result["alias"])
                caps = data.get("chat_template_caps") or {}
                result["supports_tools"] = bool(caps.get("supports_tools"))
                gen_settings = (data.get("default_generation_settings") or {}).get("params") or {}
                if gen_settings.get("n_ctx"):
                    result["context_size"] = int(gen_settings["n_ctx"])

            models = await client.get(f"{base_url}/v1/models", headers=_headers())
            if models.status_code < 400:
                payload = models.json()
                entries = payload.get("data") or payload.get("models") or []
                result["models"] = [
                    str(item.get("id") or item.get("name") or "")
                    for item in entries
                    if isinstance(item, dict) and (item.get("id") or item.get("name"))
                ]
    except Exception as exc:  # noqa: BLE001 - an absent engine is not an error
        result["detail"] = f"The local engine is not reachable: {exc}"
        return result

    result["detail"] = "The local engine is running."
    return result


async def ensure_local_provider(db: AsyncSession) -> AIProvider | None:
    """Return the provider row for the built-in engine, creating it if needed.

    The API key is deliberately *not* stored in the database: it is read from
    ``/etc/nexopanel/llm.env`` at call time. Returns ``None`` when the local
    engine is not installed on this host.
    """
    if not engine_available():
        return None

    provider = (
        (
            await db.execute(
                select(AIProvider).where(
                    AIProvider.kind == LOCAL_PROVIDER_KIND,
                    AIProvider.name == LOCAL_PROVIDER_NAME,
                )
            )
        )
        .scalars()
        .first()
    )
    if provider is None:
        provider = AIProvider(
            name=LOCAL_PROVIDER_NAME,
            kind=LOCAL_PROVIDER_KIND,
            base_url=engine_base_url(),
            api_key_encrypted="",
            default_model=engine_alias(),
            models=[engine_alias()],
            is_enabled=True,
            is_default=True,
            note="Local llama.cpp inference engine (no API key required).",
        )
        db.add(provider)
        await db.flush()
    return provider


async def find_local_provider(db: AsyncSession) -> AIProvider | None:
    """An existing local provider row, if the operator has one."""
    provider = (
        (
            await db.execute(
                select(AIProvider)
                .where(AIProvider.kind == LOCAL_PROVIDER_KIND)
                .order_by(AIProvider.is_default.desc(), AIProvider.id)
            )
        )
        .scalars()
        .first()
    )
    return provider

"""The connection between the panel's providers and the OpenCode agent.

The AI section lets an operator connect a model provider to the OpenCode
coding agent by pasting its API key.  This module owns that connection:

* the catalogue of connectable gateways lives in :mod:`app.services.ai_providers`,
* the key itself never lands in ``opencode.json`` - the configuration only
  references an environment variable,
* the value is written into the agent's environment file through the
  privileged daemon (the file belongs to ``root``),
* the binding itself is stored in the ``agent_config`` column of the provider
  row, so the panel knows which provider belongs to which agent entry.

The module also owns the working directories the agent may use.  The coding
agent may only work inside the agent workspace or inside the source tree of a
deployment managed by the panel; a redeploy picks the edited source up.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import AIProvider, Deployment
from app.services import ai_opencode, ai_providers

# The directory the agent uses when it has no other workspace.
AGENT_WORKSPACE_DIR = Path(
    os.environ.get("NEXOPANEL_AGENT_WORKSPACE", "/var/lib/nexopanel/workspace")
)


class AgentProviderError(ValueError):
    """Raised when a provider cannot be connected to the agent."""


# ---------------------------------------------------------------------------
# The working directories
# ---------------------------------------------------------------------------
def workspace_roots() -> list[Path]:
    """The roots the agent and the CLI may work in."""
    roots: list[Path] = [AGENT_WORKSPACE_DIR, settings.DEPLOYMENT_WORKSPACE_DIR]
    unique: list[Path] = []
    for root in roots:
        try:
            resolved = root.resolve(strict=False)
        except OSError:
            continue
        if resolved not in unique:
            unique.append(resolved)
    return unique


def _inside_roots(path: Path) -> bool:
    for root in workspace_roots():
        try:
            path.relative_to(root)
            return True
        except ValueError:
            continue
    return False


async def working_directories(db: AsyncSession) -> list[dict[str, Any]]:
    """The directories the operator may hand to the coding agent.

    The list contains the agent workspace and the source tree of every
    deployment.  A deployment source tree is the directory the next
    redeployment builds from, so the changes the agent makes there are
    deployed with the next release.
    """
    entries: list[dict[str, Any]] = []
    workspace = AGENT_WORKSPACE_DIR
    entries.append(
        {
            "id": "workspace",
            "label": "Agent workspace",
            "path": str(workspace),
            "kind": "workspace",
            "exists": workspace.is_dir(),
        }
    )

    deployments = (
        (await db.execute(select(Deployment).order_by(Deployment.id.desc()).limit(100)))
        .scalars()
        .all()
    )
    for deployment in deployments:
        raw = (deployment.source_path or "").strip()
        if not raw:
            continue
        path = Path(raw)
        entries.append(
            {
                "id": f"deployment-{deployment.id}",
                "label": f"{deployment.name} ({deployment.domain})",
                "path": str(path),
                "kind": "deployment",
                "deployment_id": deployment.id,
                "status": deployment.status,
                "exists": path.is_dir(),
            }
        )
    return entries


def validate_working_directory(path: str) -> Path:
    """Validate a working directory of the agent.

    Only the agent workspace and the deployment workspace are allowed.  The
    path must exist and must not leave those roots through a symlink.
    """
    raw = (path or "").strip()
    if not raw:
        raise AgentProviderError("A working directory is required.")
    if not raw.startswith("/"):
        raise AgentProviderError("The working directory must be absolute.")
    if "\x00" in raw:
        raise AgentProviderError("The working directory is invalid.")
    candidate = Path(raw)
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise AgentProviderError(
            f"The working directory does not exist: {raw}"
        ) from exc
    if not resolved.is_dir():
        raise AgentProviderError(f"The working directory is not a directory: {raw}")
    if not _inside_roots(resolved):
        raise AgentProviderError(
            "The working directory must be inside the agent workspace or a deployment."
        )
    return resolved


# ---------------------------------------------------------------------------
# The connected providers
# ---------------------------------------------------------------------------
def agent_binding(provider: AIProvider) -> dict[str, Any]:
    """The agent binding of a provider row."""
    raw = getattr(provider, "agent_config", None)
    if not isinstance(raw, dict):
        raw = {}
    return {
        "preset_id": str(raw.get("preset_id") or ""),
        "agent_provider_id": str(raw.get("agent_provider_id") or ""),
        "env_name": str(raw.get("env_name") or ""),
        "connected_at": str(raw.get("connected_at") or ""),
    }


def is_connected(provider: AIProvider) -> bool:
    """Is this provider connected to the coding agent?"""
    return bool(agent_binding(provider).get("agent_provider_id"))


def provider_payload(provider: AIProvider) -> dict[str, Any]:
    """The description of a provider inside the agent."""
    binding = agent_binding(provider)
    preset = ai_providers.find_preset(binding.get("preset_id", ""))
    env_name = binding.get("env_name", "")
    has_key = bool(env_name and ai_opencode.read_agent_env().get(env_name))
    return {
        "provider_id": provider.id,
        "name": provider.name,
        "preset_id": binding.get("preset_id", ""),
        "preset_label": preset.label if preset else "",
        "agent_provider_id": binding.get("agent_provider_id", ""),
        "env_name": env_name,
        "base_url": provider.base_url or (preset.base_url if preset else ""),
        "models": list(provider.models or []),
        "default_model": provider.default_model,
        "has_key": has_key,
        "connected_at": binding.get("connected_at", ""),
    }


async def connected_providers(db: AsyncSession) -> list[dict[str, Any]]:
    """Every provider that is connected to the coding agent."""
    rows = (
        (
            await db.execute(
                select(AIProvider).order_by(AIProvider.id)
            )
        )
        .scalars()
        .all()
    )
    return [provider_payload(row) for row in rows if is_connected(row)]


def resolve_preset(preset_id: str) -> ai_providers.ProviderPreset:
    """The catalogue entry of a preset id."""
    preset = ai_providers.find_preset(preset_id)
    if preset is None:
        raise AgentProviderError(f"Unknown provider preset: {preset_id}")
    return preset


def build_agent_entry(
    provider: AIProvider,
    preset: ai_providers.ProviderPreset,
    *,
    base_url: str = "",
    models: list[str] | None = None,
    label: str = "",
) -> dict[str, Any]:
    """The ``opencode.json`` entry of a connected provider."""
    try:
        return ai_providers.build_opencode_provider(
            preset,
            base_url=base_url or provider.base_url,
            models=models if models else (provider.models or preset.models),
            label=label or provider.name,
        )
    except ai_providers.ProviderPresetError as exc:
        raise AgentProviderError(str(exc)) from exc


def agent_provider_id(preset: ai_providers.ProviderPreset) -> str:
    """The provider id inside ``opencode.json``."""
    try:
        return ai_providers.agent_provider_id(preset.id)
    except ai_providers.ProviderPresetError as exc:
        raise AgentProviderError(str(exc)) from exc


def env_name(preset: ai_providers.ProviderPreset) -> str:
    """The environment variable that carries the key of a provider."""
    return ai_providers.agent_env_name(preset.id)


def models_for_provider(
    provider: AIProvider,
    preset: ai_providers.ProviderPreset,
    models: list[str] | None = None,
) -> list[str]:
    """The model list of a connected provider."""
    candidates = models if models else (provider.models or list(preset.models))
    try:
        return ai_providers.normalise_models(candidates)
    except ai_providers.ProviderPresetError as exc:
        raise AgentProviderError(str(exc)) from exc


async def connect_provider(
    provider: AIProvider,
    *,
    preset_id: str,
    api_key: str = "",
    base_url: str = "",
    models: list[str] | None = None,
    label: str = "",
    executor: Any = None,
) -> dict[str, Any]:
    """Connect a provider row to the coding agent.

    The API key is written into the agent's environment file through the
    privileged daemon and the provider is registered in ``opencode.json``.
    The key itself is never part of the configuration file.
    """
    preset = resolve_preset(preset_id)
    provider_id = agent_provider_id(preset)
    variable = env_name(preset)

    key = (api_key or "").strip()
    if not key:
        from app.services import ai_agent

        key = ai_agent.decrypt_provider_key(provider)
    if preset.requires_key and not key:
        raise AgentProviderError(
            f"The provider '{preset.label}' needs an API key."
        )

    resolved_url = (base_url or provider.base_url or preset.base_url).strip()
    try:
        resolved_url = ai_providers.validate_base_url(
            resolved_url, required=bool(preset.base_url or base_url or provider.base_url)
        )
    except ai_providers.ProviderPresetError as exc:
        raise AgentProviderError(str(exc)) from exc

    model_ids = models_for_provider(provider, preset, models)
    if not model_ids:
        raise AgentProviderError("A provider needs at least one model.")

    entry = build_agent_entry(
        provider,
        preset,
        base_url=resolved_url,
        models=model_ids,
        label=label,
    )

    if executor is None:
        from app.services.executor import get_node_executor

        executor = get_node_executor()

    if key:
        result = await executor.write_agent_env({variable: key})
        if not result.ok:
            raise AgentProviderError(
                "The API key could not be stored for the agent: "
                + ((result.stderr or result.stdout or "").strip()[:200] or "unknown error")
            )

    ai_opencode.set_agent_provider(provider_id, entry)

    provider.agent_config = {
        "preset_id": preset.id,
        "agent_provider_id": provider_id,
        "env_name": variable,
        "connected_at": datetime.now(timezone.utc).isoformat(),
    }
    if not provider.base_url and resolved_url:
        provider.base_url = resolved_url
    if not provider.models:
        provider.models = model_ids
    if not provider.default_model and model_ids:
        provider.default_model = model_ids[0]
    return provider_payload(provider)


async def disconnect_provider(
    provider: AIProvider,
    *,
    executor: Any = None,
) -> dict[str, Any]:
    """Remove a provider from the coding agent."""
    binding = agent_binding(provider)
    provider_id = binding.get("agent_provider_id", "")
    variable = binding.get("env_name", "")
    if not provider_id:
        raise AgentProviderError("This provider is not connected to the agent.")

    if executor is None:
        from app.services.executor import get_node_executor

        executor = get_node_executor()

    ai_opencode.remove_agent_provider(provider_id)
    if variable:
        result = await executor.write_agent_env({}, remove=[variable])
        if not result.ok:
            raise AgentProviderError(
                "The API key could not be removed from the agent: "
                + ((result.stderr or result.stdout or "").strip()[:200] or "unknown error")
            )
    provider.agent_config = {}
    return provider_payload(provider)

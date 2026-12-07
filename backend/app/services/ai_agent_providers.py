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
agent may only work inside the agent workspace, the source tree of a deployment
managed by the panel, or the source root of a hosted or one-click application.
A redeploy picks an edited deployment source up.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import AIProvider, Deployment, InstalledApp, Website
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
    """The roots the agent and the CLI may work in.

    Besides the private agent workspace and the deployment workspace, the
    agent may use the application roots managed by the hosting plane.  The
    individual entries exposed by :func:`working_directories` make the
    selected source visible in the UI; the roots keep path validation simple
    and prevent an arbitrary host path from being handed to the CLI.
    """
    roots: list[Path] = [
        AGENT_WORKSPACE_DIR,
        settings.DEPLOYMENT_WORKSPACE_DIR,
        settings.HOSTING_APP_ROOT,
        settings.WEB_ROOT_BASE,
    ]
    unique: list[Path] = []
    for root in roots:
        try:
            resolved = root.resolve(strict=False)
        except OSError:
            continue
        if resolved not in unique:
            unique.append(resolved)
    return unique


def _inside_root(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root.resolve(strict=False))
        return True
    except (OSError, ValueError):
        return False


def _inside_child_root(path: Path, root: Path) -> bool:
    try:
        relative = path.relative_to(root.resolve(strict=False))
    except (OSError, ValueError):
        return False
    return bool(relative.parts)


def _inside_roots(path: Path) -> bool:
    return any(_inside_root(path, root) for root in workspace_roots())


def _path_key(path: Path) -> str:
    """A stable key for de-duplicating work paths."""
    try:
        return str(path.resolve(strict=False))
    except OSError:
        return str(path)


def _website_source_root(
    *,
    document_root: str,
    app_slug: str | None,
) -> Path:
    """The editable source root of a hosted website.

    A modern hosted application lives in ``/srv/apps/<slug>`` while its
    document root is the ``public`` directory below it.  Older and one-click
    applications still live below the web root; their document root is the
    source root unless it is the conventional ``public`` child.
    """
    if app_slug:
        return Path(settings.HOSTING_APP_ROOT) / app_slug
    path = Path((document_root or "").strip())
    if path.name == "public":
        return path.parent
    return path


def _work_path_entry(
    *,
    entry_id: str,
    label: str,
    path: Path,
    kind: str,
    source_type: str,
    status: str = "",
    resource_id: int | None = None,
) -> dict[str, Any]:
    """Build one work-path entry for the API."""
    exists = path.is_dir()
    entry: dict[str, Any] = {
        "id": entry_id,
        "label": label,
        "path": str(path),
        "kind": kind,
        "source_type": source_type,
        "status": status,
        "exists": exists,
        "readable": bool(exists and os.access(path, os.R_OK | os.X_OK)),
        "writable": bool(exists and os.access(path, os.W_OK | os.X_OK)),
    }
    if resource_id is not None:
        entry["resource_id"] = resource_id
    return entry


async def working_directories(db: AsyncSession) -> list[dict[str, Any]]:
    """The directories the operator may hand to the coding agent.

    The list contains the agent workspace, the editable source tree of every
    automated deployment and the source root of every hosted or one-click
    application.  A deployment source tree is the directory the next
    redeployment builds from, so the changes the agent makes there are
    deployed with the next release.
    """
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    workspace = AGENT_WORKSPACE_DIR
    workspace_entry = _work_path_entry(
        entry_id="workspace",
        label="Agent workspace",
        path=workspace,
        kind="workspace",
        source_type="workspace",
    )
    entries.append(workspace_entry)
    seen.add(_path_key(workspace))

    # Select only the fields used below.  Besides keeping the query cheap,
    # this lets the work-path API keep working while an older installation
    # receives additive deployment columns during its next schema upgrade.
    deployment_rows = (
        await db.execute(
            select(
                Deployment.id,
                Deployment.name,
                Deployment.domain,
                Deployment.source_path,
                Deployment.status,
            )
            .order_by(Deployment.id.desc())
            .limit(100)
        )
    ).all()
    for deployment_id, name, domain, source_path, status in deployment_rows:
        raw = (source_path or "").strip()
        if not raw:
            continue
        path = Path(raw)
        key = _path_key(path)
        if key in seen or not _inside_child_root(
            path.resolve(strict=False),
            settings.DEPLOYMENT_WORKSPACE_DIR,
        ):
            continue
        seen.add(key)
        deployment_entry = _work_path_entry(
            entry_id=f"deployment-{deployment_id}",
            label=f"{name} · {domain}",
            path=path,
            kind="deployment",
            source_type="deployment",
            status=status,
            resource_id=deployment_id,
        )
        # Keep the original API field for clients that identify a deployment
        # by its database id.
        deployment_entry["deployment_id"] = deployment_id
        entries.append(deployment_entry)

    # One-click applications keep their complete source tree in install_path.
    app_rows = (
        await db.execute(
            select(
                InstalledApp.id,
                InstalledApp.app_slug,
                InstalledApp.domain,
                InstalledApp.install_path,
                InstalledApp.status,
            ).order_by(InstalledApp.id.desc())
            .limit(100)
        )
    ).all()
    for app_id, app_slug, domain, install_path, status in app_rows:
        raw = (install_path or "").strip()
        if not raw:
            continue
        path = Path(raw)
        key = _path_key(path)
        if key in seen or not _inside_child_root(
            path.resolve(strict=False),
            settings.WEB_ROOT_BASE,
        ):
            continue
        seen.add(key)
        entries.append(
            _work_path_entry(
                entry_id=f"one-click-{app_id}",
                label=f"{app_slug} · {domain}",
                path=path,
                kind="application",
                source_type="one-click",
                status=status,
                resource_id=app_id,
            )
        )

    # Hosted websites use an isolated application root.  The document root is
    # only the public part of the source, so the agent receives the source
    # root instead.
    website_rows = (
        await db.execute(
            select(
                Website.id,
                Website.domain,
                Website.document_root,
                Website.app_slug,
                Website.app_type,
                Website.status,
            ).order_by(Website.id.desc())
            .limit(100)
        )
    ).all()
    for site_id, domain, document_root, app_slug, app_type, status in website_rows:
        path = _website_source_root(
            document_root=document_root,
            app_slug=app_slug,
        )
        key = _path_key(path)
        if key in seen or not (
            _inside_child_root(path.resolve(strict=False), settings.HOSTING_APP_ROOT)
            or _inside_child_root(path.resolve(strict=False), settings.WEB_ROOT_BASE)
        ):
            continue
        seen.add(key)
        kind_label = (app_type or "hosted").replace("_", " ").title()
        entries.append(
            _work_path_entry(
                entry_id=f"hosted-{site_id}",
                label=f"{kind_label} · {domain}",
                path=path,
                kind="application",
                source_type="hosted",
                status=status,
                resource_id=site_id,
            )
        )
    return entries


async def _managed_entry_for_path(
    db: AsyncSession,
    resolved: Path,
) -> dict[str, Any] | None:
    """Find the managed source that owns one exact path.

    The work-path list is bounded for the user interface. A source that was
    saved earlier must stay valid even when more applications are created
    later, so the lookup queries the database for the rows that can own the
    path instead of relying on the bounded list.

    The rows are selected by the managed root they live in and are compared
    by their resolved path. A source that is stored with a trailing slash, a
    relative component or a symbolic link is therefore still recognized.
    """
    raw = str(resolved)

    if _path_key(AGENT_WORKSPACE_DIR) == raw:
        return _work_path_entry(
            entry_id="workspace",
            label="Agent workspace",
            path=AGENT_WORKSPACE_DIR,
            kind="workspace",
            source_type="workspace",
        )

    deployment_rows = (
        await db.execute(
            select(
                Deployment.id,
                Deployment.name,
                Deployment.domain,
                Deployment.source_path,
                Deployment.status,
            ).where(
                Deployment.source_path.startswith(
                    str(settings.DEPLOYMENT_WORKSPACE_DIR), autoescape=True
                )
            )
        )
    ).all()
    for deployment_id, name, domain, source_path, status in deployment_rows:
        path = Path((source_path or "").strip())
        if not str(path):
            continue
        if _path_key(path) != raw:
            continue
        if not _inside_child_root(resolved, settings.DEPLOYMENT_WORKSPACE_DIR):
            continue
        entry = _work_path_entry(
            entry_id=f"deployment-{deployment_id}",
            label=f"{name} · {domain}",
            path=path,
            kind="deployment",
            source_type="deployment",
            status=status,
            resource_id=deployment_id,
        )
        entry["deployment_id"] = deployment_id
        return entry

    app_rows = (
        await db.execute(
            select(
                InstalledApp.id,
                InstalledApp.app_slug,
                InstalledApp.domain,
                InstalledApp.install_path,
                InstalledApp.status,
            ).where(
                InstalledApp.install_path.startswith(
                    str(settings.WEB_ROOT_BASE), autoescape=True
                )
            )
        )
    ).all()
    for app_id, app_slug, domain, install_path, status in app_rows:
        path = Path((install_path or "").strip())
        if not str(path):
            continue
        if _path_key(path) != raw:
            continue
        if not _inside_child_root(resolved, settings.WEB_ROOT_BASE):
            continue
        return _work_path_entry(
            entry_id=f"one-click-{app_id}",
            label=f"{app_slug} · {domain}",
            path=path,
            kind="application",
            source_type="one-click",
            status=status,
            resource_id=app_id,
        )

    website_rows = (
        await db.execute(
            select(
                Website.id,
                Website.domain,
                Website.document_root,
                Website.app_slug,
                Website.app_type,
                Website.status,
            ).where(
                or_(
                    Website.document_root.startswith(
                        str(settings.WEB_ROOT_BASE), autoescape=True
                    ),
                    Website.document_root.startswith(
                        str(settings.HOSTING_APP_ROOT), autoescape=True
                    ),
                    Website.app_slug == resolved.name,
                )
            )
        )
    ).all()
    for site_id, domain, document_root, app_slug, app_type, status in website_rows:
        path = _website_source_root(
            document_root=document_root,
            app_slug=app_slug,
        )
        if _path_key(path) != raw:
            continue
        if not (
            _inside_child_root(resolved, settings.HOSTING_APP_ROOT)
            or _inside_child_root(resolved, settings.WEB_ROOT_BASE)
        ):
            continue
        kind_label = (app_type or "hosted").replace("_", " ").title()
        return _work_path_entry(
            entry_id=f"hosted-{site_id}",
            label=f"{kind_label} · {domain}",
            path=path,
            kind="application",
            source_type="hosted",
            status=status,
            resource_id=site_id,
        )
    return None


def validate_working_directory(path: str) -> Path:
    """Validate a working directory of the agent.

    Only the agent workspace and the managed application roots are allowed.
    The path must exist and must not leave those roots through a symlink.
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
            "The working directory must be the agent workspace or a managed application source."
        )
    return resolved


async def validate_managed_working_directory(
    db: AsyncSession,
    path: str,
    *,
    executor: Any = None,
    grant_access: bool = False,
) -> Path:
    """Validate and resolve a work path selected from the managed list.

    The broad managed roots are only a boundary. The submitted path must be
    the exact source of a known deployment or application (or the agent
    workspace), so a request cannot silently move the agent to another
    application that happens to live below the same root.
    """
    resolved = validate_working_directory(path)
    selected = await _managed_entry_for_path(db, resolved)
    if selected is None:
        raise AgentProviderError(
            "The working directory must be a source selected in Work path."
        )

    if grant_access and selected.get("source_type") in {"one-click", "hosted"}:
        if executor is None:
            from app.services.executor import get_node_executor

            executor = get_node_executor()
        result = await executor.grant_agent_source_access(str(resolved))
        if not result.ok:
            detail = (
                (result.stderr or result.stdout or "").strip()[:200]
                or "unknown error"
            )
            raise AgentProviderError(
                "The coding agent could not be granted access to the application source: "
                + detail
            )
    return resolved


# ---------------------------------------------------------------------------
# The connected providers
# ---------------------------------------------------------------------------
SUPPORTED_AGENT_NAMES: tuple[str, ...] = ("build", "plan")


def validate_agent_name(agent: str) -> str:
    """Validate the name of a primary OpenCode agent."""
    value = (agent or "").strip() or "build"
    if value not in SUPPORTED_AGENT_NAMES:
        raise AgentProviderError("Unknown agent.")
    return value


def validate_agent_model(model: str) -> str:
    """Validate a model against the providers in the agent configuration."""
    raw = (model or "").strip()
    if not raw:
        return ""
    try:
        reference = ai_providers.validate_model_reference(raw)
    except ai_providers.ProviderPresetError as exc:
        raise AgentProviderError(str(exc)) from exc
    provider_id, _, model_id = reference.partition("/")
    if provider_id == ai_opencode.LOCAL_PROVIDER_ID:
        local_model = ai_opencode.configured_model()
        if not local_model or model_id != local_model:
            raise AgentProviderError("The local model is not available to the agent.")
        return reference
    for entry in ai_opencode.connected_providers():
        if entry.get("provider_id") != provider_id:
            continue
        if model_id in (entry.get("models") or []):
            return reference
        raise AgentProviderError(
            "The model is not registered with the connected provider."
        )
    raise AgentProviderError(
        "The model must reference the local model or a provider connected to the agent."
    )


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


def provider_payload(
    provider: AIProvider,
    *,
    env_values: dict[str, str] | None = None,
) -> dict[str, Any]:
    """The description of a provider inside the agent."""
    binding = agent_binding(provider)
    preset = ai_providers.find_preset(binding.get("preset_id", ""))
    env_name = binding.get("env_name", "")
    values = env_values if env_values is not None else ai_opencode.read_agent_env()
    has_key = bool(env_name and values.get(env_name))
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
    env_values = ai_opencode.read_agent_env()
    return [
        provider_payload(row, env_values=env_values)
        for row in rows
        if is_connected(row)
    ]


def resolve_preset(preset_id: str) -> ai_providers.ProviderPreset:
    """The catalogue entry of a preset id."""
    preset = ai_providers.find_preset(preset_id)
    if preset is None:
        raise AgentProviderError(f"Unknown provider preset: {preset_id}")
    return preset


def find_preset_for_provider(
    provider: AIProvider, preset_id: str = ""
) -> ai_providers.ProviderPreset | None:
    """The catalogue entry that belongs to a provider row.

    The preset is looked up by its explicit id first.  A provider that was
    added without a preset is matched by its endpoint, so a row that points
    at a known gateway can still be connected to the agent.  The kind is the
    last resort: it only narrows the search, it never selects an endpoint on
    its own.
    """
    explicit = (preset_id or "").strip()
    if explicit:
        preset = ai_providers.find_preset(explicit)
        if preset is None:
            raise AgentProviderError(f"Unknown provider preset: {explicit}")
        return preset

    binding = agent_binding(provider)
    if binding.get("preset_id"):
        preset = ai_providers.find_preset(binding["preset_id"])
        if preset is not None:
            return preset

    base_url = (provider.base_url or "").strip().rstrip("/")
    if base_url:
        for preset in ai_providers.PROVIDER_PRESETS:
            if preset.base_url.rstrip("/") == base_url:
                return preset
    return None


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


async def refresh_connected_provider(provider: AIProvider) -> bool:
    """Write the current provider row back to the agent configuration.

    The catalogue of the gateway is checked first: a model that reached its
    end of life is dropped, so the agent never keeps a model the gateway
    refuses.
    """
    binding = agent_binding(provider)
    provider_id = binding.get("agent_provider_id", "")
    if not provider_id:
        return True
    preset = resolve_preset(binding.get("preset_id", ""))

    key = ""
    from app.services import ai_agent

    key = ai_agent.decrypt_provider_key(provider)
    live_models = await live_provider_models(provider, key)
    if live_models:
        configured = models_for_provider(provider, preset, None)
        model_ids = usable_models(configured, live_models, list(preset.models))
        if model_ids != list(provider.models or []):
            provider.models = model_ids
        default_model = str(provider.default_model or "")
        if default_model not in model_ids:
            provider.default_model = model_ids[0] if model_ids else ""

    entry = build_agent_entry(
        provider,
        preset,
        base_url=provider.base_url,
        models=provider.models,
        label=provider.name,
    )
    if not ai_opencode.set_agent_provider(provider_id, entry):
        raise AgentProviderError(
            "The provider could not be written to the OpenCode agent configuration."
        )
    return True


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


async def live_provider_models(provider: AIProvider, api_key: str) -> list[str]:
    """The models a gateway offers right now.

    The catalogue of a gateway changes while the panel runs: a model can
    reach its end of life and the gateway refuses it with an error.  The
    live list lets the panel drop a model that is gone instead of handing
    the agent a model that cannot answer.  A gateway that does not publish
    its models leaves the configured list untouched.
    """
    if not api_key:
        return []
    from app.services import ai_agent

    try:
        client = ai_agent.ProviderClient(provider, api_key)
        return list(await client.list_models())
    except Exception:  # noqa: BLE001 - the catalogue is only a refinement
        return []


def usable_models(
    configured: list[str],
    live: list[str],
    catalogue: list[str] | None = None,
) -> list[str]:
    """The configured models the gateway still offers.

    The order of the configured list is kept, so the model the operator
    picked stays the first choice.  A gateway that no longer offers any of
    them falls back to the models of the catalogue that are still live, and
    only then to the complete live list.
    """
    if not live:
        return list(configured)
    available = [model for model in configured if model in live]
    if available:
        return available
    curated = [model for model in (catalogue or []) if model in live]
    if curated:
        return curated
    return list(live)


async def _restore_agent_env(
    executor: Any,
    variable: str,
    previous_key: str,
) -> tuple[bool, str]:
    """Restore one provider credential after a failed configuration write."""
    if previous_key:
        result = await executor.write_agent_env({variable: previous_key})
    else:
        result = await executor.write_agent_env({}, remove=[variable])
    if result.ok:
        return True, ""
    detail = (result.stderr or result.stdout or "").strip()[:200]
    return False, detail or "unknown error"


def _restore_agent_config(previous_config: dict[str, Any]) -> tuple[bool, str]:
    """Restore the complete OpenCode configuration after a failed update."""
    if ai_opencode.read_agent_config() == previous_config:
        return True, ""
    if ai_opencode.write_agent_config(previous_config):
        return True, ""
    return False, "the configuration file could not be restored"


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

    # A model of the catalogue can reach its end of life while the panel
    # runs.  The live list of the gateway decides which of the models may
    # still be used, so the agent never starts with a model the gateway
    # refuses.
    live_models = await live_provider_models(provider, key)
    if live_models:
        model_ids = usable_models(model_ids, live_models, list(preset.models))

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

    previous_key = ai_opencode.read_agent_env().get(variable, "")
    if key:
        result = await executor.write_agent_env({variable: key})
        if not result.ok:
            raise AgentProviderError(
                "The API key could not be stored for the agent: "
                + ((result.stderr or result.stdout or "").strip()[:200] or "unknown error")
            )

    if not ai_opencode.set_agent_provider(provider_id, entry):
        # Restore the previous credential when the configuration could not be
        # written. Otherwise the environment would contain a key for a
        # provider that the agent does not know.
        if key:
            restored, detail = await _restore_agent_env(
                executor,
                variable,
                previous_key,
            )
            if not restored:
                raise AgentProviderError(
                    "The provider could not be written to the OpenCode agent "
                    "configuration, and its previous API key could not be "
                    "restored: " + detail
                )
        raise AgentProviderError(
            "The provider could not be written to the OpenCode agent configuration."
        )

    provider.agent_config = {
        "preset_id": preset.id,
        "agent_provider_id": provider_id,
        "env_name": variable,
        "connected_at": datetime.now(timezone.utc).isoformat(),
    }
    if not provider.base_url and resolved_url:
        provider.base_url = resolved_url
    # The panel and the agent must advertise the same models. Otherwise the
    # CLI dropdown can offer a model that the OpenCode configuration does not
    # contain.
    provider.models = model_ids
    # The default model of the provider stays the one the operator picked, as
    # long as the gateway still offers it.  Otherwise the first model of the
    # gateway is used.
    if provider.default_model not in model_ids:
        provider.default_model = model_ids[0]
    return provider_payload(provider)


async def connect_provider_row(
    provider: AIProvider,
    *,
    preset_id: str = "",
    api_key: str = "",
    base_url: str = "",
    models: list[str] | None = None,
    executor: Any = None,
) -> dict[str, Any]:
    """Connect a provider row to the coding agent and pick its model.

    This is the path the Providers tab uses: an operator who pastes an API
    key expects the provider to work like the agent work - the gateway is
    registered in ``opencode.json`` and its model becomes the model of the
    agent, so the coding agent stops running on the tiny local model.
    """
    preset = find_preset_for_provider(provider, preset_id)
    if preset is None:
        raise AgentProviderError(
            "The provider does not match a known gateway. Pick a gateway "
            "preset so the coding agent can use it."
        )
    payload = await connect_provider(
        provider,
        preset_id=preset.id,
        api_key=api_key,
        base_url=base_url,
        models=models,
        executor=executor,
    )
    return payload


def agent_model_for(payload: dict[str, Any]) -> str:
    """The ``provider/model`` reference the agent should use for a gateway."""
    provider_id = str(payload.get("agent_provider_id") or "")
    if not provider_id:
        return ""
    models = list(payload.get("models") or [])
    default_model = str(payload.get("default_model") or "")
    if default_model and default_model in models:
        model_id = default_model
    elif models:
        model_id = str(models[0])
    else:
        return ""
    try:
        return ai_providers.agent_model_reference(provider_id, model_id)
    except ai_providers.ProviderPresetError:
        return ""


def agent_model_is_available(reference: str) -> bool:
    """Is the ``provider/model`` reference still usable by the agent?"""
    value = (reference or "").strip()
    if not value:
        return False
    provider_id, _, model_id = value.partition("/")
    if provider_id == ai_opencode.LOCAL_PROVIDER_ID:
        return bool(model_id) and model_id == ai_opencode.configured_model()
    for entry in ai_opencode.connected_providers():
        if entry.get("provider_id") != provider_id:
            continue
        return model_id in (entry.get("models") or [])
    return False


def agent_model_choices() -> list[dict[str, Any]]:
    """Every model the coding agent can use right now.

    The list is built from the agent configuration, so it is also complete
    while the agent service is stopped.
    """
    choices: list[dict[str, Any]] = []
    local = ai_opencode.configured_model()
    if local:
        choices.append(
            {
                "reference": f"{ai_opencode.LOCAL_PROVIDER_ID}/{local}",
                "provider": ai_opencode.LOCAL_PROVIDER_ID,
                "provider_name": "NexoPanel Local (llama.cpp)",
                "model": local,
                "local": True,
            }
        )
    for entry in ai_opencode.connected_providers():
        provider_id = str(entry.get("provider_id") or "")
        provider_name = str(entry.get("name") or provider_id)
        for model in entry.get("models") or []:
            choices.append(
                {
                    "reference": f"{provider_id}/{model}",
                    "provider": provider_id,
                    "provider_name": provider_name,
                    "model": str(model),
                    "local": False,
                }
            )
    return choices


async def apply_agent_model(db: AsyncSession, reference: str) -> str:
    """Make *reference* the model of the coding agent.

    The model is stored twice: in ``opencode.json`` (the default of the
    agent itself) and in the panel settings (the model the panel sends when
    it opens a session).  Both have to agree, otherwise the panel and the CLI
    would use different models.
    """
    value = (reference or "").strip()
    if not value:
        return ""
    config = ai_opencode.read_agent_config()
    if str(config.get("model") or "") != value:
        config["model"] = value
        if not ai_opencode.write_agent_config(config):
            raise AgentProviderError(
                "The model of the OpenCode agent could not be written to its configuration."
            )

    from app.services import ai_agent

    settings_row = await ai_agent.get_settings_row(db)
    settings_row.agent_model = value
    return value


async def remove_configured_provider(
    provider_id: str,
    *,
    executor: Any = None,
) -> dict[str, Any]:
    """Remove an orphaned provider entry from the agent configuration.

    The database may have been reset while ``opencode.json`` and the agent
    environment still contain a gateway. This cleanup keeps those entries
    visible and removable without requiring a matching provider row.
    """
    provider_key = (provider_id or "").strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", provider_key):
        raise AgentProviderError("The provider id is invalid.")

    entries = ai_opencode.current_extra_providers()
    entry = entries.get(provider_key)
    if not isinstance(entry, dict):
        raise AgentProviderError("The provider is not configured in the agent.")
    previous_config = ai_opencode.read_agent_config()

    env_name = ""
    settings_block = entry.get("settings") or {}
    match = re.fullmatch(
        r"\{env:([A-Z0-9_]+)\}",
        str(settings_block.get("apiKey") or ""),
    )
    if match:
        env_name = match.group(1)

    if executor is None:
        from app.services.executor import get_node_executor

        executor = get_node_executor()

    if not ai_opencode.remove_agent_provider(provider_key):
        raise AgentProviderError(
            "The provider could not be removed from the OpenCode agent configuration."
        )
    if env_name:
        result = await executor.write_agent_env({}, remove=[env_name])
        if not result.ok:
            restored, restore_detail = _restore_agent_config(previous_config)
            if not restored:
                raise AgentProviderError(
                    "The API key could not be removed from the agent, and the "
                    "previous OpenCode configuration could not be restored: "
                    + restore_detail
                )
            raise AgentProviderError(
                "The API key could not be removed from the agent: "
                + ((result.stderr or result.stdout or "").strip()[:200] or "unknown error")
            )
    return {"provider_id": provider_key, "env_name": env_name}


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

    previous_config = ai_opencode.read_agent_config()
    if not ai_opencode.remove_agent_provider(provider_id):
        raise AgentProviderError(
            "The provider could not be removed from the OpenCode agent configuration."
        )
    if variable:
        result = await executor.write_agent_env({}, remove=[variable])
        if not result.ok:
            # Keep the agent and its environment in sync: restore the complete
            # configuration when the secret could not be removed.
            restored, restore_detail = _restore_agent_config(previous_config)
            if not restored:
                raise AgentProviderError(
                    "The API key could not be removed from the agent, and the "
                    "previous OpenCode configuration could not be restored: "
                    + restore_detail
                )
            raise AgentProviderError(
                "The API key could not be removed from the agent: "
                + ((result.stderr or result.stdout or "").strip()[:200] or "unknown error")
            )
    provider.agent_config = {}
    return provider_payload(provider)

"""Rust runtime router: build, deploy and supervise Rust web applications.

The panel can host two kinds of Rust application:

* a plain Rust web service (axum, Actix, Rocket, ...);
* a `laravel-rust` project - the Rust rewrite of the Laravel framework.

Both are built with the same pipeline (git -> npm -> cargo), deployed as a
release binary inside the site's own directory and supervised by a systemd
unit. The router only orchestrates; every Rust-specific rule lives in
``app.services.rust``.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_event
from app.core.config import settings
from app.core.rbac import require_permission
from app.core.security import secret_manager
from app.db.models import ManagedDatabase, RustComponent, User, Website
from app.db.session import AsyncSessionLocal, get_db
from app.drivers.distro import get_distro_driver
from app.services.executor import get_node_executor
from app.services.rust import (
    BUILD_TIMEOUT_SECONDS,
    DEFAULT_HEALTH_PATH,
    DEFAULT_PORT,
    cargo_env,
    detect_toolchain,
    ensure_workspace,
    find_binary,
    health_probe,
    install_unit,
    parse_cargo_manifest,
    privilege_wrapper,
    read_text_file,
    read_unit_logs,
    remove_unit,
    render_env_file,
    render_rust_unit,
    run_build_pipeline,
    rust_component_unit_name,
    unit_action,
    unit_is_active,
    validate_cargo_features,
    validate_repo_url,
    workspace_for_site,
)

router = APIRouter(prefix="/rust", tags=["Rust Runtimes"])

# Builds run in the background because a cold cargo build takes minutes.
# The registry keeps the task handle so a second build for the same runtime
# is refused instead of racing the first one.
_BUILD_TASKS: dict[int, asyncio.Task] = {}

# Live build logs, kept in memory so the UI can follow a running build
# without hammering the database with partial writes.
_BUILD_LOGS: dict[int, list[str]] = {}

# Maximum number of characters kept in the persisted build log.
MAX_BUILD_LOG_CHARS = 200_000

# The shared cargo home is used for the toolchain itself, never as a site's
# CARGO_HOME: it is root-owned and a site build would fail to write to it.
SHARED_CARGO_HOME = "/usr/local/cargo"


class RustRuntimeCreate(BaseModel):
    domain: str
    framework: str = Field(default="rust", pattern="^(rust|laravel-rust)$")
    crate_path: str = Field(default="app", min_length=1, max_length=512)
    binary_name: str = Field(default="app", min_length=1, max_length=128)
    repo_url: str = Field(default="", max_length=512)
    repo_ref: str = Field(default="", max_length=128)
    port: int = Field(default=DEFAULT_PORT, ge=1024, le=65535)
    health_path: str = Field(default=DEFAULT_HEALTH_PATH, max_length=64)
    npm_build: bool = True
    deploy_command: str = Field(default="", max_length=255)
    env: dict[str, str] = Field(default_factory=dict)

    @field_validator("repo_url")
    @classmethod
    def check_repo_url(cls, v: str) -> str:
        return validate_repo_url(v) if v.strip() else ""

    @field_validator("binary_name")
    @classmethod
    def check_binary_name(cls, v: str) -> str:
        name = v.strip()
        if not name or "/" in name or name.startswith("."):
            raise ValueError("Invalid binary name")
        return name

    @field_validator("health_path")
    @classmethod
    def check_health_path(cls, v: str) -> str:
        path = (v or DEFAULT_HEALTH_PATH).strip()
        if not path.startswith("/"):
            path = f"/{path}"
        return path[:64]


class RustRuntimeUpdate(BaseModel):
    framework: str | None = Field(default=None, pattern="^(rust|laravel-rust)$")
    crate_path: str | None = Field(default=None, min_length=1, max_length=512)
    binary_name: str | None = Field(default=None, min_length=1, max_length=128)
    repo_url: str | None = Field(default=None, max_length=512)
    repo_ref: str | None = Field(default=None, max_length=128)
    port: int | None = Field(default=None, ge=1024, le=65535)
    health_path: str | None = Field(default=None, max_length=64)
    npm_build: bool | None = None
    deploy_command: str | None = Field(default=None, max_length=255)

    @field_validator("repo_url")
    @classmethod
    def check_repo_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return validate_repo_url(v) if v.strip() else ""


class RustEnvUpdate(BaseModel):
    """Environment of a runtime.

    Plain values are stored in the clear so the operator can review them;
    values listed in ``secret_keys`` are encrypted with the panel master key.
    """

    env: dict[str, str] = Field(default_factory=dict)
    secret_keys: list[str] = Field(default_factory=list)
    clear_secret_keys: list[str] = Field(default_factory=list)


def _runtime_payload(runtime: RustComponent, *, active: bool | None = None) -> dict:
    return {
        "id": runtime.id,
        "domain": runtime.domain,
        "website_id": runtime.website_id,
        "framework": runtime.framework,
        "crate_path": runtime.crate_path,
        "binary_name": runtime.binary_name,
        "binary_path": runtime.binary_path,
        "workspace_path": runtime.workspace_path,
        "unit_name": runtime.unit_name,
        "package_name": runtime.package_name,
        "profile": runtime.profile,
        "port": runtime.port,
        "health_path": runtime.health_path,
        "repo_url": runtime.repo_url,
        "repo_ref": runtime.repo_ref,
        "cargo_features": [f for f in (runtime.cargo_features or "").split(",") if f],
        "npm_build": runtime.npm_build,
        "deploy_command": runtime.deploy_command,
        "env": runtime.env_json or {},
        "status": runtime.status,
        "active": active,
        "last_build_at": runtime.last_build_at.isoformat() if runtime.last_build_at else None,
        "last_build_status": runtime.last_build_status,
        "last_deploy_at": runtime.last_deploy_at.isoformat() if runtime.last_deploy_at else None,
        "created_at": runtime.created_at.isoformat(),
    }


async def _get_runtime(db: AsyncSession, runtime_id: int) -> RustComponent:
    runtime = (
        await db.execute(select(RustComponent).where(RustComponent.id == runtime_id))
    ).scalar_one_or_none()
    if not runtime:
        raise HTTPException(status_code=404, detail="Rust runtime not found")
    return runtime


async def _get_site(db: AsyncSession, runtime: RustComponent) -> Website:
    site = (
        await db.execute(select(Website).where(Website.id == runtime.website_id))
    ).scalar_one_or_none()
    if not site:
        raise HTTPException(status_code=404, detail="The linked website no longer exists")
    return site


def _site_runtime_user() -> tuple[str, str]:
    distro = get_distro_driver()
    return distro.paths.www_user, distro.paths.www_group


async def _site_resources(db: AsyncSession, runtime: RustComponent) -> dict:
    """Determine which server-side resources are attached to a site.

    A database belongs to a site when its name carries the site's prefix -
    that is the convention the application store uses when it provisions a
    database for a domain.
    """
    prefix = runtime.domain.replace(".", "_").replace("-", "_")[:24]
    databases = (await db.execute(select(ManagedDatabase))).scalars().all()
    engines = {
        str(db.engine).lower()
        for db in databases
        if db.db_name and db.db_name.endswith(prefix)
    }
    environment = {str(k).upper() for k in (runtime.env_json or {})}
    environment.update(str(k).upper() for k in _decrypt_secrets(runtime))
    return {
        "has_mysql": bool(engines & {"mariadb", "mysql"}),
        "has_postgres": "postgresql" in engines or "postgres" in engines,
        "has_redis": "REDIS_URL" in environment,
    }


def _decrypt_secrets(runtime: RustComponent) -> dict[str, str]:
    """Decrypt the secret environment of a runtime."""
    if not runtime.secrets_encrypted:
        return {}
    try:
        decrypted = json.loads(secret_manager.decrypt(runtime.secrets_encrypted))
    except Exception:
        return {}
    if not isinstance(decrypted, dict):
        return {}
    return {str(k): str(v) for k, v in decrypted.items()}


def _runtime_environment(runtime: RustComponent) -> dict[str, str]:
    """Merge the plain and secret environment of a runtime."""
    values = {str(k): str(v) for k, v in (runtime.env_json or {}).items()}
    values.update(_decrypt_secrets(runtime))
    values.setdefault("APP_ENV", "production")
    values.setdefault("APP_DEBUG", "false")
    values.setdefault("PORT", str(runtime.port))
    return values


# ---------------------------------------------------------------------------
# Toolchain
# ---------------------------------------------------------------------------
def _shared_cargo_home_usable() -> bool:
    """True when the shared system cargo home can be written by a site."""
    if not os.path.isdir(SHARED_CARGO_HOME):
        return False
    mode = os.stat(SHARED_CARGO_HOME).st_mode & 0o777
    return bool(mode & 0o002)


@router.get("/toolchain")
async def get_toolchain(_: User = Depends(require_permission("rust:read"))) -> dict:
    """Report the Rust toolchain and what the panel can do with it."""
    executor = get_node_executor()
    toolchain = await detect_toolchain(executor)
    payload = toolchain.to_dict()
    payload["minimum_version"] = "1.99"
    payload["supported"] = toolchain.installed
    payload["shared_cargo_home_usable"] = _shared_cargo_home_usable()
    payload["build_timeout_seconds"] = BUILD_TIMEOUT_SECONDS
    payload["notes"] = [
        "Each site gets its own CARGO_HOME: the shared /usr/local/cargo is root-owned.",
        "Builds are compiled as the site's own account, never as root.",
        "The build target directory must live on disk, not on tmpfs.",
    ]
    return payload


# ---------------------------------------------------------------------------
# Runtimes
# ---------------------------------------------------------------------------
@router.get("/runtimes")
async def list_runtimes(
    _: User = Depends(require_permission("rust:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    runtimes = (
        await db.execute(select(RustComponent).order_by(RustComponent.id.desc()))
    ).scalars().all()
    executor = get_node_executor()
    result: list[dict] = []
    for runtime in runtimes:
        active = await unit_is_active(executor, unit_name=runtime.unit_name)
        payload = _runtime_payload(runtime, active=active)
        if not active and runtime.status == "running":
            payload["status"] = "stopped"
        result.append(payload)
    return result


@router.get("/runtimes/{runtime_id}")
async def get_runtime(
    runtime_id: int,
    _: User = Depends(require_permission("rust:read")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    runtime = await _get_runtime(db, runtime_id)
    executor = get_node_executor()
    active = await unit_is_active(executor, unit_name=runtime.unit_name)
    payload = _runtime_payload(runtime, active=active)
    payload["last_build_log"] = runtime.last_build_log
    return payload


@router.post("/runtimes", status_code=status.HTTP_201_CREATED)
async def create_runtime(
    body: RustRuntimeCreate,
    request: Request,
    actor: User = Depends(require_permission("rust:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    site = (
        await db.execute(select(Website).where(Website.domain == body.domain))
    ).scalar_one_or_none()
    if not site:
        raise HTTPException(status_code=404, detail=f"Site {body.domain} does not exist")

    existing = (
        await db.execute(select(RustComponent).where(RustComponent.domain == body.domain))
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f"A Rust runtime is already registered for {body.domain}",
        )

    workspace = workspace_for_site(site.document_root)
    unit_name = rust_component_unit_name(body.domain)
    runtime = RustComponent(
        node_id=getattr(site, "node_id", settings.LOCAL_NODE_ID),
        website_id=site.id,
        domain=body.domain,
        framework=body.framework,
        crate_path=body.crate_path,
        binary_name=body.binary_name,
        binary_path=f"{workspace.bin_dir}/{body.binary_name}",
        workspace_path=workspace.workspace_dir,
        unit_name=unit_name,
        port=body.port,
        health_path=body.health_path,
        repo_url=body.repo_url,
        repo_ref=body.repo_ref,
        npm_build=body.npm_build,
        deploy_command=body.deploy_command,
        env_json=dict(body.env),
        status="pending",
    )
    db.add(runtime)
    await db.flush()

    user, group = _site_runtime_user()
    executor = get_node_executor()
    await ensure_workspace(executor, workspace, user=user, group=group)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="rust:write",
        action="create_rust_runtime",
        target_resource=f"rust-runtime:{body.domain}",
        after_state={"domain": body.domain, "framework": body.framework, "port": body.port},
    )
    await db.commit()
    return _runtime_payload(runtime)


@router.put("/runtimes/{runtime_id}")
async def update_runtime(
    runtime_id: int,
    body: RustRuntimeUpdate,
    request: Request,
    actor: User = Depends(require_permission("rust:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    runtime = await _get_runtime(db, runtime_id)
    site = await _get_site(db, runtime)

    workspace = workspace_for_site(site.document_root)
    updates = body.model_dump(exclude_none=True)
    for field, value in updates.items():
        setattr(runtime, field, value)
    runtime.workspace_path = workspace.workspace_dir
    runtime.binary_path = f"{workspace.bin_dir}/{runtime.binary_name}"

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="rust:write",
        action="update_rust_runtime",
        target_resource=f"rust-runtime:{runtime.domain}",
        after_state=updates,
    )
    await db.commit()
    return _runtime_payload(runtime)


@router.delete("/runtimes/{runtime_id}")
async def delete_runtime(
    runtime_id: int,
    request: Request,
    actor: User = Depends(require_permission("rust:delete")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    runtime = await _get_runtime(db, runtime_id)
    executor = get_node_executor()
    await remove_unit(executor, unit_name=runtime.unit_name)
    await db.delete(runtime)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="rust:delete",
        action="delete_rust_runtime",
        target_resource=f"rust-runtime:{runtime.domain}",
    )
    await db.commit()
    return {"deleted": True}


@router.put("/runtimes/{runtime_id}/env")
async def update_runtime_env(
    runtime_id: int,
    body: RustEnvUpdate,
    request: Request,
    actor: User = Depends(require_permission("rust:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    runtime = await _get_runtime(db, runtime_id)
    secret_values = _decrypt_secrets(runtime)
    plain = {str(k): str(v) for k, v in (runtime.env_json or {}).items()}

    secret_keys = {key.strip() for key in body.secret_keys if key.strip()}
    for key in body.clear_secret_keys:
        secret_values.pop(key.strip(), None)

    for key, value in (body.env or {}).items():
        name = str(key).strip()
        if not name:
            continue
        # A key that is already a secret stays a secret unless the operator
        # explicitly clears it, so an update can never silently expose it.
        if name in secret_keys or name in secret_values:
            secret_values[name] = str(value)
            plain.pop(name, None)
        else:
            plain[name] = str(value)
            secret_values.pop(name, None)

    runtime.env_json = plain
    runtime.secrets_encrypted = (
        secret_manager.encrypt(json.dumps(secret_values)) if secret_values else ""
    )

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="rust:write",
        action="update_rust_runtime_env",
        target_resource=f"rust-runtime:{runtime.domain}",
    )
    await db.commit()
    return {"env": plain, "secret_keys": sorted(secret_values)}


# ---------------------------------------------------------------------------
# Build & deploy
# ---------------------------------------------------------------------------
async def _write_env_file(executor, runtime: RustComponent, workspace) -> None:
    """Render and persist the systemd environment file of a runtime."""
    values = _runtime_environment(runtime)
    values.setdefault("APP_URL", f"https://{runtime.domain}")
    user, group = _site_runtime_user()
    await executor.write_privileged_file(
        workspace.env_file,
        render_env_file(values),
        mode=0o640,
        owner=user,
        group=group,
    )


async def _background_build(runtime_id: int) -> None:
    """Run a build for a runtime and persist its outcome."""
    executor = get_node_executor()
    async with AsyncSessionLocal() as db:
        runtime = (
            await db.execute(select(RustComponent).where(RustComponent.id == runtime_id))
        ).scalar_one_or_none()
        if runtime is None:
            return
        site = (
            await db.execute(select(Website).where(Website.id == runtime.website_id))
        ).scalar_one_or_none()
        if site is None:
            return

        runtime.status = "building"
        runtime.last_build_status = "running"
        runtime.last_build_log = ""
        await db.commit()

        log_lines: list[str] = _BUILD_LOGS.setdefault(runtime_id, [])

        def emit(message: str) -> None:
            log_lines.append(message)
            if len(log_lines) > 4000:
                del log_lines[:1000]

        toolchain = await detect_toolchain(executor)
        if not toolchain.installed or not toolchain.cargo_path:
            runtime.status = "failed"
            runtime.last_build_status = "failed"
            runtime.last_build_log = "No Rust toolchain is installed on this server."
            emit(runtime.last_build_log)
            await db.commit()
            return

        user, group = _site_runtime_user()
        workspace = workspace_for_site(site.document_root)
        await ensure_workspace(executor, workspace, user=user, group=group)

        # Inspect the manifest before compiling so a missing resource is
        # reported the same way Laravel Cloud reports it.
        crate_dir = Path(workspace.site_root) / runtime.crate_path
        manifest_text = await read_text_file(executor, str(crate_dir / "Cargo.toml"))

        if manifest_text.strip():
            manifest = parse_cargo_manifest(manifest_text)
            resources = await _site_resources(db, runtime)
            errors = validate_cargo_features(
                manifest.laravel_rust_features,
                has_mysql=resources["has_mysql"],
                has_postgres=resources["has_postgres"],
                has_redis=resources["has_redis"],
            )
            if errors:
                runtime.status = "failed"
                runtime.last_build_status = "failed"
                runtime.last_build_log = "\n".join(errors)
                for error in errors:
                    emit(error)
                await db.commit()
                return
            runtime.cargo_features = ",".join(manifest.laravel_rust_features)
            runtime.package_name = manifest.package_name
            if manifest.is_laravel_rust and runtime.framework != "laravel-rust":
                runtime.framework = "laravel-rust"
            emit(
                "Detected Cargo features: "
                + (", ".join(manifest.laravel_rust_features) or "none")
            )

        npm_path = find_binary("npm") if runtime.npm_build else None

        result = await run_build_pipeline(
            executor,
            workspace=workspace,
            repo_url=runtime.repo_url,
            repo_ref=runtime.repo_ref,
            user=user,
            group=group,
            cargo_path=toolchain.cargo_path,
            npm_path=npm_path,
            crate_path=runtime.crate_path,
            binary_name=runtime.binary_name,
            run_npm=runtime.npm_build,
            log=emit,
        )

        runtime.last_build_at = datetime.now(timezone.utc)
        runtime.last_build_status = result.status
        runtime.last_build_log = "\n".join(log_lines)[-MAX_BUILD_LOG_CHARS:]
        runtime.binary_path = result.binary_path or runtime.binary_path
        if result.package_name:
            runtime.package_name = result.package_name
        runtime.status = "built" if result.ok else "failed"
        await db.commit()


@router.post("/runtimes/{runtime_id}/build")
async def build_runtime(
    runtime_id: int,
    request: Request,
    actor: User = Depends(require_permission("rust:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    runtime = await _get_runtime(db, runtime_id)
    existing = _BUILD_TASKS.get(runtime_id)
    if existing and not existing.done():
        raise HTTPException(status_code=409, detail="A build is already running for this runtime")

    _BUILD_LOGS[runtime_id] = []
    task = asyncio.create_task(_background_build(runtime_id))
    _BUILD_TASKS[runtime_id] = task
    task.add_done_callback(lambda _t: _BUILD_TASKS.pop(runtime_id, None))

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="rust:write",
        action="build_rust_runtime",
        target_resource=f"rust-runtime:{runtime.domain}",
    )
    await db.commit()
    return {"started": True, "runtime_id": runtime.id, "status": "building"}


@router.get("/runtimes/{runtime_id}/build-log")
async def build_log(
    runtime_id: int,
    _: User = Depends(require_permission("rust:read")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    runtime = await _get_runtime(db, runtime_id)
    task = _BUILD_TASKS.get(runtime_id)
    running = bool(task and not task.done())
    if running:
        log = "\n".join(_BUILD_LOGS.get(runtime_id, []))
    else:
        log = runtime.last_build_log
    return {
        "status": runtime.last_build_status or runtime.status,
        "running": running,
        "log": log,
        "last_build_at": runtime.last_build_at.isoformat() if runtime.last_build_at else None,
    }


@router.post("/runtimes/{runtime_id}/deploy")
async def deploy_runtime(
    runtime_id: int,
    request: Request,
    actor: User = Depends(require_permission("rust:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Run the runtime's deploy command (for example a schema migration)."""
    runtime = await _get_runtime(db, runtime_id)
    site = await _get_site(db, runtime)

    command = (runtime.deploy_command or "").strip()
    if not command:
        raise HTTPException(status_code=422, detail="No deploy command is configured")

    user, group = _site_runtime_user()
    workspace = workspace_for_site(site.document_root)
    executor = get_node_executor()
    await ensure_workspace(executor, workspace, user=user, group=group)

    binary = Path(runtime.binary_path)
    if not binary.is_file():
        raise HTTPException(status_code=409, detail="The application has not been built yet")

    args = command.split()
    if any(arg.startswith("-") and arg != "--force" for arg in args[1:]):
        raise HTTPException(status_code=422, detail="Unsupported deploy command")

    run = await executor.run_command(
        privilege_wrapper(user=user, group=group, binary=str(binary)) + args,
        timeout=600,
        cwd=workspace.source_dir,
        env={**cargo_env(workspace), **_runtime_environment(runtime)},
    )
    if not run.ok:
        raise HTTPException(
            status_code=500,
            detail=f"Deploy command failed: {(run.stderr or run.stdout or '').strip()[:2000]}",
        )

    runtime.last_deploy_at = datetime.now(timezone.utc)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="rust:write",
        action="deploy_rust_runtime",
        target_resource=f"rust-runtime:{runtime.domain}",
    )
    await db.commit()
    return {
        "deployed": True,
        "output": (run.stdout or "").strip()[-4000:],
        "last_deploy_at": runtime.last_deploy_at.isoformat(),
    }


# ---------------------------------------------------------------------------
# Process control
# ---------------------------------------------------------------------------
async def _install_and_start(runtime: RustComponent, site: Website, *, action: str) -> dict:
    """Write the unit file and drive systemd."""
    executor = get_node_executor()
    user, group = _site_runtime_user()
    workspace = workspace_for_site(site.document_root)
    await ensure_workspace(executor, workspace, user=user, group=group)
    await _write_env_file(executor, runtime, workspace)

    unit_content = render_rust_unit(
        domain=runtime.domain,
        binary_path=runtime.binary_path,
        working_dir=workspace.source_dir,
        user=user,
        group=group,
        cargo_home=workspace.cargo_home,
        target_dir=workspace.target_dir,
        env_file=workspace.env_file,
        port=runtime.port,
        site_root=workspace.site_root,
    )
    install = await install_unit(executor, unit_name=runtime.unit_name, unit_content=unit_content)
    if not install.ok:
        raise HTTPException(
            status_code=500,
            detail=f"Could not install the systemd unit: {install.stderr or install.stdout}",
        )

    if action == "install":
        return {"installed": True, "unit_name": runtime.unit_name}

    result = await unit_action(executor, unit_name=runtime.unit_name, action=action)
    if not result.ok and action in {"start", "restart", "reload-or-restart"}:
        raise HTTPException(
            status_code=500,
            detail=f"Could not {action} the runtime: {result.stderr or result.stdout}",
        )
    return {
        "unit_name": runtime.unit_name,
        "action": action,
        "active": await unit_is_active(executor, unit_name=runtime.unit_name),
    }


@router.post("/runtimes/{runtime_id}/install")
async def install_runtime(
    runtime_id: int,
    request: Request,
    actor: User = Depends(require_permission("rust:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    runtime = await _get_runtime(db, runtime_id)
    site = await _get_site(db, runtime)
    result = await _install_and_start(runtime, site, action="install")
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="rust:write",
        action="install_rust_runtime",
        target_resource=f"rust-runtime:{runtime.domain}",
    )
    await db.commit()
    return result


@router.post("/runtimes/{runtime_id}/{action}")
async def control_runtime(
    runtime_id: int,
    action: str,
    request: Request,
    actor: User = Depends(require_permission("rust:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    if action not in {"start", "stop", "restart", "reload-or-restart"}:
        raise HTTPException(status_code=404, detail="Unknown runtime action")
    runtime = await _get_runtime(db, runtime_id)
    site = await _get_site(db, runtime)

    if action in {"start", "restart", "reload-or-restart"}:
        result = await _install_and_start(runtime, site, action=action)
    else:
        executor = get_node_executor()
        await unit_action(executor, unit_name=runtime.unit_name, action="stop")
        result = {
            "unit_name": runtime.unit_name,
            "action": action,
            "active": await unit_is_active(executor, unit_name=runtime.unit_name),
        }

    runtime.status = "running" if result.get("active") else "stopped"
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="rust:write",
        action=f"{action}_rust_runtime",
        target_resource=f"rust-runtime:{runtime.domain}",
    )
    await db.commit()
    return result


@router.get("/runtimes/{runtime_id}/logs")
async def runtime_logs(
    runtime_id: int,
    lines: int = 200,
    _: User = Depends(require_permission("rust:read")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    runtime = await _get_runtime(db, runtime_id)
    executor = get_node_executor()
    output = await read_unit_logs(executor, unit_name=runtime.unit_name, lines=lines)
    return {"unit_name": runtime.unit_name, "logs": output}


@router.get("/runtimes/{runtime_id}/health")
async def runtime_health(
    runtime_id: int,
    _: User = Depends(require_permission("rust:read")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    runtime = await _get_runtime(db, runtime_id)
    executor = get_node_executor()
    probe = await health_probe(port=runtime.port, health_path=runtime.health_path)
    probe["active"] = await unit_is_active(executor, unit_name=runtime.unit_name)
    return probe


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------
@router.get("/catalog")
async def rust_catalog(_: User = Depends(require_permission("rust:read"))) -> list[dict]:
    """The Rust application types the panel can deploy."""
    return [
        {
            "slug": "rust",
            "name": "Rust Web Service",
            "description": "Any Rust web framework (axum, Actix, Rocket) built with cargo.",
        },
        {
            "slug": "laravel-rust",
            "name": "Laravel for Rust",
            "description": "The Laravel framework rewritten in Rust, built with cargo.",
        },
    ]

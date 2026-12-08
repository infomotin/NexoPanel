"""Automated web application deployment API.

The workflow is intentionally explicit:

1. ingest an archive or clone a Git repository;
2. inspect the source and create an editable plan;
3. edit and explicitly approve the exact plan digest; and
4. execute the approved plan with streamed, redacted logs.

No server-side provisioning happens before the approval gate succeeds.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from cryptography.hazmat.primitives import serialization
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
import yaml
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_event
from app.core.config import settings
from app.core.rbac import require_permission
from app.core.security import secret_manager
from app.db.models import (
    Deployment,
    DeploymentCredential,
    DeploymentJob,
    DeploymentLog,
    DeploymentSecret,
    InstalledApp,
    User,
    Website,
)
from app.db.session import get_db
from app.drivers.distro import get_distro_driver
from app.drivers.webserver import NginxProvider
from app.services import firewall
from app.services.deployment_binding import (
    BINDING_DOMAIN,
    DeploymentBinding,
    DeploymentBindingError,
    address_is_local,
    binding_of,
    parse_binding,
    port_is_available,
)
from app.services.deployment_orchestrator import (
    _write_secret_files,
    run_deployment,
    teardown_superseded_release,
)
from app.services.deployment_publish import (
    publish_source_best_effort,
    remove_published_source,
)
from app.services.deployment_runtime import get_deployment_runtime
from app.services.deployment_scanner import scan_source
from app.services.deployment_schemas import (
    DeploymentPlan,
    canonical_deployment_secret_names,
    canonical_plan_hash,
    is_secret_environment_name,
    redact_deployment_text,
)
from app.services.deployment_source import (
    DeploymentCredential as SourceCredential,
    DeploymentSourceError,
    clone_repository,
    hash_source_tree,
    ingest_archive,
    validate_credential_scope,
    validate_known_hosts_scope,
    validate_git_ref,
    validate_git_repository_url,
)
from app.services.executor import get_node_executor

router = APIRouter(prefix="/deployments", tags=["Automated Application Deployment"])

_TLS_MAX_BYTES = 512 * 1024
_GENERATED_SECRET_NAMES = {"APP_KEY", "DATABASE_URL", "DB_PASSWORD"}


class GitDeploymentCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    domain: str
    repository_url: str = Field(min_length=8, max_length=2048)
    branch: str | None = Field(default=None, max_length=255)
    credential_id: int | None = None
    # The kind of the route: a domain name on the standard web ports or a
    # server address with its own port.
    binding_type: Literal["domain", "ip_port"] | None = None
    # The public port of an address based route.
    bind_port: int | None = Field(default=None, ge=1, le=65535)

    @field_validator("domain")
    @classmethod
    def check_domain(cls, value: str) -> str:
        # The route is validated in full by ``parse_binding``; the field
        # validator only rejects an empty value.
        if not (value or "").strip():
            raise ValueError("A domain name or a server address is required")
        return value.strip()

    @field_validator("name")
    @classmethod
    def check_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Deployment name may not be empty")
        return cleaned


class DeploymentPlanUpdate(BaseModel):
    plan: DeploymentPlan
    expected_plan_hash: str = Field(min_length=64, max_length=64)


class DeploymentRouteUpdate(BaseModel):
    """The new route of a deployment."""

    domain: str
    binding_type: Literal["domain", "ip_port"]
    bind_port: int | None = Field(default=None, ge=1, le=65535)
    expected_plan_hash: str = Field(min_length=64, max_length=64)

    @field_validator("domain")
    @classmethod
    def check_domain(cls, value: str) -> str:
        # The route is validated in full by ``parse_binding``; the field
        # validator only rejects an empty value.
        if not (value or "").strip():
            raise ValueError("A domain name or a server address is required")
        return value.strip()


class DeploymentApproval(BaseModel):
    confirm: bool
    plan_hash: str = Field(min_length=64, max_length=64)


class DeploymentStart(BaseModel):
    approved_plan_hash: str = Field(min_length=64, max_length=64)


class CredentialCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    kind: Literal["pat", "ssh_key"]
    scope: str = Field(min_length=1, max_length=512)
    secret: str | None = Field(default=None, max_length=65_536)
    private_key: str | None = Field(default=None, max_length=1_048_576)
    known_hosts: str | None = Field(default=None, max_length=65_536)

    @field_validator("name", "scope")
    @classmethod
    def check_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or "\x00" in cleaned or "\r" in cleaned or "\n" in cleaned:
            raise ValueError("Invalid credential metadata")
        return cleaned


class CredentialUpdate(BaseModel):
    """Rotate a credential's material without returning its old value."""

    name: str | None = Field(default=None, min_length=1, max_length=128)
    scope: str | None = Field(default=None, min_length=1, max_length=512)
    secret: str | None = Field(default=None, max_length=65_536)
    private_key: str | None = Field(default=None, max_length=1_048_576)
    known_hosts: str | None = Field(default=None, max_length=65_536)

    @field_validator("name", "scope")
    @classmethod
    def check_text(cls, value: str | None) -> str | None:
        if value is None:
            return value
        cleaned = value.strip()
        if not cleaned or "\x00" in cleaned or "\r" in cleaned or "\n" in cleaned:
            raise ValueError("Invalid credential metadata")
        return cleaned


def _resolve_binding(
    host: str,
    port: int | None = None,
    kind: str = "",
) -> DeploymentBinding:
    """Normalise the route of a deployment.

    The route is either a domain name on the standard web ports or a server
    address together with the port the application is served on.
    """
    try:
        return parse_binding(host, port, kind=kind)
    except DeploymentBindingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def _assert_route_is_free(
    db: AsyncSession,
    binding: DeploymentBinding,
    *,
    exclude_id: int | None = None,
) -> None:
    """Refuse a route that another deployment already owns."""
    existing = (
        await db.execute(
            select(Deployment).where(
                Deployment.domain == binding.host,
                Deployment.bind_port == binding.port,
            )
        )
    ).scalars().first()
    if existing is not None and existing.id != exclude_id:
        raise HTTPException(
            status_code=409,
            detail=(
                f"A deployment already publishes {binding.route}; edit or retry "
                "that deployment instead"
            ),
        )
    if binding.has_dedicated_port:
        # The web server binds one socket per address and port, so the
        # address has to belong to the node and the port has to be free.
        if binding.is_ip:
            if not address_is_local(binding.host):
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"The address {binding.host} is not assigned to this node; "
                        "the web server cannot bind it"
                    ),
                )
            probe_address = binding.host
        else:
            # A name based route answers on every address of the host.
            probe_address = ""
        if not port_is_available(probe_address, binding.port):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"The port {binding.port} is already in use on "
                    f"{binding.host}; choose another port"
                ),
            )


def _workspace_root() -> Path:
    root = settings.DEPLOYMENT_WORKSPACE_DIR
    root.mkdir(parents=True, exist_ok=True)
    try:
        root.chmod(0o700)
    except OSError:
        pass
    return root


def _workspace_path(path: Path) -> Path | None:
    """Return a path only when it is contained by the deployment workspace."""
    try:
        root = _workspace_root().resolve(strict=True)
        candidate = path.resolve(strict=False)
        candidate.relative_to(root)
    except (OSError, ValueError):
        return None
    return candidate


def _select_source_root(extracted: Path) -> Path:
    """Use a single archive top-level directory as the application root."""
    try:
        entries = list(extracted.iterdir())
    except OSError:
        return extracted
    if len(entries) == 1 and entries[0].is_dir() and not entries[0].is_symlink():
        return entries[0]
    return extracted


def _detected_plan(result: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    raw_plan = result.get("plan")
    detection = result.get("detection") if isinstance(result.get("detection"), dict) else {}
    if not isinstance(raw_plan, dict):
        raise DeploymentSourceError("The scanner did not return a deployment plan")
    try:
        plan = DeploymentPlan.model_validate(raw_plan).model_dump(mode="json")
    except Exception as exc:
        # Preserve an unsupported detected version as an editable warning. A
        # deployment cannot be created with an image tag that the policy does
        # not allow.
        fallback_versions = {
            "nodejs": "24.23.0",
            "python": "3.11.0",
            "php": "8.2.29",
            "laravel": "8.2.29",
            "rust": "stable",
            "laravel-rust": "stable",
        }
        runtime = str(raw_plan.get("runtime", ""))
        if runtime not in fallback_versions:
            raise DeploymentSourceError("The detected runtime is not supported") from exc
        raw_plan = dict(raw_plan)
        raw_plan["runtime_version"] = fallback_versions[runtime]
        try:
            plan = DeploymentPlan.model_validate(raw_plan).model_dump(mode="json")
        except Exception:
            raise DeploymentSourceError("The detected deployment plan is invalid") from exc
        detection = dict(detection)
        detection["warnings"] = [
            *list(detection.get("warnings", [])),
            "The detected runtime version was outside the approved image policy and was reset for review.",
        ]
    return plan, detection


async def _secret_rows(db: AsyncSession, deployment_id: int) -> list[DeploymentSecret]:
    return list(
        (
            await db.execute(
                select(DeploymentSecret).where(DeploymentSecret.deployment_id == deployment_id)
            )
        ).scalars().all()
    )


async def _secret_values(db: AsyncSession, deployment_id: int) -> set[str]:
    """Decrypt deployment secrets only for in-memory log redaction.

    Redaction setup fails closed: an unreadable secret must not allow a
    deployment to start with that value potentially exposed in build output.
    """
    values: set[str] = set()
    for row in await _secret_rows(db, deployment_id):
        try:
            value = secret_manager.decrypt(row.encrypted_value)
        except ValueError as exc:
            raise HTTPException(
                status_code=500,
                detail="A stored deployment secret cannot be decrypted; deployment was not started",
            ) from exc
        if value:
            values.add(value)
    return values


async def _secret_value_map(db: AsyncSession, deployment_id: int) -> dict[str, str]:
    """Return decrypted secret values by name, skipping unreadable rows.

    Used by cleanup paths that only need placeholder values (for example when
    a Compose project is torn down and the original secret files are gone).
    """
    values: dict[str, str] = {}
    for row in await _secret_rows(db, deployment_id):
        try:
            value = secret_manager.decrypt(row.encrypted_value)
        except ValueError:
            continue
        if value:
            values[row.name] = value
    return values


async def _effective_plan_hash(
    db: AsyncSession,
    deployment: Deployment,
    plan: dict[str, Any],
) -> str:
    """Hash the effective plan together with its immutable identity.

    The approval token covers the deployment id/domain, source revision and
    digest, the public plan, and the *names* of encrypted secret slots. Secret
    values never participate in a client-visible digest. Generated runtime
    credentials therefore cannot invalidate an already approved plan merely
    by being provisioned after approval.
    """
    secret_names = sorted(
        {
            str(name)
            for name in (plan.get("secret_names") or [])
            if str(name)
        }
    )
    identity: dict[str, Any] = {
        "id": deployment.id,
        "domain": deployment.domain,
        "source_revision": deployment.source_revision,
    }
    # The route of an address based deployment carries its port, so the
    # approval has to cover it.  Name based deployments keep the digest of
    # the releases that were approved before the route became configurable.
    if getattr(deployment, "binding_type", BINDING_DOMAIN) != BINDING_DOMAIN or (
        getattr(deployment, "bind_port", 0) or 0
    ):
        identity["binding_type"] = getattr(deployment, "binding_type", BINDING_DOMAIN)
        identity["bind_port"] = int(getattr(deployment, "bind_port", 0) or 0)
    return canonical_plan_hash(
        {
            "deployment": identity,
            "source_digest": deployment.source_digest,
            "plan": plan,
            "secret_names": secret_names,
        }
    )


def _masked_plan(
    plan: dict[str, Any] | None,
    secret_names: set[str],
) -> dict[str, Any] | None:
    if plan is None:
        return None
    masked = json.loads(json.dumps(plan))
    environment = masked.setdefault("environment", {})
    # Only materialized secrets that belong to this plan are represented as
    # masked environment entries. Generated rows may be retained for a later
    # re-enable/redeployment, but an inactive slot must not appear to be part
    # of the current public plan.
    plan_secret_names = {
        str(name)
        for name in (masked.get("secret_names") or [])
        if str(name)
    }
    for name in secret_names.intersection(plan_secret_names):
        environment[name] = "********"
    return masked


async def _serialize_deployment(
    db: AsyncSession,
    deployment: Deployment,
) -> dict[str, Any]:
    rows = await _secret_rows(db, deployment.id)
    secret_names = {row.name for row in rows}
    detected = deployment.detected_plan or {}
    detected_raw = detected.get("plan") if isinstance(detected, dict) else {}
    detection = detected.get("detection") if isinstance(detected, dict) else {}
    binding = binding_of(deployment)
    return {
        "id": deployment.id,
        "node_id": deployment.node_id,
        "name": deployment.name,
        "domain": deployment.domain,
        "binding_type": binding.kind,
        "bind_port": binding.port,
        "route": binding.route,
        "url": binding.url,
        "source_type": deployment.source_type,
        "source_reference": deployment.source_reference,
        "source_branch": deployment.source_branch,
        "source_revision": deployment.source_revision,
        "source_digest": deployment.source_digest,
        "status": deployment.status,
        "runtime": deployment.runtime,
        "runtime_version": deployment.runtime_version,
        "install_path": deployment.install_path if deployment.status == "succeeded" else "",
        "plan": _masked_plan(deployment.plan, secret_names),
        "detected_plan": _masked_plan(detected_raw if isinstance(detected_raw, dict) else {}, secret_names),
        "detection": detection if isinstance(detection, dict) else {},
        "approved_plan": _masked_plan(deployment.approved_plan, secret_names),
        "plan_hash": deployment.plan_hash,
        "approved_plan_hash": deployment.approved_plan_hash,
        "approved_at": deployment.approved_at.isoformat() if deployment.approved_at else None,
        "database_engine": deployment.database_engine,
        "database_name": deployment.database_name,
        "container_name": deployment.container_name,
        "host_port": deployment.host_port,
        "active_job_id": deployment.active_job_id,
        "error": deployment.error,
        "started_at": deployment.started_at.isoformat() if deployment.started_at else None,
        "finished_at": deployment.finished_at.isoformat() if deployment.finished_at else None,
        "created_at": deployment.created_at.isoformat(),
        "updated_at": deployment.updated_at.isoformat(),
    }


async def _get_deployment(db: AsyncSession, deployment_id: int) -> Deployment:
    deployment = (
        await db.execute(select(Deployment).where(Deployment.id == deployment_id))
    ).scalar_one_or_none()
    if deployment is None:
        raise HTTPException(status_code=404, detail="Deployment not found")
    return deployment


async def _stream_archive(upload: UploadFile, target: Path) -> None:
    total = 0
    with target.open("xb") as handle:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > settings.DEPLOYMENT_ARCHIVE_MAX_BYTES:
                raise HTTPException(status_code=413, detail="Archive exceeds the 100 MB upload limit")
            handle.write(chunk)
        handle.flush()
        os.fsync(handle.fileno())
    target.chmod(0o600)


async def _store_credential(
    db: AsyncSession,
    credential_id: int,
) -> tuple[SourceCredential | None, DeploymentCredential]:
    row = (
        await db.execute(
            select(DeploymentCredential).where(DeploymentCredential.id == credential_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Git credential not found")
    try:
        decrypted = secret_manager.decrypt(row.secret_encrypted)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail="Stored Git credential cannot be decrypted") from exc
    if row.kind == "pat":
        source_credential = SourceCredential(
            type="pat",
            secret=decrypted,
            scope=row.scope,
        )
    else:
        try:
            material = json.loads(decrypted)
            private_key = str(material["private_key"])
            known_hosts = str(material.get("known_hosts") or "").strip()
        except Exception as exc:
            raise HTTPException(status_code=500, detail="Stored SSH credential is invalid") from exc
        if not known_hosts:
            raise HTTPException(
                status_code=409,
                detail="The stored SSH credential has no pinned known_hosts entry; update it before use",
            )
        try:
            known_hosts = validate_known_hosts_scope(known_hosts, row.scope)
        except DeploymentSourceError as exc:
            raise HTTPException(
                status_code=409,
                detail="The stored SSH known_hosts entry does not match its credential scope",
            ) from exc
        known_hosts_path = ""
        if known_hosts:
            known_hosts_path = str(
                _workspace_root()
                / "credentials"
                / f"{row.id}-known-hosts"
            )
            path = Path(known_hosts_path)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.write_text(known_hosts, encoding="utf-8")
            path.chmod(0o600)
        source_credential = SourceCredential(
            type="ssh_key",
            secret=private_key,
            scope=row.scope,
            known_hosts=known_hosts_path or None,
        )
    return source_credential, row


@router.get("")
async def list_deployments(
    _: User = Depends(require_permission("deployments:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    deployments = (
        await db.execute(select(Deployment).order_by(Deployment.id.desc()))
    ).scalars().all()
    return [await _serialize_deployment(db, deployment) for deployment in deployments]


@router.get("/credentials")
async def list_credentials(
    _: User = Depends(require_permission("deployments:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    credentials = (
        await db.execute(
            select(DeploymentCredential).order_by(DeploymentCredential.id.desc())
        )
    ).scalars().all()
    return [
        {
            "id": row.id,
            "name": row.name,
            "kind": row.kind,
            "scope": row.scope,
            "has_secret": bool(row.secret_encrypted),
            "fingerprint": row.fingerprint,
            "created_at": row.created_at.isoformat(),
            "updated_at": row.updated_at.isoformat(),
        }
        for row in credentials
    ]


@router.get("/credentials/{credential_id}")
async def get_credential(
    credential_id: int,
    _: User = Depends(require_permission("deployments:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    credential = (
        await db.execute(
            select(DeploymentCredential).where(DeploymentCredential.id == credential_id)
        )
    ).scalar_one_or_none()
    if credential is None:
        raise HTTPException(status_code=404, detail="Git credential not found")
    return {
        "id": credential.id,
        "name": credential.name,
        "kind": credential.kind,
        "scope": credential.scope,
        "has_secret": bool(credential.secret_encrypted),
        "fingerprint": credential.fingerprint,
        "created_at": credential.created_at.isoformat(),
        "updated_at": credential.updated_at.isoformat(),
    }


@router.post("/credentials", status_code=status.HTTP_201_CREATED)
async def create_credential(
    body: CredentialCreate,
    request: Request,
    actor: User = Depends(require_permission("deployments:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    try:
        body.scope = validate_credential_scope(body.scope)
    except DeploymentSourceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    existing = (
        await db.execute(
            select(DeploymentCredential).where(DeploymentCredential.name == body.name)
        )
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="A credential with this name already exists")

    fingerprint = ""
    if body.kind == "pat":
        secret = body.secret or ""
        if len(secret) < 8 or any(ch in secret for ch in "\x00\r\n"):
            raise HTTPException(status_code=400, detail="A valid PAT is required")
        encrypted = secret_manager.encrypt(secret)
    else:
        private_key = body.private_key or ""
        if not private_key or "PRIVATE KEY" not in private_key:
            raise HTTPException(status_code=400, detail="A valid OpenSSH private key is required")
        if any(ch in private_key for ch in "\x00"):
            raise HTTPException(status_code=400, detail="Invalid SSH private key")
        try:
            loaded = serialization.load_ssh_private_key(private_key.encode("utf-8"), password=None)
            public_bytes = loaded.public_key().public_bytes(
                encoding=serialization.Encoding.OpenSSH,
                format=serialization.PublicFormat.OpenSSH,
            )
            digest = hashlib.sha256(public_bytes).digest()
            fingerprint = "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail="The SSH key must be a valid unencrypted OpenSSH private key",
            ) from exc
        known_hosts = body.known_hosts or ""
        if not known_hosts.strip():
            raise HTTPException(
                status_code=400,
                detail="A pinned known_hosts entry is required for SSH credentials",
            )
        if any(ch in known_hosts for ch in "\x00"):
            raise HTTPException(status_code=400, detail="Invalid SSH known_hosts data")
        try:
            known_hosts = validate_known_hosts_scope(known_hosts, body.scope)
        except DeploymentSourceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        encrypted = secret_manager.encrypt(
            json.dumps({"private_key": private_key, "known_hosts": known_hosts})
        )

    credential = DeploymentCredential(
        node_id=settings.LOCAL_NODE_ID,
        name=body.name,
        kind=body.kind,
        scope=body.scope,
        secret_encrypted=encrypted,
        fingerprint=fingerprint,
    )
    db.add(credential)
    await db.flush()
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="deployments:write",
        action="create_deployment_credential",
        target_resource=f"deployment_credential:{credential.id}",
        after_state={"kind": credential.kind, "scope": credential.scope},
    )
    await db.commit()
    return {
        "id": credential.id,
        "name": credential.name,
        "kind": credential.kind,
        "scope": credential.scope,
        "has_secret": True,
        "fingerprint": fingerprint,
        "created_at": credential.created_at.isoformat(),
    }


@router.put("/credentials/{credential_id}")
async def update_credential(
    credential_id: int,
    body: CredentialUpdate,
    request: Request,
    actor: User = Depends(require_permission("deployments:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    credential = (
        await db.execute(
            select(DeploymentCredential).where(DeploymentCredential.id == credential_id)
        )
    ).scalar_one_or_none()
    if credential is None:
        raise HTTPException(status_code=404, detail="Git credential not found")
    old_name = credential.name
    old_scope = credential.scope
    name = body.name.strip() if body.name is not None else credential.name
    if body.scope is not None:
        try:
            scope = validate_credential_scope(body.scope)
        except DeploymentSourceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        scope = credential.scope
    if not name or not scope:
        raise HTTPException(status_code=400, detail="Credential name and scope are required")
    duplicate = (
        await db.execute(
            select(DeploymentCredential).where(
                DeploymentCredential.name == name,
                DeploymentCredential.id != credential_id,
            )
        )
    ).scalar_one_or_none()
    if duplicate is not None:
        raise HTTPException(status_code=409, detail="A credential with this name already exists")

    encrypted = credential.secret_encrypted
    fingerprint = credential.fingerprint
    if credential.kind == "pat":
        if body.secret is not None:
            secret = body.secret
            if len(secret) < 8 or any(ch in secret for ch in "\x00\r\n"):
                raise HTTPException(status_code=400, detail="A valid PAT is required")
            encrypted = secret_manager.encrypt(secret)
    else:
        old_material: dict[str, Any] = {}
        try:
            old_material = json.loads(secret_manager.decrypt(credential.secret_encrypted))
        except Exception as exc:
            raise HTTPException(status_code=500, detail="Stored SSH credential is invalid") from exc
        if not isinstance(old_material, dict):
            raise HTTPException(status_code=500, detail="Stored SSH credential is invalid")
        private_key = body.private_key or str(old_material.get("private_key", ""))
        known_hosts = (
            body.known_hosts
            if body.known_hosts is not None
            else str(old_material.get("known_hosts", ""))
        )
        if not private_key or "PRIVATE KEY" not in private_key:
            raise HTTPException(status_code=400, detail="A valid OpenSSH private key is required")
        if any(ch in private_key for ch in "\x00"):
            raise HTTPException(status_code=400, detail="Invalid SSH private key")
        try:
            loaded = serialization.load_ssh_private_key(private_key.encode("utf-8"), password=None)
            public_bytes = loaded.public_key().public_bytes(
                encoding=serialization.Encoding.OpenSSH,
                format=serialization.PublicFormat.OpenSSH,
            )
            digest = hashlib.sha256(public_bytes).digest()
            fingerprint = "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail="The SSH key must be a valid unencrypted OpenSSH private key",
            ) from exc
        if not known_hosts.strip():
            raise HTTPException(
                status_code=400,
                detail="A pinned known_hosts entry is required for SSH credentials",
            )
        if any(ch in known_hosts for ch in "\x00"):
            raise HTTPException(status_code=400, detail="Invalid SSH known_hosts data")
        try:
            known_hosts = validate_known_hosts_scope(known_hosts, scope)
        except DeploymentSourceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        encrypted = secret_manager.encrypt(
            json.dumps({"private_key": private_key, "known_hosts": known_hosts})
        )

    credential.name = name
    credential.scope = scope
    credential.secret_encrypted = encrypted
    credential.fingerprint = fingerprint
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="deployments:write",
        action="update_deployment_credential",
        target_resource=f"deployment_credential:{credential.id}",
        before_state={"name": old_name, "scope": old_scope},
        after_state={"name": name, "scope": scope, "kind": credential.kind},
    )
    await db.commit()
    return {
        "id": credential.id,
        "name": credential.name,
        "kind": credential.kind,
        "scope": credential.scope,
        "has_secret": True,
        "fingerprint": credential.fingerprint,
        "created_at": credential.created_at.isoformat(),
        "updated_at": credential.updated_at.isoformat(),
    }


@router.delete("/credentials/{credential_id}")
async def delete_credential(
    credential_id: int,
    request: Request,
    actor: User = Depends(require_permission("deployments:delete")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    credential = (
        await db.execute(
            select(DeploymentCredential).where(DeploymentCredential.id == credential_id)
        )
    ).scalar_one_or_none()
    if credential is None:
        raise HTTPException(status_code=404, detail="Git credential not found")
    in_use = (
        await db.execute(
            select(Deployment.id).where(
                Deployment.source_credential_id == credential_id,
                Deployment.status.not_in(["failed", "cancelled"]),
            )
        )
    ).scalar_one_or_none()
    if in_use is not None:
        raise HTTPException(status_code=409, detail="Credential is still referenced by a deployment")
    known_hosts_path = _workspace_root() / "credentials" / f"{credential_id}-known-hosts"
    await db.delete(credential)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="deployments:delete",
        action="delete_deployment_credential",
        target_resource=f"deployment_credential:{credential_id}",
    )
    await db.commit()
    try:
        known_hosts_path.unlink(missing_ok=True)
    except OSError:
        pass
    return {"deleted": True, "id": credential_id}


@router.post("/archive", status_code=status.HTTP_201_CREATED)
async def create_archive_deployment(
    request: Request,
    file: UploadFile = File(...),
    name: str = Form(...),
    domain: str = Form(...),
    binding_type: str | None = Form(default=None),
    bind_port: int | None = Form(default=None),
    actor: User = Depends(require_permission("deployments:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    clean_name = name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="Deployment name may not be empty")
    binding = _resolve_binding(domain, bind_port, kind=(binding_type or ""))
    await _assert_route_is_free(db, binding)

    operation = _workspace_root() / f"ingest-{uuid.uuid4().hex}"
    operation.mkdir(mode=0o700, parents=True)
    archive_path = operation / "source.archive"
    extracted = operation / "source"
    try:
        await _stream_archive(file, archive_path)
        await file.close()
        try:
            ingest_archive(archive_path, extracted)
        except DeploymentSourceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        archive_path.unlink(missing_ok=True)
        source_root = _select_source_root(extracted)
        # The digest must cover exactly the application tree selected for the
        # deployment. A single top-level archive directory is the application
        # root, not its extraction parent.
        source_digest = hash_source_tree(source_root)
        try:
            detection = scan_source(source_root)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        plan, metadata = _detected_plan(detection)
    except Exception:
        shutil.rmtree(operation, ignore_errors=True)
        raise

    try:
        deployment = Deployment(
            node_id=settings.LOCAL_NODE_ID,
            name=clean_name,
            domain=binding.host,
            binding_type=binding.kind,
            bind_port=binding.port,
            source_type="archive",
            source_reference="archive upload",
            source_path=str(source_root),
            source_digest=source_digest,
            status="review",
            runtime=plan["runtime"],
            runtime_version=plan["runtime_version"],
            detected_plan={"plan": plan, "detection": metadata},
            plan=plan,
        )
        db.add(deployment)
        await db.flush()
        # The hash is computed after the row id is available so it binds the
        # approval to this exact deployment and source snapshot.
        deployment.plan_hash = await _effective_plan_hash(db, deployment, plan)
        await record_audit_event(
            db,
            actor=actor,
            request=request,
            permission="deployments:write",
            action="create_archive_deployment",
            target_resource=f"deployment:{deployment.id}",
            after_state={
                "domain": deployment.domain,
                "binding_type": deployment.binding_type,
                "bind_port": deployment.bind_port,
                "runtime": deployment.runtime,
                "runtime_version": deployment.runtime_version,
                "plan_hash": deployment.plan_hash,
            },
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        shutil.rmtree(operation, ignore_errors=True)
        if "domain" in str(exc).lower() or "route" in str(exc).lower():
            raise HTTPException(
                status_code=409,
                detail="A deployment already exists for this route",
            ) from exc
        raise
    except Exception:
        await db.rollback()
        shutil.rmtree(operation, ignore_errors=True)
        raise
    # The source of the deployment is published below the web root, so that
    # the file manager shows - and edits - the files of the application.
    if await publish_source_best_effort(db, deployment):
        await db.commit()
    return await _serialize_deployment(db, deployment)


@router.post("/git", status_code=status.HTTP_201_CREATED)
async def create_git_deployment(
    body: GitDeploymentCreate,
    request: Request,
    actor: User = Depends(require_permission("deployments:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    binding = _resolve_binding(
        body.domain, body.bind_port, kind=(body.binding_type or "")
    )
    await _assert_route_is_free(db, binding)

    try:
        repository_url = validate_git_repository_url(body.repository_url)
        branch = validate_git_ref(body.branch) if body.branch else None
    except DeploymentSourceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    source_credential: SourceCredential | None = None
    credential_row: DeploymentCredential | None = None
    if body.credential_id is not None:
        source_credential, credential_row = await _store_credential(db, body.credential_id)
        if credential_row.kind == "pat" and not repository_url.startswith("https://"):
            raise HTTPException(status_code=400, detail="A PAT can only be used with an HTTPS repository")
        if credential_row.kind == "ssh_key" and repository_url.startswith("https://"):
            raise HTTPException(status_code=400, detail="An SSH key can only be used with an SSH repository")

    operation = _workspace_root() / f"ingest-{uuid.uuid4().hex}"
    operation.mkdir(mode=0o700, parents=True)
    source_root = operation / "source"
    try:
        try:
            result = await asyncio.to_thread(
                clone_repository,
                repository_url,
                source_root,
                branch,
                source_credential,
            )
        except DeploymentSourceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            detection = scan_source(source_root)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        plan, metadata = _detected_plan(detection)
    except Exception:
        shutil.rmtree(operation, ignore_errors=True)
        raise

    try:
        deployment = Deployment(
            node_id=settings.LOCAL_NODE_ID,
            name=body.name.strip(),
            domain=binding.host,
            binding_type=binding.kind,
            bind_port=binding.port,
            source_type="git",
            source_reference=str(result.get("repository_url", repository_url)),
            source_branch=str(result.get("branch") or branch or ""),
            source_revision=str(result.get("commit") or ""),
            source_credential_id=credential_row.id if credential_row else None,
            source_path=str(source_root),
            source_digest=str(result.get("tree_sha256", "")),
            status="review",
            runtime=plan["runtime"],
            runtime_version=plan["runtime_version"],
            detected_plan={"plan": plan, "detection": metadata},
            plan=plan,
        )
        db.add(deployment)
        await db.flush()
        deployment.plan_hash = await _effective_plan_hash(db, deployment, plan)
        await record_audit_event(
            db,
            actor=actor,
            request=request,
            permission="deployments:write",
            action="create_git_deployment",
            target_resource=f"deployment:{deployment.id}",
            after_state={
                "domain": deployment.domain,
                "binding_type": deployment.binding_type,
                "bind_port": deployment.bind_port,
                "repository": deployment.source_reference,
                "branch": deployment.source_branch,
                "runtime": deployment.runtime,
                "plan_hash": deployment.plan_hash,
            },
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        shutil.rmtree(operation, ignore_errors=True)
        if "domain" in str(exc).lower() or "route" in str(exc).lower():
            raise HTTPException(
                status_code=409,
                detail="A deployment already exists for this route",
            ) from exc
        raise
    except Exception:
        await db.rollback()
        shutil.rmtree(operation, ignore_errors=True)
        raise
    # The source of the deployment is published below the web root, so that
    # the file manager shows - and edits - the files of the application.
    if await publish_source_best_effort(db, deployment):
        await db.commit()
    return await _serialize_deployment(db, deployment)


@router.get("/{deployment_id}")
async def get_deployment(
    deployment_id: int,
    _: User = Depends(require_permission("deployments:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    deployment = await _get_deployment(db, deployment_id)
    return await _serialize_deployment(db, deployment)


@router.put("/{deployment_id}/plan")
async def update_deployment_plan(
    deployment_id: int,
    body: DeploymentPlanUpdate,
    request: Request,
    actor: User = Depends(require_permission("deployments:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    deployment = await _get_deployment(db, deployment_id)
    if deployment.status == "deploying":
        raise HTTPException(status_code=409, detail="A running deployment cannot be edited")
    binding = binding_of(deployment)
    if body.plan.enable_tls and not binding.supports_tls:
        # A certificate is issued for a name that is reachable on the standard
        # HTTP port.  The route of this deployment is published under an
        # address or on a port of its own, so it cannot receive one.
        raise HTTPException(
            status_code=422,
            detail=(
                f"The route {binding.route} cannot receive a certificate. "
                "Disable TLS for this deployment."
            ),
        )
    current_hash = await _effective_plan_hash(db, deployment, deployment.plan or {})
    if body.expected_plan_hash != current_hash:
        raise HTTPException(status_code=409, detail="The plan changed; reload it before saving")

    existing_rows = await _secret_rows(db, deployment.id)
    existing_names = {row.name for row in existing_rows}
    effective_environment = dict(body.plan.environment)
    previous_plan = deployment.plan or {}
    previous_database = previous_plan.get("database")
    previous_database_enabled = bool(
        isinstance(previous_database, dict) and previous_database.get("enabled")
    )
    previous_runtime = str(previous_plan.get("runtime") or "")
    if previous_database_enabled and not body.plan.database.enabled:
        for name in ("DATABASE_URL", "DB_PASSWORD"):
            if effective_environment.get(name) == "********":
                effective_environment.pop(name, None)
    if previous_runtime in {"laravel", "laravel-rust"} and body.plan.runtime != previous_runtime:
        if effective_environment.get("APP_KEY") == "********":
            effective_environment.pop("APP_KEY", None)
    canonical_secret_names = canonical_deployment_secret_names(
        runtime=body.plan.runtime,
        database_enabled=body.plan.database.enabled,
        environment=effective_environment,
    )
    storage_environment: dict[str, str] = {}
    for name, value in effective_environment.items():
        if not is_secret_environment_name(name):
            storage_environment[name] = value
            continue
        if value == "********":
            if name not in existing_names:
                raise HTTPException(status_code=400, detail=f"Secret {name} is not configured")
            continue
        encrypted = secret_manager.encrypt(value)
        row = next((item for item in existing_rows if item.name == name), None)
        if row is None:
            db.add(
                DeploymentSecret(
                    deployment_id=deployment.id,
                    name=name,
                    encrypted_value=encrypted,
                )
            )
        else:
            row.encrypted_value = encrypted
    # A secret omitted from the edited environment is an explicit removal.
    # Managed/generated names remain because their values are reused across
    # retries, runtime re-enables, and redeployments even though they are not
    # displayed as active plan environment variables.
    for row in existing_rows:
        if row.name not in canonical_secret_names and row.name not in _GENERATED_SECRET_NAMES:
            await db.delete(row)
    storage_plan = body.plan.model_dump(mode="json")
    storage_plan["environment"] = storage_environment
    # The API owns the canonical secret-name set. Values remain encrypted in
    # DeploymentSecret rows, while names are part of the approval envelope.
    storage_plan["secret_names"] = canonical_secret_names
    await db.flush()

    new_hash = await _effective_plan_hash(db, deployment, storage_plan)
    result = await db.execute(
        update(Deployment)
        .where(
            Deployment.id == deployment.id,
            Deployment.status != "deploying",
            Deployment.plan_hash == current_hash,
        )
        .values(
            plan=storage_plan,
            runtime=storage_plan["runtime"],
            runtime_version=storage_plan["runtime_version"],
            status="review",
            approved_plan=None,
            approved_plan_hash="",
            approved_by_id=None,
            approved_at=None,
            plan_hash=new_hash,
            error=None,
        )
        .execution_options(synchronize_session=False)
    )
    if int(result.rowcount or 0) != 1:
        await db.rollback()
        raise HTTPException(status_code=409, detail="The plan changed; reload it before saving")
    await db.refresh(deployment)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="deployments:write",
        action="update_deployment_plan",
        target_resource=f"deployment:{deployment.id}",
        after_state={
            "runtime": deployment.runtime,
            "runtime_version": deployment.runtime_version,
            "plan_hash": deployment.plan_hash,
        },
    )
    await db.commit()
    return await _serialize_deployment(db, deployment)


async def _release_managed_route(
    deployment: Deployment,
    binding: DeploymentBinding,
) -> None:
    """Give the route of a deployment back to the host.

    A deployment that took a route over from another site restores the
    configuration it found; a route that did not exist before is removed.
    The web server is validated and reloaded afterwards, so the host never
    keeps a configuration it refuses to load.

    A route on a port of its own also returns the port to the firewall:
    the rule the panel opened for the deployment is closed, so the port
    does not stay open for an application that is gone.
    """
    provider = NginxProvider(get_distro_driver())
    executor = get_node_executor(deployment.node_id)
    enabled = provider.vhost_enabled_path(binding.vhost_key)
    config = provider.vhost_config_path(binding.vhost_key)
    original_config = deployment.original_vhost
    original_enabled = deployment.original_vhost_enabled
    if not original_config and deployment.previous_vhost:
        # Deployments that predate the immutable snapshot only have the
        # route that was captured before their latest release.
        original_config = deployment.previous_vhost
        original_enabled = True
    if original_config:
        await executor.write_privileged_file(config, original_config, mode=0o644)
        if original_enabled:
            await executor.remove_file(enabled)
            await executor.create_symlink(config, enabled)
        else:
            await executor.remove_file(enabled)
    else:
        await executor.remove_file(enabled)
        await executor.remove_file(config)
    test_result = await executor.run_command(provider.test_config_command())
    if not test_result.ok:
        raise RuntimeError(
            f"Nginx configuration validation failed: {test_result.stderr or test_result.stdout}"
        )
    reload_result = await executor.run_command(provider.reload_command())
    if not reload_result.ok:
        raise RuntimeError(
            f"Nginx reload failed: {reload_result.stderr or reload_result.stdout}"
        )
    if binding.has_dedicated_port:
        # The web server does not listen on the port any more, so the
        # firewall may close it again.
        await firewall.release_route_port(
            executor,
            port=binding.port,
            comment=firewall.route_rule_comment(deployment.id),
        )


@router.put("/{deployment_id}/route")
async def update_deployment_route(
    deployment_id: int,
    body: DeploymentRouteUpdate,
    request: Request,
    actor: User = Depends(require_permission("deployments:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Publish a deployment under another route.

    The route is part of the approval envelope, so a new route returns the
    deployment to the review state: the operator approves the plan of the
    new route before the release is published under it.  The route that the
    deployment owned is released immediately, so the application is no longer
    reachable under the old address.
    """
    deployment = await _get_deployment(db, deployment_id)
    if deployment.status == "deploying":
        raise HTTPException(status_code=409, detail="A running deployment cannot be edited")
    current_hash = await _effective_plan_hash(db, deployment, deployment.plan or {})
    if body.expected_plan_hash != current_hash:
        raise HTTPException(status_code=409, detail="The plan changed; reload it before saving")
    binding = _resolve_binding(body.domain, body.bind_port, body.binding_type)
    current = binding_of(deployment)
    if binding.kind == current.kind and binding.route == current.route:
        return await _serialize_deployment(db, deployment)
    plan = deployment.plan or {}
    if plan.get("enable_tls") and not binding.supports_tls:
        # A certificate is issued for a name that is reachable on the standard
        # HTTP port.  The new route is published under an address or on a
        # port of its own, so it cannot receive one and the plan never asks
        # for it.
        plan = dict(plan)
        plan["enable_tls"] = False
        plan["force_https"] = False
        plan["create_dns_record"] = False
        deployment.plan = plan
    await _assert_route_is_free(db, binding, exclude_id=deployment.id)
    if deployment.vhost_managed:
        try:
            await _release_managed_route(deployment, current)
        except Exception as exc:
            raise HTTPException(
                status_code=409,
                detail=f"The previous route could not be released: {exc}",
            ) from exc
    deployment.domain = binding.host
    deployment.binding_type = binding.kind
    deployment.bind_port = binding.port
    # The next release captures the route of the new address, so the
    # bookkeeping of the released route is cleared.
    deployment.vhost_managed = False
    deployment.original_vhost = ""
    deployment.original_vhost_enabled = False
    deployment.previous_vhost = ""
    await db.flush()
    new_hash = await _effective_plan_hash(db, deployment, deployment.plan or {})
    result = await db.execute(
        update(Deployment)
        .where(
            Deployment.id == deployment.id,
            Deployment.status != "deploying",
        )
        .values(
            plan_hash=new_hash,
            status="review",
            approved_plan=None,
            approved_plan_hash="",
            approved_by_id=None,
            approved_at=None,
            error=None,
        )
        .execution_options(synchronize_session=False)
    )
    if int(result.rowcount or 0) != 1:
        await db.rollback()
        raise HTTPException(status_code=409, detail="The deployment changed; reload it before saving")
    await db.refresh(deployment)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="deployments:write",
        action="update_deployment_route",
        target_resource=f"deployment:{deployment.id}",
        before_state={
            "domain": current.host,
            "binding_type": current.kind,
            "bind_port": current.port,
        },
        after_state={
            "domain": binding.host,
            "binding_type": binding.kind,
            "bind_port": binding.port,
            "plan_hash": deployment.plan_hash,
        },
    )
    await db.commit()
    return await _serialize_deployment(db, deployment)


@router.post("/{deployment_id}/approve")
async def approve_deployment(
    deployment_id: int,
    body: DeploymentApproval,
    request: Request,
    actor: User = Depends(require_permission("deployments:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    deployment = await _get_deployment(db, deployment_id)
    if body.confirm is not True:
        raise HTTPException(status_code=400, detail="Explicit approval confirmation is required")
    if deployment.status != "review":
        raise HTTPException(status_code=409, detail="Only a deployment in review can be approved")
    current_hash = await _effective_plan_hash(db, deployment, deployment.plan or {})
    if body.plan_hash != current_hash or body.plan_hash != deployment.plan_hash:
        raise HTTPException(status_code=409, detail="The approved plan digest is stale")
    approved_plan = json.loads(json.dumps(deployment.plan or {}))
    approved_at = datetime.now(timezone.utc)
    result = await db.execute(
        update(Deployment)
        .where(
            Deployment.id == deployment.id,
            Deployment.status == "review",
            Deployment.plan_hash == current_hash,
        )
        .values(
            approved_plan=approved_plan,
            approved_plan_hash=current_hash,
            approved_by_id=actor.id,
            approved_at=approved_at,
            status="approved",
        )
        .execution_options(synchronize_session=False)
    )
    if int(result.rowcount or 0) != 1:
        await db.rollback()
        raise HTTPException(status_code=409, detail="The deployment was changed before it could be approved")
    await db.refresh(deployment)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="deployments:write",
        action="approve_deployment",
        target_resource=f"deployment:{deployment.id}",
        after_state={"plan_hash": current_hash},
    )
    await db.commit()
    return await _serialize_deployment(db, deployment)


@router.post("/{deployment_id}/deploy")
async def deploy_application(
    deployment_id: int,
    body: DeploymentStart,
    request: Request,
    actor: User = Depends(require_permission("deployments:write")),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    deployment = await _get_deployment(db, deployment_id)
    if deployment.status not in {"approved", "failed"}:
        raise HTTPException(status_code=409, detail="Deployment must be approved before it can run")
    current_hash = await _effective_plan_hash(db, deployment, deployment.plan or {})
    if not isinstance(deployment.approved_plan, dict):
        raise HTTPException(status_code=409, detail="The approved deployment plan is missing")
    approved_hash = await _effective_plan_hash(db, deployment, deployment.approved_plan)
    if (
        body.approved_plan_hash != current_hash
        or body.approved_plan_hash != approved_hash
        or body.approved_plan_hash != deployment.approved_plan_hash
    ):
        raise HTTPException(status_code=409, detail="The approved plan digest is stale")

    try:
        plan = DeploymentPlan.model_validate(deployment.approved_plan)
    except Exception as exc:
        raise HTTPException(status_code=422, detail="The approved deployment plan is invalid") from exc

    # Resolve every redaction value before changing state. A secret that
    # cannot be decrypted must never result in a running deployment.
    known_secret_values = await _secret_values(db, deployment.id)

    job = DeploymentJob(deployment_id=deployment.id, status="running")
    db.add(job)
    await db.flush()
    started_at = datetime.now(timezone.utc)
    result = await db.execute(
        update(Deployment)
        .where(
            Deployment.id == deployment.id,
            Deployment.status.in_(["approved", "failed"]),
            Deployment.plan_hash == body.approved_plan_hash,
            Deployment.approved_plan_hash == body.approved_plan_hash,
            Deployment.cleanup_pending.is_(False),
        )
        .values(
            status="deploying",
            started_at=started_at,
            finished_at=None,
            error=None,
        )
        .execution_options(synchronize_session=False)
    )
    if int(result.rowcount or 0) != 1:
        await db.rollback()
        raise HTTPException(status_code=409, detail="The deployment is already running or its approval is stale")
    await db.commit()
    await db.refresh(deployment)

    max_sequence = (
        await db.execute(
            select(func.max(DeploymentLog.sequence)).where(
                DeploymentLog.deployment_id == deployment.id
            )
        )
    ).scalar_one_or_none()
    sequence = int(max_sequence or 0)
    queue: asyncio.Queue[tuple[str, str, int]] = asyncio.Queue()
    log_bytes = 0
    log_truncated = False

    async def event_stream():
        # Log rows are flushed on the request transaction rather than
        # committed independently. This keeps partially-applied deployment
        # mutations atomic while ensuring the log writer always targets the
        # same database engine as the deployment itself.
        emit_lock = asyncio.Lock()

        async def emit(stream: str, message: str) -> None:
            nonlocal sequence, log_bytes, log_truncated
            sequence += 1
            safe_message = redact_deployment_text(str(message), known_secret_values)[:16_384]
            # Keep the persisted log bounded even when a build emits an unbounded
            # stream of diagnostics.  The marker is emitted once so operators can
            # tell that the console is incomplete.
            if log_bytes + len(safe_message.encode("utf-8")) > settings.DEPLOYMENT_LOG_MAX_BYTES:
                if not log_truncated:
                    log_truncated = True
                    safe_message = "[deployment log output truncated after the configured limit]"
                    log_bytes += len(safe_message.encode("utf-8"))
                else:
                    return
            else:
                log_bytes += len(safe_message.encode("utf-8"))
            async with emit_lock:
                db.add(
                    DeploymentLog(
                        deployment_id=deployment.id,
                        job_id=job.id,
                        sequence=sequence,
                        stream=stream,
                        message=safe_message,
                    )
                )
                await db.flush()
            queue.put_nowait((stream, safe_message, sequence))

        task = asyncio.create_task(
            run_deployment(
                db=db,
                deployment=deployment,
                job=job,
                plan=plan,
                emit_log=emit,
            )
        )
        returncode = 0
        run_result = None
        try:
            while True:
                if task.done() and queue.empty():
                    break
                try:
                    stream, message, event_sequence = await asyncio.wait_for(queue.get(), timeout=0.25)
                except TimeoutError:
                    continue
                yield f"id: {event_sequence}\ndata: {json.dumps({'line': message, 'stream': stream})}\n\n"
            try:
                run_result = await task
            except asyncio.CancelledError:
                returncode = 1
                deployment.status = "cancelled"
                deployment.error = "Deployment was cancelled"
                job.status = "cancelled"
                job.error = deployment.error
            except Exception as exc:
                returncode = 1
                deployment.status = "failed"
                deployment.error = redact_deployment_text(str(exc), known_secret_values)[:4_000]
                job.status = "failed"
                job.error = deployment.error
            else:
                deployment.status = "succeeded"
                job.status = "succeeded"
            deployment.finished_at = datetime.now(timezone.utc)
            job.finished_at = deployment.finished_at
            await record_audit_event(
                db,
                actor=actor,
                request=request,
                permission="deployments:write",
                action="deploy_application" if returncode == 0 else "deployment_failed",
                target_resource=f"deployment:{deployment.id}",
                status="success" if returncode == 0 else "failed",
                after_state={"status": deployment.status, "job_id": job.id},
            )
            await db.commit()
            if run_result is not None and run_result.superseded_job_id is not None:
                # The previous release keeps serving traffic until the new
                # deployment is committed. Only now is it safe to stop it.
                await emit("stdout", "Stopping the superseded application release...")
                try:
                    await teardown_superseded_release(
                        runtime=get_deployment_runtime(),
                        deployment_id=deployment.id,
                        previous_job_id=run_result.superseded_job_id,
                        secret_values=await _secret_value_map(db, deployment.id),
                        emit_log=emit,
                    )
                except Exception as cleanup_exc:
                    await emit(
                        "stderr",
                        "! The superseded release is still present and requires operator cleanup: "
                        + str(cleanup_exc),
                    )
                try:
                    await db.commit()
                except Exception:
                    await db.rollback()
            yield f"data: {json.dumps({'done': True, 'returncode': returncode, 'status': deployment.status})}\n\n"
        except asyncio.CancelledError:
            # A disconnected browser must not leave a deployment permanently
            # marked as running.  The orchestrator performs compensating
            # cleanup when its task is cancelled.
            task.cancel()
            try:
                await task
            except BaseException:
                pass
            deployment.status = "cancelled"
            deployment.error = "Deployment was cancelled"
            job.status = "cancelled"
            job.error = deployment.error
            deployment.finished_at = datetime.now(timezone.utc)
            job.finished_at = deployment.finished_at
            try:
                await record_audit_event(
                    db,
                    actor=actor,
                    request=request,
                    permission="deployments:write",
                    action="deployment_cancelled",
                    target_resource=f"deployment:{deployment.id}",
                    status="failed",
                    after_state={"status": deployment.status, "job_id": job.id},
                )
                await db.commit()
            except Exception:
                await db.rollback()
            raise
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass
            await db.flush()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/{deployment_id}/logs")
async def get_deployment_logs(
    deployment_id: int,
    after: int = Query(default=0, ge=0),
    limit: int = Query(default=1_000, ge=1, le=5_000),
    _: User = Depends(require_permission("deployments:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    await _get_deployment(db, deployment_id)
    logs = (
        await db.execute(
            select(DeploymentLog)
            .where(
                DeploymentLog.deployment_id == deployment_id,
                DeploymentLog.sequence > after,
            )
            .order_by(DeploymentLog.sequence)
            .limit(limit)
        )
    ).scalars().all()
    return [
        {
            "id": row.id,
            "job_id": row.job_id,
            "sequence": row.sequence,
            "stream": row.stream,
            "message": row.message,
            "created_at": row.created_at.isoformat(),
        }
        for row in logs
    ]


@router.delete("/{deployment_id}")
async def delete_deployment(
    deployment_id: int,
    request: Request,
    actor: User = Depends(require_permission("deployments:delete")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    deployment = await _get_deployment(db, deployment_id)
    if deployment.status == "deploying":
        raise HTTPException(status_code=409, detail="A running deployment cannot be deleted")

    # Claim the row atomically. The claim prevents a deployment start from
    # racing with the deletion, and a stale claim can be retried by an
    # operator after the previous attempt failed.
    now = datetime.now(timezone.utc)
    stale_claim = now - timedelta(minutes=5)
    claim = await db.execute(
        update(Deployment)
        .where(
            Deployment.id == deployment.id,
            Deployment.status != "deploying",
            or_(
                Deployment.cleanup_pending.is_(False),
                Deployment.cleanup_started_at.is_(None),
                Deployment.cleanup_started_at < stale_claim,
            ),
        )
        .values(cleanup_pending=True, cleanup_started_at=now)
        .execution_options(synchronize_session=False)
    )
    if int(claim.rowcount or 0) != 1:
        await db.rollback()
        await db.refresh(deployment)
        raise HTTPException(
            status_code=409,
            detail=(
                "A running deployment cannot be deleted"
                if deployment.status == "deploying"
                else "A cleanup attempt for this deployment is already running"
            ),
        )
    await db.commit()
    await db.refresh(deployment)

    runtime = get_deployment_runtime()
    deployment_root = _workspace_root() / f"deployment-{deployment.id}"
    secret_values = await _secret_value_map(db, deployment.id)
    failures: list[str] = []

    for compose_file in sorted(deployment_root.glob("release-*/docker-compose.yml")):
        job_id = compose_file.parent.name.removeprefix("release-")
        if not job_id.isdigit():
            continue
        try:
            document = yaml.safe_load(compose_file.read_text(encoding="utf-8")) or {}
            secret_names = sorted((document.get("secrets") or {}).keys())
            if secret_names:
                deletion_values = {
                    name: secret_values.get(name, "") for name in secret_names
                }
                _write_secret_files(compose_file.parent, secret_names, deletion_values)
            # Deletion policy: the release's containers, networks, named
            # volumes and its locally built application image are removed.
            # The managed database and its credentials are retained so the
            # operator can recover the data explicitly.
            teardown = await runtime.compose(
                str(compose_file),
                ["down", "--remove-orphans", "--volumes"],
                project_name=f"np_dep_{deployment.id}_job_{job_id}",
                cwd=str(compose_file.parent),
                timeout=180,
            )
            if not teardown.ok:
                failures.append(
                    f"release {job_id}: {teardown.stderr or teardown.stdout or 'compose down failed'}"
                )
            image_name = ""
            services = document.get("services")
            app = services.get("app") if isinstance(services, dict) else None
            if isinstance(app, dict):
                candidate = app.get("image")
                if isinstance(candidate, str):
                    image_name = candidate
            if image_name and re.fullmatch(r"[a-z0-9][a-z0-9._/-]{0,255}:[A-Za-z0-9._-]{1,128}", image_name):
                # Image removal is garbage collection; a failure must not
                # block the deletion of the tracking metadata.
                try:
                    await runtime.run(["image", "rm", "--force", image_name], timeout=120)
                except Exception:
                    pass
        except Exception as exc:
            failures.append(f"release {job_id}: {exc}")
        finally:
            shutil.rmtree(compose_file.parent / "secrets", ignore_errors=True)

    # The deployment owns the Nginx route whenever it applied one, no matter
    # which terminal status the deployment reached. The immutable pre-
    # deployment snapshot is restored, validated and reloaded before any
    # tracking metadata is removed.
    if deployment.domain and deployment.vhost_managed:
        provider = NginxProvider(get_distro_driver())
        executor = get_node_executor(deployment.node_id)
        binding = binding_of(deployment)
        enabled = provider.vhost_enabled_path(binding.vhost_key)
        config = provider.vhost_config_path(binding.vhost_key)
        try:
            original_config = deployment.original_vhost
            original_enabled = deployment.original_vhost_enabled
            if not original_config and deployment.previous_vhost:
                # Deployments that predate the immutable snapshot only have
                # the route that was captured before their latest release.
                original_config = deployment.previous_vhost
                original_enabled = True
            if original_config:
                await executor.write_privileged_file(
                    config, original_config, mode=0o644
                )
                if original_enabled:
                    await executor.remove_file(enabled)
                    await executor.create_symlink(config, enabled)
                else:
                    await executor.remove_file(enabled)
            else:
                await executor.remove_file(enabled)
                await executor.remove_file(config)
            test_result = await executor.run_command(provider.test_config_command())
            if not test_result.ok:
                raise RuntimeError(
                    f"Nginx configuration validation failed: {test_result.stderr or test_result.stdout}"
                )
            reload_result = await executor.run_command(provider.reload_command())
            if not reload_result.ok:
                raise RuntimeError(
                    f"Nginx reload failed: {reload_result.stderr or reload_result.stdout}"
                )
            if binding.has_dedicated_port:
                # The route is gone, so the port of the route is closed in
                # the firewall as well.
                await firewall.release_route_port(
                    executor,
                    port=binding.port,
                    comment=firewall.route_rule_comment(deployment.id),
                )
        except Exception as exc:
            failures.append(f"nginx: {exc}")

    if failures:
        # Keep the deployment row (and its release metadata) so the operator
        # can retry the cleanup instead of losing the tracking information.
        # The claim is released so the retry is not blocked by the failed
        # attempt.
        deployment.cleanup_pending = True
        deployment.cleanup_started_at = None
        deployment.error = "Cleanup pending: " + "; ".join(failures)[:4_000]
        await db.commit()
        raise HTTPException(
            status_code=409,
            detail=(
                "The deployment could not be fully removed. The tracking record was "
                "kept so the cleanup can be retried: " + "; ".join(failures)
            ),
        )

    if deployment.vhost_managed or deployment.status == "succeeded":
        binding = binding_of(deployment)
        if binding.supports_tls:
            site = (
                await db.execute(select(Website).where(Website.domain == binding.host))
            ).scalar_one_or_none()
            if site:
                await db.delete(site)
        installed = (
            await db.execute(
                select(InstalledApp).where(InstalledApp.domain == binding.route)
            )
        ).scalar_one_or_none()
        if installed:
            await db.delete(installed)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="deployments:delete",
        action="delete_deployment",
        target_resource=f"deployment:{deployment.id}",
        before_state={
            "domain": deployment.domain,
            "binding_type": binding_of(deployment).kind,
            "bind_port": binding_of(deployment).port,
            "status": deployment.status,
        },
    )
    source_path = Path(deployment.source_path) if deployment.source_path else None
    source_parent = source_path.parent if source_path is not None else None
    await db.delete(deployment)
    await db.commit()
    shutil.rmtree(deployment_root, ignore_errors=True)
    # The published source of the deployment lives below the web root; it is
    # removed together with the deployment.
    await remove_published_source(source_path)
    if source_parent is not None:
        safe_source = _workspace_path(source_parent)
        if safe_source is not None and safe_source != _workspace_root().resolve():
            cleanup_root = (
                safe_source.parent
                if safe_source.parent.name.startswith("ingest-")
                else safe_source
            )
            safe_cleanup = _workspace_path(cleanup_root)
            if safe_cleanup is not None and safe_cleanup != _workspace_root().resolve():
                shutil.rmtree(safe_cleanup, ignore_errors=True)
    return {"deleted": True, "id": deployment_id}

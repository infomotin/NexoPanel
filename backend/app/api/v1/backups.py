"""Backup & Disaster Recovery Engine API router."""
from __future__ import annotations

import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_event
from app.core.config import settings
from app.core.rbac import require_permission
from app.db.models import (
    BackupJob,
    BackupManifest,
    MailDomain,
    ManagedDatabase,
    PanelSetting,
    User,
    Website,
)
from app.db.session import get_db
from app.services.backups import (
    UnsafeBackupArchive,
    create_backup_archive,
    delete_backup_artifact,
    execute_backup_job,
    prune_expired_backups,
    prune_job_manifests,
    restore_backup_archive,
    store_backup_archive,
    validate_backup_identifier,
    verify_backup_artifact,
)
from app.services.scheduler import (
    schedule_backup_job,
    unschedule_backup_job,
    validate_cron_expression,
)

router = APIRouter(prefix="/backups", tags=["Backup & Disaster Recovery"])

TARGET_LABELS = {
    "website": "Website files",
    "database": "Database dump",
    "mail": "Mail directory",
}


class BackupJobCreate(BaseModel):
    name: str = Field(min_length=2, max_length=128)
    target_type: str = Field(pattern="^(website|database|mail)$")
    target_identifier: str = Field(min_length=1, max_length=255)
    cron_expression: str | None = Field(default="0 2 * * *", max_length=64)
    retention_count: int = Field(default=7, ge=1, le=365)
    is_enabled: bool = True


class BackupJobUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=128)
    target_type: str | None = Field(default=None, pattern="^(website|database|mail)$")
    target_identifier: str | None = Field(default=None, min_length=1, max_length=255)
    cron_expression: str | None = Field(default=None, max_length=64)
    retention_count: int | None = Field(default=None, ge=1, le=365)
    is_enabled: bool | None = None


class ManualBackupRequest(BaseModel):
    target_type: str = Field(pattern="^(website|database|mail)$")
    target_identifier: str = Field(min_length=1, max_length=255)
    job_id: int | None = None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _normalise_cron(expression: str | None) -> str | None:
    value = (expression or "").strip()
    if not value:
        return None
    if not validate_cron_expression(value):
        raise HTTPException(
            status_code=422,
            detail="Invalid 5-field cron expression (for example '0 2 * * *')",
        )
    return value


def _validate_identifier_or_422(identifier: str) -> str:
    try:
        return validate_backup_identifier(identifier)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _artifact_path(manifest: BackupManifest) -> Path:
    """Return the validated archive path of a manifest inside the backup dir."""
    if not manifest.artifact_path:
        raise HTTPException(status_code=404, detail="This backup has no archive on disk")
    path = Path(manifest.artifact_path)
    try:
        resolved = path.resolve()
    except OSError as exc:
        raise HTTPException(status_code=404, detail="Backup archive is not accessible") from exc
    backup_dir = settings.BACKUP_DIR.resolve()
    if resolved != backup_dir and backup_dir not in resolved.parents:
        raise HTTPException(status_code=404, detail="Backup archive is outside the backup directory")
    if not resolved.is_file():
        raise HTTPException(status_code=404, detail="The backup archive is missing from disk")
    return resolved


def serialize_manifest(
    manifest: BackupManifest, job_names: dict[int, str] | None = None
) -> dict[str, Any]:
    job_names = job_names or {}
    path = Path(manifest.artifact_path) if manifest.artifact_path else None
    exists = bool(path and path.is_file())
    return {
        "id": manifest.id,
        "job_id": manifest.job_id,
        "job_name": job_names.get(manifest.job_id) if manifest.job_id else None,
        "target_type": manifest.target_type,
        "target_type_label": TARGET_LABELS.get(manifest.target_type, manifest.target_type),
        "target_identifier": manifest.target_identifier,
        "storage_backend": manifest.storage_backend,
        "artifact_path": manifest.artifact_path,
        "filename": path.name if path else "",
        "size_bytes": manifest.size_bytes,
        "checksum_sha256": manifest.checksum_sha256,
        "status": manifest.status,
        "error_message": manifest.error_message or "",
        "file_exists": exists,
        "created_at": _iso(manifest.created_at),
    }


def serialize_job(
    job: BackupJob,
    *,
    latest: BackupManifest | None = None,
    backup_count: int = 0,
) -> dict[str, Any]:
    return {
        "id": job.id,
        "name": job.name,
        "target_type": job.target_type,
        "target_type_label": TARGET_LABELS.get(job.target_type, job.target_type),
        "target_identifier": job.target_identifier,
        "storage_backend": job.storage_backend,
        "cron_expression": job.cron_expression,
        "retention_count": job.retention_count,
        "is_enabled": job.is_enabled,
        "backup_count": backup_count,
        "last_run_at": _iso(latest.created_at) if latest else None,
        "last_status": latest.status if latest else None,
        "last_error": (latest.error_message or "") if latest else "",
        "last_size_bytes": latest.size_bytes if latest else 0,
        "created_at": _iso(job.created_at),
    }


async def _setting_value(db: AsyncSession, key: str, default: str = "") -> str:
    row = (
        await db.execute(select(PanelSetting).where(PanelSetting.key == key))
    ).scalar_one_or_none()
    return row.value if row and row.value not in (None, "") else default


def _as_naive_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.min
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


# ---------------------------------------------------------------------------
# Overview & targets
# ---------------------------------------------------------------------------
@router.get("/overview")
async def backups_overview(
    _: User = Depends(require_permission("backups:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    manifests = (
        await db.execute(select(BackupManifest).order_by(BackupManifest.id.desc()))
    ).scalars().all()
    jobs = (await db.execute(select(BackupJob))).scalars().all()
    job_names = {job.id: job.name for job in jobs}

    completed = [m for m in manifests if m.status == "completed"]
    failed = [m for m in manifests if m.status != "completed"]
    total_size = sum(m.size_bytes for m in completed)
    latest = manifests[0] if manifests else None
    last_success = completed[0] if completed else None

    try:
        retention_days = int(
            await _setting_value(db, "backup_retention_days", "14")
        )
    except ValueError:
        retention_days = 14
    provider = await _setting_value(db, "backup_storage_provider", "local")
    bucket = await _setting_value(db, "s3_bucket", "")

    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
        days=max(0, retention_days)
    )
    expired = [
        m for m in completed if _as_naive_utc(m.created_at) < cutoff
    ]

    backup_dir = Path(settings.BACKUP_DIR)
    try:
        usage = shutil.disk_usage(backup_dir if backup_dir.exists() else backup_dir.parent)
        disk_total, disk_used, disk_free = usage.total, usage.used, usage.free
    except OSError:
        disk_total, disk_used, disk_free = 0, 0, 0

    website_count = (await db.execute(select(func.count(Website.id)))).scalar_one()
    database_count = (
        await db.execute(select(func.count(ManagedDatabase.id)))
    ).scalar_one()
    mail_count = (await db.execute(select(func.count(MailDomain.id)))).scalar_one()

    return {
        "counts": {
            "manifests": len(manifests),
            "completed": len(completed),
            "failed": len(failed),
            "jobs": len(jobs),
            "jobs_enabled": sum(1 for job in jobs if job.is_enabled),
        },
        "resources": {
            "websites": website_count,
            "databases": database_count,
            "mail_domains": mail_count,
        },
        "total_size_bytes": total_size,
        "last_backup": serialize_manifest(latest, job_names) if latest else None,
        "last_success_at": _iso(last_success.created_at) if last_success else None,
        "storage": {
            "provider": provider,
            "path": str(backup_dir),
            "bucket": bucket,
            "total_bytes": disk_total,
            "used_bytes": disk_used,
            "free_bytes": disk_free,
            "backup_bytes": total_size,
        },
        "retention": {
            "days": retention_days,
            "expired_count": len(expired),
            "expired_size_bytes": sum(m.size_bytes for m in expired),
        },
        "server_time": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/targets")
async def backup_targets(
    _: User = Depends(require_permission("backups:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, list[dict[str, Any]]]:
    root = Path(settings.WEB_ROOT_BASE)
    website_rows = (
        await db.execute(select(Website).order_by(Website.domain))
    ).scalars().all()
    websites: list[dict[str, Any]] = []
    if root.is_dir():
        for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if entry.name.startswith(".") or entry.name.startswith("_"):
                continue
            try:
                if entry.is_symlink() or not entry.is_dir():
                    continue
            except OSError:
                continue
            domain = ""
            for row in website_rows:
                doc_root = (row.document_root or "").rstrip("/")
                candidate = str(root / entry.name).rstrip("/")
                if (
                    row.domain == entry.name
                    or row.primary_domain == entry.name
                    or doc_root == candidate
                    or doc_root.startswith(candidate + "/")
                ):
                    domain = row.primary_domain or row.domain
                    break
            label = entry.name if not domain or domain == entry.name else f"{entry.name} — {domain}"
            websites.append(
                {"identifier": entry.name, "label": label, "domain": domain}
            )

    databases = [
        {
            "identifier": row.db_name,
            "label": f"{row.db_name} ({row.engine})",
            "engine": row.engine,
        }
        for row in (
            await db.execute(select(ManagedDatabase).order_by(ManagedDatabase.db_name))
        ).scalars().all()
    ]

    mail_rows = (
        await db.execute(select(MailDomain).order_by(MailDomain.domain))
    ).scalars().all()
    mail: list[dict[str, Any]] = [
        {"identifier": row.domain, "label": row.domain} for row in mail_rows
    ]
    seen_mail = {entry["identifier"] for entry in mail}
    mail_root = Path(settings.MAIL_DIR_BASE)
    try:
        for entry in sorted(mail_root.iterdir(), key=lambda p: p.name.lower()):
            if entry.name.startswith(".") or entry.name in seen_mail:
                continue
            if entry.is_dir() and not entry.is_symlink():
                mail.append({"identifier": entry.name, "label": entry.name})
    except OSError:
        pass

    return {"websites": websites, "databases": databases, "mail": mail}


# ---------------------------------------------------------------------------
# Scheduled backup jobs
# ---------------------------------------------------------------------------
@router.get("/jobs")
async def list_backup_jobs(
    _: User = Depends(require_permission("backups:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    jobs = (
        await db.execute(select(BackupJob).order_by(BackupJob.id.desc()))
    ).scalars().all()
    manifests = (
        await db.execute(select(BackupManifest).order_by(BackupManifest.id.desc()))
    ).scalars().all()
    latest: dict[int, BackupManifest] = {}
    counts: dict[int, int] = {}
    for manifest in manifests:
        if manifest.job_id is None:
            continue
        counts[manifest.job_id] = counts.get(manifest.job_id, 0) + 1
        latest.setdefault(manifest.job_id, manifest)
    return [
        serialize_job(
            job,
            latest=latest.get(job.id),
            backup_count=counts.get(job.id, 0),
        )
        for job in jobs
    ]


@router.post("/jobs", status_code=status.HTTP_201_CREATED)
async def create_backup_job(
    body: BackupJobCreate,
    request: Request,
    actor: User = Depends(require_permission("backups:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    identifier = _validate_identifier_or_422(body.target_identifier)
    cron = _normalise_cron(body.cron_expression)
    job = BackupJob(
        name=body.name.strip(),
        target_type=body.target_type,
        target_identifier=identifier,
        cron_expression=cron,
        retention_count=body.retention_count,
        is_enabled=body.is_enabled,
    )
    db.add(job)
    await db.flush()
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="backups:write",
        action="create_backup_job",
        target_resource=f"backup_job:{job.name}",
        after_state={
            "name": job.name,
            "target_type": job.target_type,
            "target_identifier": job.target_identifier,
            "cron_expression": job.cron_expression,
            "retention_count": job.retention_count,
            "is_enabled": job.is_enabled,
        },
    )
    await db.commit()
    schedule_backup_job(job)
    return serialize_job(job)


@router.put("/jobs/{job_id}")
async def update_backup_job(
    job_id: int,
    body: BackupJobUpdate,
    request: Request,
    actor: User = Depends(require_permission("backups:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    job = (
        await db.execute(select(BackupJob).where(BackupJob.id == job_id))
    ).scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Backup job not found")

    before = {
        "name": job.name,
        "target_type": job.target_type,
        "target_identifier": job.target_identifier,
        "cron_expression": job.cron_expression,
        "retention_count": job.retention_count,
        "is_enabled": job.is_enabled,
    }
    changes = body.model_dump(exclude_unset=True)
    if "target_identifier" in changes and changes["target_identifier"] is not None:
        changes["target_identifier"] = _validate_identifier_or_422(
            changes["target_identifier"]
        )
    if "name" in changes and changes["name"] is not None:
        changes["name"] = changes["name"].strip()
    if "cron_expression" in changes:
        changes["cron_expression"] = _normalise_cron(changes["cron_expression"])

    for field, value in changes.items():
        if value is not None or field == "cron_expression":
            setattr(job, field, value)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="backups:write",
        action="update_backup_job",
        target_resource=f"backup_job:{job.id}",
        before_state=before,
        after_state={
            "name": job.name,
            "target_type": job.target_type,
            "target_identifier": job.target_identifier,
            "cron_expression": job.cron_expression,
            "retention_count": job.retention_count,
            "is_enabled": job.is_enabled,
        },
    )
    await db.commit()
    if job.is_enabled and job.cron_expression:
        schedule_backup_job(job)
    else:
        unschedule_backup_job(job.id)

    manifests = (
        await db.execute(
            select(BackupManifest)
            .where(BackupManifest.job_id == job.id)
            .order_by(BackupManifest.id.desc())
        )
    ).scalars().all()
    return serialize_job(
        job,
        latest=manifests[0] if manifests else None,
        backup_count=len(manifests),
    )


@router.delete("/jobs/{job_id}")
async def delete_backup_job(
    job_id: int,
    request: Request,
    actor: User = Depends(require_permission("backups:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    job = (
        await db.execute(select(BackupJob).where(BackupJob.id == job_id))
    ).scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Backup job not found")
    # Keep the manifests and the archives of the job; only the schedule is
    # removed.  Detaching them avoids the cascade deleting the backup history.
    manifests = (
        await db.execute(select(BackupManifest).where(BackupManifest.job_id == job.id))
    ).scalars().all()
    for manifest in manifests:
        manifest.job_id = None
    await db.flush()
    unschedule_backup_job(job.id)
    name = job.name
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="backups:write",
        action="delete_backup_job",
        target_resource=f"backup_job:{job.id}",
        before_state={"name": name, "target_type": job.target_type},
    )
    await db.delete(job)
    await db.commit()
    return {"deleted": True, "id": job_id, "name": name}


@router.post("/jobs/{job_id}/run")
async def run_backup_job_now(
    job_id: int,
    request: Request,
    actor: User = Depends(require_permission("backups:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    job = (
        await db.execute(select(BackupJob).where(BackupJob.id == job_id))
    ).scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Backup job not found")
    manifest = await execute_backup_job(db, job)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="backups:write",
        action="run_backup_job",
        target_resource=f"backup_job:{job.id}",
        after_state={
            "manifest_id": manifest.id,
            "status": manifest.status,
            "target_type": job.target_type,
            "target_identifier": job.target_identifier,
            "error_message": manifest.error_message,
        },
        status="success" if manifest.status == "completed" else "failed",
    )
    await db.commit()
    return serialize_manifest(manifest, {job.id: job.name})


# ---------------------------------------------------------------------------
# Manifests, restore, verification, download and deletion
# ---------------------------------------------------------------------------
@router.get("/manifests")
async def list_manifests(
    target_type: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    search: str | None = Query(default=None),
    _: User = Depends(require_permission("backups:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    stmt = select(BackupManifest).order_by(BackupManifest.id.desc())
    if target_type:
        stmt = stmt.where(BackupManifest.target_type == target_type)
    if status_filter == "completed":
        stmt = stmt.where(BackupManifest.status == "completed")
    elif status_filter == "failed":
        stmt = stmt.where(BackupManifest.status != "completed")
    manifests = (await db.execute(stmt)).scalars().all()
    jobs = (await db.execute(select(BackupJob))).scalars().all()
    job_names = {job.id: job.name for job in jobs}
    entries = [serialize_manifest(m, job_names) for m in manifests]
    if search:
        q = search.strip().lower()
        entries = [
            entry
            for entry in entries
            if q in entry["target_identifier"].lower()
            or q in (entry["job_name"] or "").lower()
            or q in entry["target_type"].lower()
            or q in entry["status"].lower()
        ]
    return entries


@router.post("/run", status_code=status.HTTP_201_CREATED)
async def run_manual_backup(
    body: ManualBackupRequest,
    request: Request,
    actor: User = Depends(require_permission("backups:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    identifier = _validate_identifier_or_422(body.target_identifier)
    job = None
    if body.job_id is not None:
        job = (
            await db.execute(select(BackupJob).where(BackupJob.id == body.job_id))
        ).scalar_one_or_none()
        if not job:
            raise HTTPException(status_code=404, detail="Backup job not found")

    engine = "mariadb"
    if body.target_type == "database":
        record = (
            await db.execute(
                select(ManagedDatabase).where(ManagedDatabase.db_name == identifier)
            )
        ).scalar_one_or_none()
        if record:
            engine = record.engine

    staging_path: Path | None = None
    try:
        staging_path = await create_backup_archive(
            body.target_type, identifier, engine=engine
        )
        stored_uri, size_bytes, checksum = await store_backup_archive(staging_path)
    except (RuntimeError, ValueError, OSError) as exc:
        if staging_path is not None and staging_path.exists():
            staging_path.unlink(missing_ok=True)
        failed = BackupManifest(
            job_id=body.job_id,
            target_type=body.target_type,
            target_identifier=identifier,
            storage_backend="local",
            artifact_path="",
            size_bytes=0,
            checksum_sha256="",
            status="failed",
            error_message=str(exc)[:2000],
        )
        db.add(failed)
        await db.flush()
        await record_audit_event(
            db,
            actor=actor,
            request=request,
            permission="backups:write",
            action="run_backup",
            target_resource=f"backup:{body.target_type}:{identifier}",
            after_state={
                "status": "failed",
                "manifest_id": failed.id,
                "error_message": failed.error_message,
            },
            status="failed",
        )
        await db.commit()
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    manifest = BackupManifest(
        job_id=body.job_id,
        target_type=body.target_type,
        target_identifier=identifier,
        storage_backend="local",
        artifact_path=stored_uri,
        size_bytes=size_bytes,
        checksum_sha256=checksum,
        status="completed",
    )
    db.add(manifest)
    await db.flush()
    if job is not None:
        await prune_job_manifests(db, job.id, job.retention_count)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="backups:write",
        action="run_backup",
        target_resource=f"backup:{body.target_type}:{identifier}",
        after_state={
            "manifest_id": manifest.id,
            "status": "completed",
            "size_bytes": size_bytes,
            "checksum_sha256": checksum,
        },
    )
    await db.commit()
    return serialize_manifest(manifest, {job.id: job.name} if job else None)


@router.post("/manifests/{manifest_id}/verify")
async def verify_backup(
    manifest_id: int,
    request: Request,
    actor: User = Depends(require_permission("backups:restore")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    manifest = (
        await db.execute(select(BackupManifest).where(BackupManifest.id == manifest_id))
    ).scalar_one_or_none()
    if not manifest:
        raise HTTPException(status_code=404, detail="Backup manifest not found")
    result = verify_backup_artifact(
        manifest.artifact_path,
        expected_checksum=manifest.checksum_sha256,
        expected_size=manifest.size_bytes,
    )
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="backups:restore",
        action="verify_backup",
        target_resource=f"backup_manifest:{manifest.id}",
        after_state={"valid": result["valid"], "detail": result["detail"]},
        status="success" if result["valid"] else "failed",
    )
    await db.commit()
    return {"manifest_id": manifest.id, **result}


@router.get("/manifests/{manifest_id}/download")
async def download_backup(
    manifest_id: int,
    _: User = Depends(require_permission("backups:read")),
    db: AsyncSession = Depends(get_db),
):
    manifest = (
        await db.execute(select(BackupManifest).where(BackupManifest.id == manifest_id))
    ).scalar_one_or_none()
    if not manifest:
        raise HTTPException(status_code=404, detail="Backup manifest not found")
    path = _artifact_path(manifest)
    filename = re.sub(r"[^A-Za-z0-9._-]+", "_", path.name) or f"backup-{manifest.id}.tar.gz"
    return FileResponse(
        path,
        media_type="application/gzip",
        filename=filename,
    )


@router.delete("/manifests/{manifest_id}")
async def delete_backup(
    manifest_id: int,
    request: Request,
    actor: User = Depends(require_permission("backups:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    manifest = (
        await db.execute(select(BackupManifest).where(BackupManifest.id == manifest_id))
    ).scalar_one_or_none()
    if not manifest:
        raise HTTPException(status_code=404, detail="Backup manifest not found")
    artifact_deleted = await delete_backup_artifact(manifest.artifact_path)
    before = {
        "target_type": manifest.target_type,
        "target_identifier": manifest.target_identifier,
        "size_bytes": manifest.size_bytes,
        "status": manifest.status,
    }
    await db.delete(manifest)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="backups:write",
        action="delete_backup",
        target_resource=f"backup_manifest:{manifest_id}",
        before_state=before,
        after_state={"deleted": True, "artifact_deleted": artifact_deleted},
    )
    await db.commit()
    return {"deleted": True, "id": manifest_id, "artifact_deleted": artifact_deleted}


@router.post("/manifests/{manifest_id}/restore")
async def restore_backup(
    manifest_id: int,
    request: Request,
    actor: User = Depends(require_permission("backups:restore")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    manifest = (
        await db.execute(select(BackupManifest).where(BackupManifest.id == manifest_id))
    ).scalar_one_or_none()
    if not manifest:
        raise HTTPException(status_code=404, detail="Backup manifest not found")
    if manifest.status != "completed":
        raise HTTPException(
            status_code=400, detail="A failed backup cannot be restored"
        )
    if not manifest.artifact_path:
        raise HTTPException(status_code=404, detail="The backup has no archive on disk")

    verification = verify_backup_artifact(
        manifest.artifact_path,
        expected_checksum=manifest.checksum_sha256,
        expected_size=manifest.size_bytes,
    )
    if not verification["valid"]:
        code = (
            409
            if not verification["checksum_ok"] or not verification["size_ok"]
            else 400
        )
        raise HTTPException(status_code=code, detail=verification["detail"])

    engine = "mariadb"
    if manifest.target_type == "database":
        record = (
            await db.execute(
                select(ManagedDatabase).where(
                    ManagedDatabase.db_name == manifest.target_identifier
                )
            )
        ).scalar_one_or_none()
        if record:
            engine = record.engine

    try:
        summary = await restore_backup_archive(
            target_type=manifest.target_type,
            target_identifier=manifest.target_identifier,
            artifact_path=manifest.artifact_path,
            engine=engine,
        )
    except UnsafeBackupArchive as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (RuntimeError, ValueError, OSError) as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="backups:restore",
        action="restore_backup",
        target_resource=f"backup_manifest:{manifest.id}",
        after_state={
            "target_type": manifest.target_type,
            "target_identifier": manifest.target_identifier,
            "detail": summary,
        },
    )
    await db.commit()
    return {"restored": True, "manifest_id": manifest.id, "detail": summary}


@router.post("/prune")
async def prune_backups(
    request: Request,
    actor: User = Depends(require_permission("backups:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    try:
        retention_days = int(await _setting_value(db, "backup_retention_days", "14"))
    except ValueError:
        retention_days = 14
    result = await prune_expired_backups(db, retention_days)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="backups:write",
        action="prune_backups",
        target_resource="backups",
        after_state=result,
    )
    await db.commit()
    return {"ok": True, **result}

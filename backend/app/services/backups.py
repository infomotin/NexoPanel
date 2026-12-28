"""Backup orchestration shared by the backups API, the cron jobs and the scheduler.

Every backup is a gzip-compressed tar archive stored through the pluggable
``BackupStorageBackend``.  Restores validate each archive member before
extraction so a tampered backup cannot write outside its target root (tar
path-traversal / link-escape).  Archives are written below
``Settings.BACKUP_DIR`` and the manifest table records their checksum so a
backup can be verified before it is restored.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import shutil
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import BackupJob, BackupManifest, ManagedDatabase
from app.db.session import AsyncSessionLocal
from app.drivers.storage import LocalDiskStorageBackend
from app.services.databases import dump_database, import_sql
from app.services.executor import get_node_executor

logger = logging.getLogger(__name__)

SUPPORTED_TARGET_TYPES = {"website", "database", "mail"}


class UnsafeBackupArchive(ValueError):
    """Raised when an archive member would escape the restore destination."""


def validate_backup_identifier(identifier: str) -> str:
    """Validate a backup target name before it is used in a path or filename.

    A website or mail target is a single directory of the managed root and a
    database target is a database name, so a path separator, a parent
    reference or a NUL byte is never legitimate here.  Refusing them early
    keeps a crafted target identifier from escaping the backup or restore
    root.
    """
    value = (identifier or "").strip()
    if (
        not value
        or value in {".", ".."}
        or "/" in value
        or "\\" in value
        or "\x00" in value
        or ".." in value
    ):
        raise ValueError(
            "The target identifier must be a single name without path separators"
        )
    return value


def _target_directory(base: Path, identifier: str) -> Path:
    """Return ``base / identifier`` after proving it is a direct child of *base*."""
    validate_backup_identifier(identifier)
    root = base.resolve()
    candidate = (root / identifier).resolve()
    if candidate.parent != root:
        raise UnsafeBackupArchive(
            f"Refusing backup target outside {root}: {identifier}"
        )
    return candidate


def _validate_archive_members(tf: tarfile.TarFile, destination: Path) -> int:
    """Validate every member of an open archive and return its file count."""
    destination = destination.resolve()
    files = 0
    for member in tf.getmembers():
        if member.name.startswith("/") or member.name.startswith("\\"):
            raise UnsafeBackupArchive(
                f"Refusing absolute archive member: {member.name}"
            )
        member_path = (destination / member.name).resolve()
        if member_path != destination and destination not in member_path.parents:
            raise UnsafeBackupArchive(
                f"Refusing archive member outside destination: {member.name}"
            )
        if member.issym() or member.islnk():
            raise UnsafeBackupArchive(f"Refusing archive link member: {member.name}")
        if not (member.isfile() or member.isdir()):
            raise UnsafeBackupArchive(
                f"Refusing special archive member: {member.name}"
            )
        if member.isfile():
            files += 1
    return files


def _safe_extract(archive: Path, destination: Path) -> None:
    destination = destination.resolve()
    with tarfile.open(archive, "r:gz") as tf:
        _validate_archive_members(tf, destination)
        try:
            # Python 3.12+ can enforce its own data filter as a second layer.
            tf.extractall(destination, filter="data")
        except TypeError:  # pragma: no cover - older Python without the filter kwarg
            tf.extractall(destination)


async def _safe_extract_privileged(archive: Path, destination: Path) -> None:
    """Extract an already validated archive, falling back to the daemon.

    The panel account owns the website roots it creates, but legacy roots and
    the virtual mail store can belong to other accounts (``www-data``,
    ``root`` or ``vmail``).  When a direct extraction is refused for lack of
    permission the archive is validated by ``_safe_extract`` first and only
    then handed to the privileged daemon's ``tar`` command, which runs with
    the rights needed to restore the files.
    """
    try:
        _safe_extract(archive, destination)
        return
    except PermissionError:
        pass
    except OSError:
        # A partial extraction can fail halfway through; validate the archive
        # once more and retry through the daemon below.
        pass

    with tarfile.open(archive, "r:gz") as tf:
        _validate_archive_members(tf, destination)
    executor = get_node_executor()
    result = await executor.run_command(
        [
            "/usr/bin/tar",
            "-xzf",
            str(archive),
            "-C",
            str(destination),
            "--no-same-owner",
            "--no-same-permissions",
        ]
    )
    if not result.ok:
        raise RuntimeError(result.stderr or f"Unable to extract archive to {destination}")


def build_backup_filename(target_type: str, target_identifier: str) -> str:
    # Microseconds keep two backups of the same target in the same second
    # from overwriting each other's archive.
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    safe_target = target_identifier.replace("/", "_")
    return f"{target_type}_{safe_target}_{ts}.tar.gz"


async def _archive_directory(base: Path, identifier: str, staging_path: Path) -> None:
    """Archive a managed directory into *staging_path*.

    A missing target keeps the historic behaviour of producing an empty
    archive rather than failing the request.  When the directory exists but
    the panel account cannot read every entry (for example the ``vmail`` mail
    store or a root-owned web root), the archive is created by the privileged
    daemon instead.
    """
    src_dir = _target_directory(base, identifier)
    if not src_dir.exists():
        with tarfile.open(staging_path, "w:gz"):
            pass
        return

    try:
        with tarfile.open(staging_path, "w:gz") as tf:
            tf.add(src_dir, arcname=identifier)
        return
    except (PermissionError, OSError):
        staging_path.unlink(missing_ok=True)

    executor = get_node_executor()
    result = await executor.run_command(
        [
            "/usr/bin/tar",
            "-czf",
            str(staging_path),
            "-C",
            str(base),
            identifier,
        ]
    )
    if not result.ok or not staging_path.exists():
        staging_path.unlink(missing_ok=True)
        raise RuntimeError(
            result.stderr
            or f"Unable to archive {identifier} (permission denied and the privileged daemon refused)"
        )


async def create_backup_archive(
    target_type: str, target_identifier: str, *, engine: str = "mariadb"
) -> Path:
    """Create a local backup archive and return its staging path."""
    target_identifier = validate_backup_identifier(target_identifier)
    if target_type not in SUPPORTED_TARGET_TYPES:
        raise ValueError(f"Unsupported backup target type: {target_type}")

    filename = build_backup_filename(target_type, target_identifier)
    staging_path = settings.BACKUP_DIR / filename
    staging_path.parent.mkdir(parents=True, exist_ok=True)

    if target_type == "website":
        await _archive_directory(settings.WEB_ROOT_BASE, target_identifier, staging_path)
        return staging_path

    if target_type == "mail":
        await _archive_directory(settings.MAIL_DIR_BASE, target_identifier, staging_path)
        return staging_path

    executor = get_node_executor()
    dump = await dump_database(executor, engine=engine, db_name=target_identifier)
    if not dump.ok:
        raise RuntimeError(dump.stderr or f"Database dump failed for {target_identifier}")
    dump_file = settings.BACKUP_DIR / f"{target_identifier}_{filename.removesuffix('.tar.gz')}.sql"
    dump_file.write_text(dump.stdout, encoding="utf-8")
    try:
        with tarfile.open(staging_path, "w:gz") as tf:
            tf.add(dump_file, arcname=dump_file.name)
    finally:
        dump_file.unlink(missing_ok=True)
    return staging_path


async def store_backup_archive(staging_path: Path) -> tuple[str, int, str]:
    backend = LocalDiskStorageBackend(settings.BACKUP_DIR)
    return await backend.store(staging_path, staging_path.name)


def _read_sql_member(archive: Path) -> str:
    with tarfile.open(archive, "r:gz") as tf:
        member = next(
            (m for m in tf.getmembers() if m.isfile() and m.name.endswith(".sql")), None
        )
        if member is None:
            raise ValueError("Backup archive does not contain a .sql dump")
        extracted = tf.extractfile(member)
        if extracted is None:
            raise ValueError("Unable to read the .sql dump from the backup archive")
        return extracted.read().decode("utf-8", errors="replace")


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_backup_artifact(
    artifact_path: str,
    *,
    expected_checksum: str = "",
    expected_size: int | None = None,
) -> dict[str, Any]:
    """Verify the file, checksum, size and member safety of a backup archive."""
    path = Path(artifact_path) if artifact_path else Path("")
    if not artifact_path or not path.is_file():
        return {
            "valid": False,
            "checksum_ok": False,
            "size_ok": False,
            "size_bytes": 0,
            "sha256": "",
            "files": 0,
            "directories": 0,
            "top_level": [],
            "detail": "The backup archive is missing from the backup directory",
        }

    size_bytes = path.stat().st_size
    sha256 = _file_sha256(path)
    checksum_ok = not expected_checksum or sha256 == expected_checksum
    size_ok = expected_size is None or expected_size == 0 or size_bytes == expected_size
    files = 0
    directories = 0
    top_level: list[str] = []
    detail = "The archive is intact"
    archive_ok = True
    try:
        with tarfile.open(path, "r:gz") as tf:
            members = tf.getmembers()
            files = _validate_archive_members(tf, Path("/tmp/nexopanel-backup-verify"))
            directories = sum(1 for m in members if m.isdir())
            for member in members:
                first = member.name.strip("/").split("/")[0]
                if first and first not in top_level:
                    top_level.append(first)
    except UnsafeBackupArchive as exc:
        archive_ok = False
        detail = str(exc)
    except (tarfile.TarError, OSError, EOFError) as exc:
        archive_ok = False
        detail = f"The archive cannot be read: {exc}"

    if not checksum_ok:
        detail = "The SHA-256 checksum does not match the manifest"
    elif not size_ok:
        detail = "The file size does not match the manifest"
    elif not archive_ok:
        pass
    valid = bool(checksum_ok and size_ok and archive_ok)
    return {
        "valid": valid,
        "checksum_ok": checksum_ok,
        "size_ok": size_ok,
        "size_bytes": size_bytes,
        "sha256": sha256,
        "files": files,
        "directories": directories,
        "top_level": top_level[:20],
        "detail": detail if not valid else f"{files} file(s) in an intact archive",
    }


async def delete_backup_artifact(artifact_path: str) -> bool:
    """Delete an archive, but only when it lives inside the backup directory."""
    if not artifact_path:
        return False
    backup_dir = settings.BACKUP_DIR.resolve()
    try:
        resolved = Path(artifact_path).resolve()
    except OSError:
        return False
    if resolved != backup_dir and backup_dir not in resolved.parents:
        logger.warning("Refusing to delete artifact outside backup dir: %s", artifact_path)
        return False
    if not resolved.is_file():
        return False
    backend = LocalDiskStorageBackend(settings.BACKUP_DIR)
    await backend.delete(str(resolved))
    return not resolved.exists()


async def _backup_engine_databases(db: AsyncSession, engine: str) -> int:
    records = (
        await db.execute(select(ManagedDatabase).where(ManagedDatabase.engine == engine))
    ).scalars().all()
    created = 0
    for record in records:
        staging_path: Path | None = None
        try:
            staging_path = await create_backup_archive(
                "database", record.db_name, engine=engine
            )
            stored_uri, size_bytes, checksum = await store_backup_archive(staging_path)
        except Exception as exc:  # one failing database must not abort the batch
            logger.exception("Automatic backup failed for database %s", record.db_name)
            if staging_path is not None:
                staging_path.unlink(missing_ok=True)
            db.add(
                BackupManifest(
                    target_type="database",
                    target_identifier=record.db_name,
                    storage_backend="local",
                    artifact_path="",
                    size_bytes=0,
                    checksum_sha256="",
                    status="failed",
                    error_message=str(exc)[:2000],
                )
            )
            continue
        db.add(
            BackupManifest(
                target_type="database",
                target_identifier=record.db_name,
                storage_backend="local",
                artifact_path=stored_uri,
                size_bytes=size_bytes,
                checksum_sha256=checksum,
                status="completed",
            )
        )
        created += 1
    return created


async def backup_all_databases(engine: str, *, db: AsyncSession | None = None) -> int:
    """Back up every managed database for *engine* and record a manifest each.

    When *db* is given the caller owns the transaction; otherwise a session is
    opened from the application factory (used by the scheduler).
    """
    if db is not None:
        return await _backup_engine_databases(db, engine)
    async with AsyncSessionLocal() as session:
        created = await _backup_engine_databases(session, engine)
        await session.commit()
        return created


async def prune_job_manifests(db: AsyncSession, job_id: int, keep: int) -> int:
    """Keep the *keep* newest manifests of a job and delete the older ones."""
    keep = max(1, int(keep))
    manifests = (
        await db.execute(
            select(BackupManifest)
            .where(BackupManifest.job_id == job_id)
            .order_by(BackupManifest.id.desc())
        )
    ).scalars().all()
    removed = 0
    for manifest in manifests[keep:]:
        await delete_backup_artifact(manifest.artifact_path)
        await db.delete(manifest)
        removed += 1
    if removed:
        await db.flush()
    return removed


def _naive_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.min
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


async def prune_expired_backups(db: AsyncSession, retention_days: int) -> dict[str, int]:
    """Delete manifests (and their archives) older than *retention_days*."""
    days = max(0, int(retention_days))
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
    manifests = (
        await db.execute(select(BackupManifest).order_by(BackupManifest.id))
    ).scalars().all()
    removed_manifests = 0
    removed_files = 0
    freed_bytes = 0
    for manifest in manifests:
        if _naive_utc(manifest.created_at) >= cutoff:
            continue
        artifact = Path(manifest.artifact_path) if manifest.artifact_path else None
        size = 0
        if artifact is not None:
            try:
                if artifact.is_file():
                    size = artifact.stat().st_size
            except OSError:
                size = 0
        deleted = await delete_backup_artifact(manifest.artifact_path)
        if deleted:
            removed_files += 1
            freed_bytes += size
        await db.delete(manifest)
        removed_manifests += 1
    if removed_manifests:
        await db.flush()
    return {
        "removed_manifests": removed_manifests,
        "removed_files": removed_files,
        "freed_bytes": freed_bytes,
        "retention_days": days,
    }


async def execute_backup_job(db: AsyncSession, job: BackupJob) -> BackupManifest:
    """Run one scheduled backup job and record its manifest.

    The caller owns the transaction and commits the session.  A failure is
    recorded as a failed manifest with the reason in ``error_message`` so the
    page can show what went wrong without losing the schedule history.
    """
    engine = "mariadb"
    if job.target_type == "database":
        record = (
            await db.execute(
                select(ManagedDatabase).where(ManagedDatabase.db_name == job.target_identifier)
            )
        ).scalar_one_or_none()
        if record:
            engine = record.engine

    manifest = BackupManifest(
        job_id=job.id,
        target_type=job.target_type,
        target_identifier=job.target_identifier,
        storage_backend="local",
        artifact_path="",
        size_bytes=0,
        checksum_sha256="",
        status="failed",
    )
    staging_path: Path | None = None
    try:
        staging_path = await create_backup_archive(
            job.target_type, job.target_identifier, engine=engine
        )
        stored_uri, size_bytes, checksum = await store_backup_archive(staging_path)
        manifest.artifact_path = stored_uri
        manifest.size_bytes = size_bytes
        manifest.checksum_sha256 = checksum
        manifest.status = "completed"
    except Exception as exc:  # noqa: BLE001 - any failure is recorded on the manifest
        if staging_path is not None and staging_path.exists() and not manifest.artifact_path:
            staging_path.unlink(missing_ok=True)
        manifest.status = "failed"
        manifest.error_message = str(exc)[:2000]
        logger.exception("Backup job %s failed for %s %s", job.id, job.target_type, job.target_identifier)

    db.add(manifest)
    await db.flush()
    await prune_job_manifests(db, job.id, job.retention_count)
    await _notify_backup_digest(db, job, manifest)
    return manifest


async def _notify_backup_digest(
    db: AsyncSession, job: BackupJob, manifest: BackupManifest
) -> None:
    """Email a backup digest when outgoing notifications are enabled.

    Best-effort: a mail failure is logged and never fails the backup itself.
    """
    try:
        from app.services import emailer

        if manifest.status == "completed":
            subject = f"[NexoPanel] Backup completed: {job.target_type} {job.target_identifier}"
            size_kb = manifest.size_bytes / 1024
            body = (
                f"Backup job '{job.name or job.id}' completed successfully.\n\n"
                f"Target:  {job.target_type} / {job.target_identifier}\n"
                f"Archive: {manifest.artifact_path}\n"
                f"Size:    {size_kb:.1f} KB\n"
                f"SHA-256: {manifest.checksum_sha256}\n"
            )
        else:
            subject = f"[NexoPanel] Backup FAILED: {job.target_type} {job.target_identifier}"
            body = (
                f"Backup job '{job.name or job.id}' failed.\n\n"
                f"Target: {job.target_type} / {job.target_identifier}\n"
                f"Error:  {manifest.error_message or 'unknown error'}\n"
            )
        ok, detail = await emailer.send_notification_email(db, subject=subject, body=body)
        if ok:
            logger.info("Backup digest sent for job %s", job.id)
        else:
            logger.info("Backup digest not sent for job %s: %s", job.id, detail)
    except Exception:  # noqa: BLE001 - notification must not break the backup
        logger.exception("Unable to send backup digest for job %s", job.id)


async def restore_backup_archive(
    *, target_type: str, target_identifier: str, artifact_path: str, engine: str = "mariadb"
) -> str:
    """Restore a stored backup and return a short human-readable summary."""
    target_identifier = validate_backup_identifier(target_identifier)
    backend = LocalDiskStorageBackend(settings.BACKUP_DIR)
    tmp_archive = (
        settings.BACKUP_DIR
        / f"restore_{secrets.token_hex(4)}_{Path(artifact_path).name}"
    )
    await backend.retrieve(artifact_path, tmp_archive)
    try:
        if target_type == "website":
            await _safe_extract_privileged(tmp_archive, settings.WEB_ROOT_BASE)
            return f"Website files for {target_identifier} restored"
        if target_type == "mail":
            await _safe_extract_privileged(tmp_archive, settings.MAIL_DIR_BASE)
            return f"Mail directory for {target_identifier} restored"
        if target_type == "database":
            sql_text = _read_sql_member(tmp_archive)
            executor = get_node_executor()
            res = await import_sql(
                executor, engine=engine, db_name=target_identifier, sql_content=sql_text
            )
            if not res.ok:
                raise RuntimeError(res.stderr or f"Database restore failed for {target_identifier}")
            return f"Database {target_identifier} restored from dump"
        raise ValueError(f"Unsupported backup target type: {target_type}")
    finally:
        tmp_archive.unlink(missing_ok=True)

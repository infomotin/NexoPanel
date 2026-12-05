"""Cron Jobs, Scheduled Tasks & Script Library API router.

The module mirrors the layout of a classic control panel: a list of scheduled
tasks, a task editor with an execute-cycle builder and an explicit execute
user, an execution log, and a reusable script library.

Security notes:

* Shell tasks are never evaluated by the unprivileged web worker. The task
  script is stored in a dedicated directory and executed by the privileged
  daemon, which drops to the account the operator selected.
* Scripts that contain a host-destroying command (``shutdown``, ``mkfs``,
  ``passwd`` ...) are refused by the API; the task editor shows the same
  notice next to the script field.
* Every mutating action is written to the panel audit trail.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_event
from app.core.rbac import require_permission
from app.db.models import CronJob, CronLog, CronScript, User
from app.db.session import get_db
from app.services.cron import (
    DANGEROUS_COMMAND_NOTICE,
    EXECUTE_USERS,
    SCHEDULE_TYPES,
    SCRIPT_TYPES,
    ScheduleError,
    build_schedule_expression,
    describe_schedule,
    execute_cron_job,
    execute_library_script,
    scan_dangerous_commands,
)
from app.services.scheduler import schedule_job, unschedule_job

router = APIRouter(prefix="/cron", tags=["Cron & Scheduled Tasks"])

CRON_RE = re.compile(r"^(\S+\s+){4}\S+$")

# "custom" is used by tasks that were created with a hand-written cron
# expression; it is never offered by the task editor.
CUSTOM_SCHEDULE_TYPE = "custom"


class CronJobCreate(BaseModel):
    name: str = Field(min_length=2, max_length=128)
    job_type: str = Field(default="shell", pattern="^(shell|url|backup_site|backup_db|log_rotate)$")
    schedule: str | None = Field(default=None, max_length=64)
    command_or_target: str = Field(default="", max_length=4096)
    is_enabled: bool = True

    # --- Advanced task editor ---------------------------------------------
    schedule_type: str = Field(default="day", pattern="^(minute|hour|day|week|month|custom)$")
    schedule_time: str = Field(default="01:30", max_length=16)
    week_days: str = Field(default="", max_length=64)
    month_days: str = Field(default="", max_length=64)
    execute_user: str = Field(default="root", pattern="^(root|www-data|nexopanel)$")
    script_type: str = Field(default="bash", pattern="^(bash|python)$")
    script_content: str = Field(default="", max_length=200000)
    script_id: int | None = None
    multiple_executions: bool = False
    backup_to: str = Field(default="", max_length=255)
    category: str = Field(default="system", max_length=64)
    remark: str = Field(default="", max_length=255)


class CronJobUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=128)
    job_type: str | None = Field(default=None, pattern="^(shell|url|backup_site|backup_db|log_rotate)$")
    schedule: str | None = Field(default=None, max_length=64)
    command_or_target: str | None = Field(default=None, max_length=4096)
    is_enabled: bool | None = None
    schedule_type: str | None = Field(default=None, pattern="^(minute|hour|day|week|month|custom)$")
    schedule_time: str | None = Field(default=None, max_length=16)
    week_days: str | None = Field(default=None, max_length=64)
    month_days: str | None = Field(default=None, max_length=64)
    execute_user: str | None = Field(default=None, pattern="^(root|www-data|nexopanel)$")
    script_type: str | None = Field(default=None, pattern="^(bash|python)$")
    script_content: str | None = Field(default=None, max_length=200000)
    script_id: int | None = None
    multiple_executions: bool | None = None
    backup_to: str | None = Field(default=None, max_length=255)
    category: str | None = Field(default=None, max_length=64)
    remark: str | None = Field(default=None, max_length=255)


class CronScriptCreate(BaseModel):
    name: str = Field(min_length=2, max_length=128)
    script_type: str = Field(default="bash", pattern="^(bash|python)$")
    return_type: str = Field(default="string", pattern="^(string|float)$")
    remark: str = Field(default="", max_length=255)
    content: str = Field(default="", max_length=200000)


class CronScriptUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=128)
    script_type: str | None = Field(default=None, pattern="^(bash|python)$")
    return_type: str | None = Field(default=None, pattern="^(string|float)$")
    remark: str | None = Field(default=None, max_length=255)
    content: str | None = Field(default=None, max_length=200000)


class CronImportRequest(BaseModel):
    tasks: list[dict[str, Any]] = Field(default_factory=list)
    scripts: list[dict[str, Any]] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _schedule_description(job: CronJob) -> str:
    """Human readable summary of the execute cycle.

    When the stored cron expression does not match the cycle the operator
    picked (which is the case for tasks created by an older client), the raw
    expression is shown instead of a misleading summary.
    """
    if job.schedule_type == CUSTOM_SCHEDULE_TYPE:
        return job.schedule
    try:
        derived = build_schedule_expression(
            job.schedule_type,
            job.schedule_time,
            job.week_days,
            job.month_days,
        )
    except ScheduleError:
        return job.schedule
    if derived != job.schedule:
        return job.schedule
    return describe_schedule(
        job.schedule_type,
        job.schedule_time,
        job.week_days,
        job.month_days,
    )


def _serialize_job(job: CronJob) -> dict[str, Any]:
    return {
        "id": job.id,
        "name": job.name,
        "job_type": job.job_type,
        "schedule": job.schedule,
        "schedule_type": job.schedule_type,
        "schedule_time": job.schedule_time,
        "week_days": job.week_days,
        "month_days": job.month_days,
        "schedule_description": _schedule_description(job),
        "execute_user": job.execute_user or "nexopanel",
        "script_type": job.script_type,
        "script_content": job.script_content,
        "script_id": job.script_id,
        "multiple_executions": job.multiple_executions,
        "run_count": job.run_count or 0,
        "backup_to": job.backup_to,
        "category": job.category,
        "remark": job.remark,
        "command_or_target": job.command_or_target,
        "is_enabled": job.is_enabled,
        "last_run_at": job.last_run_at.isoformat() if job.last_run_at else None,
        "last_status": job.last_status,
        "last_output": job.last_output,
        "created_at": job.created_at.isoformat() if job.created_at else None,
    }


def _serialize_script(script: CronScript) -> dict[str, Any]:
    return {
        "id": script.id,
        "name": script.name,
        "script_type": script.script_type,
        "return_type": script.return_type,
        "remark": script.remark,
        "content": script.content,
        "is_builtin": script.is_builtin,
        "run_count": script.run_count or 0,
        "last_run_at": script.last_run_at.isoformat() if script.last_run_at else None,
        "last_status": script.last_status,
        "created_at": script.created_at.isoformat() if script.created_at else None,
        "updated_at": script.updated_at.isoformat() if script.updated_at else None,
    }


def _serialize_log(entry: CronLog) -> dict[str, Any]:
    return {
        "id": entry.id,
        "job_id": entry.job_id,
        "script_id": entry.script_id,
        "task_name": entry.task_name,
        "trigger": entry.trigger,
        "execute_user": entry.execute_user,
        "started_at": entry.started_at.isoformat() if entry.started_at else None,
        "finished_at": entry.finished_at.isoformat() if entry.finished_at else None,
        "status": entry.status,
        "exit_code": entry.exit_code,
        "output": entry.output,
    }


def _reject_dangerous_script(content: str) -> None:
    findings = scan_dangerous_commands(content)
    if findings:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "The script contains commands that are not allowed in scheduled "
                f"tasks: {', '.join(findings)}. {DANGEROUS_COMMAND_NOTICE}."
            ),
        )


def _resolve_schedule(
    values: dict[str, Any],
    *,
    explicit_schedule: str | None,
    schedule_type_given: bool,
    current: CronJob | None = None,
) -> tuple[str, str, str, str, str]:
    """Work out the cron expression and the schedule fields of a task.

    Returns ``(expression, schedule_type, schedule_time, week_days, month_days)``.
    """
    schedule_type = values.get("schedule_type") or (current.schedule_type if current else "day")
    schedule_time = values.get("schedule_time") or (current.schedule_time if current else "01:30")
    week_days = values.get("week_days") if "week_days" in values else (current.week_days if current else "")
    month_days = values.get("month_days") if "month_days" in values else (current.month_days if current else "")

    # A hand-written cron expression is only honoured when the caller did not
    # pick a schedule type in the task editor.
    if explicit_schedule and not schedule_type_given:
        expression = explicit_schedule.strip()
        if not CRON_RE.match(expression):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Invalid 5-field cron expression (e.g. '0 2 * * *')",
            )
        return expression, CUSTOM_SCHEDULE_TYPE, schedule_time, week_days or "", month_days or ""

    if schedule_type == CUSTOM_SCHEDULE_TYPE:
        expression = (explicit_schedule or (current.schedule if current else "")).strip()
        if not expression or not CRON_RE.match(expression):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="A custom schedule requires a valid 5-field cron expression",
            )
        return expression, CUSTOM_SCHEDULE_TYPE, schedule_time, week_days or "", month_days or ""

    try:
        expression = build_schedule_expression(schedule_type, schedule_time, week_days, month_days)
    except ScheduleError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))
    return expression, schedule_type, schedule_time, week_days or "", month_days or ""


async def _apply_script_reference(
    db: AsyncSession,
    values: dict[str, Any],
) -> None:
    """Fill the script content from the library when the task links a script."""
    script_id = values.get("script_id")
    if script_id is None:
        return
    script = (await db.execute(select(CronScript).where(CronScript.id == script_id))).scalar_one_or_none()
    if script is None:
        raise HTTPException(status_code=404, detail="Script not found")
    values["script_id"] = script.id
    if not values.get("script_content"):
        values["script_content"] = script.content
        values["script_type"] = script.script_type


# ---------------------------------------------------------------------------
# Meta / import / export
# ---------------------------------------------------------------------------
@router.get("/meta")
async def cron_meta(
    _: User = Depends(require_permission("cron:read")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Static information the task editor needs."""
    total = (await db.execute(select(func.count(CronJob.id)))).scalar_one()
    enabled = (
        await db.execute(select(func.count(CronJob.id)).where(CronJob.is_enabled.is_(True)))
    ).scalar_one()
    categories = (
        await db.execute(select(CronJob.category).distinct().where(CronJob.category != ""))
    ).scalars().all()
    return {
        "schedule_types": list(SCHEDULE_TYPES),
        "execute_users": list(EXECUTE_USERS),
        "script_types": list(SCRIPT_TYPES),
        "dangerous_command_notice": DANGEROUS_COMMAND_NOTICE,
        "categories": sorted(categories),
        "counts": {"total": total, "enabled": enabled, "disabled": total - enabled},
    }


@router.get("/export")
async def export_cron(
    _: User = Depends(require_permission("cron:read")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Export every task and library script as a portable JSON document."""
    jobs = (await db.execute(select(CronJob).order_by(CronJob.id))).scalars().all()
    scripts = (await db.execute(select(CronScript).order_by(CronScript.id))).scalars().all()
    return {
        "version": 1,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "tasks": [
            {
                "name": job.name,
                "job_type": job.job_type,
                "schedule": job.schedule,
                "schedule_type": job.schedule_type,
                "schedule_time": job.schedule_time,
                "week_days": job.week_days,
                "month_days": job.month_days,
                "execute_user": job.execute_user,
                "script_type": job.script_type,
                "script_content": job.script_content,
                "command_or_target": job.command_or_target,
                "multiple_executions": job.multiple_executions,
                "backup_to": job.backup_to,
                "category": job.category,
                "remark": job.remark,
                "is_enabled": job.is_enabled,
            }
            for job in jobs
        ],
        "scripts": [
            {
                "name": script.name,
                "script_type": script.script_type,
                "return_type": script.return_type,
                "remark": script.remark,
                "content": script.content,
            }
            for script in scripts
        ],
    }


@router.post("/import", status_code=status.HTTP_201_CREATED)
async def import_cron(
    body: CronImportRequest,
    request: Request,
    actor: User = Depends(require_permission("cron:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Import tasks and scripts from an exported JSON document."""
    imported_tasks = 0
    imported_scripts = 0
    skipped: list[str] = []

    for raw in body.scripts[:500]:
        name = str(raw.get("name", "")).strip()
        content = str(raw.get("content", ""))
        if not name or not content.strip():
            skipped.append(f"script:{name or '(unnamed)'}")
            continue
        _reject_dangerous_script(content)
        script_type = str(raw.get("script_type", "bash"))
        if script_type not in SCRIPT_TYPES:
            script_type = "bash"
        return_type = str(raw.get("return_type", "string"))
        if return_type not in {"string", "float"}:
            return_type = "string"
        db.add(
            CronScript(
                name=name[:128],
                script_type=script_type,
                return_type=return_type,
                remark=str(raw.get("remark", ""))[:255],
                content=content,
            )
        )
        imported_scripts += 1

    await db.flush()

    for raw in body.tasks[:500]:
        name = str(raw.get("name", "")).strip()
        if not name:
            skipped.append("task:(unnamed)")
            continue
        content = str(raw.get("script_content", ""))
        if content.strip():
            _reject_dangerous_script(content)
        schedule_type = str(raw.get("schedule_type", "day"))
        if schedule_type not in {*SCHEDULE_TYPES, CUSTOM_SCHEDULE_TYPE}:
            schedule_type = "day"
        expression = str(raw.get("schedule", "")).strip()
        schedule_time = str(raw.get("schedule_time", "01:30"))[:16]
        week_days = str(raw.get("week_days", ""))[:64]
        month_days = str(raw.get("month_days", ""))[:64]
        if not expression:
            try:
                expression = build_schedule_expression(
                    schedule_type,
                    schedule_time,
                    week_days,
                    month_days,
                )
            except ScheduleError:
                expression = "0 1 * * *"
        if not CRON_RE.match(expression):
            expression = "0 1 * * *"
        # Keep the cycle and the expression consistent: when they disagree the
        # task is stored as a custom expression so the editor never silently
        # replaces the imported schedule.
        if schedule_type != CUSTOM_SCHEDULE_TYPE:
            try:
                derived = build_schedule_expression(
                    schedule_type,
                    schedule_time,
                    week_days,
                    month_days,
                )
            except ScheduleError:
                derived = ""
            if derived != expression:
                schedule_type = CUSTOM_SCHEDULE_TYPE
        execute_user = str(raw.get("execute_user", "nexopanel"))
        if execute_user not in EXECUTE_USERS:
            execute_user = "nexopanel"
        script_type = str(raw.get("script_type", "bash"))
        if script_type not in SCRIPT_TYPES:
            script_type = "bash"
        db.add(
            CronJob(
                name=name[:128],
                job_type=str(raw.get("job_type", "shell"))[:32],
                schedule=expression[:64],
                schedule_type=schedule_type,
                schedule_time=schedule_time,
                week_days=week_days,
                month_days=month_days,
                execute_user=execute_user,
                script_type=script_type,
                script_content=content,
                command_or_target=str(raw.get("command_or_target", ""))[:4096],
                multiple_executions=bool(raw.get("multiple_executions", False)),
                backup_to=str(raw.get("backup_to", ""))[:255],
                category=str(raw.get("category", "system"))[:64],
                remark=str(raw.get("remark", ""))[:255],
                is_enabled=bool(raw.get("is_enabled", True)),
            )
        )
        imported_tasks += 1

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="cron:write",
        action="import_cron_tasks",
        target_resource="cron:import",
        after_state={"tasks": imported_tasks, "scripts": imported_scripts},
    )
    await db.commit()
    return {"imported_tasks": imported_tasks, "imported_scripts": imported_scripts, "skipped": skipped}


# ---------------------------------------------------------------------------
# Script library
# ---------------------------------------------------------------------------
@router.get("/scripts")
async def list_cron_scripts(
    _: User = Depends(require_permission("cron:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    scripts = (await db.execute(select(CronScript).order_by(CronScript.id))).scalars().all()
    return [_serialize_script(script) for script in scripts]


@router.post("/scripts", status_code=status.HTTP_201_CREATED)
async def create_cron_script(
    body: CronScriptCreate,
    request: Request,
    actor: User = Depends(require_permission("cron:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    if not body.content.strip():
        raise HTTPException(status_code=422, detail="The script needs a body")
    if body.script_type == "bash":
        _reject_dangerous_script(body.content)
    script = CronScript(
        name=body.name,
        script_type=body.script_type,
        return_type=body.return_type,
        remark=body.remark,
        content=body.content,
    )
    db.add(script)
    await db.flush()
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="cron:write",
        action="create_cron_script",
        target_resource=f"cron-script:{script.name}",
    )
    await db.commit()
    return _serialize_script(script)


@router.put("/scripts/{script_id}")
async def update_cron_script(
    script_id: int,
    body: CronScriptUpdate,
    request: Request,
    actor: User = Depends(require_permission("cron:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    script = (await db.execute(select(CronScript).where(CronScript.id == script_id))).scalar_one_or_none()
    if not script:
        raise HTTPException(status_code=404, detail="Script not found")
    values = body.model_dump(exclude_unset=True)
    if values.get("content"):
        if (values.get("script_type") or script.script_type) == "bash":
            _reject_dangerous_script(values["content"])
    for key, value in values.items():
        if value is not None and hasattr(script, key):
            setattr(script, key, value)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="cron:write",
        action="update_cron_script",
        target_resource=f"cron-script:{script.name}",
    )
    await db.commit()
    return _serialize_script(script)


@router.delete("/scripts/{script_id}")
async def delete_cron_script(
    script_id: int,
    request: Request,
    actor: User = Depends(require_permission("cron:delete")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    script = (await db.execute(select(CronScript).where(CronScript.id == script_id))).scalar_one_or_none()
    if not script:
        raise HTTPException(status_code=404, detail="Script not found")
    await db.delete(script)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="cron:delete",
        action="delete_cron_script",
        target_resource=f"cron-script:{script.name}",
    )
    await db.commit()
    return {"deleted": True, "id": script_id}


@router.post("/scripts/{script_id}/run")
async def run_cron_script(
    script_id: int,
    request: Request,
    actor: User = Depends(require_permission("cron:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    script = (await db.execute(select(CronScript).where(CronScript.id == script_id))).scalar_one_or_none()
    if not script:
        raise HTTPException(status_code=404, detail="Script not found")

    output = ""
    status_str = "success"
    try:
        status_str, output = await execute_library_script(db, script)
    except Exception as exc:
        status_str, output = "failed", str(exc)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="cron:write",
        action="run_cron_script",
        target_resource=f"cron-script:{script.name}",
    )
    await db.commit()
    return {"id": script.id, "status": status_str, "output": output}


# ---------------------------------------------------------------------------
# Execution log
# ---------------------------------------------------------------------------
@router.get("/logs")
async def list_cron_logs(
    limit: int = Query(default=100, ge=1, le=500),
    job_id: int | None = Query(default=None),
    script_id: int | None = Query(default=None),
    _: User = Depends(require_permission("cron:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    query = select(CronLog).order_by(CronLog.id.desc()).limit(limit)
    if job_id is not None:
        query = query.where(CronLog.job_id == job_id)
    if script_id is not None:
        query = query.where(CronLog.script_id == script_id)
    entries = (await db.execute(query)).scalars().all()
    return [_serialize_log(entry) for entry in entries]


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------
@router.get("")
async def list_cron_jobs(
    search: str | None = Query(default=None, max_length=128),
    category: str | None = Query(default=None, max_length=64),
    job_status: str | None = Query(default=None, pattern="^(active|paused)$"),
    _: User = Depends(require_permission("cron:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    query = select(CronJob).order_by(CronJob.id.desc())
    if search:
        pattern = f"%{search.strip()}%"
        query = query.where(CronJob.name.ilike(pattern))
    if category:
        query = query.where(CronJob.category == category)
    if job_status == "active":
        query = query.where(CronJob.is_enabled.is_(True))
    elif job_status == "paused":
        query = query.where(CronJob.is_enabled.is_(False))
    jobs = (await db.execute(query)).scalars().all()
    return [_serialize_job(job) for job in jobs]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_cron_job(
    body: CronJobCreate,
    request: Request,
    actor: User = Depends(require_permission("cron:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    values = body.model_dump()
    await _apply_script_reference(db, values)
    if values.get("script_content", "").strip() and values.get("script_type", "bash") == "bash":
        _reject_dangerous_script(values["script_content"])

    expression, schedule_type, schedule_time, week_days, month_days = _resolve_schedule(
        values,
        explicit_schedule=body.schedule,
        schedule_type_given="schedule_type" in body.model_fields_set,
    )

    job = CronJob(
        name=body.name,
        job_type=body.job_type,
        schedule=expression,
        schedule_type=schedule_type,
        schedule_time=schedule_time,
        week_days=week_days,
        month_days=month_days,
        execute_user=body.execute_user,
        script_type=body.script_type,
        script_content=values.get("script_content", ""),
        script_id=values.get("script_id"),
        command_or_target=body.command_or_target,
        multiple_executions=body.multiple_executions,
        backup_to=body.backup_to,
        category=body.category,
        remark=body.remark,
        is_enabled=body.is_enabled,
    )
    db.add(job)
    await db.flush()
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="cron:write",
        action="create_cron_job",
        target_resource=f"cron:{job.name}",
        after_state={"schedule": job.schedule, "execute_user": job.execute_user},
    )
    await db.commit()
    schedule_job(job)
    return _serialize_job(job)


@router.get("/{job_id}")
async def get_cron_job(
    job_id: int,
    _: User = Depends(require_permission("cron:read")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    job = (await db.execute(select(CronJob).where(CronJob.id == job_id))).scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Cron job not found")
    return _serialize_job(job)


@router.put("/{job_id}")
async def update_cron_job(
    job_id: int,
    body: CronJobUpdate,
    request: Request,
    actor: User = Depends(require_permission("cron:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    job = (await db.execute(select(CronJob).where(CronJob.id == job_id))).scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Cron job not found")

    values = body.model_dump(exclude_unset=True)
    if "script_id" in values:
        await _apply_script_reference(db, values)
    if values.get("script_content") and (values.get("script_type") or job.script_type) == "bash":
        _reject_dangerous_script(values["script_content"])

    expression, schedule_type, schedule_time, week_days, month_days = _resolve_schedule(
        values,
        explicit_schedule=body.schedule,
        schedule_type_given="schedule_type" in body.model_fields_set,
        current=job,
    )

    before = {"schedule": job.schedule, "is_enabled": job.is_enabled, "execute_user": job.execute_user}
    for key, value in values.items():
        if value is not None and hasattr(job, key):
            setattr(job, key, value)
    job.schedule = expression
    job.schedule_type = schedule_type
    job.schedule_time = schedule_time
    job.week_days = week_days
    job.month_days = month_days

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="cron:write",
        action="update_cron_job",
        target_resource=f"cron:{job.name}",
        before_state=before,
        after_state={"schedule": job.schedule, "is_enabled": job.is_enabled, "execute_user": job.execute_user},
    )
    await db.commit()
    if job.is_enabled:
        schedule_job(job)
    else:
        unschedule_job(job.id)
    return _serialize_job(job)


@router.post("/{job_id}/run")
async def run_cron_job_now(
    job_id: int,
    request: Request,
    actor: User = Depends(require_permission("cron:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    job = (await db.execute(select(CronJob).where(CronJob.id == job_id))).scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Cron job not found")

    output = ""
    status_str = "success"
    try:
        status_str, output = await execute_cron_job(db, job, trigger="manual")
    except Exception as exc:
        status_str, output = "failed", str(exc)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="cron:write",
        action="run_cron_job",
        target_resource=f"cron:{job.name}",
    )
    await db.commit()
    return {"id": job.id, "status": status_str, "output": output, "run_count": job.run_count}


@router.post("/{job_id}/toggle")
async def toggle_cron_job(
    job_id: int,
    request: Request,
    actor: User = Depends(require_permission("cron:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    job = (await db.execute(select(CronJob).where(CronJob.id == job_id))).scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Cron job not found")
    job.is_enabled = not job.is_enabled
    if job.is_enabled:
        schedule_job(job)
    else:
        unschedule_job(job.id)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="cron:write",
        action="toggle_cron_job",
        target_resource=f"cron:{job.name}",
    )
    await db.commit()
    return {"id": job.id, "is_enabled": job.is_enabled}


@router.get("/{job_id}/logs")
async def list_cron_job_logs(
    job_id: int,
    limit: int = Query(default=50, ge=1, le=500),
    _: User = Depends(require_permission("cron:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    job = (await db.execute(select(CronJob).where(CronJob.id == job_id))).scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Cron job not found")
    entries = (
        await db.execute(
            select(CronLog).where(CronLog.job_id == job_id).order_by(CronLog.id.desc()).limit(limit)
        )
    ).scalars().all()
    return [_serialize_log(entry) for entry in entries]


@router.delete("/{job_id}")
async def delete_cron_job(
    job_id: int,
    request: Request,
    actor: User = Depends(require_permission("cron:delete")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    job = (await db.execute(select(CronJob).where(CronJob.id == job_id))).scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Cron job not found")
    await db.delete(job)
    unschedule_job(job.id)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="cron:delete",
        action="delete_cron_job",
        target_resource=f"cron:{job.name}",
    )
    await db.commit()
    return {"deleted": True}

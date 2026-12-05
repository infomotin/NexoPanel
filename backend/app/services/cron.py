"""Execution engine for cron jobs, shared by manual runs and the scheduler.

On top of the original "run this shell command" behaviour the module now
supports the full aaPanel-style task editor:

* a schedule **builder** (minute / hour / day / week / month) that produces
  the canonical five-field cron expression,
* a reusable **script library**,
* an explicit **execute user** (root / www-data / nexopanel) for every task,
* an **execution log** per run.

Script tasks are never evaluated by the unprivileged web worker: the script
is written to a dedicated directory and executed by the privileged daemon,
which drops to the account the operator selected. That keeps the panel
process itself free of shell evaluation and gives the operator the same
"execute as root" capability the reference control panel offers.
"""
from __future__ import annotations

import asyncio
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.validators import validate_outbound_url
from app.db.models import BackupManifest, CronJob, CronLog, CronScript, ManagedDatabase
from app.services.backups import create_backup_archive, store_backup_archive
from app.services.executor import get_node_executor

SHELL_TIMEOUT_SECONDS = 300

# The schedule granularities offered by the task editor.
SCHEDULE_TYPES: tuple[str, ...] = ("minute", "hour", "day", "week", "month")

# Accounts a task may be executed as.
EXECUTE_USERS: tuple[str, ...] = ("root", "www-data", "nexopanel")

# Interpreters a task/library script may use.
SCRIPT_TYPES: tuple[str, ...] = ("bash", "python")

# ---------------------------------------------------------------------------
# Safety
# ---------------------------------------------------------------------------
# Commands that can take the host down or rewrite account credentials. The
# task editor warns about them and the API refuses to store a task that
# contains one of them.
_FORBIDDEN_COMMANDS: frozenset[str] = frozenset(
    {
        "shutdown",
        "poweroff",
        "halt",
        "passwd",
        "chpasswd",
        "mkfs",
        "mkfs.ext",
        "mkfs.ext4",
        "mkfs.xfs",
        "mkfs.btrfs",
        "mke2fs",
        "mke4fs",
        "mkswap",
        "fdisk",
        "parted",
    }
)

# Wrappers that may precede the real command inside a single line.
_SCRIPT_WRAPPERS: frozenset[str] = frozenset(
    {"sudo", "doas", "env", "nohup", "time", "command", "exec", "nice", "ionice", "setsid", "xargs"}
)

# Flags that are dangerous regardless of the command they are attached to.
_FORBIDDEN_FLAGS: frozenset[str] = frozenset({"--stdin"})

_TOKEN_RE = re.compile(r"[A-Za-z0-9_./@:+-]+")
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

# The exact wording shown next to the script editor.
DANGEROUS_COMMAND_NOTICE = (
    "To ensure the security and stability of the server, the following commands "
    "should not be used in shell scripts: shutdown, init 0, mkfs, passwd, "
    "chpasswd, --stdin, mkfs.ext, mke2fs"
)


def scan_dangerous_commands(content: str) -> list[str]:
    """Return the dangerous commands found in *content*.

    The scanner is intentionally conservative but not naive: it only inspects
    the command name of every simple command in the script, so mentioning
    ``passwd`` inside an ``echo`` or a comment is harmless.
    """
    findings: list[str] = []
    seen: set[str] = set()
    text = content or ""

    for segment in re.split(r"[\n;|]+", text):
        stripped = segment.strip()
        if not stripped or stripped.startswith("#"):
            continue
        tokens = _TOKEN_RE.findall(stripped)
        if not tokens:
            continue
        index = 0
        # Skip leading VAR=value assignments (``FOO=bar cmd``).
        while index < len(tokens) and _ASSIGNMENT_RE.match(tokens[index]):
            index += 1
        # Skip one level of wrappers (``sudo cmd``, ``env FOO=1 cmd``).
        while index < len(tokens) and Path(tokens[index]).name in _SCRIPT_WRAPPERS:
            index += 1
            while index < len(tokens) and _ASSIGNMENT_RE.match(tokens[index]):
                index += 1
        if index >= len(tokens):
            continue

        name = Path(tokens[index]).name
        found: str | None = None
        if name in _FORBIDDEN_COMMANDS:
            found = name
        elif name == "init" and index + 1 < len(tokens) and tokens[index + 1] == "0":
            found = "init 0"
        if found and found not in seen:
            seen.add(found)
            findings.append(found)

    for flag in _FORBIDDEN_FLAGS:
        if flag in text and flag not in seen:
            seen.add(flag)
            findings.append(flag)

    return findings


# ---------------------------------------------------------------------------
# Schedule builder
# ---------------------------------------------------------------------------
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?$")


class ScheduleError(ValueError):
    """Raised when the operator's schedule choice cannot be expressed."""


def _parse_schedule_time(schedule_time: str) -> tuple[int, int]:
    match = _TIME_RE.match((schedule_time or "").strip())
    if not match:
        raise ScheduleError("Invalid time, use the HH:MM format")
    hour = int(match.group(1))
    minute = int(match.group(2))
    if hour > 23 or minute > 59:
        raise ScheduleError("Invalid time, use the HH:MM format")
    return minute, hour


def _parse_day_list(raw: str, *, minimum: int, maximum: int, label: str) -> list[int]:
    days: list[int] = []
    for chunk in re.split(r"[,\s]+", (raw or "").strip()):
        if not chunk:
            continue
        if not chunk.isdigit():
            raise ScheduleError(f"Invalid {label} selection: {chunk}")
        value = int(chunk)
        if value < minimum or value > maximum:
            raise ScheduleError(f"Invalid {label} selection: {chunk}")
        if value not in days:
            days.append(value)
    return days


def build_schedule_expression(
    schedule_type: str,
    schedule_time: str = "01:30",
    week_days: str = "",
    month_days: str = "",
) -> str:
    """Turn the task editor's choices into a five-field cron expression.

    ``minute`` runs every minute, ``hour`` runs at the selected minute of
    every hour, ``day`` runs once a day, ``week`` runs on the selected
    weekdays and ``month`` runs on the selected days of the month.
    """
    schedule_type = (schedule_type or "day").strip().lower()
    if schedule_type not in SCHEDULE_TYPES:
        raise ScheduleError(f"Unsupported execute cycle: {schedule_type}")

    minute, hour = _parse_schedule_time(schedule_time)

    if schedule_type == "minute":
        return "* * * * *"
    if schedule_type == "hour":
        return f"{minute} * * * *"
    if schedule_type == "day":
        return f"{minute} {hour} * * *"
    if schedule_type == "week":
        days = _parse_day_list(week_days, minimum=0, maximum=6, label="weekday")
        if not days:
            days = [0]
        return f"{minute} {hour} * * {','.join(str(day) for day in sorted(days))}"
    days = _parse_day_list(month_days, minimum=1, maximum=31, label="month day")
    if not days:
        days = [1]
    return f"{minute} {hour} {','.join(str(day) for day in sorted(days))} * *"


_WEEKDAY_NAMES = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")


def describe_schedule(
    schedule_type: str,
    schedule_time: str,
    week_days: str = "",
    month_days: str = "",
) -> str:
    """Human readable summary of the execute cycle (shown in the task list)."""
    schedule_type = (schedule_type or "day").strip().lower()
    clock = (schedule_time or "").strip() or "01:30"

    if schedule_type == "minute":
        return "Every minute"
    if schedule_type == "hour":
        return f"Hourly at {clock}"
    if schedule_type == "day":
        return f"Daily at {clock}"
    if schedule_type == "week":
        days = _parse_day_list(week_days, minimum=0, maximum=6, label="weekday")
        if not days:
            days = [0]
        names = ", ".join(_WEEKDAY_NAMES[day] for day in sorted(days))
        return f"Weekly on {names} at {clock}"
    days = _parse_day_list(month_days, minimum=1, maximum=31, label="month day")
    if not days:
        days = [1]
    return f"Monthly on {', '.join(str(day) for day in sorted(days))} at {clock}"


# ---------------------------------------------------------------------------
# Script files
# ---------------------------------------------------------------------------
def scripts_dir() -> Path:
    """The directory that holds the task and library script files."""
    path = Path(settings.CRON_SCRIPT_DIR)
    try:
        path.mkdir(parents=True, exist_ok=True)
        # The scripts are executed by other accounts (www-data), so they must
        # be traversable and readable by everyone.
        os.chmod(path, 0o755)
    except OSError:
        pass
    return path


def script_suffix(script_type: str) -> str:
    return ".py" if (script_type or "bash").lower() == "python" else ".sh"


def write_script_file(path: Path, content: str) -> Path:
    """Write *content* to *path* and make it executable."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content or "", encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def remove_script_file(path: Path | None) -> None:
    if not path:
        return
    try:
        Path(path).unlink()
    except OSError:
        pass


def job_script_path(job: CronJob) -> Path:
    return scripts_dir() / f"job-{job.id}{script_suffix(job.script_type)}"


def library_script_path(script: CronScript) -> Path:
    return scripts_dir() / f"script-{script.id}{script_suffix(script.script_type)}"


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------
async def _run_shell(command: str) -> tuple[str, str]:
    """Run a shell job as the unprivileged panel user (never the root daemon)."""
    if sys.platform == "win32":
        return "failed", "Shell cron jobs require a POSIX host"
    proc = await asyncio.create_subprocess_shell(
        command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=SHELL_TIMEOUT_SECONDS)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return "failed", "Shell command timed out"
    output = (out_b + err_b).decode("utf-8", errors="replace").strip()
    status = "success" if proc.returncode == 0 else "failed"
    return status, output[:1000]


async def run_script_as_user(
    path: Path,
    script_type: str,
    execute_user: str,
    timeout: int = SHELL_TIMEOUT_SECONDS,
) -> tuple[str, str]:
    """Execute a stored script file under *execute_user*.

    The privileged daemon performs the privilege drop, so the panel process
    itself never gains the requested account's rights.
    """
    executor = get_node_executor()
    result = await executor.run_script(
        str(path),
        script_type=script_type or "bash",
        user=execute_user or "nexopanel",
        timeout=timeout,
    )
    output = (result.stdout or "").strip()
    errors = (result.stderr or "").strip()
    if errors:
        output = f"{output}\n{errors}".strip()
    return ("success" if result.ok else "failed"), output[:4000]


async def _run_backup_job(db: AsyncSession, job: CronJob) -> tuple[str, str]:
    target_type = "website" if job.job_type == "backup_site" else "database"
    engine = "mariadb"
    if target_type == "database":
        record = (
            await db.execute(select(ManagedDatabase).where(ManagedDatabase.db_name == job.command_or_target))
        ).scalar_one_or_none()
        if record:
            engine = record.engine

    try:
        staging_path = await create_backup_archive(
            target_type, job.command_or_target, engine=engine
        )
        stored_uri, size_bytes, checksum = await store_backup_archive(staging_path)
    except (RuntimeError, ValueError) as exc:
        return "failed", str(exc)

    db.add(
        BackupManifest(
            job_id=None,
            target_type=target_type,
            target_identifier=job.command_or_target,
            storage_backend="local",
            artifact_path=stored_uri,
            size_bytes=size_bytes,
            checksum_sha256=checksum,
            status="completed",
        )
    )
    return "success", f"Backup stored at {stored_uri} ({size_bytes} bytes)"


def _record_log(
    db: AsyncSession,
    *,
    task_name: str,
    status: str,
    output: str,
    trigger: str,
    execute_user: str,
    job_id: int | None = None,
    script_id: int | None = None,
) -> None:
    db.add(
        CronLog(
            job_id=job_id,
            script_id=script_id,
            task_name=task_name,
            trigger=trigger,
            execute_user=execute_user,
            started_at=datetime.now(timezone.utc),
            finished_at=datetime.now(timezone.utc),
            status=status,
            exit_code=0 if status == "success" else 1,
            output=output[:8000],
        )
    )


async def execute_cron_job(
    db: AsyncSession,
    job: CronJob,
    trigger: str = "schedule",
) -> tuple[str, str]:
    """Execute one cron job, update its run state, and return (status, output).

    The caller owns the transaction and must commit the session afterwards.
    """
    status = "success"
    output = ""

    if job.job_type == "url":
        try:
            # SSRF guard: a scheduled URL job must not be usable to reach
            # loopback, link-local (cloud metadata) or private addresses.
            target_url = validate_outbound_url(job.command_or_target)
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
                response = await client.get(target_url)
            output = f"HTTP {response.status_code}: {response.text[:500]}"
            if not response.is_success:
                status = "failed"
        except Exception as exc:
            output = str(exc)
            status = "failed"
    elif job.job_type == "log_rotate":
        executor = get_node_executor()
        res = await executor.run_command(["/usr/sbin/nginx", "-s", "reopen"])
        output = res.stdout or res.stderr or "Rotated nginx logs"
        status = "success" if res.ok else "failed"
    elif job.job_type in {"backup_site", "backup_db"}:
        status, output = await _run_backup_job(db, job)
    elif job.job_type == "shell":
        status, output = await _execute_shell_job(job)
    else:
        status = "failed"
        output = f"Unsupported cron job type: {job.job_type}"

    job.last_run_at = datetime.now(timezone.utc)
    job.last_status = status
    job.last_output = output
    job.run_count = (job.run_count or 0) + 1
    _record_log(
        db,
        task_name=job.name,
        status=status,
        output=output,
        trigger=trigger,
        execute_user=job.execute_user or "nexopanel",
        job_id=job.id,
    )
    return status, output


async def _execute_shell_job(job: CronJob) -> tuple[str, str]:
    """Run a shell task, preferring the stored script file."""
    content = job.script_content or ""
    if not content.strip():
        # Legacy task: a bare command that is evaluated by the unprivileged
        # worker (never as root).
        if not job.command_or_target.strip():
            return "failed", "Task has no script content"
        return await _run_shell(job.command_or_target)

    path = job_script_path(job)
    try:
        write_script_file(path, content)
    except OSError as exc:
        return "failed", f"Could not store the task script: {exc.strerror or exc}"

    execute_user = job.execute_user or "nexopanel"
    try:
        return await run_script_as_user(path, job.script_type, execute_user)
    finally:
        remove_script_file(path)


async def execute_library_script(
    db: AsyncSession,
    script: CronScript,
    trigger: str = "script",
) -> tuple[str, str]:
    """Execute a script from the operator's script library."""
    if not (script.content or "").strip():
        return "failed", "Script has no content"

    path = library_script_path(script)
    try:
        write_script_file(path, script.content)
    except OSError as exc:
        return "failed", f"Could not store the script: {exc.strerror or exc}"

    try:
        status, output = await run_script_as_user(path, script.script_type, "nexopanel")
    finally:
        remove_script_file(path)

    script.last_run_at = datetime.now(timezone.utc)
    script.last_status = status
    script.run_count = (script.run_count or 0) + 1
    _record_log(
        db,
        task_name=script.name,
        status=status,
        output=output,
        trigger=trigger,
        execute_user="nexopanel",
        script_id=script.id,
    )
    return status, output

"""Telemetry, Log Observability, Service Control, System Package Manager, Audit Logs & Settings."""
from __future__ import annotations

import asyncio
import os
import platform
import shutil
import socket
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psutil
from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_event
from app.core.config import settings
from app.core.rbac import require_permission
from app.core.security import decode_token
from app.db.models import (
    AuditLog,
    BackupJob,
    BackupManifest,
    CronJob,
    DnsZone,
    FirewallRule,
    FtpAccount,
    InstalledApp,
    MailDomain,
    Mailbox,
    ManagedDatabase,
    PanelSetting,
    SslCertificate,
    Subdomain,
    User,
    Website,
)
from app.db.session import get_db
from app.drivers.distro import get_distro_driver
from app.services import apt_index, php_runtime
from app.services.executor import get_node_executor
from app.services.procinfo import collect_listening_ports_privileged, collect_processes
from app.services.updater import check_for_updates

router = APIRouter(prefix="/system", tags=["Telemetry, Packages, Logs & Settings"])


class ServiceControlRequest(BaseModel):
    service: str
    action: str = Field(pattern="^(start|stop|restart|reload)$")


class SettingUpdateRequest(BaseModel):
    value: str


class SettingsBatchUpdateRequest(BaseModel):
    settings: dict[str, str]


class TestSmtpRequest(BaseModel):
    smtp_host: str = Field(min_length=1)
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_encryption: str = Field(default="tls")
    smtp_user: str = Field(default="")
    smtp_password: str = Field(default="")
    smtp_from_email: str = Field(default="")
    test_recipient: str = Field(default="")


class TestS3Request(BaseModel):
    s3_endpoint: str = Field(default="")
    s3_bucket: str = Field(min_length=1)
    s3_region: str = Field(default="us-east-1")
    s3_access_key: str = Field(min_length=1)
    s3_secret_key: str = Field(min_length=1)


class RestartServiceRequest(BaseModel):
    service: str = Field(pattern="^[a-zA-Z0-9_-]{1,64}$")
    action: str = Field(default="restart", pattern="^(restart|reload|start|stop)$")


def _collect_disks() -> list[dict]:
    """Every mounted filesystem of the host with a real capacity."""
    disks: list[dict] = []
    seen: set[str] = set()
    try:
        partitions = psutil.disk_partitions(all=False)
    except Exception:
        partitions = []
    for partition in partitions:
        mountpoint = partition.mountpoint
        if mountpoint in seen:
            continue
        try:
            usage = psutil.disk_usage(mountpoint)
        except (PermissionError, OSError):
            continue
        if usage.total <= 0:
            continue
        seen.add(mountpoint)
        disks.append(
            {
                "device": partition.device,
                "mountpoint": mountpoint,
                "fstype": partition.fstype,
                "total": usage.total,
                "used": usage.used,
                "free": usage.free,
                "percent": usage.percent,
            }
        )
    disks.sort(key=lambda item: (item["mountpoint"] != "/", item["mountpoint"]))
    return disks[:12]


def _collect_telemetry() -> dict:
    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()
    disk = psutil.disk_usage("/")
    net = psutil.net_io_counters()
    load_avg = os.getloadavg() if hasattr(os, "getloadavg") else (0.0, 0.0, 0.0)
    cpu_cores = psutil.cpu_count(logical=True)
    return {
        "hostname": socket.gethostname(),
        "os": f"{platform.system()} {platform.release()}",
        "arch": platform.machine(),
        "uptime_seconds": int(time.time() - psutil.boot_time()),
        "cpu_percent": psutil.cpu_percent(interval=0.1),
        "cpu_cores": cpu_cores,
        "load_average": [round(x, 2) for x in load_avg],
        "memory": {
            "total": mem.total,
            "used": mem.used,
            "available": mem.available,
            "percent": mem.percent,
        },
        "swap": {
            "total": swap.total,
            "used": swap.used,
            "free": swap.free,
            "percent": swap.percent,
        },
        "disk": {
            "total": disk.total,
            "used": disk.used,
            "free": disk.free,
            "percent": disk.percent,
        },
        "disks": _collect_disks(),
        "network": {
            "bytes_sent": net.bytes_sent,
            "bytes_recv": net.bytes_recv,
            "packets_sent": net.packets_sent,
            "packets_recv": net.packets_recv,
            "errors_in": net.errin,
            "errors_out": net.errout,
        },
        "collected_at": datetime.now(timezone.utc).isoformat(),
    }


def _as_utc(value: datetime | None) -> datetime | None:
    """Treat a naive database timestamp as UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


@router.get("/telemetry")
async def get_telemetry(_: User = Depends(require_permission("telemetry:read"))) -> dict:
    return _collect_telemetry()


@router.get("/dashboard")
async def get_dashboard_summary(
    user: User = Depends(require_permission("dashboard:read")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Aggregated panel overview: resource counts, service health and process hotspots.

    Every section is permission-gated independently. A role may hold
    `dashboard:read` without holding `databases:read` (or any other module
    permission), so the corresponding counts are omitted instead of leaking
    data the caller is not allowed to see.
    """
    perms = set(user.role.permissions or [])
    if "*" in perms:
        perms = {"*"}

    def allowed(permission: str) -> bool:
        return "*" in perms or permission in perms

    async def count(model) -> int:
        return int((await db.execute(select(func.count()).select_from(model))).scalar_one())

    counts: dict[str, int] = {}
    if allowed("websites:read"):
        counts["websites"] = await count(Website)
    if allowed("subdomains:read"):
        counts["subdomains"] = await count(Subdomain)
    if allowed("databases:read"):
        counts["databases"] = await count(ManagedDatabase)
    if allowed("mail:read"):
        counts["mail_domains"] = await count(MailDomain)
        counts["mailboxes"] = await count(Mailbox)
    if allowed("ftp:read"):
        counts["ftp_accounts"] = await count(FtpAccount)
    if allowed("cron:read"):
        counts["cron_jobs"] = await count(CronJob)
    if allowed("ssl:read"):
        counts["ssl_certificates"] = await count(SslCertificate)
    if allowed("dns:read"):
        counts["dns_zones"] = await count(DnsZone)
    if allowed("firewall:read"):
        counts["firewall_rules"] = await count(FirewallRule)
    if allowed("backups:read"):
        counts["backup_jobs"] = await count(BackupJob)
    if allowed("apps:read"):
        counts["installed_apps"] = await count(InstalledApp)

    process_summary: dict = {}
    if allowed("processes:read"):
        procs = collect_processes()
        listening = await collect_listening_ports_privileged(get_node_executor())
        by_cpu = sorted(procs, key=lambda p: (p["cpu_percent"], p["memory_percent"]), reverse=True)[:5]
        by_memory = sorted(procs, key=lambda p: (p["memory_percent"], p["rss_bytes"]), reverse=True)[:5]
        process_summary = {
            "total": len(procs),
            "threads": sum(p["num_threads"] for p in procs),
            "listening_ports": len(listening),
            "top_cpu": [
                {
                    "pid": p["pid"],
                    "name": p["name"],
                    "username": p["username"],
                    "cpu_percent": p["cpu_percent"],
                    "memory_percent": p["memory_percent"],
                    "rss_bytes": p["rss_bytes"],
                }
                for p in by_cpu
            ],
            "top_memory": [
                {
                    "pid": p["pid"],
                    "name": p["name"],
                    "username": p["username"],
                    "cpu_percent": p["cpu_percent"],
                    "memory_percent": p["memory_percent"],
                    "rss_bytes": p["rss_bytes"],
                }
                for p in by_memory
            ],
        }

    telemetry = _collect_telemetry()

    alerts: list[dict[str, str]] = []

    def add_alert(level: str, title: str, detail: str, module: str) -> None:
        alerts.append({"level": level, "title": title, "detail": detail, "module": module})

    memory_percent = float(telemetry["memory"]["percent"] or 0)
    if memory_percent >= 90:
        add_alert("critical", "Memory usage is critical", f"{memory_percent:.0f}% of RAM is in use", "processes")
    elif memory_percent >= 80:
        add_alert("warning", "Memory usage is high", f"{memory_percent:.0f}% of RAM is in use", "processes")

    disk_percent = float(telemetry["disk"]["percent"] or 0)
    if disk_percent >= 90:
        add_alert("critical", "Root disk is almost full", f"{disk_percent:.0f}% of / is used", "files")
    elif disk_percent >= 80:
        add_alert("warning", "Root disk is filling up", f"{disk_percent:.0f}% of / is used", "files")

    # Alert on any additional mounted volume that is close to capacity.
    for volume in telemetry.get("disks", []):
        mountpoint = volume.get("mountpoint") or ""
        if mountpoint == "/":
            continue
        usage_percent = float(volume.get("percent") or 0)
        if usage_percent >= 90:
            add_alert(
                "critical",
                f"Disk {mountpoint} is almost full",
                f"{usage_percent:.0f}% of {mountpoint} is used",
                "files",
            )
        elif usage_percent >= 80:
            add_alert(
                "warning",
                f"Disk {mountpoint} is filling up",
                f"{usage_percent:.0f}% of {mountpoint} is used",
                "files",
            )

    cores = max(int(telemetry.get("cpu_cores") or 1), 1)
    load_1m = float((telemetry.get("load_average") or [0])[0])
    if load_1m > cores * 2:
        add_alert("critical", "CPU load is saturated", f"1m load {load_1m:.2f} on {cores} cores", "processes")
    elif load_1m > cores * 1.5:
        add_alert("warning", "CPU load is high", f"1m load {load_1m:.2f} on {cores} cores", "processes")

    swap_percent = float(telemetry["swap"]["percent"] or 0)
    if swap_percent >= 80 and telemetry["swap"]["total"]:
        add_alert("warning", "Swap usage is high", f"{swap_percent:.0f}% of swap is in use", "processes")

    websites_payload: list[dict[str, Any]] = []
    if allowed("websites:read"):
        sites = (
            await db.execute(select(Website).order_by(Website.id.desc()).limit(10))
        ).scalars().all()
        websites_payload = [
            {
                "id": site.id,
                "domain": site.primary_domain or site.domain,
                "runtime_type": site.runtime_type,
                "runtime_version": site.runtime_version or site.php_version or "",
                "ssl_enabled": bool(site.ssl_enabled),
                "ssl_status": site.ssl_status or "none",
                "status": site.status,
            }
            for site in sites
        ]

    ssl_payload: dict[str, Any] = {}
    if allowed("ssl:read"):
        now = datetime.now(timezone.utc)
        certificates = (await db.execute(select(SslCertificate))).scalars().all()
        expiring: list[dict[str, Any]] = []
        active_count = 0
        expired_count = 0
        expiring_count = 0
        for certificate in certificates:
            expires = _as_utc(certificate.expires_at)
            days_left = None
            if expires is not None:
                days_left = int((expires - now).total_seconds() // 86400)
            if certificate.status == "active":
                active_count += 1
            if certificate.status == "expired" or (days_left is not None and days_left < 0):
                expired_count += 1
            if days_left is not None and days_left <= 30:
                expiring_count += 1
                expiring.append(
                    {
                        "id": certificate.id,
                        "domain": certificate.domain,
                        "status": certificate.status,
                        "expires_at": expires.isoformat() if expires else None,
                        "days_left": days_left,
                    }
                )
            if days_left is not None and days_left <= 7:
                level = "critical" if days_left < 0 else "warning"
                detail = (
                    f"{certificate.domain} expired {abs(days_left)} day(s) ago"
                    if days_left < 0
                    else f"{certificate.domain} expires in {days_left} day(s)"
                )
                add_alert(level, "SSL certificate needs attention", detail, "ssl")
        expiring.sort(key=lambda item: item["days_left"] if item["days_left"] is not None else 999999)
        ssl_payload = {
            "total": len(certificates),
            "active": active_count,
            "expiring_count": expiring_count,
            "expired_count": expired_count,
            "expiring": expiring[:10],
        }

    backups_payload: dict[str, Any] = {}
    if allowed("backups:read"):
        jobs = (await db.execute(select(BackupJob))).scalars().all()
        latest = (
            await db.execute(select(BackupManifest).order_by(BackupManifest.id.desc()).limit(1))
        ).scalar_one_or_none()
        backups_payload = {
            "jobs": len(jobs),
            "enabled_jobs": sum(1 for job in jobs if job.is_enabled),
            "last_status": latest.status if latest else "",
            "last_target": latest.target_identifier if latest else "",
            "last_created_at": latest.created_at.isoformat() if latest and latest.created_at else None,
        }

    payload: dict[str, Any] = {
        "counts": counts,
        "processes": process_summary,
        "telemetry": telemetry,
        "alerts": alerts,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    if allowed("websites:read"):
        payload["websites"] = websites_payload
    if allowed("ssl:read"):
        payload["ssl"] = ssl_payload
    if allowed("backups:read"):
        payload["backups"] = backups_payload
    return payload


@router.get("/updates")
async def get_update_status(
    force: bool = Query(default=False),
    _: User = Depends(require_permission("dashboard:read")),
) -> dict:
    """Compare the installed panel with the upstream Git repository."""
    return await check_for_updates(force=force)


@router.websocket("/telemetry/ws")
async def telemetry_stream(websocket: WebSocket) -> None:
    # Authenticate with the HttpOnly session cookie only (no token in the URL).
    token = websocket.cookies.get("access_token")
    if not token:
        await websocket.close(code=4401)
        return
    try:
        decode_token(token)
    except Exception:
        await websocket.close(code=4401)
        return

    await websocket.accept()
    try:
        while True:
            await websocket.send_json(_collect_telemetry())
            await asyncio.sleep(2)
    except WebSocketDisconnect:
        pass


@router.get("/services")
async def get_service_statuses(_: User = Depends(require_permission("telemetry:read"))) -> list[dict]:
    distro = get_distro_driver()
    executor = get_node_executor()
    core_services = ["nginx", "mariadb", "postgresql", "postfix", "dovecot", "bind9", "pure-ftpd", "redis-server", "docker", "fail2ban"]
    results = []
    for svc in core_services:
        res = await executor.run_command(distro.build_service_control_cmd(svc, "is-active"))
        status_str = res.stdout.strip() or ("active" if res.ok else "inactive")
        results.append({"name": svc, "status": status_str})
    return results


@router.post("/services/control")
async def control_service(
    body: ServiceControlRequest,
    request: Request,
    actor: User = Depends(require_permission("settings:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    distro = get_distro_driver()
    executor = get_node_executor()
    try:
        cmd = distro.build_service_control_cmd(body.service, body.action)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    res = await executor.run_command(cmd)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="settings:write",
        action=f"service_{body.action}",
        target_resource=f"service:{body.service}",
        status="success" if res.ok else "failed",
    )
    await db.commit()
    return {"ok": res.ok, "stdout": res.stdout, "stderr": res.stderr}


@router.get("/runtimes/php")
async def get_php_runtimes(_: User = Depends(require_permission("websites:read"))) -> list[dict]:
    """The PHP versions of the host.

    A distribution carries one PHP version in its archive, and the repository
    of Ondřej Surý carries a build of every version the panel may offer.  The
    answer names the repository a version comes from, so the operator knows
    that an old version is installed from the repository of the maintainer
    and not from the archive of the distribution.
    """
    executor = get_node_executor()
    runtimes = await php_runtime.collect_runtimes(executor)
    return [runtime.as_dict() for runtime in runtimes]


@router.get("/runtimes/python")
async def get_python_runtimes(_: User = Depends(require_permission("websites:read"))) -> list[dict]:
    executor = get_node_executor()
    versions = ["3.14", "3.13", "3.12", "3.11", "3.10"]
    results = []

    res = await executor.run_command(
        ["/usr/bin/dpkg-query", "-W", "-f=${Package}\t${Version}\t${Status}\n"]
    )
    installed_pkgs = set()
    if res.ok:
        for line in res.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and "installed" in parts[2]:
                installed_pkgs.add(parts[0])

    # The distributions carry one Python version in their archive; a version
    # that neither the archive nor the configured repositories offer cannot
    # be installed and is reported as such instead of letting the operator
    # start an installation that is bound to fail.
    candidates = await apt_index.candidates(
        executor, [f"python{v}" for v in versions]
    )

    for v in versions:
        pkg_name = f"python{v}"
        is_installed = pkg_name in installed_pkgs
        available = apt_index.is_available(candidates, pkg_name)
        availability_note = ""
        if available is False and not is_installed:
            availability_note = (
                f"Python {v} is not offered by the repositories of "
                f"{apt_index.host_description()}."
            )
        binary_path = f"/usr/bin/python{v}"
        detailed_version = ""
        if is_installed:
            v_res = await executor.run_command([binary_path, "--version"])
            if v_res.ok:
                detailed_version = (v_res.stdout.strip() or v_res.stderr.strip())

        has_venv = f"python{v}-venv" in installed_pkgs
        results.append({
            "version": v,
            "is_installed": is_installed,
            "is_available": available,
            "availability_note": availability_note,
            "binary_path": binary_path,
            "detailed_version": detailed_version or (f"Python {v} (Available)" if not is_installed else f"Python {v}"),
            "has_venv": has_venv,
            "label": f"Python {v} ({'Installed' if is_installed else 'Not Installed'})",
        })

    return results


# --- Log Observability & System Diagnostics ---

SYSTEM_LOG_TARGETS: dict[str, dict[str, str]] = {
    # System core
    "syslog": {"name": "System Syslog", "path": "/var/log/syslog", "category": "system", "type": "syslog"},
    "auth": {"name": "Auth & Security Log", "path": "/var/log/auth.log", "category": "system", "type": "auth"},
    "fail2ban": {"name": "Fail2Ban Protection", "path": "/var/log/fail2ban.log", "category": "system", "type": "security"},
    "dmesg": {"name": "Kernel Ring Buffer (dmesg)", "path": "/var/log/dmesg", "category": "system", "type": "kernel"},
    "mail": {"name": "Postfix / Dovecot Mail Log", "path": "/var/log/mail.log", "category": "system", "type": "mail"},
    # Web & Reverse Proxy
    "nginx_access": {"name": "Nginx Global Access", "path": "/var/log/nginx/access.log", "category": "web", "type": "access"},
    "nginx_error": {"name": "Nginx Global Error", "path": "/var/log/nginx/error.log", "category": "web", "type": "error"},
    # Application & Daemons
    "nexopanel": {"name": "NexoPanel API Server", "path": str(settings.LOG_DIR / "nexopanel.log"), "category": "app", "type": "app"},
    "php_fpm": {"name": "PHP-FPM Main Log", "path": "/var/log/php8.2-fpm.log", "category": "app", "type": "php"},
    # Databases
    "mariadb_error": {"name": "MariaDB Error Log", "path": "/var/log/mysql/error.log", "category": "database", "type": "database"},
    "postgresql": {"name": "PostgreSQL Main Log", "path": "/var/log/postgresql/postgresql-16-main.log", "category": "database", "type": "database"},
}

LOG_TARGETS: dict[str, Path] = {
    k: Path(v["path"]) for k, v in SYSTEM_LOG_TARGETS.items()
}


class ClearLogRequest(BaseModel):
    target: str
    path: str | None = None


def _detect_log_level(line: str) -> str:
    lower = line.lower()
    if any(k in lower for k in ("error", "crit", "fatal", "emerg", "alert", "panic", "exception", "traceback")):
        return "ERROR"
    if any(k in lower for k in ("warn", "warning")):
        return "WARN"
    if any(k in lower for k in ("info", "notice", "start", "ready")):
        return "INFO"
    return "DEBUG"


@router.get("/logs/catalog")
async def get_logs_catalog(
    _: User = Depends(require_permission("logs:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """Return categorized catalog of all observable system, web, app, database, and site log files."""
    items: list[dict[str, Any]] = []

    # 1. Built-in system targets
    for target_id, info in SYSTEM_LOG_TARGETS.items():
        p = Path(info["path"])
        # Handle distro variations (e.g. php8.3 vs 8.2 or mariadb.log vs mysql/error.log)
        alt_path = info["path"]
        if not p.exists():
            if target_id == "php_fpm":
                for ver in ("php8.3-fpm.log", "php8.4-fpm.log", "php8.1-fpm.log", "php8.0-fpm.log", "php7.4-fpm.log"):
                    candidate = Path(f"/var/log/{ver}")
                    if candidate.exists():
                        alt_path = str(candidate)
                        break
            elif target_id == "mariadb_error":
                for candidate in (Path("/var/log/mariadb/mariadb.log"), Path("/var/log/mysql.err")):
                    if candidate.exists():
                        alt_path = str(candidate)
                        break
            elif target_id == "postgresql":
                for candidate in Path("/var/log/postgresql").glob("*.log") if Path("/var/log/postgresql").exists() else []:
                    alt_path = str(candidate)
                    break

        items.append({
            "id": target_id,
            "name": info["name"],
            "path": alt_path,
            "category": info["category"],
            "type": info["type"],
            "exists": Path(alt_path).exists(),
            "size_bytes": Path(alt_path).stat().st_size if Path(alt_path).exists() else 0,
        })

    # 2. Dynamic website access and error logs
    sites = (await db.execute(select(Website).order_by(Website.domain))).scalars().all()
    for site in sites:
        acc_path = f"/var/log/nginx/{site.domain}.access.log"
        err_path = f"/var/log/nginx/{site.domain}.error.log"
        items.append({
            "id": f"site_{site.id}_access",
            "name": f"{site.domain} (Access Log)",
            "path": acc_path,
            "category": "websites",
            "type": "access",
            "domain": site.domain,
            "exists": Path(acc_path).exists(),
            "size_bytes": Path(acc_path).stat().st_size if Path(acc_path).exists() else 0,
        })
        items.append({
            "id": f"site_{site.id}_error",
            "name": f"{site.domain} (Error Log)",
            "path": err_path,
            "category": "websites",
            "type": "error",
            "domain": site.domain,
            "exists": Path(err_path).exists(),
            "size_bytes": Path(err_path).stat().st_size if Path(err_path).exists() else 0,
        })

    return items


@router.get("/logs/read")
async def read_system_log(
    target: str = Query(default="syslog"),
    path: str | None = Query(default=None),
    lines: int = Query(default=150, ge=10, le=2000),
    search: str = Query(default=""),
    level: str = Query(default="ALL"),
    _: User = Depends(require_permission("logs:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Read privileged log files via daemon executor with keyword and severity level filtering."""
    resolved_path: str = ""
    if path and (path.startswith("/var/log/") or path.startswith(str(settings.LOG_DIR))):
        resolved_path = path
    elif target in SYSTEM_LOG_TARGETS:
        resolved_path = SYSTEM_LOG_TARGETS[target]["path"]
    elif target.startswith("site_"):
        # Resolve from website domain
        parts = target.split("_")
        if len(parts) >= 3 and parts[1].isdigit():
            s_id = int(parts[1])
            site = (await db.execute(select(Website).where(Website.id == s_id))).scalar_one_or_none()
            if site:
                log_kind = parts[2]  # access or error
                resolved_path = f"/var/log/nginx/{site.domain}.{log_kind}.log"

    if not resolved_path:
        raise HTTPException(status_code=400, detail="Invalid log target or file path specified")

    executor = get_node_executor()
    fetch_lines = min(2000, lines * 3 if level != "ALL" else lines)
    log_res = await executor.read_log_file(resolved_path, lines=fetch_lines, filter_text=search)
    raw_lines = log_res.stdout.splitlines() if log_res.ok else []

    # Filter by level if specified
    parsed_entries: list[dict[str, Any]] = []
    for raw in raw_lines:
        line_level = _detect_log_level(raw)
        if level != "ALL" and line_level != level:
            continue
        parsed_entries.append({
            "raw": raw,
            "level": line_level,
        })
        if len(parsed_entries) >= lines:
            break

    file_obj = Path(resolved_path)
    return {
        "target": target,
        "path": resolved_path,
        "total_lines": len(parsed_entries),
        "exists": file_obj.exists(),
        "size_bytes": file_obj.stat().st_size if file_obj.exists() else 0,
        "entries": parsed_entries,
        "lines": [e["raw"] for e in parsed_entries],
    }


@router.post("/logs/clear")
async def clear_system_log(
    body: ClearLogRequest,
    request: Request,
    actor: User = Depends(require_permission("logs:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Truncate permitted log file on host."""
    resolved_path: str = ""
    if body.path and (body.path.startswith("/var/log/") or body.path.startswith(str(settings.LOG_DIR))):
        resolved_path = body.path
    elif body.target in SYSTEM_LOG_TARGETS:
        resolved_path = SYSTEM_LOG_TARGETS[body.target]["path"]

    if not resolved_path:
        raise HTTPException(status_code=400, detail="Invalid log target or file path specified")

    executor = get_node_executor()
    clear_res = await executor.clear_log_file(resolved_path)
    if not clear_res.ok:
        raise HTTPException(status_code=500, detail="Failed to clear log file on host")

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="logs:write",
        action="clear_log_file",
        target_resource=resolved_path,
    )
    await db.commit()
    return {"ok": True, "path": resolved_path, "cleared_at": datetime.now(timezone.utc).isoformat()}


@router.post("/drop-caches")
async def drop_ram_caches(
    request: Request,
    actor: User = Depends(require_permission("system:manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Free pagecache, dentries, and inodes (sync && echo 3 > /proc/sys/vm/drop_caches)."""
    executor = get_node_executor()
    mem_before = psutil.virtual_memory()
    drop_res = await executor.drop_caches()
    mem_after = psutil.virtual_memory()

    freed_mb = round(max(0, (mem_before.used - mem_after.used) / (1024 * 1024)), 1)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="system:manage",
        action="drop_caches",
        target_resource="host:memory",
    )
    await db.commit()
    return {
        "ok": drop_res.ok,
        "freed_mb": freed_mb,
        "memory_used_percent": mem_after.percent,
        "available_mb": round(mem_after.available / (1024 * 1024), 1),
    }


@router.get("/logs/{target}")
async def get_system_logs(
    target: str,
    lines: int = Query(default=150, ge=10, le=2000),
    search: str = Query(default=""),
    _: User = Depends(require_permission("logs:read")),
) -> dict:
    resolved_path: str = ""
    if target in SYSTEM_LOG_TARGETS:
        resolved_path = SYSTEM_LOG_TARGETS[target]["path"]
    elif target in LOG_TARGETS:
        resolved_path = str(LOG_TARGETS[target])
    else:
        raise HTTPException(status_code=404, detail="Unknown log target")

    executor = get_node_executor()
    res = await executor.read_log_file(resolved_path, lines=lines, filter_text=search)
    content = res.stdout.splitlines() if res.ok else []
    return {"target": target, "path": resolved_path, "lines": content}


# --- Immutable Audit Log ---

@router.get("/audit-logs")
async def get_audit_logs(
    limit: int = Query(default=100, ge=1, le=500),
    _: User = Depends(require_permission("security:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    logs = (await db.execute(select(AuditLog).order_by(AuditLog.id.desc()).limit(limit))).scalars().all()
    return [
        {
            "id": l.id,
            "node_id": l.node_id,
            "timestamp": l.timestamp.isoformat(),
            "actor_username": l.actor_username,
            "source_ip": l.source_ip,
            "permission": l.permission,
            "action": l.action,
            "target_resource": l.target_resource,
            "before_state": l.before_state,
            "after_state": l.after_state,
            "status": l.status,
        }
        for l in logs
    ]


# --- Panel Settings & System Maintenance ---

DEFAULT_PANEL_SETTINGS: dict[str, str] = {
    # 1. General Branding & Localization
    "panel_title": "NexoPanel",
    "panel_url": "http://129.121.128.122:8443",
    "admin_email": "admin@localhost.localdomain",
    "timezone": "UTC",
    "language": "en",
    "date_format": "YYYY-MM-DD HH:mm:ss",

    # 2. Security & Session Hardening
    "session_timeout_minutes": "10080",
    "force_https": "false",
    "rate_limit_login": "true",
    "max_login_attempts": "5",
    "lockout_duration_minutes": "15",
    "ip_allowlist": "",
    "hsts_enabled": "true",
    "security_headers": "true",

    # 3. Panel Web Port & SSL
    "panel_port": "8443",
    "panel_domain": "",
    "panel_ssl_type": "self_signed",

    # 4. Outgoing SMTP Mail Server
    "smtp_enabled": "false",
    "smtp_host": "",
    "smtp_port": "587",
    "smtp_encryption": "tls",
    "smtp_user": "",
    "smtp_password": "",
    "smtp_from_email": "noreply@localhost",
    "smtp_from_name": "NexoPanel Alerts",

    # 5. Web & Runtime Defaults
    "default_php_version": "8.3",
    "default_web_root": "/var/www/{domain}/public",
    "auto_ssl_enabled": "true",
    "nginx_client_max_body_size": "128M",
    "default_database_prefix": "db_",

    # 6. Automated Backup & Storage
    "backup_retention_days": "14",
    "backup_storage_provider": "local",
    "s3_endpoint": "",
    "s3_bucket": "",
    "s3_region": "us-east-1",
    "s3_access_key": "",
    "s3_secret_key": "",

    # 7. System Maintenance
    "auto_update_check": "true",
    "maintenance_mode": "false",
    "maintenance_message": "System is undergoing scheduled maintenance. Please check back shortly.",
}

SECRET_KEYS = {"smtp_password", "s3_secret_key"}


@router.get("/settings")
async def list_settings(
    _: User = Depends(require_permission("settings:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """Retrieve full list of panel configuration settings with defaults merged."""
    rows = (await db.execute(select(PanelSetting))).scalars().all()
    saved_map = {r.key: r for r in rows}

    results: list[dict] = []
    # Include all saved rows
    for r in rows:
        val = "********" if (r.is_secret and r.value) else r.value
        results.append({"key": r.key, "value": val, "is_secret": r.is_secret})

    # Include any default settings not yet persisted in database
    for k, v in DEFAULT_PANEL_SETTINGS.items():
        if k not in saved_map:
            is_sec = k in SECRET_KEYS
            results.append({"key": k, "value": "********" if is_sec and v else v, "is_secret": is_sec})

    return results


@router.get("/settings/map")
async def get_settings_map(
    _: User = Depends(require_permission("settings:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Retrieve all panel settings as a key-value dictionary with defaults merged."""
    rows = (await db.execute(select(PanelSetting))).scalars().all()
    out = dict(DEFAULT_PANEL_SETTINGS)
    for r in rows:
        if r.is_secret and r.value:
            out[r.key] = "********"
        else:
            out[r.key] = r.value
    return out


@router.post("/settings/batch")
async def update_settings_batch(
    body: SettingsBatchUpdateRequest,
    request: Request,
    actor: User = Depends(require_permission("settings:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Batch update multiple panel configuration settings in a single atomic transaction."""
    updated_count = 0
    for key, val in body.settings.items():
        # Do not overwrite secret passwords with masked placeholder
        if key in SECRET_KEYS and val == "********":
            continue

        row = (await db.execute(select(PanelSetting).where(PanelSetting.key == key))).scalar_one_or_none()
        is_sec = key in SECRET_KEYS
        if not row:
            row = PanelSetting(key=key, value=val, is_secret=is_sec)
            db.add(row)
        else:
            row.value = val
            row.is_secret = is_sec
        updated_count += 1

    await record_audit_event(
        db, actor=actor, request=request, permission="settings:write", action="update_settings_batch", target_resource="settings"
    )
    await db.commit()
    return {"ok": True, "updated_count": updated_count}


@router.put("/settings/{key}")
async def update_setting(
    key: str,
    body: SettingUpdateRequest,
    request: Request,
    actor: User = Depends(require_permission("settings:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Update a single panel setting."""
    if key in SECRET_KEYS and body.value == "********":
        return {"key": key, "updated": False, "note": "Secret masked value ignored"}

    row = (await db.execute(select(PanelSetting).where(PanelSetting.key == key))).scalar_one_or_none()
    is_sec = key in SECRET_KEYS
    if not row:
        row = PanelSetting(key=key, value=body.value, is_secret=is_sec)
        db.add(row)
    else:
        row.value = body.value
        row.is_secret = is_sec
    await record_audit_event(
        db, actor=actor, request=request, permission="settings:write", action="update_setting", target_resource=f"setting:{key}"
    )
    await db.commit()
    return {"key": key, "updated": True}


@router.post("/settings/test-smtp")
async def test_smtp(
    body: TestSmtpRequest,
    _: User = Depends(require_permission("settings:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Test the SMTP relay, and optionally send a real test message.

    When ``test_recipient`` is supplied the panel delivers an end-to-end test
    email through the configured relay (the same code path notifications use).
    Otherwise it only verifies the connection, TLS handshake and login.  A
    masked password from the settings form falls back to the stored secret.
    """
    from app.services import emailer

    executor = get_node_executor()
    if getattr(executor, "use_mock", False):
        return {"ok": True, "message": f"SMTP connection to {body.smtp_host}:{body.smtp_port} successful (mock)."}

    overrides = body.model_dump()
    recipient = (body.test_recipient or "").strip()
    if recipient:
        ok, detail = await emailer.send_test_email(db, to=recipient, overrides=overrides)
        return {"ok": ok, "message": detail} if ok else {"ok": False, "error": detail}

    ok, detail = await emailer.test_connection(db, overrides=overrides)
    return {"ok": ok, "message": detail} if ok else {"ok": False, "error": detail}


@router.post("/settings/test-s3")
async def test_s3(
    body: TestS3Request,
    _: User = Depends(require_permission("settings:write")),
) -> dict[str, Any]:
    """Test DNS resolution and basic reachability of S3 endpoint or bucket."""
    executor = get_node_executor()
    if getattr(executor, "use_mock", False):
        return {"ok": True, "message": f"Connected to S3 bucket '{body.s3_bucket}' successfully (mock)."}

    if body.s3_endpoint:
        from urllib.parse import urlparse
        host = urlparse(body.s3_endpoint).hostname or body.s3_endpoint
    else:
        host = f"{body.s3_bucket}.s3.{body.s3_region}.amazonaws.com"

    try:
        socket.gethostbyname(host)
        return {"ok": True, "message": f"S3 endpoint '{host}' resolved successfully."}
    except Exception as exc:
        return {"ok": False, "error": f"Failed to reach S3 endpoint: {exc}"}


@router.post("/settings/clean-cache")
async def clean_system_cache(
    request: Request,
    actor: User = Depends(require_permission("settings:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Clean panel temporary working directories, package manager cache, and transient files."""
    executor = get_node_executor()
    cleaned_items: list[str] = []

    # Clean panel temp staging dir
    tmp_path = Path("/run/nexopanel/tmp")
    if tmp_path.exists():
        import shutil
        for f in tmp_path.iterdir():
            try:
                if f.is_file() or f.is_symlink():
                    f.unlink()
                elif f.is_dir():
                    shutil.rmtree(f, ignore_errors=True)
                cleaned_items.append(f.name)
            except Exception:
                pass

    # Run apt-get clean if available
    await executor.run_command(["/usr/bin/apt-get", "clean"])

    await record_audit_event(
        db, actor=actor, request=request, permission="settings:write", action="clean_cache", target_resource="system"
    )
    await db.commit()
    return {
        "ok": True,
        "message": "Temporary files, package manager cache, and session buffers cleaned.",
        "cleaned_count": len(cleaned_items),
    }


@router.get("/settings/export")
async def export_settings(
    _: User = Depends(require_permission("settings:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Export non-secret panel configuration settings as a portable JSON payload."""
    rows = (await db.execute(select(PanelSetting))).scalars().all()
    export_dict = {}
    for r in rows:
        if not r.is_secret:
            export_dict[r.key] = r.value
    # Also include any defaults not explicitly in DB
    for k, v in DEFAULT_PANEL_SETTINGS.items():
        if k not in export_dict and k not in SECRET_KEYS:
            export_dict[k] = v

    return {
        "version": "1.0",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "settings": export_dict,
    }


@router.post("/settings/import")
async def import_settings(
    body: dict[str, Any],
    request: Request,
    actor: User = Depends(require_permission("settings:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Import and apply panel configuration settings from JSON payload."""
    imported_settings = body.get("settings", {})
    if not isinstance(imported_settings, dict):
        raise HTTPException(status_code=400, detail="Invalid settings payload. Expected an object with a 'settings' dictionary.")

    count = 0
    for k, v in imported_settings.items():
        if not isinstance(v, str):
            continue
        is_sec = k in SECRET_KEYS
        row = (await db.execute(select(PanelSetting).where(PanelSetting.key == k))).scalar_one_or_none()
        if not row:
            db.add(PanelSetting(key=k, value=v, is_secret=is_sec))
        else:
            row.value = v
            row.is_secret = is_sec
        count += 1

    await record_audit_event(
        db, actor=actor, request=request, permission="settings:write", action="import_settings", target_resource="settings"
    )
    await db.commit()
    return {"ok": True, "imported_count": count}


@router.post("/settings/reset-defaults")
async def reset_settings_defaults(
    request: Request,
    actor: User = Depends(require_permission("settings:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Reset panel configuration settings to factory defaults."""
    for k, v in DEFAULT_PANEL_SETTINGS.items():
        is_sec = k in SECRET_KEYS
        row = (await db.execute(select(PanelSetting).where(PanelSetting.key == k))).scalar_one_or_none()
        if not row:
            db.add(PanelSetting(key=k, value=v, is_secret=is_sec))
        else:
            row.value = v
            row.is_secret = is_sec

    await record_audit_event(
        db, actor=actor, request=request, permission="settings:write", action="reset_settings_defaults", target_resource="settings"
    )
    await db.commit()
    return {"ok": True, "message": "Settings restored to factory defaults."}


@router.post("/maintenance/restart-service")
async def restart_system_service(
    body: RestartServiceRequest,
    request: Request,
    actor: User = Depends(require_permission("settings:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Restart or reload key system and web services."""
    allowed_services = {
        "nexopanel",
        "nginx",
        "mariadb",
        "postgresql",
        "redis-server",
        "fail2ban",
        "postfix",
        "dovecot",
        "docker",
    }
    if body.service not in allowed_services:
        raise HTTPException(status_code=400, detail=f"Service not allowed. Choose from {sorted(list(allowed_services))}")

    executor = get_node_executor()
    distro = get_distro_driver()
    cmd = distro.build_service_control_cmd(body.service, body.action)
    res = await executor.run_command(cmd)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="settings:write",
        action=f"maintenance_{body.action}_{body.service}",
        target_resource=body.service,
    )
    await db.commit()
    return {"ok": res.ok, "service": body.service, "action": body.action, "stdout": res.stdout, "stderr": res.stderr}

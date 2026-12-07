"""ChatOps: the operational tools the AI assistant can run against the host.

Every action is read-only by default. Mutating actions (restarting a
service, running a shell command) exist but are refused unless the operator
has explicitly enabled them in the AI settings, and they are always
recorded in the panel audit trail.

The tool functions return plain JSON-serialisable dictionaries; they are
handed straight to the model as the result of a tool call.
"""
from __future__ import annotations

import json
import os
import platform
import re
import socket
import time
from typing import Any

import psutil
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Deployment,
    ManagedDatabase,
    Website,
)

# Actions that change the state of the host. They are only available when
# `destructive_allowed` is enabled in the AI settings.
DESTRUCTIVE_ACTIONS = frozenset(
    {
        "service_control",
        "docker_container_action",
        "run_command",
    }
)


def _fmt_bytes(value: float | int | None) -> str:
    try:
        size = float(value or 0)
    except (TypeError, ValueError):
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(size) < 1024.0:
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} PB"


async def _service_states(executor: Any) -> list[dict[str, str]]:
    from app.drivers.distro import get_distro_driver

    distro = get_distro_driver()
    services = ["nginx", "mariadb", "postgresql", "redis-server", "docker", "ssh"]
    out: list[dict[str, str]] = []
    for name in services:
        try:
            res = await executor.run_command(distro.build_service_control_cmd(name, "is-active"))
            state = (res.stdout or "").strip() or ("active" if res.ok else "inactive")
        except Exception:  # noqa: BLE001 - a broken probe must not abort the report
            state = "unknown"
        out.append({"name": name, "status": state})
    return out


async def server_health_check(executor: Any, db: AsyncSession) -> dict[str, Any]:
    """Overall host health: load, memory, disk, services and panel counts."""
    load = os.getloadavg() if hasattr(os, "getloadavg") else (0.0, 0.0, 0.0)
    mem = psutil.virtual_memory()
    disk = psutil.disk_usage("/")
    cpu_count = psutil.cpu_count(logical=True) or 1
    services = await _service_states(executor)

    websites = int((await db.execute(select(func.count(Website.id)))).scalar() or 0)
    databases = int((await db.execute(select(func.count(ManagedDatabase.id)))).scalar() or 0)

    problems: list[str] = []
    if load[0] / cpu_count > 1.0:
        problems.append(f"Load average {load[0]:.2f} exceeds the {cpu_count} available cores.")
    if mem.percent > 90:
        problems.append(f"Memory usage is {mem.percent:.1f}%.")
    if disk.percent > 90:
        problems.append(f"Root disk usage is {disk.percent:.1f}%.")
    for service in services:
        if service["status"] not in {"active", "unknown"}:
            problems.append(f"Service {service['name']} is {service['status']}.")

    return {
        "hostname": socket.gethostname(),
        "os": f"{platform.system()} {platform.release()}",
        "uptime_seconds": int(time.time() - psutil.boot_time()),
        "cpu_cores": cpu_count,
        "load_average": [round(x, 2) for x in load],
        "memory_percent": mem.percent,
        "memory_used": _fmt_bytes(mem.used),
        "memory_total": _fmt_bytes(mem.total),
        "disk_percent": disk.percent,
        "disk_used": _fmt_bytes(disk.used),
        "disk_total": _fmt_bytes(disk.total),
        "services": services,
        "counts": {"websites": websites, "databases": databases},
        "problems": problems,
        "healthy": not problems,
    }


async def resource_usage(executor: Any) -> dict[str, Any]:
    """CPU, memory, disk, network and the top processes."""
    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()
    disk = psutil.disk_usage("/")
    net = psutil.net_io_counters()
    load = os.getloadavg() if hasattr(os, "getloadavg") else (0.0, 0.0, 0.0)

    procs = []
    for proc in psutil.process_iter(["pid", "name", "username", "cpu_percent", "memory_percent", "rss_bytes"]):
        try:
            info = proc.info
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        procs.append(info)

    top_cpu = sorted(procs, key=lambda p: p.get("cpu_percent") or 0, reverse=True)[:5]
    top_mem = sorted(procs, key=lambda p: p.get("memory_percent") or 0, reverse=True)[:5]

    return {
        "cpu_percent": psutil.cpu_percent(interval=0.1),
        "cpu_cores": psutil.cpu_count(logical=True),
        "load_average": [round(x, 2) for x in load],
        "memory": {
            "percent": mem.percent,
            "used": _fmt_bytes(mem.used),
            "total": _fmt_bytes(mem.total),
        },
        "swap": {
            "percent": swap.percent,
            "used": _fmt_bytes(swap.used),
            "total": _fmt_bytes(swap.total),
        },
        "disk": {
            "percent": disk.percent,
            "used": _fmt_bytes(disk.used),
            "total": _fmt_bytes(disk.total),
        },
        "network": {
            "bytes_sent": _fmt_bytes(net.bytes_sent),
            "bytes_recv": _fmt_bytes(net.bytes_recv),
        },
        "top_cpu": [
            {
                "pid": p.get("pid"),
                "name": p.get("name"),
                "username": p.get("username"),
                "cpu_percent": p.get("cpu_percent"),
                "memory_percent": p.get("memory_percent"),
            }
            for p in top_cpu
        ],
        "top_memory": [
            {
                "pid": p.get("pid"),
                "name": p.get("name"),
                "username": p.get("username"),
                "cpu_percent": p.get("cpu_percent"),
                "memory_percent": p.get("memory_percent"),
            }
            for p in top_mem
        ],
    }


async def service_status(executor: Any, db: AsyncSession) -> dict[str, Any]:
    """State of the host services."""
    states = await _service_states(executor)
    return {"host_services": states}


async def docker_containers(executor: Any, db: AsyncSession) -> dict[str, Any]:
    """Docker daemon status and the container list.

    The container list is read live from the Docker CLI rather than from a
    database table, so it reflects the real state of the daemon.  The
    deployments of the panel run on the rootless engine of the panel account,
    so that engine is the one that is queried - the system-wide daemon of the
    host does not know the containers of a deployment.
    """
    from app.drivers.distro import get_distro_driver

    distro = get_distro_driver()
    svc = await executor.run_command(distro.build_service_control_cmd("docker", "is-active"))
    daemon_status = (svc.stdout or "").strip() or ("active" if svc.ok else "inactive")

    containers: list[dict[str, Any]] = []
    engine = "rootless"
    try:
        from app.services.deployment_runtime import get_deployment_runtime

        runtime = get_deployment_runtime()
        res = await runtime.run(
            ["ps", "-a", "--format", "{{json .}}"], timeout=60
        )
        stdout = res.stdout
        stderr = res.stderr
    except Exception as exc:  # noqa: BLE001 - report the failure, do not raise
        stdout = ""
        stderr = f"{type(exc).__name__}: {exc}"
        engine = "unavailable"
    else:
        if res.returncode != 0:
            engine = "unavailable"

    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        containers.append(
            {
                "id": entry.get("ID", "")[:12],
                "name": entry.get("Names", ""),
                "image": entry.get("Image", ""),
                "state": entry.get("State", ""),
                "status": entry.get("Status", ""),
                "ports": entry.get("Ports", ""),
            }
        )

    unhealthy = [
        c
        for c in containers
        if str(c.get("state", "")).lower() not in {"running", ""}
        or "unhealthy" in str(c.get("status", "")).lower()
    ]
    return {
        "daemon_status": daemon_status,
        "engine": engine,
        "total": len(containers),
        "containers": containers,
        "unhealthy": unhealthy,
        "error": (stderr or "").strip()[:500],
    }


async def website_traffic_report(db: AsyncSession, lines: int = 500) -> dict[str, Any]:
    """HTTP traffic overview parsed from the nginx access log."""
    from app.api.v1.sites import _parse_nginx_logs
    from app.services.executor import get_node_executor

    executor = get_node_executor()
    res = await executor.read_log_file("/var/log/nginx/access.log", lines=max(50, min(lines, 2000)))
    raw = res.stdout.splitlines() if res.ok and res.stdout.strip() else []
    analytics = _parse_nginx_logs(raw)
    sites = (await db.execute(select(Website))).scalars().all()
    analytics["active_sites_count"] = len(sites)
    analytics["sites"] = [
        {"domain": s.domain, "document_root": s.document_root, "php_version": s.php_version}
        for s in sites
    ]
    return analytics


async def database_status(db: AsyncSession) -> dict[str, Any]:
    """Managed databases and the panel database connection."""
    rows = (await db.execute(select(ManagedDatabase))).scalars().all()
    databases = [
        {
            "name": r.db_name,
            "type": r.engine,
            "host": r.db_host,
            "user": r.db_user,
            "charset": r.charset,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]

    panel_ok = True
    panel_error = ""
    try:
        from sqlalchemy import text

        await db.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001 - report the failure, do not raise
        panel_ok = False
        panel_error = str(exc)

    return {
        "panel_connection": "ok" if panel_ok else "failed",
        "panel_error": panel_error,
        "databases": databases,
        "total": len(databases),
    }


async def list_sites(db: AsyncSession) -> dict[str, Any]:
    """The websites hosted by this panel."""
    rows = (await db.execute(select(Website))).scalars().all()
    return {
        "total": len(rows),
        "sites": [
            {
                "domain": s.domain,
                "document_root": s.document_root,
                "php_version": s.php_version,
                "created_at": s.created_at.isoformat() if s.created_at else None,
            }
            for s in rows
        ],
    }


async def read_log(executor: Any, target: str, lines: int = 100) -> dict[str, Any]:
    """Read the tail of a log file the panel is allowed to read."""
    from app.services.executor import get_node_executor

    allowed = {
        "/var/log/nginx/access.log",
        "/var/log/nginx/error.log",
        "/var/log/syslog",
        "/var/log/auth.log",
        "/var/log/nexopanel/panel.log",
    }
    if target not in allowed and not target.startswith("/var/log/nginx/"):
        raise ValueError(f"Log file not readable by the assistant: {target}")

    res = await get_node_executor().read_log_file(target, lines=max(10, min(lines, 1000)))
    return {
        "target": target,
        "lines": (res.stdout or "").splitlines()[-max(10, min(lines, 1000)) :],
        "error": res.stderr if not res.ok else "",
    }


# --------------------------------------------------------------------------
# Mutating actions - only reachable when destructive actions are enabled
# --------------------------------------------------------------------------
async def service_control(executor: Any, service: str, action: str) -> dict[str, Any]:
    """Start, stop or restart a host service."""
    from app.drivers.distro import get_distro_driver

    distro = get_distro_driver()
    if action not in {"start", "stop", "restart", "reload"}:
        raise ValueError(f"Unsupported service action: {action}")
    cmd = distro.build_service_control_cmd(service, action)
    res = await executor.run_command(cmd, timeout=120)
    return {
        "service": service,
        "action": action,
        "ok": res.ok,
        "stdout": res.stdout,
        "stderr": res.stderr,
    }


async def docker_container_action(
    executor: Any,
    container_id: str,
    action: str,
    db: AsyncSession | None = None,
) -> dict[str, Any]:
    """Start, stop or restart a Docker container.

    The container is addressed in the rootless engine of the panel, because
    that is the engine the deployments of the panel run on.  A container of a
    deployment needs the secret files of its release, so they are written back
    before the container is started again.
    """
    if action not in {"start", "stop", "restart"}:
        raise ValueError(f"Unsupported container action: {action}")
    identifier = (container_id or "").strip()
    if not identifier:
        raise ValueError("A container id or name is required")

    restored: list[str] = []
    if action in {"start", "restart"} and db is not None:
        restored = await _restore_deployment_secrets(db, identifier)

    from app.services.deployment_runtime import get_deployment_runtime

    runtime = get_deployment_runtime()
    res = await runtime.run([action, identifier], timeout=120)
    return {
        "container": identifier,
        "action": action,
        "ok": res.returncode == 0,
        "secrets_restored": restored,
        "stdout": res.stdout,
        "stderr": res.stderr,
    }


# The name of a container of a deployment: ``np_dep_<deployment>_job_<job>-...``
_DEPLOYMENT_CONTAINER_RE = re.compile(r"^np[-_]dep[-_](\d+)[-_]job[-_](\d+)")


async def _restore_deployment_secrets(db: AsyncSession, container_id: str) -> list[str]:
    """Write the secret files of a deployment release back to the disk.

    Compose mounts the files of a release into the container, so they have to
    exist when the container is started again.  The panel removes the
    plaintext copies after a successful release, therefore the values are
    read back from the encrypted store of the panel.
    """
    match = _DEPLOYMENT_CONTAINER_RE.match(container_id.strip())
    if not match:
        return []
    deployment_id = int(match.group(1))
    job_id = int(match.group(2))
    deployment = await db.get(Deployment, deployment_id)
    if deployment is None or deployment.active_job_id != job_id:
        return []
    from app.services.deployment_orchestrator import restore_release_secrets

    try:
        return await restore_release_secrets(db, deployment)
    except Exception:  # noqa: BLE001 - the action itself reports the failure
        return []


async def run_command(executor: Any, command: str) -> dict[str, Any]:
    """Run a single command on the host.

    The command is executed through the privileged daemon, which enforces its
    own allowlist. This is only reachable when destructive actions are
    explicitly enabled.
    """
    import shlex
    import shutil

    if not command or len(command) > 2000:
        raise ValueError("Command must be a non-empty string of at most 2000 characters")
    if any(character in command for character in (";", "|", "&", ">", "<", "`", "$(", "\n")):
        raise ValueError(
            "The command may not contain shell operators. Run one program at a time."
        )
    args = shlex.split(command)
    if not args:
        raise ValueError("Command is empty")

    # The daemon only runs a program with its absolute path, so a plain name
    # is resolved first.  A program that is not installed is refused with a
    # readable message.
    binary = args[0]
    if not binary.startswith("/"):
        resolved = shutil.which(binary)
        if not resolved:
            raise ValueError(f"The program '{binary}' is not installed on this host.")
        args[0] = resolved

    res = await executor.run_command(args, timeout=120)
    detail = res.stderr.strip() if not res.ok else ""
    if not res.ok and "not allowlisted" in detail:
        detail = (
            f"{detail}. The assistant may run the inspection commands of the "
            "panel (ls, cat, head, tail, grep, ps, df, du, free, uptime, "
            "stat, wc, diff, find, id, uname, hostname, date), systemctl, "
            "journalctl, docker, ss, git and the build tools."
        )
    return {
        "command": command,
        "ok": res.ok,
        "returncode": res.returncode,
        "stdout": res.stdout[:20000],
        "stderr": detail[:20000],
    }


# --------------------------------------------------------------------------
# Tool schema exposed to the model
# --------------------------------------------------------------------------
TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "server_health_check",
        "description": "Run a full server health check: load, memory, disk, service states and panel counts.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "resource_usage",
        "description": "Report CPU, memory, swap, disk and network usage plus the top processes.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "service_status",
        "description": "Report the state of the host services (nginx, mariadb, postgresql, redis, docker, ssh).",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "docker_containers",
        "description": "List the Docker containers and report any that are not running or healthy.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "website_traffic_report",
        "description": "Generate a website traffic report from the nginx access log.",
        "input_schema": {
            "type": "object",
            "properties": {"lines": {"type": "integer", "description": "Log lines to analyse."}},
        },
    },
    {
        "name": "database_status",
        "description": "Report the managed databases and whether the panel database connection works.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_sites",
        "description": "List the websites hosted by this panel with their document roots.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "read_log",
        "description": "Read the last lines of a log file (nginx access/error, syslog, auth, panel).",
        "input_schema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Absolute path of the log file."},
                "lines": {"type": "integer", "description": "How many lines to read."},
            },
            "required": ["target"],
        },
    },
    {
        "name": "service_control",
        "description": "Start, stop, restart or reload a host service. Requires destructive actions to be enabled.",
        "input_schema": {
            "type": "object",
            "properties": {
                "service": {"type": "string"},
                "action": {"type": "string", "enum": ["start", "stop", "restart", "reload"]},
            },
            "required": ["service", "action"],
        },
    },
    {
        "name": "docker_container_action",
        "description": "Start, stop or restart a Docker container. Requires destructive actions to be enabled.",
        "input_schema": {
            "type": "object",
            "properties": {
                "container_id": {"type": "string"},
                "action": {"type": "string", "enum": ["start", "stop", "restart"]},
            },
            "required": ["container_id", "action"],
        },
    },
    {
        "name": "run_command",
        "description": "Run a shell command on the host. Requires destructive actions to be enabled.",
        "input_schema": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    },
]


def tool_schemas(allow_destructive: bool) -> list[dict[str, Any]]:
    """The tool schemas offered to the model for this request."""
    if allow_destructive:
        return list(TOOL_SCHEMAS)
    return [tool for tool in TOOL_SCHEMAS if tool["name"] not in DESTRUCTIVE_ACTIONS]


async def execute_tool(
    name: str,
    arguments: dict[str, Any],
    *,
    executor: Any,
    db: AsyncSession,
    allow_destructive: bool,
) -> dict[str, Any]:
    """Run one tool call and return its JSON-serialisable result."""
    arguments = arguments or {}

    if name in DESTRUCTIVE_ACTIONS and not allow_destructive:
        return {
            "ok": False,
            "error": (
                f"The '{name}' action changes the state of the host and is disabled. "
                "Enable destructive actions in the AI settings if you want the assistant to use it."
            ),
        }

    try:
        if name == "server_health_check":
            return await server_health_check(executor, db)
        if name == "resource_usage":
            return await resource_usage(executor)
        if name == "service_status":
            return await service_status(executor, db)
        if name == "docker_containers":
            return await docker_containers(executor, db)
        if name == "website_traffic_report":
            return await website_traffic_report(db, int(arguments.get("lines") or 500))
        if name == "database_status":
            return await database_status(db)
        if name == "list_sites":
            return await list_sites(db)
        if name == "read_log":
            return await read_log(executor, str(arguments.get("target") or ""), int(arguments.get("lines") or 100))
        if name == "service_control":
            return await service_control(
                executor, str(arguments.get("service") or ""), str(arguments.get("action") or "")
            )
        if name == "docker_container_action":
            return await docker_container_action(
                executor,
                str(arguments.get("container_id") or ""),
                str(arguments.get("action") or ""),
                db=db,
            )
        if name == "run_command":
            return await run_command(executor, str(arguments.get("command") or ""))
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - a failing tool must not kill the chat
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    return {"ok": False, "error": f"Unknown tool: {name}"}


def tool_catalog() -> list[dict[str, Any]]:
    """A description of every tool, for the ChatOps tab."""
    catalog = []
    for tool in TOOL_SCHEMAS:
        catalog.append(
            {
                "name": tool["name"],
                "description": tool["description"],
                "destructive": tool["name"] in DESTRUCTIVE_ACTIONS,
                "parameters": tool["input_schema"].get("properties", {}),
            }
        )
    return catalog


def json_dumps(value: Any) -> str:
    """Compact JSON for a tool result payload."""
    return json.dumps(value, ensure_ascii=False, default=str)

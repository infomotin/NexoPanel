"""Process Task Manager & Listening Network Ports API router."""
from __future__ import annotations

import psutil
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_event
from app.core.rbac import require_permission
from app.db.models import User
from app.db.session import get_db
from app.services.executor import get_node_executor
from app.services.procinfo import collect_listening_ports_privileged, collect_processes

router = APIRouter(prefix="/processes", tags=["Task & Process Manager"])

SORT_FIELDS = {
    "cpu": lambda p: p["cpu_percent"],
    "memory": lambda p: p["memory_percent"],
    "rss": lambda p: p["rss_bytes"],
    "pid": lambda p: p["pid"],
    "name": lambda p: (p["name"] or "").lower(),
}


@router.get("")
async def list_processes(
    limit: int = Query(default=50, ge=10, le=500),
    search: str = Query(default=""),
    user: str = Query(default=""),
    sort: str = Query(default="cpu", pattern="^(cpu|memory|rss|pid|name)$"),
    order: str = Query(default="desc", pattern="^(asc|desc)$"),
    _: User = Depends(require_permission("processes:read")),
) -> list[dict]:
    procs = collect_processes()

    # Cross-reference the listening sockets owned by each process so the table
    # can show which ports a daemon exposes without a second lookup.
    ports_by_pid: dict[int, list[int]] = {}
    try:
        for port in await collect_listening_ports_privileged(get_node_executor()):
            if port.get("pid"):
                ports_by_pid.setdefault(port["pid"], []).append(port["port"])
    except Exception:
        ports_by_pid = {}

    for p in procs:
        p["listening_ports"] = sorted(ports_by_pid.get(p["pid"], []))

    if search.strip():
        q = search.strip().lower()
        procs = [
            p
            for p in procs
            if q in p["name"].lower()
            or q in p["cmdline"].lower()
            or q in str(p["pid"])
            or q in p["username"].lower()
            or any(str(port) == q for port in p["listening_ports"])
        ]
    if user.strip():
        u = user.strip().lower()
        procs = [p for p in procs if p["username"].lower() == u]

    key = SORT_FIELDS[sort]
    procs.sort(key=key, reverse=order == "desc")
    return procs[:limit]


@router.get("/summary")
async def get_process_summary(_: User = Depends(require_permission("processes:read"))) -> dict:
    """Aggregated process statistics used by the dashboard overview."""
    procs = collect_processes()
    if not procs:
        return {
            "total": 0,
            "threads": 0,
            "top_cpu": [],
            "top_memory": [],
            "users": [],
            "listening_ports": 0,
        }

    by_cpu = sorted(procs, key=lambda p: (p["cpu_percent"], p["memory_percent"]), reverse=True)[:5]
    by_memory = sorted(procs, key=lambda p: (p["memory_percent"], p["rss_bytes"]), reverse=True)[:5]

    user_counts: dict[str, int] = {}
    for p in procs:
        user_counts[p["username"]] = user_counts.get(p["username"], 0) + 1

    listening = await collect_listening_ports_privileged(get_node_executor())

    return {
        "total": len(procs),
        "threads": sum(p["num_threads"] for p in procs),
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
        "users": [
            {"username": name, "count": count}
            for name, count in sorted(user_counts.items(), key=lambda kv: kv[1], reverse=True)
        ],
        "listening_ports": len(listening),
    }


@router.get("/ports")
async def list_listening_ports(_: User = Depends(require_permission("processes:read"))) -> list[dict]:
    return await collect_listening_ports_privileged(get_node_executor())


@router.get("/{pid}")
async def get_process_detail(pid: int, _: User = Depends(require_permission("processes:read"))) -> dict:
    """Detailed snapshot of a single process (executable, cwd, threads, files, sockets)."""
    if pid <= 0:
        raise HTTPException(status_code=400, detail="Invalid PID")
    try:
        proc = psutil.Process(pid)
        with proc.oneshot():
            mem = proc.memory_info()
            try:
                cpu_times = proc.cpu_times()
                cpu = {
                    "user_seconds": round(cpu_times.user, 2),
                    "system_seconds": round(cpu_times.system, 2),
                    "total_seconds": round(cpu_times.user + cpu_times.system, 2),
                }
            except (psutil.AccessDenied, OSError):
                cpu = {}
            try:
                open_files = [f.path for f in proc.open_files()][:25]
            except (psutil.AccessDenied, OSError):
                open_files = []
            try:
                connections = [
                    {
                        "family": c.family.name,
                        "type": c.type.name,
                        "local": f"{c.laddr.ip}:{c.laddr.port}" if c.laddr else "",
                        "remote": f"{c.raddr.ip}:{c.raddr.port}" if c.raddr else "",
                        "status": c.status,
                    }
                    for c in proc.net_connections()
                ][:25]
            except (psutil.AccessDenied, OSError):
                connections = []
            try:
                cwd = proc.cwd()
            except (psutil.AccessDenied, OSError):
                cwd = ""
            try:
                exe = proc.exe()
            except (psutil.AccessDenied, OSError):
                exe = ""
            try:
                num_fds = proc.num_fds()
            except (psutil.AccessDenied, OSError):
                num_fds = 0

            return {
                "pid": pid,
                "ppid": proc.ppid(),
                "name": proc.name(),
                "username": proc.username(),
                "status": proc.status(),
                "cmdline": " ".join(proc.cmdline()),
                "exe": exe,
                "cwd": cwd,
                "create_time": proc.create_time(),
                "cpu_percent": proc.cpu_percent(None),
                "memory_percent": proc.memory_percent(),
                "rss_bytes": mem.rss,
                "vms_bytes": mem.vms,
                "num_threads": proc.num_threads(),
                "num_fds": num_fds,
                "nice": proc.nice(),
                "cpu": cpu,
                "open_files": open_files,
                "connections": connections,
            }
    except psutil.NoSuchProcess as exc:
        raise HTTPException(status_code=404, detail="Process not found") from exc
    except psutil.AccessDenied as exc:
        raise HTTPException(status_code=403, detail="Permission denied reading process") from exc


@router.post("/{pid}/kill")
async def kill_process(
    pid: int,
    request: Request,
    actor: User = Depends(require_permission("processes:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    if pid <= 1:
        raise HTTPException(status_code=400, detail="Refusing to terminate PID <= 1")
    try:
        proc = psutil.Process(pid)
        name = proc.name()
        proc.terminate()
    except psutil.NoSuchProcess as exc:
        raise HTTPException(status_code=404, detail="Process not found") from exc
    except psutil.AccessDenied as exc:
        raise HTTPException(status_code=403, detail="Permission denied terminating process") from exc

    await record_audit_event(
        db, actor=actor, request=request, permission="processes:write", action="kill_process", target_resource=f"pid:{pid}:{name}"
    )
    await db.commit()
    return {"terminated": True, "pid": pid, "name": name}

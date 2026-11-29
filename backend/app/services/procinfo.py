"""Shared host process introspection helpers (psutil).

Shared by the Task & Process Manager (`/api/v1/processes`) and the dashboard
summary (`/api/v1/system/dashboard`) so both surfaces report identical
process facts (PID, PPID, user, CPU, RSS, threads, command line, uptime).

Every attribute is read defensively: the panel worker runs unprivileged, so
individual `/proc` entries may be hidden by the kernel (AccessDenied) or may
disappear between two reads (NoSuchProcess / ZombieProcess).
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable, TypeVar

import psutil

T = TypeVar("T")

# Command lines can be very long (e.g. `java -jar ...`); the UI only needs a
# recognisable prefix, and the full string can contain inline secrets.
MAX_CMDLINE_CHARS = 240


def _safe(fn: Callable[[], T], default: T | None = None) -> T | None:
    try:
        return fn()
    except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied, OSError):
        return default


def _truncate_cmdline(cmdline: list[str] | None) -> str:
    if not cmdline:
        return ""
    text = " ".join(cmdline)
    if len(text) > MAX_CMDLINE_CHARS:
        text = text[: MAX_CMDLINE_CHARS - 1] + "…"
    return text


def collect_processes(limit: int | None = None) -> list[dict[str, Any]]:
    """Return process snapshots sorted by CPU usage (then memory) descending."""
    now = time.time()
    procs: list[dict[str, Any]] = []

    for proc in psutil.process_iter():
        info = _safe(proc.as_dict, {}) or {}
        pid = info.get("pid")
        if pid is None:
            continue

        rss = 0
        mem_info = _safe(proc.memory_info)
        if mem_info is not None:
            rss = int(mem_info.rss)

        create_time = _safe(proc.create_time)
        procs.append(
            {
                "pid": pid,
                "ppid": info.get("ppid"),
                "name": info.get("name") or "-",
                "username": info.get("username") or "-",
                "cpu_percent": round(float(info.get("cpu_percent") or 0.0), 2),
                "memory_percent": round(float(info.get("memory_percent") or 0.0), 2),
                "rss_bytes": rss,
                "num_threads": int(info.get("num_threads") or 0),
                "status": info.get("status") or "unknown",
                "cmdline": _truncate_cmdline(_safe(proc.cmdline, [])),
                "started_at": create_time,
                "uptime_seconds": int(now - create_time) if create_time else None,
            }
        )

    procs.sort(key=lambda p: (p["cpu_percent"], p["memory_percent"]), reverse=True)
    return procs[:limit] if limit else procs


def collect_listening_ports() -> list[dict[str, Any]]:
    """Return TCP listening sockets with the owning process name (when visible)."""
    ports: list[dict[str, Any]] = []
    try:
        connections = psutil.net_connections(kind="inet")
    except (psutil.AccessDenied, OSError):
        return ports

    for conn in connections:
        if conn.status != "LISTEN" or not conn.laddr:
            continue
        name = ""
        username = ""
        if conn.pid:
            try:
                p = psutil.Process(conn.pid)
                name = _safe(p.name, "") or ""
                username = _safe(p.username, "") or ""
            except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied):
                pass
        ports.append(
            {
                "ip": conn.laddr.ip,
                "port": conn.laddr.port,
                "pid": conn.pid,
                "family": "IPv6" if conn.family.name == "AF_INET6" else "IPv4",
                "process": name,
                "username": username,
            }
        )
    return sorted(ports, key=lambda x: x["port"])


_SS_PROCESS_RE = re.compile(r'\("([^"]+)",pid=(\d+)')


def parse_ss_listening(stdout: str) -> list[dict[str, Any]]:
    """Parse `ss -H -ltnp` output into the same shape as `collect_listening_ports`.

    The privileged daemon can read every socket owner, so this is the only way
    to attribute ports held by other users' daemons (nginx, mariadbd, ...).
    """
    rows: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        # `ss -H -ltnp` columns: State Recv-Q Send-Q Local Peer [users:(...)]
        local = parts[3]
        if ":" not in local:
            continue
        host, _, port_str = local.rpartition(":")
        try:
            port = int(port_str)
        except ValueError:
            continue

        host = host.strip("[]")
        if "%" in host:
            host = host.split("%", 1)[0]
        family = "IPv6" if ":" in host else "IPv4"

        pid: int | None = None
        process = ""
        if "users:" in line:
            match = _SS_PROCESS_RE.search(line)
            if match:
                process = match.group(1)
                try:
                    pid = int(match.group(2))
                except ValueError:
                    pid = None

        rows.append(
            {
                "ip": host or "*",
                "port": port,
                "pid": pid,
                "family": family,
                "process": process,
                "username": "",
            }
        )
    return sorted(rows, key=lambda x: x["port"])


async def collect_listening_ports_privileged(executor) -> list[dict[str, Any]]:
    """Listening sockets with owning process, resolved through the root daemon.

    Falls back to the unprivileged psutil scan when the daemon is unavailable
    (e.g. mock executor in tests); in that case sockets owned by other users
    simply have no PID attached.
    """
    try:
        res = await executor.run_command(["/usr/bin/ss", "-H", "-ltnp"], timeout=30)
    except Exception:
        res = None

    if res is not None and res.ok and res.stdout.strip():
        parsed = parse_ss_listening(res.stdout)
        if parsed:
            return parsed

    return collect_listening_ports()

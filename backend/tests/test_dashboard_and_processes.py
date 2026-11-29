"""Tests for the enriched dashboard summary and the process manager endpoints."""
from __future__ import annotations

import psutil
from httpx import AsyncClient

from app.services.procinfo import parse_ss_listening


def test_parse_ss_listening_output():
    sample = (
        'LISTEN 0      4096   127.0.0.1:5432      0.0.0.0:*    users:(("postgres",pid=21236,fd=6))\n'
        'LISTEN 0      2048         [::]:8443        [::]:*    users:(("uvicorn",pid=94156,fd=15))\n'
        'LISTEN 0      511      127.0.0.53%lo:53        0.0.0.0:*    users:(("systemd-resolve",pid=210,fd=19))\n'
    )
    rows = parse_ss_listening(sample)
    assert len(rows) == 3
    assert rows[0]["port"] == 53
    assert rows[0]["ip"] == "127.0.0.53"
    assert rows[0]["process"] == "systemd-resolve"
    assert rows[0]["pid"] == 210
    assert rows[1]["port"] == 5432
    assert rows[1]["process"] == "postgres"
    assert rows[2]["port"] == 8443
    assert rows[2]["family"] == "IPv6"


def test_parse_ss_listening_ignores_unowned_sockets():
    rows = parse_ss_listening("LISTEN 0      128    0.0.0.0:22    0.0.0.0:*\n")
    assert len(rows) == 1
    assert rows[0]["pid"] is None
    assert rows[0]["process"] == ""


def test_daemon_rejects_unsupported_ss_invocations():
    from daemon.nexopanel_daemon import _validate_ss

    assert _validate_ss(["-H", "-ltnp"]) is None
    assert _validate_ss(["-H", "-ltnup"]) is None
    # State-changing / filter / shell-capable forms must be rejected.
    assert _validate_ss(["-ltnp", "-K"]) is not None
    assert _validate_ss(["-ltnp"]) is not None
    assert _validate_ss(["-a"]) is not None
    assert _validate_ss(["-H", "-ltnp", "dst", "sport", "=", ":22"]) is not None


async def test_dashboard_summary_aggregates_counts_and_processes(
    client: AsyncClient, admin_headers: dict[str, str]
):
    # Seed a website + database so the summary has something to aggregate.
    site = await client.post(
        "/api/v1/sites",
        headers=admin_headers,
        json={"domain": "summary.example.com", "runtime_type": "static"},
    )
    assert site.status_code == 201

    res = await client.get("/api/v1/system/dashboard", headers=admin_headers)
    assert res.status_code == 200
    data = res.json()

    assert "counts" in data
    assert "processes" in data
    assert "telemetry" in data
    assert data["counts"]["websites"] >= 1
    assert data["counts"]["databases"] >= 0

    procs = data["processes"]
    assert procs["total"] > 0
    assert procs["threads"] > 0
    assert len(procs["top_cpu"]) <= 5
    assert len(procs["top_memory"]) <= 5
    assert "cpu_percent" in procs["top_cpu"][0]
    assert "rss_bytes" in procs["top_memory"][0]


async def test_dashboard_summary_hides_modules_without_permission(
    client: AsyncClient, admin_headers: dict[str, str]
):
    """A role holding only `dashboard:read` must not receive other module counts."""
    roles = (await client.get("/api/v1/rbac/roles", headers=admin_headers)).json()
    operator = next(r for r in roles if r["name"] == "Site Operator")

    create = await client.post(
        "/api/v1/rbac/users",
        headers=admin_headers,
        json={
            "username": "dashoperator",
            "email": "dashoperator@example.com",
            "password": "Password123!",
            "role_id": operator["id"],
        },
    )
    assert create.status_code == 201

    login = await client.post(
        "/api/v1/auth/login", json={"username": "dashoperator", "password": "Password123!"}
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    res = await client.get("/api/v1/system/dashboard", headers=headers)
    assert res.status_code == 200
    data = res.json()
    counts = data["counts"]

    # Site Operator holds websites:read / databases:read but has no FTP, mail,
    # cron, firewall or process privileges.
    assert "websites" in counts
    assert "databases" in counts
    assert "ftp_accounts" not in counts
    assert "mail_domains" not in counts
    assert "cron_jobs" not in counts
    assert "firewall_rules" not in counts
    # Without processes:read the process section must be omitted entirely.
    assert data["processes"] == {}


async def test_process_manager_exposes_filters_and_summary(
    client: AsyncClient, admin_headers: dict[str, str]
):
    listing = await client.get("/api/v1/processes?limit=50", headers=admin_headers)
    assert listing.status_code == 200
    procs = listing.json()
    assert len(procs) > 0

    first = procs[0]
    for key in ("pid", "ppid", "name", "username", "cpu_percent", "memory_percent", "rss_bytes", "num_threads", "status", "cmdline"):
        assert key in first

    # Search filter narrows the result set by name / command.
    search = await client.get(
        "/api/v1/processes?limit=50&search=python", headers=admin_headers
    )
    assert search.status_code == 200
    for p in search.json():
        assert "python" in (p["name"] + p["cmdline"] + p["username"]).lower()

    # Sorting by PID ascending must be monotonic.
    by_pid = await client.get(
        "/api/v1/processes?limit=50&sort=pid&order=asc", headers=admin_headers
    )
    pids = [p["pid"] for p in by_pid.json()]
    assert pids == sorted(pids)

    summary = await client.get("/api/v1/processes/summary", headers=admin_headers)
    assert summary.status_code == 200
    s = summary.json()
    assert s["total"] > 0
    assert s["listening_ports"] >= 0
    assert len(s["top_cpu"]) <= 5


async def test_process_ports_expose_owning_process(client: AsyncClient, admin_headers: dict[str, str]):
    res = await client.get("/api/v1/processes/ports", headers=admin_headers)
    assert res.status_code == 200
    for port in res.json():
        assert "port" in port
        assert "ip" in port
        assert "family" in port
        assert "process" in port


async def test_process_detail_endpoint(client: AsyncClient, admin_headers: dict[str, str]):
    pid = psutil.Process().pid
    res = await client.get(f"/api/v1/processes/{pid}", headers=admin_headers)
    assert res.status_code == 200
    detail = res.json()
    assert detail["pid"] == pid
    assert "cmdline" in detail
    assert "num_threads" in detail
    assert "rss_bytes" in detail

    missing = await client.get("/api/v1/processes/999999", headers=admin_headers)
    assert missing.status_code == 404

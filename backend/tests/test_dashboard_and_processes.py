"""Tests for the enriched dashboard summary and the process manager endpoints."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import psutil
from httpx import AsyncClient

import app.api.v1.system as system_api
from app.db.models import BackupJob, BackupManifest, SslCertificate
from app.db.session import get_db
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


# ---------------------------------------------------------------------------
# Enriched dashboard payload
# ---------------------------------------------------------------------------


async def _with_db(test_app, callback):
    """Run a callback against the same in-memory database as the API client."""
    generator = test_app.dependency_overrides[get_db]()
    session = await generator.__anext__()
    try:
        result = await callback(session)
        await session.commit()
        return result
    finally:
        await generator.aclose()


async def test_dashboard_exposes_live_telemetry_breakdown(
    client: AsyncClient, admin_headers: dict[str, str]
):
    res = await client.get("/api/v1/system/dashboard", headers=admin_headers)
    assert res.status_code == 200
    data = res.json()

    assert data["generated_at"]
    assert isinstance(data["alerts"], list)
    assert "websites" in data
    assert "ssl" in data
    assert "backups" in data

    telemetry = data["telemetry"]
    assert telemetry["cpu_cores"] >= 1
    assert telemetry["collected_at"]
    assert {"bytes_sent", "bytes_recv", "packets_sent", "packets_recv", "errors_in", "errors_out"} <= set(
        telemetry["network"]
    )
    assert {"total", "used", "available", "percent"} <= set(telemetry["memory"])
    assert {"total", "used", "free", "percent"} <= set(telemetry["disk"])
    assert isinstance(telemetry["disks"], list)
    for disk in telemetry["disks"]:
        assert {"device", "mountpoint", "fstype", "total", "used", "free", "percent"} <= set(disk)


async def test_dashboard_aggregates_websites_ssl_and_backups(
    client: AsyncClient, admin_headers: dict[str, str], test_app
):
    site = await client.post(
        "/api/v1/sites",
        headers=admin_headers,
        json={"domain": "dash-site.example.com", "runtime_type": "static"},
    )
    assert site.status_code == 201

    async def seed(db):
        now = datetime.now(timezone.utc)
        db.add_all(
            [
                SslCertificate(
                    domain="soon.example.com",
                    cert_path="/etc/letsencrypt/live/soon/fullchain.pem",
                    key_path="/etc/letsencrypt/live/soon/privkey.pem",
                    status="active",
                    expires_at=now + timedelta(days=3),
                ),
                SslCertificate(
                    domain="expired.example.com",
                    cert_path="/etc/letsencrypt/live/expired/fullchain.pem",
                    key_path="/etc/letsencrypt/live/expired/privkey.pem",
                    status="expired",
                    expires_at=now - timedelta(days=2),
                ),
                BackupJob(
                    name="nightly",
                    target_type="website",
                    target_identifier="dash-site.example.com",
                    is_enabled=True,
                ),
                BackupManifest(
                    target_type="website",
                    target_identifier="dash-site.example.com",
                    artifact_path="/var/backups/nightly.tar.gz",
                    checksum_sha256="a" * 64,
                    status="completed",
                ),
            ]
        )

    await _with_db(test_app, seed)

    res = await client.get("/api/v1/system/dashboard", headers=admin_headers)
    assert res.status_code == 200
    data = res.json()

    assert any(site["domain"] == "dash-site.example.com" for site in data["websites"])

    ssl = data["ssl"]
    assert ssl["total"] == 2
    assert ssl["active"] == 1
    assert ssl["expiring_count"] == 2
    assert ssl["expired_count"] == 1
    assert {item["domain"] for item in ssl["expiring"]} == {
        "soon.example.com",
        "expired.example.com",
    }
    ssl_alerts = [alert for alert in data["alerts"] if alert["module"] == "ssl"]
    assert any(alert["level"] == "critical" for alert in ssl_alerts)
    assert any(alert["level"] == "warning" for alert in ssl_alerts)

    backups = data["backups"]
    assert backups["jobs"] == 1
    assert backups["enabled_jobs"] == 1
    assert backups["last_status"] == "completed"
    assert backups["last_target"] == "dash-site.example.com"
    assert backups["last_created_at"]


async def test_dashboard_generates_capacity_alerts(
    client: AsyncClient, admin_headers: dict[str, str], monkeypatch
):
    def pressured_telemetry():
        return {
            "hostname": "test-host",
            "os": "Linux test",
            "arch": "x86_64",
            "uptime_seconds": 3600,
            "cpu_percent": 50.0,
            "cpu_cores": 2,
            "load_average": [5.0, 4.0, 3.0],
            "memory": {"total": 1000, "used": 930, "available": 70, "percent": 93.0},
            "swap": {"total": 1000, "used": 850, "free": 150, "percent": 85.0},
            "disk": {"total": 1000, "used": 850, "free": 150, "percent": 85.0},
            "disks": [
                {
                    "device": "/dev/vda1",
                    "mountpoint": "/",
                    "fstype": "ext4",
                    "total": 1000,
                    "used": 850,
                    "free": 150,
                    "percent": 85.0,
                },
                {
                    "device": "/dev/vdb1",
                    "mountpoint": "/data",
                    "fstype": "ext4",
                    "total": 1000,
                    "used": 920,
                    "free": 80,
                    "percent": 92.0,
                },
            ],
            "network": {
                "bytes_sent": 1,
                "bytes_recv": 2,
                "packets_sent": 3,
                "packets_recv": 4,
                "errors_in": 0,
                "errors_out": 0,
            },
            "collected_at": datetime.now(timezone.utc).isoformat(),
        }

    monkeypatch.setattr(system_api, "_collect_telemetry", pressured_telemetry)
    res = await client.get("/api/v1/system/dashboard", headers=admin_headers)
    assert res.status_code == 200
    alerts = res.json()["alerts"]

    titles = {(alert["level"], alert["title"]) for alert in alerts}
    assert ("critical", "Memory usage is critical") in titles
    assert ("warning", "Root disk is filling up") in titles
    assert ("critical", "Disk /data is almost full") in titles
    assert ("critical", "CPU load is saturated") in titles
    assert ("warning", "Swap usage is high") in titles


async def test_dashboard_with_only_dashboard_permission_omits_protected_sections(
    client: AsyncClient, admin_headers: dict[str, str]
):
    role = await client.post(
        "/api/v1/rbac/roles",
        headers=admin_headers,
        json={
            "name": "Dashboard Viewer",
            "description": "Only sees the health dashboard",
            "permissions": ["dashboard:read"],
        },
    )
    assert role.status_code == 201
    user = await client.post(
        "/api/v1/rbac/users",
        headers=admin_headers,
        json={
            "username": "dashboardviewer",
            "email": "dashboardviewer@example.com",
            "password": "Password123!",
            "role_id": role.json()["id"],
        },
    )
    assert user.status_code == 201
    login = await client.post(
        "/api/v1/auth/login",
        json={"username": "dashboardviewer", "password": "Password123!"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    res = await client.get("/api/v1/system/dashboard", headers=headers)
    assert res.status_code == 200
    data = res.json()
    assert data["counts"] == {}
    assert data["processes"] == {}
    assert "websites" not in data
    assert "ssl" not in data
    assert "backups" not in data
    assert "telemetry" in data
    assert "alerts" in data
    assert "generated_at" in data

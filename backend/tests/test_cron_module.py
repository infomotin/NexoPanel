"""Tests for the advanced Cron module (task editor, script library, logs)."""
from __future__ import annotations

import pytest
from httpx import AsyncClient

from app.services.cron import (
    DANGEROUS_COMMAND_NOTICE,
    build_schedule_expression,
    describe_schedule,
    scan_dangerous_commands,
)


# ---------------------------------------------------------------------------
# Schedule builder
# ---------------------------------------------------------------------------
def test_schedule_builder_covers_every_cycle():
    assert build_schedule_expression("minute", "01:30") == "* * * * *"
    assert build_schedule_expression("hour", "01:30") == "30 * * * *"
    assert build_schedule_expression("day", "01:30") == "30 1 * * *"
    assert build_schedule_expression("week", "02:15", week_days="1,3,5") == "15 2 * * 1,3,5"
    assert build_schedule_expression("month", "03:00", month_days="1,15") == "0 3 1,15 * *"


def test_schedule_builder_defaults_and_rejects_nonsense():
    # A week without a day selection falls back to Sunday.
    assert build_schedule_expression("week", "02:00") == "0 2 * * 0"
    assert build_schedule_expression("month", "03:00") == "0 3 1 * *"
    with pytest.raises(ValueError):
        build_schedule_expression("week", "02:00", week_days="9")
    with pytest.raises(ValueError):
        build_schedule_expression("month", "03:00", month_days="0")
    with pytest.raises(ValueError):
        build_schedule_expression("day", "25:00")
    with pytest.raises(ValueError):
        build_schedule_expression("yearly", "01:30")


def test_schedule_description_is_human_readable():
    assert describe_schedule("minute", "01:30") == "Every minute"
    assert describe_schedule("hour", "01:30") == "Hourly at 01:30"
    assert describe_schedule("day", "01:30") == "Daily at 01:30"
    assert "Mon" in describe_schedule("week", "01:30", week_days="1")
    assert "Monthly" in describe_schedule("month", "01:30", month_days="5")


# ---------------------------------------------------------------------------
# Dangerous command scanner
# ---------------------------------------------------------------------------
def test_dangerous_command_scanner_flags_host_destroying_commands():
    assert "shutdown" in scan_dangerous_commands("shutdown -h now")
    assert any(item.startswith("mkfs") for item in scan_dangerous_commands("mkfs.ext4 /dev/sda1"))
    assert "mke2fs" in scan_dangerous_commands("/sbin/mke2fs /dev/sda")
    assert "passwd" in scan_dangerous_commands("passwd root")
    assert "chpasswd" in scan_dangerous_commands("chpasswd")
    assert "--stdin" in scan_dangerous_commands("useradd --stdin tester")
    assert "init 0" in scan_dangerous_commands("/sbin/init 0")


def test_dangerous_command_scanner_ignores_ordinary_scripts():
    assert scan_dangerous_commands("systemctl restart nginx") == []
    assert scan_dangerous_commands("# passwd is not used here") == []
    assert scan_dangerous_commands("echo 'please passwd the user'") == []
    assert scan_dangerous_commands("df -h && free -m") == []


# ---------------------------------------------------------------------------
# Task CRUD
# ---------------------------------------------------------------------------
async def test_create_advanced_task(client: AsyncClient, admin_headers: dict[str, str]):
    response = await client.post(
        "/api/v1/cron",
        headers=admin_headers,
        json={
            "name": "Nightly Nginx Restart",
            "job_type": "shell",
            "schedule_type": "day",
            "schedule_time": "01:30",
            "execute_user": "root",
            "script_type": "bash",
            "script_content": "#!/bin/bash\nsystemctl restart nginx\n",
            "multiple_executions": True,
            "category": "system",
            "remark": "restart the web server",
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["schedule"] == "30 1 * * *"
    assert body["schedule_description"] == "Daily at 01:30"
    assert body["execute_user"] == "root"
    assert body["multiple_executions"] is True
    assert body["run_count"] == 0
    assert body["is_enabled"] is True


async def test_task_with_dangerous_script_is_refused(client: AsyncClient, admin_headers: dict[str, str]):
    response = await client.post(
        "/api/v1/cron",
        headers=admin_headers,
        json={
            "name": "Dangerous Task",
            "job_type": "shell",
            "script_type": "bash",
            "script_content": "shutdown -h now\n",
        },
    )
    assert response.status_code == 422
    assert "shutdown" in response.json()["detail"]


async def test_task_run_records_log_and_run_count(client: AsyncClient, admin_headers: dict[str, str]):
    created = await client.post(
        "/api/v1/cron",
        headers=admin_headers,
        json={
            "name": "Health Probe",
            "job_type": "shell",
            "schedule_type": "minute",
            "execute_user": "nexopanel",
            "script_content": "echo healthy\n",
        },
    )
    assert created.status_code == 201
    job_id = created.json()["id"]

    run = await client.post(f"/api/v1/cron/{job_id}/run", headers=admin_headers)
    assert run.status_code == 200
    assert run.json()["status"] == "success"
    assert run.json()["run_count"] == 1

    logs = (await client.get(f"/api/v1/cron/{job_id}/logs", headers=admin_headers)).json()
    assert len(logs) == 1
    assert logs[0]["task_name"] == "Health Probe"
    assert logs[0]["status"] == "success"
    assert logs[0]["trigger"] == "manual"

    listed = (await client.get("/api/v1/cron", headers=admin_headers)).json()
    entry = next(item for item in listed if item["id"] == job_id)
    assert entry["run_count"] == 1
    assert entry["last_status"] == "success"


async def test_task_update_toggles_and_deletes(client: AsyncClient, admin_headers: dict[str, str]):
    created = await client.post(
        "/api/v1/cron",
        headers=admin_headers,
        json={
            "name": "Weekly Report",
            "job_type": "shell",
            "schedule_type": "week",
            "schedule_time": "02:00",
            "week_days": "1,5",
            "execute_user": "www-data",
            "script_content": "echo report\n",
        },
    )
    job_id = created.json()["id"]
    assert created.json()["schedule"] == "0 2 * * 1,5"

    updated = await client.put(
        f"/api/v1/cron/{job_id}",
        headers=admin_headers,
        json={"schedule_type": "month", "month_days": "3", "schedule_time": "04:15", "remark": "changed"},
    )
    assert updated.status_code == 200
    assert updated.json()["schedule"] == "15 4 3 * *"
    assert updated.json()["remark"] == "changed"
    # Untouched fields survive a partial update.
    assert updated.json()["execute_user"] == "www-data"
    assert updated.json()["script_content"] == "echo report\n"

    toggled = await client.post(f"/api/v1/cron/{job_id}/toggle", headers=admin_headers)
    assert toggled.json()["is_enabled"] is False

    deleted = await client.delete(f"/api/v1/cron/{job_id}", headers=admin_headers)
    assert deleted.status_code == 200
    assert (await client.get(f"/api/v1/cron/{job_id}", headers=admin_headers)).status_code == 404


async def test_task_list_filters(client: AsyncClient, admin_headers: dict[str, str]):
    await client.post(
        "/api/v1/cron",
        headers=admin_headers,
        json={
            "name": "Alpha Cleanup",
            "job_type": "shell",
            "category": "cleanup",
            "script_content": "echo alpha\n",
        },
    )
    await client.post(
        "/api/v1/cron",
        headers=admin_headers,
        json={
            "name": "Beta Cleanup",
            "job_type": "shell",
            "category": "maintenance",
            "script_content": "echo beta\n",
        },
    )

    by_name = (await client.get("/api/v1/cron?search=Alpha", headers=admin_headers)).json()
    assert len(by_name) == 1
    assert by_name[0]["name"] == "Alpha Cleanup"

    by_category = (await client.get("/api/v1/cron?category=maintenance", headers=admin_headers)).json()
    assert [item["name"] for item in by_category] == ["Beta Cleanup"]


async def test_legacy_cron_expression_is_still_accepted(client: AsyncClient, admin_headers: dict[str, str]):
    response = await client.post(
        "/api/v1/cron",
        headers=admin_headers,
        json={
            "name": "Legacy Task",
            "job_type": "log_rotate",
            "schedule": "0 2 * * *",
            "command_or_target": "nginx",
        },
    )
    assert response.status_code == 201
    assert response.json()["schedule"] == "0 2 * * *"


async def test_cron_meta_exposes_editor_configuration(client: AsyncClient, admin_headers: dict[str, str]):
    meta = (await client.get("/api/v1/cron/meta", headers=admin_headers)).json()
    assert meta["dangerous_command_notice"] == DANGEROUS_COMMAND_NOTICE
    assert "root" in meta["execute_users"]
    assert "minute" in meta["schedule_types"]
    assert "counts" in meta


# ---------------------------------------------------------------------------
# Script library
# ---------------------------------------------------------------------------
async def test_script_library_is_seeded(client: AsyncClient, admin_headers: dict[str, str]):
    scripts = (await client.get("/api/v1/cron/scripts", headers=admin_headers)).json()
    names = {script["name"] for script in scripts}
    assert "Restart Nginx" in names
    assert "Get MySQL Memory Usage" in names

    nginx = next(script for script in scripts if script["name"] == "Restart Nginx")
    assert nginx["script_type"] == "bash"
    assert nginx["return_type"] == "string"
    assert nginx["is_builtin"] is True

    meter = next(script for script in scripts if script["name"] == "Get Nginx Memory Usage")
    assert meter["script_type"] == "python"
    assert meter["return_type"] == "float"


async def test_script_library_crud(client: AsyncClient, admin_headers: dict[str, str]):
    created = await client.post(
        "/api/v1/cron/scripts",
        headers=admin_headers,
        json={
            "name": "Disk Usage Probe",
            "script_type": "bash",
            "return_type": "string",
            "remark": "prints df output",
            "content": "#!/bin/bash\ndf -h /\n",
        },
    )
    assert created.status_code == 201
    script_id = created.json()["id"]

    updated = await client.put(
        f"/api/v1/cron/scripts/{script_id}",
        headers=admin_headers,
        json={"remark": "updated"},
    )
    assert updated.status_code == 200
    assert updated.json()["remark"] == "updated"

    run = await client.post(f"/api/v1/cron/scripts/{script_id}/run", headers=admin_headers)
    assert run.status_code == 200
    assert run.json()["status"] == "success"

    logs = (await client.get("/api/v1/cron/logs", headers=admin_headers)).json()
    assert any(entry["script_id"] == script_id for entry in logs)

    deleted = await client.delete(f"/api/v1/cron/scripts/{script_id}", headers=admin_headers)
    assert deleted.status_code == 200
    assert (await client.get("/api/v1/cron/scripts", headers=admin_headers)).json() is not None


async def test_script_with_dangerous_content_is_refused(client: AsyncClient, admin_headers: dict[str, str]):
    response = await client.post(
        "/api/v1/cron/scripts",
        headers=admin_headers,
        json={
            "name": "Wipe Disk",
            "script_type": "bash",
            "content": "mkfs.ext4 /dev/sda1\n",
        },
    )
    assert response.status_code == 422


async def test_task_can_reference_a_library_script(client: AsyncClient, admin_headers: dict[str, str]):
    script = await client.post(
        "/api/v1/cron/scripts",
        headers=admin_headers,
        json={
            "name": "Memory Snapshot",
            "script_type": "bash",
            "content": "#!/bin/bash\nfree -m\n",
        },
    )
    script_id = script.json()["id"]

    task = await client.post(
        "/api/v1/cron",
        headers=admin_headers,
        json={
            "name": "Memory Task",
            "job_type": "shell",
            "schedule_type": "hour",
            "script_id": script_id,
        },
    )
    assert task.status_code == 201
    assert task.json()["script_id"] == script_id
    assert "free -m" in task.json()["script_content"]


# ---------------------------------------------------------------------------
# Import / export
# ---------------------------------------------------------------------------
async def test_export_and_import_round_trip(client: AsyncClient, admin_headers: dict[str, str]):
    await client.post(
        "/api/v1/cron",
        headers=admin_headers,
        json={
            "name": "Exported Task",
            "job_type": "shell",
            "schedule_type": "week",
            "schedule_time": "03:20",
            "week_days": "2",
            "execute_user": "root",
            "script_content": "echo exported\n",
            "remark": "keep me",
        },
    )

    exported = (await client.get("/api/v1/cron/export", headers=admin_headers)).json()
    assert exported["version"] == 1
    assert any(task["name"] == "Exported Task" for task in exported["tasks"])
    assert exported["scripts"]

    imported = await client.post(
        "/api/v1/cron/import",
        headers=admin_headers,
        json={
            "tasks": [
                {
                    "name": "Imported Task",
                    "job_type": "shell",
                    "schedule_type": "day",
                    "schedule_time": "05:00",
                    "execute_user": "root",
                    "script_content": "echo imported\n",
                }
            ],
            "scripts": [
                {"name": "Imported Script", "script_type": "bash", "content": "echo script\n"}
            ],
        },
    )
    assert imported.status_code == 201
    assert imported.json()["imported_tasks"] == 1
    assert imported.json()["imported_scripts"] == 1

    names = {item["name"] for item in (await client.get("/api/v1/cron", headers=admin_headers)).json()}
    assert "Imported Task" in names


async def test_import_refuses_dangerous_tasks(client: AsyncClient, admin_headers: dict[str, str]):
    response = await client.post(
        "/api/v1/cron/import",
        headers=admin_headers,
        json={
            "tasks": [
                {"name": "Bad Task", "job_type": "shell", "script_content": "shutdown now\n"}
            ]
        },
    )
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# Permissions
# ---------------------------------------------------------------------------
async def test_cron_requires_permission(client: AsyncClient):
    response = await client.get("/api/v1/cron")
    assert response.status_code == 401
    response = await client.get("/api/v1/cron/scripts")
    assert response.status_code == 401

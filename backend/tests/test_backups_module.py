"""Tests for the backup module: jobs, scheduling, retention, verify, restore."""
from __future__ import annotations

from pathlib import Path

from httpx import AsyncClient

from app.core.config import settings
from app.db.models import BackupJob
from app.services import scheduler


async def test_overview_targets_and_job_lifecycle(
    client: AsyncClient, admin_headers: dict[str, str]
):
    site_dir = settings.WEB_ROOT_BASE / "shop.example.com"
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "index.html").write_text("shop", encoding="utf-8")

    targets = (await client.get("/api/v1/backups/targets", headers=admin_headers)).json()
    assert any(w["identifier"] == "shop.example.com" for w in targets["websites"])
    assert "databases" in targets and "mail" in targets

    overview = (await client.get("/api/v1/backups/overview", headers=admin_headers)).json()
    assert overview["counts"]["manifests"] == 0
    assert overview["storage"]["path"] == str(settings.BACKUP_DIR)
    assert overview["retention"]["days"] >= 0

    bad_cron = await client.post(
        "/api/v1/backups/jobs",
        headers=admin_headers,
        json={
            "name": "Bad schedule",
            "target_type": "website",
            "target_identifier": "shop.example.com",
            "cron_expression": "not a cron",
        },
    )
    assert bad_cron.status_code == 422

    bad_target = await client.post(
        "/api/v1/backups/jobs",
        headers=admin_headers,
        json={
            "name": "Traversal",
            "target_type": "website",
            "target_identifier": "../etc",
            "cron_expression": "0 2 * * *",
        },
    )
    assert bad_target.status_code == 422

    created = await client.post(
        "/api/v1/backups/jobs",
        headers=admin_headers,
        json={
            "name": "Nightly shop",
            "target_type": "website",
            "target_identifier": "shop.example.com",
            "cron_expression": "0 2 * * *",
            "retention_count": 3,
            "is_enabled": True,
        },
    )
    assert created.status_code == 201, created.text
    job = created.json()
    assert job["cron_expression"] == "0 2 * * *"
    assert job["target_type_label"] == "Website files"
    assert job["last_status"] is None

    listed = (await client.get("/api/v1/backups/jobs", headers=admin_headers)).json()
    assert [entry["id"] for entry in listed] == [job["id"]]

    updated = await client.put(
        f"/api/v1/backups/jobs/{job['id']}",
        headers=admin_headers,
        json={
            "name": "Nightly shop (paused)",
            "cron_expression": "30 3 * * 1",
            "retention_count": 5,
            "is_enabled": False,
        },
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["name"] == "Nightly shop (paused)"
    assert body["cron_expression"] == "30 3 * * 1"
    assert body["retention_count"] == 5
    assert body["is_enabled"] is False
    assert body["target_identifier"] == "shop.example.com"

    deleted = await client.delete(
        f"/api/v1/backups/jobs/{job['id']}", headers=admin_headers
    )
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    assert (await client.get("/api/v1/backups/jobs", headers=admin_headers)).json() == []


async def test_job_run_retention_verify_download_and_delete(
    client: AsyncClient, admin_headers: dict[str, str]
):
    site_dir = settings.WEB_ROOT_BASE / "retention.example.com"
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "index.html").write_text("hello", encoding="utf-8")

    job = (
        await client.post(
            "/api/v1/backups/jobs",
            headers=admin_headers,
            json={
                "name": "Retained site",
                "target_type": "website",
                "target_identifier": "retention.example.com",
                "cron_expression": "0 1 * * *",
                "retention_count": 2,
            },
        )
    ).json()

    runs = []
    for _ in range(3):
        response = await client.post(
            f"/api/v1/backups/jobs/{job['id']}/run", headers=admin_headers
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "completed"
        runs.append(response.json())

    # Only the two newest archives of the job survive the retention policy.
    manifests = (
        await client.get("/api/v1/backups/manifests", headers=admin_headers)
    ).json()
    job_manifests = [m for m in manifests if m["job_id"] == job["id"]]
    assert len(job_manifests) == 2
    assert {m["id"] for m in job_manifests} == {runs[1]["id"], runs[2]["id"]}
    assert not Path(runs[0]["artifact_path"]).exists()

    jobs = (await client.get("/api/v1/backups/jobs", headers=admin_headers)).json()
    entry = next(j for j in jobs if j["id"] == job["id"])
    assert entry["backup_count"] == 2
    assert entry["last_status"] == "completed"
    assert entry["last_run_at"]

    latest_id = runs[-1]["id"]
    verified = await client.post(
        f"/api/v1/backups/manifests/{latest_id}/verify", headers=admin_headers
    )
    assert verified.status_code == 200
    assert verified.json()["valid"] is True
    assert verified.json()["checksum_ok"] is True
    assert verified.json()["files"] >= 1

    download = await client.get(
        f"/api/v1/backups/manifests/{latest_id}/download", headers=admin_headers
    )
    assert download.status_code == 200
    assert download.content[:2] == b"\x1f\x8b"
    assert "attachment" in download.headers["content-disposition"]

    # A tampered archive fails verification and is refused by restore.
    artifact = Path(runs[-1]["artifact_path"])
    artifact.write_bytes(b"tampered")
    tampered = await client.post(
        f"/api/v1/backups/manifests/{latest_id}/verify", headers=admin_headers
    )
    assert tampered.status_code == 200
    assert tampered.json()["valid"] is False
    assert tampered.json()["checksum_ok"] is False
    refused = await client.post(
        f"/api/v1/backups/manifests/{latest_id}/restore", headers=admin_headers
    )
    assert refused.status_code == 409

    removed = await client.delete(
        f"/api/v1/backups/manifests/{latest_id}", headers=admin_headers
    )
    assert removed.status_code == 200
    assert removed.json()["artifact_deleted"] is True
    assert not artifact.exists()

    # Deleting the schedule keeps the remaining history and its archives.
    remaining = (
        await client.get("/api/v1/backups/manifests", headers=admin_headers)
    ).json()
    assert len(remaining) == 1
    remaining_artifact = Path(remaining[0]["artifact_path"])
    deleted_job = await client.delete(
        f"/api/v1/backups/jobs/{job['id']}", headers=admin_headers
    )
    assert deleted_job.status_code == 200
    after = (
        await client.get("/api/v1/backups/manifests", headers=admin_headers)
    ).json()
    assert len(after) == 1
    assert after[0]["id"] == remaining[0]["id"]
    assert after[0]["job_id"] is None
    assert after[0]["job_name"] is None
    assert remaining_artifact.is_file()


async def test_failed_job_records_manifest_and_cannot_restore(
    client: AsyncClient, admin_headers: dict[str, str], monkeypatch
):
    job = (
        await client.post(
            "/api/v1/backups/jobs",
            headers=admin_headers,
            json={
                "name": "Failing job",
                "target_type": "website",
                "target_identifier": "broken.example.com",
                "cron_expression": "0 4 * * *",
                "retention_count": 2,
            },
        )
    ).json()

    async def _boom(*args, **kwargs):
        raise RuntimeError("disk is full")

    monkeypatch.setattr("app.services.backups.create_backup_archive", _boom)
    failed = await client.post(
        f"/api/v1/backups/jobs/{job['id']}/run", headers=admin_headers
    )
    assert failed.status_code == 200
    body = failed.json()
    assert body["status"] == "failed"
    assert "disk is full" in body["error_message"]
    assert body["file_exists"] is False

    restore = await client.post(
        f"/api/v1/backups/manifests/{body['id']}/restore", headers=admin_headers
    )
    assert restore.status_code == 400


async def test_manual_restore_mail_and_prune(
    client: AsyncClient,
    admin_headers: dict[str, str],
    tmp_path: Path,
    monkeypatch,
):
    mail_root = tmp_path / "mail"
    monkeypatch.setattr(settings, "MAIL_DIR_BASE", mail_root)
    domain_dir = mail_root / "mail.example.com"
    domain_dir.mkdir(parents=True, exist_ok=True)
    (domain_dir / "mail.txt").write_text("original mail", encoding="utf-8")

    run = await client.post(
        "/api/v1/backups/run",
        headers=admin_headers,
        json={"target_type": "mail", "target_identifier": "mail.example.com"},
    )
    assert run.status_code == 201, run.text
    manifest_id = run.json()["id"]

    (domain_dir / "mail.txt").write_text("changed mail", encoding="utf-8")
    restore = await client.post(
        f"/api/v1/backups/manifests/{manifest_id}/restore", headers=admin_headers
    )
    assert restore.status_code == 200, restore.text
    assert (domain_dir / "mail.txt").read_text(encoding="utf-8") == "original mail"

    await client.post(
        "/api/v1/system/settings/batch",
        headers=admin_headers,
        json={"settings": {"backup_retention_days": "0"}},
    )
    pruned = await client.post("/api/v1/backups/prune", headers=admin_headers)
    assert pruned.status_code == 200, pruned.text
    result = pruned.json()
    assert result["ok"] is True
    assert result["removed_manifests"] >= 1
    assert (await client.get("/api/v1/backups/manifests", headers=admin_headers)).json() == []


def test_scheduler_registers_and_removes_backup_jobs(monkeypatch):
    class FakeScheduler:
        def __init__(self):
            self.jobs: dict[str, dict] = {}

        def add_job(self, func, trigger, **kwargs):
            self.jobs[kwargs["id"]] = {"func": func, "trigger": trigger, **kwargs}

        def remove_job(self, job_id):
            self.jobs.pop(job_id, None)

    fake = FakeScheduler()
    monkeypatch.setattr(scheduler, "_scheduler", fake)

    job = BackupJob(
        id=11,
        name="Hourly site",
        target_type="website",
        target_identifier="shop.example.com",
        cron_expression="0 * * * *",
        retention_count=4,
        is_enabled=True,
    )
    assert scheduler.schedule_backup_job(job) is True
    assert "backup-job-11" in fake.jobs
    assert fake.jobs["backup-job-11"]["args"] == [11]

    scheduler.unschedule_backup_job(11)
    assert "backup-job-11" not in fake.jobs

    job.is_enabled = False
    assert scheduler.schedule_backup_job(job) is False

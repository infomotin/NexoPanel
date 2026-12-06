"""End-to-end tests for the automated deployment review/approval workflow."""
from __future__ import annotations

import io
import json
import zipfile

import pytest
import yaml
from httpx import AsyncClient

from app.core.config import settings
from app.services.deployment_runtime import CommandResult, MockDeploymentRuntime


class _RecordingRuntime(MockDeploymentRuntime):
    """Mock runtime that records the Compose calls it receives."""

    def __init__(self, fail_on: str = "") -> None:
        self.calls: list[list[str]] = []
        self.projects: list[str] = []
        self.fail_on = fail_on

    async def compose(
        self,
        compose_file,
        arguments,
        *,
        project_name,
        cwd=None,
        env=None,
        timeout=None,
        on_output=None,
    ) -> CommandResult:
        call = [str(item) for item in arguments]
        self.calls.append(call)
        self.projects.append(str(project_name))
        if self.fail_on and call and call[0] == self.fail_on:
            return CommandResult(returncode=1, stdout="", stderr="mock failure")
        return CommandResult(returncode=0, stdout="[mock-docker] ok", stderr="")


class _FailingTeardownRuntime(_RecordingRuntime):
    """Mock runtime whose ``compose down`` always fails."""

    def __init__(self) -> None:
        super().__init__(fail_on="down")


def _application_archive() -> bytes:
    manifest = json.dumps(
        {
            "name": "sample-app",
            "scripts": {"build": "vite build", "start": "node server.js"},
            "engines": {"node": ">=20.11"},
            "dependencies": {"express": "^4.0.0"},
        }
    ).encode("utf-8")
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("package.json", manifest)
        archive.writestr("package-lock.json", "{}")
        archive.writestr("server.js", "console.log('ready')")
    return output.getvalue()


def _laravel_rust_archive() -> bytes:
    cargo_manifest = """[package]
name = "laravel-app"
version = "0.1.0"
edition = "2021"
rust-version = "1.99"

[dependencies]
laravel-rust = { version = "1.0", features = ["database-postgres"] }
"""
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("Cargo.toml", cargo_manifest)
        archive.writestr("Cargo.lock", "# lockfile\n")
        archive.writestr(
            "rust-toolchain.toml",
            '[toolchain]\nchannel = "1.99.0"\n',
        )
    return output.getvalue()


async def test_archive_detection_plan_approval_and_streamed_deploy(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={"name": "Sample App", "domain": "sample.example.com"},
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert create.status_code == 201, create.text
    deployment = create.json()
    assert deployment["status"] == "review"
    assert deployment["runtime"] == "nodejs"
    assert deployment["plan"]["start_command"] == "npm run start"
    assert deployment["plan_hash"]

    # A server change cannot be requested before the explicit approval gate.
    denied = await client.post(
        f"/api/v1/deployments/{deployment['id']}/deploy",
        headers=admin_headers,
        json={"approved_plan_hash": deployment["plan_hash"]},
    )
    assert denied.status_code == 409

    plan = deployment["plan"]
    missing_secret_plan = json.loads(json.dumps(plan))
    missing_secret_plan["environment"] = {"API_TOKEN": "********"}
    missing_secret = await client.put(
        f"/api/v1/deployments/{deployment['id']}/plan",
        headers=admin_headers,
        json={
            "plan": missing_secret_plan,
            "expected_plan_hash": deployment["plan_hash"],
        },
    )
    assert missing_secret.status_code == 400
    assert "not configured" in missing_secret.json()["detail"].lower()

    invalid_secret_plan = json.loads(json.dumps(plan))
    invalid_secret_plan["environment"] = {"API_TOKEN": "must-not-be-echoed"}
    invalid_secret_plan["start_command"] = "npm run start; touch /tmp/injected"
    invalid_response = await client.put(
        f"/api/v1/deployments/{deployment['id']}/plan",
        headers=admin_headers,
        json={
            "plan": invalid_secret_plan,
            "expected_plan_hash": deployment["plan_hash"],
        },
    )
    assert invalid_response.status_code == 422
    assert "must-not-be-echoed" not in invalid_response.text

    plan["environment"] = {"API_TOKEN": "super-secret-value"}
    updated = await client.put(
        f"/api/v1/deployments/{deployment['id']}/plan",
        headers=admin_headers,
        json={"plan": plan, "expected_plan_hash": deployment["plan_hash"]},
    )
    assert updated.status_code == 200, updated.text
    updated_deployment = updated.json()
    assert updated_deployment["plan"]["environment"]["API_TOKEN"] == "********"
    assert updated_deployment["status"] == "review"
    assert updated_deployment["plan_hash"] != deployment["plan_hash"]
    assert "super-secret-value" not in updated.text

    stale = await client.post(
        f"/api/v1/deployments/{deployment['id']}/approve",
        headers=admin_headers,
        json={"confirm": True, "plan_hash": deployment["plan_hash"]},
    )
    assert stale.status_code == 409

    approved = await client.post(
        f"/api/v1/deployments/{deployment['id']}/approve",
        headers=admin_headers,
        json={"confirm": True, "plan_hash": updated_deployment["plan_hash"]},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"

    deploy = await client.post(
        f"/api/v1/deployments/{deployment['id']}/deploy",
        headers=admin_headers,
        json={"approved_plan_hash": updated_deployment["plan_hash"]},
    )
    assert deploy.status_code == 200, deploy.text
    assert '"done": true' in deploy.text.lower()
    assert "super-secret-value" not in deploy.text

    detail = await client.get(
        f"/api/v1/deployments/{deployment['id']}", headers=admin_headers
    )
    assert detail.status_code == 200
    assert detail.json()["status"] == "succeeded", detail.text
    assert detail.json()["plan"]["environment"]["API_TOKEN"] == "********"

    logs = await client.get(
        f"/api/v1/deployments/{deployment['id']}/logs", headers=admin_headers
    )
    assert logs.status_code == 200
    assert any("completed successfully" in row["message"] for row in logs.json())


async def test_laravel_rust_generated_secrets_keep_the_approved_hash(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={"name": "Laravel Rust", "domain": "laravel-rust.example.com"},
        files={
            "file": (
                "laravel-rust.zip",
                _laravel_rust_archive(),
                "application/zip",
            )
        },
    )
    assert create.status_code == 201, create.text
    deployment = create.json()
    assert deployment["runtime"] == "laravel-rust"
    assert deployment["plan"]["secret_names"] == [
        "APP_KEY",
        "DATABASE_URL",
        "DB_PASSWORD",
    ]
    approved_hash = deployment["plan_hash"]

    approved = await client.post(
        f"/api/v1/deployments/{deployment['id']}/approve",
        headers=admin_headers,
        json={"confirm": True, "plan_hash": approved_hash},
    )
    assert approved.status_code == 200, approved.text

    deploy = await client.post(
        f"/api/v1/deployments/{deployment['id']}/deploy",
        headers=admin_headers,
        json={"approved_plan_hash": approved_hash},
    )
    assert deploy.status_code == 200, deploy.text
    assert '"done": true' in deploy.text.lower()

    detail = await client.get(
        f"/api/v1/deployments/{deployment['id']}", headers=admin_headers
    )
    assert detail.status_code == 200
    result = detail.json()
    assert result["status"] == "succeeded", detail.text
    assert result["plan_hash"] == approved_hash
    assert result["approved_plan_hash"] == approved_hash
    assert result["plan"]["secret_names"] == [
        "APP_KEY",
        "DATABASE_URL",
        "DB_PASSWORD",
    ]
    assert result["plan"]["environment"]["APP_KEY"] == "********"
    assert result["plan"]["environment"]["DATABASE_URL"] == "********"
    assert result["plan"]["environment"]["DB_PASSWORD"] == "********"

    releases = list(
        (
            settings.DEPLOYMENT_WORKSPACE_DIR
            / f"deployment-{deployment['id']}"
        ).glob("release-*")
    )
    assert len(releases) == 1
    compose = yaml.safe_load((releases[0] / "docker-compose.yml").read_text())
    app = compose["services"]["app"]
    assert app["command"] == [
        "/app/nexopanel-entrypoint.sh",
        "/app/bin/laravel-app",
    ]
    assert app["secrets"] == ["APP_KEY", "DATABASE_URL", "DB_PASSWORD"]
    assert "APP_KEY" not in app["environment"]
    assert "DATABASE_URL" not in app["environment"]
    assert not (releases[0] / "secrets").exists()

    # Generated credentials survive a later plan edit. Their values remain
    # encrypted and absent from the public plan/hash; only their stable names
    # participate in approval.
    edited_plan = json.loads(json.dumps(result["plan"]))
    edited_plan["document_root"] = "public"
    edited = await client.put(
        f"/api/v1/deployments/{deployment['id']}/plan",
        headers=admin_headers,
        json={"plan": edited_plan, "expected_plan_hash": approved_hash},
    )
    assert edited.status_code == 200, edited.text
    edited_deployment = edited.json()
    assert edited_deployment["status"] == "review"
    assert edited_deployment["plan_hash"] != approved_hash
    assert edited_deployment["plan"]["secret_names"] == [
        "APP_KEY",
        "DATABASE_URL",
        "DB_PASSWORD",
    ]

    edited_approved = await client.post(
        f"/api/v1/deployments/{deployment['id']}/approve",
        headers=admin_headers,
        json={
            "confirm": True,
            "plan_hash": edited_deployment["plan_hash"],
        },
    )
    assert edited_approved.status_code == 200, edited_approved.text
    edited_deploy = await client.post(
        f"/api/v1/deployments/{deployment['id']}/deploy",
        headers=admin_headers,
        json={"approved_plan_hash": edited_deployment["plan_hash"]},
    )
    assert edited_deploy.status_code == 200, edited_deploy.text

    final_detail = await client.get(
        f"/api/v1/deployments/{deployment['id']}", headers=admin_headers
    )
    assert final_detail.status_code == 200
    final_result = final_detail.json()
    assert final_result["status"] == "succeeded", final_detail.text
    assert final_result["plan_hash"] == edited_deployment["plan_hash"]
    assert final_result["plan"]["environment"]["APP_KEY"] == "********"
    assert final_result["plan"]["environment"]["DATABASE_URL"] == "********"
    assert final_result["plan"]["environment"]["DB_PASSWORD"] == "********"

    # Generated credentials remain available when a managed database is
    # temporarily disabled, but inactive slots do not masquerade as part of the
    # current public plan. Re-enabling the database reuses the same values.
    disabled_plan = json.loads(json.dumps(final_result["plan"]))
    disabled_plan["database"]["enabled"] = False
    disabled_plan["deploy_commands"] = []
    disabled = await client.put(
        f"/api/v1/deployments/{deployment['id']}/plan",
        headers=admin_headers,
        json={
            "plan": disabled_plan,
            "expected_plan_hash": final_result["plan_hash"],
        },
    )
    assert disabled.status_code == 200, disabled.text
    disabled_deployment = disabled.json()
    assert disabled_deployment["plan"]["secret_names"] == ["APP_KEY"]
    assert "DATABASE_URL" not in disabled_deployment["plan"]["environment"]
    assert "DB_PASSWORD" not in disabled_deployment["plan"]["environment"]

    reenabled_plan = json.loads(json.dumps(disabled_deployment["plan"]))
    reenabled_plan["database"]["enabled"] = True
    reenabled_plan["deploy_commands"] = ["/app/bin/laravel-app migrate --force"]
    reenabled = await client.put(
        f"/api/v1/deployments/{deployment['id']}/plan",
        headers=admin_headers,
        json={
            "plan": reenabled_plan,
            "expected_plan_hash": disabled_deployment["plan_hash"],
        },
    )
    assert reenabled.status_code == 200, reenabled.text
    reenabled_deployment = reenabled.json()
    assert reenabled_deployment["plan"]["secret_names"] == [
        "APP_KEY",
        "DATABASE_URL",
        "DB_PASSWORD",
    ]
    assert reenabled_deployment["plan"]["environment"]["DATABASE_URL"] == "********"
    assert reenabled_deployment["plan"]["environment"]["DB_PASSWORD"] == "********"


async def test_archive_traversal_is_rejected_by_api(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("../escape.py", "print('no')")
    response = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={"name": "Unsafe", "domain": "unsafe.example.com"},
        files={"file": ("unsafe.zip", output.getvalue(), "application/zip")},
    )
    assert response.status_code == 400
    assert "traversal" in response.json()["detail"].lower()


async def test_repository_credentials_are_encrypted_and_never_returned(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    created = await client.post(
        "/api/v1/deployments/credentials",
        headers=admin_headers,
        json={
            "name": "GitHub deploy",
            "kind": "pat",
            "scope": "github.com/example/app",
            "secret": "github_pat_never_return_this_value",
        },
    )
    assert created.status_code == 201, created.text
    assert "github_pat_never_return_this_value" not in created.text
    credential = created.json()
    assert credential["has_secret"] is True
    assert "secret" not in credential

    listed = await client.get("/api/v1/deployments/credentials", headers=admin_headers)
    assert listed.status_code == 200
    assert "github_pat_never_return_this_value" not in listed.text

    deleted = await client.delete(
        f"/api/v1/deployments/credentials/{credential['id']}",
        headers=admin_headers,
    )
    assert deleted.status_code == 200


async def test_delete_removes_the_deployment_after_a_successful_release(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={"name": "Removable", "domain": "removable.example.com"},
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert create.status_code == 201, create.text
    deployment = create.json()
    approved = await client.post(
        f"/api/v1/deployments/{deployment['id']}/approve",
        headers=admin_headers,
        json={"confirm": True, "plan_hash": deployment["plan_hash"]},
    )
    assert approved.status_code == 200, approved.text
    deploy = await client.post(
        f"/api/v1/deployments/{deployment['id']}/deploy",
        headers=admin_headers,
        json={"approved_plan_hash": deployment["plan_hash"]},
    )
    assert deploy.status_code == 200, deploy.text

    deleted = await client.delete(
        f"/api/v1/deployments/{deployment['id']}", headers=admin_headers
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] is True

    missing = await client.get(
        f"/api/v1/deployments/{deployment['id']}", headers=admin_headers
    )
    assert missing.status_code == 404


async def test_delete_keeps_tracking_metadata_when_the_teardown_fails(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={"name": "Stuck", "domain": "stuck.example.com"},
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert create.status_code == 201, create.text
    deployment = create.json()
    approved = await client.post(
        f"/api/v1/deployments/{deployment['id']}/approve",
        headers=admin_headers,
        json={"confirm": True, "plan_hash": deployment["plan_hash"]},
    )
    assert approved.status_code == 200, approved.text
    deploy = await client.post(
        f"/api/v1/deployments/{deployment['id']}/deploy",
        headers=admin_headers,
        json={"approved_plan_hash": deployment["plan_hash"]},
    )
    assert deploy.status_code == 200, deploy.text

    monkeypatch.setattr(
        "app.api.v1.deployments.get_deployment_runtime",
        lambda: _FailingTeardownRuntime(),
    )
    failed = await client.delete(
        f"/api/v1/deployments/{deployment['id']}", headers=admin_headers
    )
    assert failed.status_code == 409, failed.text
    assert "cleanup" in failed.json()["detail"].lower()

    # The tracking metadata is retained so the cleanup can be retried.
    detail = await client.get(
        f"/api/v1/deployments/{deployment['id']}", headers=admin_headers
    )
    assert detail.status_code == 200
    assert "cleanup pending" in (detail.json().get("error") or "").lower()

    monkeypatch.undo()
    retried = await client.delete(
        f"/api/v1/deployments/{deployment['id']}", headers=admin_headers
    )
    assert retried.status_code == 200, retried.text


async def test_failed_deploy_command_still_tears_down_the_compose_project(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _RecordingRuntime(fail_on="run")
    monkeypatch.setattr(
        "app.services.deployment_orchestrator.get_deployment_runtime",
        lambda: runtime,
    )
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={"name": "Migrating", "domain": "migrating.example.com"},
        files={"file": ("laravel.zip", _laravel_rust_archive(), "application/zip")},
    )
    assert create.status_code == 201, create.text
    deployment = create.json()
    assert deployment["plan"]["deploy_commands"] == [
        "/app/bin/laravel-app migrate --force"
    ]
    approved = await client.post(
        f"/api/v1/deployments/{deployment['id']}/approve",
        headers=admin_headers,
        json={"confirm": True, "plan_hash": deployment["plan_hash"]},
    )
    assert approved.status_code == 200, approved.text
    deploy = await client.post(
        f"/api/v1/deployments/{deployment['id']}/deploy",
        headers=admin_headers,
        json={"approved_plan_hash": deployment["plan_hash"]},
    )
    assert deploy.status_code == 200, deploy.text

    detail = await client.get(
        f"/api/v1/deployments/{deployment['id']}", headers=admin_headers
    )
    assert detail.status_code == 200
    assert detail.json()["status"] == "failed"

    # A ``compose run`` container can outlive the failed command, so the
    # compensating cleanup has to tear the whole project down.
    assert any(call[0] == "run" for call in runtime.calls)
    assert any(call[0] == "down" for call in runtime.calls)


async def test_redeploy_stops_the_superseded_release_after_the_commit(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _RecordingRuntime()
    monkeypatch.setattr(
        "app.services.deployment_orchestrator.get_deployment_runtime",
        lambda: runtime,
    )
    monkeypatch.setattr(
        "app.api.v1.deployments.get_deployment_runtime",
        lambda: runtime,
    )
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={"name": "Blue green", "domain": "blue-green.example.com"},
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert create.status_code == 201, create.text
    deployment = create.json()
    approved = await client.post(
        f"/api/v1/deployments/{deployment['id']}/approve",
        headers=admin_headers,
        json={"confirm": True, "plan_hash": deployment["plan_hash"]},
    )
    assert approved.status_code == 200, approved.text
    first = await client.post(
        f"/api/v1/deployments/{deployment['id']}/deploy",
        headers=admin_headers,
        json={"approved_plan_hash": deployment["plan_hash"]},
    )
    assert first.status_code == 200, first.text
    detail = await client.get(
        f"/api/v1/deployments/{deployment['id']}", headers=admin_headers
    )
    first_job_id = detail.json()["active_job_id"]
    assert first_job_id

    # A redeploy requires a fresh review and approval.
    plan = detail.json()["plan"]
    plan["document_root"] = "public"
    edited = await client.put(
        f"/api/v1/deployments/{deployment['id']}/plan",
        headers=admin_headers,
        json={"plan": plan, "expected_plan_hash": detail.json()["plan_hash"]},
    )
    assert edited.status_code == 200, edited.text
    reapproved = await client.post(
        f"/api/v1/deployments/{deployment['id']}/approve",
        headers=admin_headers,
        json={"confirm": True, "plan_hash": edited.json()["plan_hash"]},
    )
    assert reapproved.status_code == 200, reapproved.text
    second = await client.post(
        f"/api/v1/deployments/{deployment['id']}/deploy",
        headers=admin_headers,
        json={"approved_plan_hash": edited.json()["plan_hash"]},
    )
    assert second.status_code == 200, second.text

    # The superseded release is stopped once the new deployment is committed.
    down_projects = [
        project
        for call, project in zip(runtime.calls, runtime.projects)
        if call and call[0] == "down"
    ]
    assert f"np_dep_{deployment['id']}_job_{first_job_id}" in down_projects

    detail = await client.get(
        f"/api/v1/deployments/{deployment['id']}", headers=admin_headers
    )
    assert detail.json()["status"] == "succeeded"
    assert detail.json()["active_job_id"] != first_job_id


async def test_deployment_permissions_are_enforced(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    roles = (await client.get("/api/v1/rbac/roles", headers=admin_headers)).json()
    auditor = next(role for role in roles if role["name"] == "Auditor")
    created_user = await client.post(
        "/api/v1/rbac/users",
        headers=admin_headers,
        json={
            "username": "deployment-auditor",
            "email": "deployment-auditor@example.com",
            "password": "Password123!",
            "role_id": auditor["id"],
        },
    )
    assert created_user.status_code == 201
    login = await client.post(
        "/api/v1/auth/login",
        json={"username": "deployment-auditor", "password": "Password123!"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    assert (await client.get("/api/v1/deployments", headers=headers)).status_code == 200
    denied = await client.post(
        "/api/v1/deployments/credentials",
        headers=headers,
        json={
            "name": "Not allowed",
            "kind": "pat",
            "scope": "example.com/repo",
            "secret": "not-allowed-secret",
        },
    )
    assert denied.status_code == 403

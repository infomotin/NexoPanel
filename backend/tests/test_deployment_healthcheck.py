"""Tests for the health check and the seeding of a Laravel release.

Docker Compose expands the dollar signs of every value of a compose file, so
the script of the health check of a PHP release needs escaped dollar signs.
A Laravel application that is installed for the first time needs the accounts
of its seeders, otherwise nobody can log in to it.
"""
from __future__ import annotations

import io
import json
import zipfile

import yaml
from httpx import AsyncClient

from app.core.config import settings
from app.services.deployment_orchestrator import (
    _escape_compose_interpolation,
    _healthcheck,
)
from app.services.deployment_runtime import CommandResult, MockDeploymentRuntime
from app.services.deployment_schemas import DeploymentPlan


class _RecordingRuntime(MockDeploymentRuntime):
    """Mock runtime that records the Compose calls it receives."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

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
        self.calls.append([str(item) for item in arguments])
        if on_output is not None:
            await on_output("stdout", f"[mock-docker] compose {' '.join(arguments)}")
        return CommandResult(returncode=0, stdout="[mock-docker] ok", stderr="")


def _laravel_archive() -> bytes:
    """A minimal Laravel project with a public directory."""
    composer = json.dumps(
        {
            "name": "acme/attendance",
            "require": {"php": "^8.2", "laravel/framework": "^11.0"},
        }
    ).encode("utf-8")
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("composer.json", composer)
        archive.writestr("artisan", "#!/usr/bin/env php\n")
        archive.writestr("public/index.php", "<?php\n")
        archive.writestr("routes/web.php", "<?php\n")
    return output.getvalue()


def _php_plan() -> DeploymentPlan:
    return DeploymentPlan.model_validate(
        {
            "runtime": "php",
            "runtime_version": "8.2.0",
            "start_command": "php -S 0.0.0.0:8000 -t public",
            "health_check_path": "/",
        }
    )


def test_the_health_check_of_a_php_release_keeps_its_variables():
    script = _healthcheck(_php_plan())[3]

    # The script of the health check uses variables, so Compose would empty
    # them without the escaping.
    assert "$s" in script
    escaped = _escape_compose_interpolation(script)
    assert "$$s=@fsockopen" in escaped
    assert escaped.replace("$$", "$") == script


def test_the_environment_values_keep_their_dollar_signs():
    assert _escape_compose_interpolation("p@$$w0rd") == "p@$$$$w0rd"


async def test_the_compose_file_protects_the_health_check(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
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
        data={"name": "Attendance", "domain": "attendance.example.com"},
        files={"file": ("laravel.zip", _laravel_archive(), "application/zip")},
    )
    assert create.status_code == 201, create.text
    deployment = create.json()
    assert deployment["runtime"] == "laravel", create.text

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

    releases = list(
        (
            settings.DEPLOYMENT_WORKSPACE_DIR
            / f"deployment-{deployment['id']}"
        ).glob("release-*")
    )
    assert len(releases) == 1
    compose = yaml.safe_load((releases[0] / "docker-compose.yml").read_text())
    test = compose["services"]["app"]["healthcheck"]["test"]
    assert test[:3] == ["CMD", "php", "-r"]
    assert "$$s=@fsockopen" in test[3]
    assert "$$e" in test[3] and "$$m" in test[3]


async def _deploy_laravel(
    client: AsyncClient,
    admin_headers: dict[str, str],
    runtime: _RecordingRuntime,
    *,
    domain: str = "attendance.example.com",
) -> dict:
    """Create a Laravel deployment with a managed database and deploy it."""
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={"name": "Attendance", "domain": domain},
        files={"file": ("laravel.zip", _laravel_archive(), "application/zip")},
    )
    assert create.status_code == 201, create.text
    deployment = create.json()
    assert deployment["runtime"] == "laravel", create.text

    # The operator asks for a managed database, so the release gets one.
    plan = json.loads(json.dumps(deployment["plan"]))
    plan["database"] = {"enabled": True, "engine": "mariadb"}
    updated = await client.put(
        f"/api/v1/deployments/{deployment['id']}/plan",
        headers=admin_headers,
        json={"plan": plan, "expected_plan_hash": deployment["plan_hash"]},
    )
    assert updated.status_code == 200, updated.text
    current = updated.json()
    assert current["plan"]["database"]["enabled"] is True
    assert "DB_PASSWORD" in current["plan"]["secret_names"]
    assert "DATABASE_URL" in current["plan"]["secret_names"]

    approved = await client.post(
        f"/api/v1/deployments/{deployment['id']}/approve",
        headers=admin_headers,
        json={"confirm": True, "plan_hash": current["plan_hash"]},
    )
    assert approved.status_code == 200, approved.text

    deploy = await client.post(
        f"/api/v1/deployments/{deployment['id']}/deploy",
        headers=admin_headers,
        json={"approved_plan_hash": current["plan_hash"]},
    )
    assert deploy.status_code == 200, deploy.text

    detail = await client.get(
        f"/api/v1/deployments/{deployment['id']}", headers=admin_headers
    )
    assert detail.status_code == 200
    result = detail.json()
    assert result["status"] == "succeeded", detail.text
    return result


async def test_a_fresh_laravel_database_is_seeded(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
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

    deployment = await _deploy_laravel(client, admin_headers, runtime)

    seed_calls = [
        call
        for call in runtime.calls
        if "db:seed" in call and "--force" in call
    ]
    assert len(seed_calls) == 1, runtime.calls
    assert seed_calls[0][-4:] == ["php", "artisan", "db:seed", "--force"]

    logs = await client.get(
        f"/api/v1/deployments/{deployment['id']}/logs", headers=admin_headers
    )
    assert logs.status_code == 200
    assert any(
        "seeders of the application have run" in row["message"]
        for row in logs.json()
    )


async def test_a_redeployed_application_is_not_seeded_again(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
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

    deployment = await _deploy_laravel(client, admin_headers, runtime)
    assert len([call for call in runtime.calls if "db:seed" in call]) == 1

    # A second release of the same application keeps the data of the first
    # one, so the seeders must not run again.
    plan = json.loads(json.dumps(deployment["plan"]))
    plan["environment"] = dict(plan.get("environment") or {})
    plan["environment"]["RELEASE"] = "second"

    updated = await client.put(
        f"/api/v1/deployments/{deployment['id']}/plan",
        headers=admin_headers,
        json={"plan": plan, "expected_plan_hash": deployment["plan_hash"]},
    )
    assert updated.status_code == 200, updated.text
    updated_deployment = updated.json()

    approved = await client.post(
        f"/api/v1/deployments/{deployment['id']}/approve",
        headers=admin_headers,
        json={"confirm": True, "plan_hash": updated_deployment["plan_hash"]},
    )
    assert approved.status_code == 200, approved.text
    deploy = await client.post(
        f"/api/v1/deployments/{deployment['id']}/deploy",
        headers=admin_headers,
        json={"approved_plan_hash": updated_deployment["plan_hash"]},
    )
    assert deploy.status_code == 200, deploy.text

    assert len([call for call in runtime.calls if "db:seed" in call]) == 1

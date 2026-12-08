"""The firewall rules of the published routes.

A deployment that is published on a port of its own is only reachable when
the firewall of the host allows that port.  The panel opens the port of
the route when the release is published and closes it again when the route
is released.
"""
from __future__ import annotations

import io
import json
import zipfile

import pytest
from httpx import AsyncClient

from app.services import firewall
from app.services.deployment_runtime import CommandResult, MockDeploymentRuntime
from app.services.executor import ExecutionResult


class _RecordingExecutor:
    """An executor that records the commands it receives."""

    def __init__(self, returncode: int = 0) -> None:
        self.commands: list[list[str]] = []
        self.returncode = returncode
        self.stderr = ""

    async def run_command(
        self,
        args: list[str],
        timeout: int = 120,
        stdin: str | None = None,
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecutionResult:
        self.commands.append([str(item) for item in args])
        return ExecutionResult(
            returncode=self.returncode, stdout="[mock-executor] ok", stderr=self.stderr
        )

    async def write_privileged_file(
        self,
        path: str,
        content: str,
        mode: int = 0o644,
        *,
        owner: str | None = None,
        group: str | None = None,
    ) -> ExecutionResult:
        self.commands.append(["write", str(path)])
        return ExecutionResult(returncode=0, stdout="", stderr="")

    async def remove_file(self, path: str) -> ExecutionResult:
        self.commands.append(["remove", str(path)])
        return ExecutionResult(returncode=0, stdout="", stderr="")

    async def create_symlink(self, target: str, link: str) -> ExecutionResult:
        self.commands.append(["symlink", str(target), str(link)])
        return ExecutionResult(returncode=0, stdout="", stderr="")


class _RecordingRuntime(MockDeploymentRuntime):
    """A mock runtime that records the Compose calls it receives."""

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
        return CommandResult(returncode=0, stdout="[mock-docker] ok", stderr="")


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


def _ufw_commands(executor: _RecordingExecutor) -> list[list[str]]:
    return [
        command
        for command in executor.commands
        if command and command[0] == firewall.UFW_BINARY
    ]


def test_the_rule_of_a_route_names_the_deployment() -> None:
    """The comment of the rule tells the panel which rule it may close."""
    comment = firewall.route_rule_comment(7)
    assert comment == "NexoPanel deployment 7"
    # The comment ends up in a shell free argument vector, so it may not
    # carry the characters ufw reads as a comment or a quote.
    assert "#" not in comment
    assert "'" not in comment
    assert len(comment) <= 255


def test_the_privileged_daemon_accepts_the_rule_of_a_route() -> None:
    """The daemon knows the command the panel uses for a route."""
    from daemon.nexopanel_daemon import _validate_ufw

    comment = firewall.route_rule_comment(1)
    assert (
        _validate_ufw(
            [
                "--force",
                "rule",
                "allow",
                "proto",
                "tcp",
                "from",
                "any",
                "to",
                "any",
                "port",
                "8087",
                "comment",
                comment,
            ]
        )
        is None
    )
    assert (
        _validate_ufw(
            [
                "--force",
                "rule",
                "delete",
                "allow",
                "proto",
                "tcp",
                "from",
                "any",
                "to",
                "any",
                "port",
                "8087",
                "comment",
                comment,
            ]
        )
        is None
    )
    # A rule that writes a file or starts another program is not a rule.
    assert (
        _validate_ufw(
            ["--force", "rule", "allow", "proto", "tcp", "from", "any", "to", "any", "port", "8087; rm -rf /"]
        )
        is not None
    )


async def test_the_port_of_a_route_is_opened_in_the_firewall() -> None:
    """The rule allows the port of the route for every client."""
    executor = _RecordingExecutor()

    allowed = await firewall.ensure_route_port_allowed(
        executor, port=8087, comment=firewall.route_rule_comment(1)
    )

    assert allowed is True
    commands = _ufw_commands(executor)
    assert len(commands) == 1
    assert commands[0] == [
        "/usr/sbin/ufw",
        "--force",
        "rule",
        "allow",
        "proto",
        "tcp",
        "from",
        "any",
        "to",
        "any",
        "port",
        "8087",
        "comment",
        "NexoPanel deployment 1",
    ]


async def test_a_firewall_that_refuses_the_rule_is_reported() -> None:
    """A port that stays closed must not be published as reachable."""
    executor = _RecordingExecutor(returncode=1)

    allowed = await firewall.ensure_route_port_allowed(
        executor, port=8087, comment=firewall.route_rule_comment(1)
    )

    assert allowed is False


async def test_the_port_of_a_route_is_closed_when_it_is_released() -> None:
    """Only the rule of the deployment is closed."""
    executor = _RecordingExecutor()

    released = await firewall.release_route_port(
        executor, port=8087, comment=firewall.route_rule_comment(1)
    )

    assert released is True
    commands = _ufw_commands(executor)
    assert len(commands) == 1
    assert commands[0][:5] == ["/usr/sbin/ufw", "--force", "rule", "delete", "allow"]
    assert "8087" in commands[0]
    assert "NexoPanel deployment 1" in commands[0]


async def test_a_rule_that_is_already_gone_is_not_an_error() -> None:
    """The route is closed either way."""
    executor = _RecordingExecutor(returncode=1)
    executor.stderr = "Could not delete non-existent rule"

    released = await firewall.release_route_port(
        executor, port=8087, comment=firewall.route_rule_comment(1)
    )

    assert released is True
    assert _ufw_commands(executor)


async def test_a_firewall_that_fails_to_close_the_port_is_reported() -> None:
    """A port that stays open is reported, so the operator can act."""
    executor = _RecordingExecutor(returncode=1)

    released = await firewall.release_route_port(
        executor, port=8087, comment=firewall.route_rule_comment(1)
    )

    assert released is False
    assert _ufw_commands(executor)


async def test_a_deployment_on_a_port_of_its_own_opens_the_port(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The release of a dedicated port opens the port in the firewall."""
    executor = _RecordingExecutor()
    runtime = _RecordingRuntime()
    monkeypatch.setattr(
        "app.services.deployment_orchestrator.get_node_executor",
        lambda *args, **kwargs: executor,
    )
    monkeypatch.setattr(
        "app.services.deployment_orchestrator.get_deployment_runtime",
        lambda: runtime,
    )

    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={
            "name": "Published Port",
            "domain": "127.0.0.1",
            "binding_type": "ip_port",
            "bind_port": "45890",
        },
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

    commands = _ufw_commands(executor)
    assert commands, "the port of the route was not opened in the firewall"
    assert commands[0][:4] == ["/usr/sbin/ufw", "--force", "rule", "allow"]
    assert "45890" in commands[0]
    assert f"NexoPanel deployment {deployment['id']}" in commands[0]


async def test_a_deployment_on_the_standard_ports_does_not_touch_the_firewall(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The web ports of the host belong to the websites of the panel."""
    executor = _RecordingExecutor()
    runtime = _RecordingRuntime()
    monkeypatch.setattr(
        "app.services.deployment_orchestrator.get_node_executor",
        lambda *args, **kwargs: executor,
    )
    monkeypatch.setattr(
        "app.services.deployment_orchestrator.get_deployment_runtime",
        lambda: runtime,
    )

    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={"name": "Standard Ports", "domain": "standard.example.com"},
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

    assert _ufw_commands(executor) == []


async def test_the_old_port_is_closed_when_the_route_is_changed(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A route that is given back does not leave its port open."""
    executor = _RecordingExecutor()
    runtime = _RecordingRuntime()
    monkeypatch.setattr(
        "app.services.deployment_orchestrator.get_node_executor",
        lambda *args, **kwargs: executor,
    )
    monkeypatch.setattr(
        "app.services.deployment_orchestrator.get_deployment_runtime",
        lambda: runtime,
    )
    monkeypatch.setattr(
        "app.api.v1.deployments.get_node_executor",
        lambda *args, **kwargs: executor,
    )

    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={
            "name": "Moved Port",
            "domain": "127.0.0.1",
            "binding_type": "ip_port",
            "bind_port": "45891",
        },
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

    executor.commands.clear()
    moved = await client.put(
        f"/api/v1/deployments/{deployment['id']}/route",
        headers=admin_headers,
        json={
            "domain": "127.0.0.1",
            "binding_type": "ip_port",
            "bind_port": 45892,
            "expected_plan_hash": deployment["plan_hash"],
        },
    )
    assert moved.status_code == 200, moved.text

    commands = _ufw_commands(executor)
    assert commands, "the port of the old route stayed open"
    assert commands[0][:5] == ["/usr/sbin/ufw", "--force", "rule", "delete", "allow"]
    assert "45891" in commands[0]

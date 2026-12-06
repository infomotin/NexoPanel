"""Focused API tests for firewall rule management and read-only SSH status."""
from __future__ import annotations

from httpx import AsyncClient

from app.api.v1 import firewall as firewall_module
from app.services.executor import ExecutionResult


LIVE_UFW_STATUS = """Status: active
Logging: on (low)
Default: deny (incoming), allow (outgoing), deny (routed)
New profiles: skip

To                         Action      From
--                         ------      ----
22/tcp                     ALLOW IN    Anywhere                   # SSH - always accessible
8443/tcp                   ALLOW IN    Anywhere                   # NexoPanel panel
80/tcp                     ALLOW IN    Anywhere                   # HTTP web application
8088/tcp                   ALLOW IN    Anywhere                   # Hazira testing simulator
22/tcp (v6)                ALLOW IN    Anywhere (v6)              # SSH - always accessible
8443/tcp (v6)              ALLOW IN    Anywhere (v6)              # NexoPanel panel
80/tcp (v6)                ALLOW IN    Anywhere (v6)              # HTTP web application
8088/tcp (v6)              ALLOW IN    Anywhere (v6)              # Hazira testing simulator
"""


def test_rule_source_matching_respects_network_scope_and_global_any():
    rules = [
        {
            "port": "80",
            "protocol": "tcp",
            "action": "deny",
            "source_ip": "any",
            "comment": "",
        },
        {
            "port": "80",
            "protocol": "tcp",
            "action": "allow",
            "source_ip": "203.0.113.0/24",
            "comment": "",
        },
    ]

    assert (
        firewall_module._first_matching_rule_action(
            rules,
            "tcp",
            "80",
            "203.0.113.10",
        )
        == "deny"
    )
    assert (
        firewall_module._first_matching_rule_action(
            rules,
            "tcp",
            "80",
            "any",
        )
        == "deny"
    )


async def test_firewall_rule_edit_import_export_and_batch_delete(
    client: AsyncClient, admin_headers: dict[str, str]
):
    created = await client.post(
        "/api/v1/firewall/rules",
        headers=admin_headers,
        json={
            "port": "443",
            "protocol": "tcp",
            "action": "allow",
            "source_ip": "any",
            "comment": "HTTPS",
        },
    )
    assert created.status_code == 201
    rule_id = created.json()["id"]

    edited = await client.put(
        f"/api/v1/firewall/rules/{rule_id}",
        headers=admin_headers,
        json={
            "port": "8443",
            "protocol": "tcp",
            "action": "allow",
            "source_ip": "192.0.2.0/24",
            "comment": "Panel HTTPS",
        },
    )
    assert edited.status_code == 200
    assert edited.json()["port"] == "8443"
    assert edited.json()["source_ip"] == "192.0.2.0/24"

    comment_only = await client.put(
        f"/api/v1/firewall/rules/{rule_id}",
        headers=admin_headers,
        json={"comment": "Panel HTTPS (reviewed)"},
    )
    assert comment_only.status_code == 200
    assert comment_only.json()["port"] == "8443"
    assert comment_only.json()["source_ip"] == "192.0.2.0/24"

    imported = await client.post(
        "/api/v1/firewall/rules/import",
        headers=admin_headers,
        json={
            "rules": [
                {
                    "port": "22",
                    "protocol": "tcp",
                    "action": "allow",
                    "source_ip": "any",
                    "comment": "SSH",
                },
                {
                    "port": "22",
                    "protocol": "tcp",
                    "action": "allow",
                    "source_ip": "any",
                    "comment": "Duplicate SSH",
                },
                {"port": "not-a-port", "protocol": "tcp", "action": "allow"},
            ]
        },
    )
    assert imported.status_code == 200
    assert imported.json()["total"] == 3
    assert imported.json()["imported"] == 1
    assert imported.json()["skipped"] == 1
    assert imported.json()["errors"] == 1
    assert imported.json()["error_details"][0]["index"] == 2

    exported = await client.get(
        "/api/v1/firewall/rules/export", headers=admin_headers
    )
    assert exported.status_code == 200
    payload = exported.json()
    assert payload["version"]
    assert payload["exported_at"]
    assert len(payload["rules"]) == 2
    assert all("id" not in rule for rule in payload["rules"])

    rules = (await client.get("/api/v1/firewall/rules", headers=admin_headers)).json()
    ids = [rule["id"] for rule in rules]
    deleted = await client.post(
        "/api/v1/firewall/rules/batch-delete",
        headers=admin_headers,
        json={"ids": [*ids, 999999]},
    )
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] == 2
    assert deleted.json()["failed"] == 1
    assert any(
        result.get("error") == "Rule not found" for result in deleted.json()["results"]
    )
    assert (
        await client.get("/api/v1/firewall/rules", headers=admin_headers)
    ).json() == []


async def test_firewall_rule_rejects_ufw_unsafe_comment(
    client: AsyncClient,
    admin_headers: dict[str, str],
):
    response = await client.post(
        "/api/v1/firewall/rules",
        headers=admin_headers,
        json={
            "port": "80",
            "protocol": "tcp",
            "action": "allow",
            "source_ip": "any",
            "comment": "Unsafe 'comment'",
        },
    )
    assert response.status_code == 422


async def test_firewall_import_accepts_bare_list(
    client: AsyncClient, admin_headers: dict[str, str]
):
    response = await client.post(
        "/api/v1/firewall/rules/import",
        headers=admin_headers,
        json=[
            {
                "port": "80",
                "protocol": "tcp",
                "action": "allow",
                "source_ip": "any",
                "comment": "HTTP",
            }
        ],
    )
    assert response.status_code == 200
    assert response.json()["imported"] == 1
    assert response.json()["errors"] == 0


async def test_firewall_icmp_and_ssh_status(
    client: AsyncClient, admin_headers: dict[str, str]
):
    icmp = await client.post(
        "/api/v1/firewall/icmp", headers=admin_headers, json={"enabled": True}
    )
    assert icmp.status_code == 200
    assert icmp.json()["icmp_blocked"] is True

    status = await client.get("/api/v1/firewall/status", headers=admin_headers)
    assert status.status_code == 200
    assert "icmp_blocked" in status.json()

    ssh = await client.get("/api/v1/firewall/ssh/status", headers=admin_headers)
    assert ssh.status_code == 200
    payload = ssh.json()
    assert payload["read_only"] is True
    assert isinstance(payload["running"], bool)
    assert 1 <= payload["port"] <= 65535
    assert isinstance(payload["password_authentication"], bool)
    assert isinstance(payload["pubkey_authentication"], bool)
    assert payload["permit_root_login"]
    assert payload["max_auth_tries"] >= 1
    assert isinstance(payload["x11_forwarding"], bool)
    assert isinstance(payload["allow_tcp_forwarding"], bool)


def test_parse_ufw_rules_uses_live_rules_and_collapses_ipv6_duplicates():
    rules = firewall_module._parse_ufw_rules(LIVE_UFW_STATUS)

    assert {(rule["port"], rule["protocol"], rule["action"]) for rule in rules} == {
        ("22", "tcp", "allow"),
        ("80", "tcp", "allow"),
        ("8088", "tcp", "allow"),
        ("8443", "tcp", "allow"),
    }
    assert all(rule["source_ip"] == "any" for rule in rules)
    http_rule = next(rule for rule in rules if rule["port"] == "80")
    assert http_rule["comment"] == "HTTP web application"


def test_ufw_source_rules_apply_to_addresses_within_their_networks():
    global_rule = {"source_ip": "any"}

    assert firewall_module._rule_source_matches(global_rule, "203.0.113.10")
    assert firewall_module._rule_source_matches(
        {"source_ip": "203.0.113.0/24"}, "203.0.113.10"
    )
    assert not firewall_module._rule_source_matches(
        {"source_ip": "203.0.113.0/24"}, "198.51.100.10"
    )
    assert not firewall_module._rule_source_matches(
        {"source_ip": "203.0.113.0/24"}, "any"
    )


async def test_firewall_rules_are_synchronized_from_live_ufw(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    stale = await client.post(
        "/api/v1/firewall/rules",
        headers=admin_headers,
        json={
            "port": "9999",
            "protocol": "tcp",
            "action": "allow",
            "source_ip": "any",
            "comment": "Stale database-only rule",
        },
    )
    assert stale.status_code == 201

    class LiveUfwExecutor:
        use_mock = False

        async def run_command(self, args: list[str], timeout: int = 120, **kwargs):
            return ExecutionResult(returncode=0, stdout=LIVE_UFW_STATUS, stderr="")

    monkeypatch.setattr(
        firewall_module,
        "get_node_executor",
        lambda: LiveUfwExecutor(),
    )

    response = await client.get(
        "/api/v1/firewall/rules",
        headers=admin_headers,
    )
    assert response.status_code == 200

    rules = response.json()
    ports = {rule["port"] for rule in rules}
    assert {"22", "80", "8088", "8443"}.issubset(ports)
    assert "9999" not in ports


async def test_live_listening_ports_are_cross_referenced_with_live_ufw(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    class LiveHostExecutor:
        use_mock = False

        async def run_command(self, args: list[str], timeout: int = 120, **kwargs):
            if args[:3] == ["/usr/bin/ss", "-H", "-tulnp"]:
                return ExecutionResult(
                    returncode=0,
                    stdout=(
                        "tcp LISTEN 0 511 0.0.0.0:80 0.0.0.0:* "
                        "users:((\"nginx\",pid=1042,fd=7))\n"
                        "tcp LISTEN 0 511 0.0.0.0:8088 0.0.0.0:* "
                        "users:((\"nginx\",pid=1042,fd=23))\n"
                    ),
                    stderr="",
                )
            if args[:3] == ["/usr/sbin/ufw", "status", "verbose"]:
                return ExecutionResult(
                    returncode=0,
                    stdout=LIVE_UFW_STATUS,
                    stderr="",
                )
            return ExecutionResult(
                returncode=1,
                stdout="",
                stderr=f"Unexpected command: {args}",
            )

    monkeypatch.setattr(
        firewall_module,
        "get_node_executor",
        lambda: LiveHostExecutor(),
    )

    response = await client.get(
        "/api/v1/firewall/listening-ports",
        headers=admin_headers,
    )
    assert response.status_code == 200

    ports = response.json()
    assert {item["port"] for item in ports} == {"80", "8088"}
    assert all(item["firewall_status"] == "allowed" for item in ports)

    services_response = await client.get(
        "/api/v1/firewall/services",
        headers=admin_headers,
    )
    assert services_response.status_code == 200
    services = {item["key"]: item["enabled"] for item in services_response.json()}
    assert services["web_http"] is True
    assert services["panel"] is True


async def test_external_live_rules_can_be_edited_and_deleted(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    class LiveUfwExecutor:
        use_mock = False

        def __init__(self) -> None:
            self.commands: list[list[str]] = []

        async def run_command(self, args: list[str], timeout: int = 120, **kwargs):
            self.commands.append(args)
            if args[:3] == ["/usr/sbin/ufw", "status", "verbose"]:
                return ExecutionResult(
                    returncode=0,
                    stdout=LIVE_UFW_STATUS,
                    stderr="",
                )
            return ExecutionResult(returncode=0, stdout="Rules updated", stderr="")

    executor = LiveUfwExecutor()
    monkeypatch.setattr(
        firewall_module,
        "get_node_executor",
        lambda: executor,
    )

    rules_response = await client.get(
        "/api/v1/firewall/rules",
        headers=admin_headers,
    )
    assert rules_response.status_code == 200
    external_rule = next(rule for rule in rules_response.json() if rule["port"] == "8088")

    edited_response = await client.put(
        f"/api/v1/firewall/rules/{external_rule['id']}",
        headers=admin_headers,
        json={"comment": "Reviewed simulator access"},
    )
    assert edited_response.status_code == 200
    assert edited_response.json()["comment"] == "Reviewed simulator access"

    delete_response = await client.delete(
        f"/api/v1/firewall/rules/{external_rule['id']}",
        headers=admin_headers,
    )
    assert delete_response.status_code == 200

    mutation_commands = [
        command
        for command in executor.commands
        if command[:3] == ["/usr/sbin/ufw", "--force", "rule"]
    ]
    assert any(
        "delete" in command
        and "port" in command
        and "8088" in command
        for command in mutation_commands
    )
    assert any(
        "comment" in command
        and command[-2:] == ["comment", "Reviewed simulator access"]
        for command in mutation_commands
    )


async def test_inactive_ufw_preserves_the_rule_mirror(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    created = await client.post(
        "/api/v1/firewall/rules",
        headers=admin_headers,
        json={
            "port": "9999",
            "protocol": "tcp",
            "action": "allow",
            "source_ip": "any",
            "comment": "Retained while UFW is inactive",
        },
    )
    assert created.status_code == 201

    class InactiveUfwExecutor:
        use_mock = False

        async def run_command(self, args: list[str], timeout: int = 120, **kwargs):
            return ExecutionResult(
                returncode=0,
                stdout=(
                    "Status: inactive\n"
                    "Logging: on (low)\n"
                    "Default: deny (incoming), allow (outgoing), deny (routed)\n"
                ),
                stderr="",
            )

        async def read_ufw_rules(self, path: str):
            return ExecutionResult(returncode=1, stdout="", stderr="Unavailable")

    monkeypatch.setattr(
        firewall_module,
        "get_node_executor",
        lambda: InactiveUfwExecutor(),
    )

    rules_response = await client.get(
        "/api/v1/firewall/rules",
        headers=admin_headers,
    )
    assert rules_response.status_code == 200
    assert "9999" in {rule["port"] for rule in rules_response.json()}

    status_response = await client.get(
        "/api/v1/firewall/status",
        headers=admin_headers,
    )
    assert status_response.status_code == 200
    assert status_response.json()["active"] is False
    assert status_response.json()["rule_count"] == 1


async def test_unsupported_live_rule_shapes_do_not_wipe_the_mirror(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    created = await client.post(
        "/api/v1/firewall/rules",
        headers=admin_headers,
        json={
            "port": "9999",
            "protocol": "tcp",
            "action": "allow",
            "source_ip": "any",
            "comment": "Retained until the live listing is fully supported",
        },
    )
    assert created.status_code == 201

    class UnsupportedRuleExecutor:
        use_mock = False

        async def run_command(self, args: list[str], timeout: int = 120, **kwargs):
            return ExecutionResult(
                returncode=0,
                stdout=(
                    "Status: active\n"
                    "Default: deny (incoming), allow (outgoing), deny (routed)\n\n"
                    "To                         Action      From\n"
                    "--                         ------      ----\n"
                    "80/tcp                     ALLOW IN    Anywhere\n"
                    "22/tcp (OpenSSH)           ALLOW IN    Anywhere\n"
                ),
                stderr="",
            )

    monkeypatch.setattr(
        firewall_module,
        "get_node_executor",
        lambda: UnsupportedRuleExecutor(),
    )

    response = await client.get(
        "/api/v1/firewall/rules",
        headers=admin_headers,
    )
    assert response.status_code == 200
    assert "9999" in {rule["port"] for rule in response.json()}


async def test_live_effective_status_uses_rule_order_and_default_policy(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    class OrderedRuleExecutor:
        use_mock = False

        async def run_command(self, args: list[str], timeout: int = 120, **kwargs):
            if args[:3] == ["/usr/bin/ss", "-H", "-tulnp"]:
                return ExecutionResult(
                    returncode=0,
                    stdout=(
                        "tcp LISTEN 0 511 0.0.0.0:80 0.0.0.0:* "
                        "users:((\"nginx\",pid=1042,fd=7))\n"
                        "tcp LISTEN 0 511 0.0.0.0:8088 0.0.0.0:* "
                        "users:((\"nginx\",pid=1042,fd=23))\n"
                    ),
                    stderr="",
                )
            if args[:3] == ["/usr/sbin/ufw", "status", "verbose"]:
                return ExecutionResult(
                    returncode=0,
                    stdout=(
                        "Status: active\n"
                        "Default: deny (incoming), allow (outgoing), deny (routed)\n\n"
                        "To                         Action      From\n"
                        "--                         ------      ----\n"
                        "80/tcp                     ALLOW IN    Anywhere\n"
                        "8080:8090                  DENY IN     Anywhere\n"
                        "8088                       ALLOW IN    Anywhere\n"
                    ),
                    stderr="",
                )
            return ExecutionResult(returncode=1, stdout="", stderr="Unexpected command")

    monkeypatch.setattr(
        firewall_module,
        "get_node_executor",
        lambda: OrderedRuleExecutor(),
    )

    response = await client.get(
        "/api/v1/firewall/listening-ports",
        headers=admin_headers,
    )
    assert response.status_code == 200
    statuses = {item["port"]: item["firewall_status"] for item in response.json()}
    assert statuses["80"] == "allowed"
    assert statuses["8088"] == "blocked"


async def test_service_disable_does_not_delete_an_external_exact_rule(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    class ExternalRuleExecutor:
        use_mock = False

        def __init__(self) -> None:
            self.commands: list[list[str]] = []

        async def run_command(self, args: list[str], timeout: int = 120, **kwargs):
            self.commands.append(args)
            if args[:3] == ["/usr/sbin/ufw", "status", "verbose"]:
                return ExecutionResult(
                    returncode=0,
                    stdout=(
                        "Status: active\n"
                        "Default: deny (incoming), allow (outgoing), deny (routed)\n\n"
                        "To                         Action      From\n"
                        "--                         ------      ----\n"
                        "80/tcp                     ALLOW IN    Anywhere   # External HTTP\n"
                    ),
                    stderr="",
                )
            return ExecutionResult(returncode=0, stdout="Rules updated", stderr="")

    executor = ExternalRuleExecutor()
    monkeypatch.setattr(
        firewall_module,
        "get_node_executor",
        lambda: executor,
    )

    response = await client.post(
        "/api/v1/firewall/services/toggle",
        headers=admin_headers,
        json={"service_key": "web_http", "enable": False, "source_ip": "any"},
    )
    assert response.status_code == 200
    assert response.json()["enabled"] is True
    assert response.json()["ok"] is False
    assert not any(
        command[:3] == ["/usr/sbin/ufw", "--force", "rule"]
        and "delete" in command
        for command in executor.commands
    )


async def test_ufw_delete_noop_is_not_reported_as_success(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    class NoopDeleteExecutor:
        use_mock = False

        async def run_command(self, args: list[str], timeout: int = 120, **kwargs):
            if args[:3] == ["/usr/sbin/ufw", "status", "verbose"]:
                return ExecutionResult(
                    returncode=0,
                    stdout=LIVE_UFW_STATUS,
                    stderr="",
                )
            return ExecutionResult(
                returncode=0,
                stdout="Could not delete non-existent rule",
                stderr="",
            )

    monkeypatch.setattr(
        firewall_module,
        "get_node_executor",
        lambda: NoopDeleteExecutor(),
    )

    rules_response = await client.get(
        "/api/v1/firewall/rules",
        headers=admin_headers,
    )
    rule = next(item for item in rules_response.json() if item["port"] == "8088")

    response = await client.delete(
        f"/api/v1/firewall/rules/{rule['id']}",
        headers=admin_headers,
    )
    assert response.status_code == 500


async def test_inactive_ufw_rejects_live_rule_mutations(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    retained = await client.post(
        "/api/v1/firewall/rules",
        headers=admin_headers,
        json={
            "port": "9999",
            "protocol": "tcp",
            "action": "allow",
            "source_ip": "any",
            "comment": "Retained while UFW is inactive",
        },
    )
    assert retained.status_code == 201

    class InactiveUfwExecutor:
        use_mock = False

        async def run_command(self, args: list[str], timeout: int = 120, **kwargs):
            return ExecutionResult(
                returncode=0,
                stdout=(
                    "Status: inactive\n"
                    "Default: deny (incoming), allow (outgoing), deny (routed)\n"
                ),
                stderr="",
            )

    monkeypatch.setattr(
        firewall_module,
        "get_node_executor",
        lambda: InactiveUfwExecutor(),
    )

    rejected = await client.post(
        "/api/v1/firewall/rules",
        headers=admin_headers,
        json={
            "port": "9998",
            "protocol": "tcp",
            "action": "allow",
            "source_ip": "any",
        },
    )
    assert rejected.status_code == 503

    rules = await client.get(
        "/api/v1/firewall/rules",
        headers=admin_headers,
    )
    assert rules.status_code == 200
    ports = {rule["port"] for rule in rules.json()}
    assert "9999" in ports
    assert "9998" not in ports


async def test_firewall_rule_queries_are_scoped_by_node(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    class ScopedMockExecutor:
        use_mock = True

        def __init__(self, node_id: str) -> None:
            self.node_id = node_id

        async def run_command(self, args: list[str], timeout: int = 120, **kwargs):
            return ExecutionResult(returncode=0, stdout="Rules updated", stderr="")

    node_a = ScopedMockExecutor("node-a")
    monkeypatch.setattr(
        firewall_module,
        "get_node_executor",
        lambda: node_a,
    )
    created = await client.post(
        "/api/v1/firewall/rules",
        headers=admin_headers,
        json={
            "port": "9999",
            "protocol": "tcp",
            "action": "allow",
            "source_ip": "any",
            "comment": "Node A only",
        },
    )
    assert created.status_code == 201
    rule_id = created.json()["id"]

    node_b = ScopedMockExecutor("node-b")
    monkeypatch.setattr(
        firewall_module,
        "get_node_executor",
        lambda: node_b,
    )
    node_b_rules = await client.get(
        "/api/v1/firewall/rules",
        headers=admin_headers,
    )
    assert node_b_rules.status_code == 200
    assert "9999" not in {rule["port"] for rule in node_b_rules.json()}

    cross_node_delete = await client.delete(
        f"/api/v1/firewall/rules/{rule_id}",
        headers=admin_headers,
    )
    assert cross_node_delete.status_code == 404

    monkeypatch.setattr(
        firewall_module,
        "get_node_executor",
        lambda: node_a,
    )
    node_a_rules = await client.get(
        "/api/v1/firewall/rules",
        headers=admin_headers,
    )
    assert node_a_rules.status_code == 200
    assert "9999" in {rule["port"] for rule in node_a_rules.json()}


async def test_inactive_ufw_reports_listening_ports_as_unfiltered(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    class InactiveHostExecutor:
        use_mock = False

        async def run_command(self, args: list[str], timeout: int = 120, **kwargs):
            if args[:3] == ["/usr/bin/ss", "-H", "-tulnp"]:
                return ExecutionResult(
                    returncode=0,
                    stdout=(
                        "tcp LISTEN 0 511 0.0.0.0:80 0.0.0.0:* "
                        "users:((\"nginx\",pid=1042,fd=7))\n"
                    ),
                    stderr="",
                )
            return ExecutionResult(
                returncode=0,
                stdout=(
                    "Status: inactive\n"
                    "Default: deny (incoming), allow (outgoing), deny (routed)\n"
                ),
                stderr="",
            )

    monkeypatch.setattr(
        firewall_module,
        "get_node_executor",
        lambda: InactiveHostExecutor(),
    )

    response = await client.get(
        "/api/v1/firewall/listening-ports",
        headers=admin_headers,
    )
    assert response.status_code == 200
    port = next(item for item in response.json() if item["port"] == "80")
    assert port["firewall_status"] == "allowed"
    assert port["firewall_source"] == "inactive"


async def test_unsupported_ufw_does_not_report_a_false_effective_port_state(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    class UnsupportedHostExecutor:
        use_mock = False

        async def run_command(self, args: list[str], timeout: int = 120, **kwargs):
            if args[:3] == ["/usr/bin/ss", "-H", "-tulnp"]:
                return ExecutionResult(
                    returncode=0,
                    stdout=(
                        "tcp LISTEN 0 511 0.0.0.0:80 0.0.0.0:* "
                        "users:((\"nginx\",pid=1042,fd=7))\n"
                    ),
                    stderr="",
                )
            return ExecutionResult(
                returncode=0,
                stdout=(
                    "Status: active\n"
                    "Default: deny (incoming), allow (outgoing), deny (routed)\n\n"
                    "To                         Action      From\n"
                    "--                         ------      ----\n"
                    "22/tcp (OpenSSH)           ALLOW IN    Anywhere\n"
                ),
                stderr="",
            )

    monkeypatch.setattr(
        firewall_module,
        "get_node_executor",
        lambda: UnsupportedHostExecutor(),
    )

    response = await client.get(
        "/api/v1/firewall/listening-ports",
        headers=admin_headers,
    )
    assert response.status_code == 200
    port = next(item for item in response.json() if item["port"] == "80")
    assert port["firewall_status"] == "unknown"
    assert port["firewall_source"] == "unsupported"

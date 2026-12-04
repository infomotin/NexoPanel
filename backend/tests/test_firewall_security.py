"""Focused API tests for firewall rule management and read-only SSH status."""
from __future__ import annotations

from httpx import AsyncClient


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

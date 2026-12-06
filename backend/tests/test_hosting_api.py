"""End-to-end tests of the ``/websites`` API of the hosting plane."""
from __future__ import annotations

from httpx import AsyncClient


async def test_the_runtimes_are_reported(client: AsyncClient, admin_headers: dict[str, str]):
    response = await client.get("/api/v1/websites/runtimes", headers=admin_headers)
    assert response.status_code == 200
    payload = response.json()
    assert "8.2" in payload["php_versions"]
    assert payload["server_modes"] == ["gunicorn_wsgi", "gunicorn_asgi", "uvicorn_asgi"]
    assert payload["ssl_modes"] == ["none", "http01", "dns01", "custom"]


async def test_a_php_site_is_created_and_listed(
    client: AsyncClient, admin_headers: dict[str, str]
):
    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "Shop.Example.COM",
            "runtime_type": "php",
            "runtime_version": "8.2",
            "aliases": [{"domain": "www.shop.example.com", "type": "alias"}],
        },
    )
    assert created.status_code == 201, created.text
    payload = created.json()
    assert payload["primary_domain"] == "shop.example.com"
    assert payload["domain_aliases"] == [
        {"domain": "www.shop.example.com", "type": "alias"}
    ]
    assert payload["runtime_type"] == "php"
    assert payload["runtime_version"] == "8.2"
    assert payload["app_slug"]

    listed = await client.get("/api/v1/websites", headers=admin_headers)
    assert listed.status_code == 200
    assert any(item["primary_domain"] == "shop.example.com" for item in listed.json())


async def test_a_domain_cannot_be_used_twice(client: AsyncClient, admin_headers: dict[str, str]):
    first = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "taken.example.com", "runtime_type": "php", "runtime_version": "8.2"},
    )
    assert first.status_code == 201

    second = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "taken.example.com", "runtime_type": "php", "runtime_version": "8.2"},
    )
    assert second.status_code == 409


async def test_an_alias_of_another_site_is_refused(
    client: AsyncClient, admin_headers: dict[str, str]
):
    await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "first.example.com", "runtime_type": "php", "runtime_version": "8.2"},
    )
    conflict = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "second.example.com",
            "runtime_type": "php",
            "runtime_version": "8.2",
            "aliases": [{"domain": "first.example.com", "type": "alias"}],
        },
    )
    assert conflict.status_code == 409


async def test_a_python_site_is_created(client: AsyncClient, admin_headers: dict[str, str]):
    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "api.example.com",
            "runtime_type": "python",
            "runtime_version": "3.12",
            "python_server_mode": "gunicorn_wsgi",
            "entry_point": "app:application",
            "env_vars": {"SECRET_KEY": "value"},
        },
    )
    assert created.status_code == 201, created.text
    payload = created.json()
    assert payload["runtime_type"] == "python"
    assert payload["entry_point"] == "app:application"
    # The secret is never returned by the API.
    assert "value" not in str(payload)


async def test_an_invalid_domain_is_refused(client: AsyncClient, admin_headers: dict[str, str]):
    response = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "not a domain", "runtime_type": "php", "runtime_version": "8.2"},
    )
    assert response.status_code == 422


async def test_a_wildcard_domain_is_accepted(client: AsyncClient, admin_headers: dict[str, str]):
    response = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "*.wild.example.com", "runtime_type": "php", "runtime_version": "8.2"},
    )
    assert response.status_code == 201, response.text
    assert response.json()["primary_domain"] == "*.wild.example.com"


async def test_domains_are_added_and_removed(client: AsyncClient, admin_headers: dict[str, str]):
    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "domains.example.com", "runtime_type": "php", "runtime_version": "8.2"},
    )
    site_id = created.json()["id"]

    added = await client.post(
        f"/api/v1/websites/{site_id}/domains",
        headers=admin_headers,
        json={"domain": "alias.example.com", "type": "redirect_301"},
    )
    assert added.status_code == 201, added.text
    assert added.json()["domain_aliases"] == [
        {"domain": "alias.example.com", "type": "redirect_301"}
    ]

    removed = await client.request(
        "DELETE",
        f"/api/v1/websites/{site_id}/domains/alias.example.com",
        headers=admin_headers,
    )
    assert removed.status_code == 200, removed.text
    assert removed.json()["domain_aliases"] == []


async def test_the_php_version_is_switched(client: AsyncClient, admin_headers: dict[str, str]):
    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "switch.example.com", "runtime_type": "php", "runtime_version": "8.2"},
    )
    site_id = created.json()["id"]

    switched = await client.post(
        f"/api/v1/websites/{site_id}/php/switch",
        headers=admin_headers,
        json={"version": "8.3"},
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["runtime_version"] == "8.3"


async def test_an_unknown_php_version_is_refused(
    client: AsyncClient, admin_headers: dict[str, str]
):
    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "unknown.example.com", "runtime_type": "php", "runtime_version": "8.2"},
    )
    site_id = created.json()["id"]

    switched = await client.post(
        f"/api/v1/websites/{site_id}/php/switch",
        headers=admin_headers,
        json={"version": "6.9"},
    )
    assert switched.status_code == 422


async def test_the_health_report_is_available(client: AsyncClient, admin_headers: dict[str, str]):
    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "health.example.com", "runtime_type": "php", "runtime_version": "8.2"},
    )
    site_id = created.json()["id"]

    response = await client.get(f"/api/v1/websites/{site_id}/health", headers=admin_headers)
    assert response.status_code == 200
    payload = response.json()
    assert "checks" in payload
    assert any(check["name"] == "nginx_configuration" for check in payload["checks"])


async def test_the_site_is_deleted(client: AsyncClient, admin_headers: dict[str, str]):
    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "delete.example.com", "runtime_type": "php", "runtime_version": "8.2"},
    )
    site_id = created.json()["id"]

    deleted = await client.delete(f"/api/v1/websites/{site_id}", headers=admin_headers)
    assert deleted.status_code == 200, deleted.text

    listed = await client.get("/api/v1/websites", headers=admin_headers)
    assert not any(item["id"] == site_id for item in listed.json())

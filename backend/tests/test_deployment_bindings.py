"""Tests for the route of an automated deployment.

A deployment is published either under a domain name on the standard web
ports or under a server address with a port of its own.  The tests verify
the validation of the route, the configuration the web server receives and
the API contract of the two route kinds.
"""
from __future__ import annotations

import io
import json
import zipfile

import pytest
from httpx import AsyncClient

from app.drivers.webserver import NginxProvider, VhostConfig
from app.services.deployment_binding import (
    BINDING_DOMAIN,
    BINDING_IP_PORT,
    DeploymentBindingError,
    binding_of,
    parse_binding,
)
from app.services.deployment_orchestrator import _laravel_deploy_commands
from app.services.deployment_schemas import DeploymentPlan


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


# ---------------------------------------------------------------------------
# The validation of the route
# ---------------------------------------------------------------------------
def test_a_domain_name_is_served_on_the_standard_web_ports():
    binding = parse_binding("App.Example.com")

    assert binding.kind == BINDING_DOMAIN
    assert binding.host == "app.example.com"
    assert binding.port == 0
    assert binding.route == "app.example.com"
    assert binding.vhost_key == "app.example.com"
    assert binding.listen_directives == ["80", "[::]:80"]
    assert binding.supports_tls is True


def test_a_server_address_needs_a_port():
    with pytest.raises(DeploymentBindingError):
        parse_binding("203.0.113.10")


def test_a_server_address_with_a_port_is_an_address_route():
    binding = parse_binding("203.0.113.10", 8080)

    assert binding.kind == BINDING_IP_PORT
    assert binding.host == "203.0.113.10"
    assert binding.port == 8080
    assert binding.route == "203.0.113.10:8080"
    # The file name of the configuration carries the port, so two
    # applications may share the address.
    assert binding.vhost_key == "203-0-113-10-8080"
    assert binding.listen_directives == ["203.0.113.10:8080 default_server"]
    assert binding.url == "http://203.0.113.10:8080"
    # A certificate is issued for a name, never for an address.
    assert binding.supports_tls is False


def test_the_port_may_be_part_of_the_route_value():
    binding = parse_binding("203.0.113.10:9090")

    assert binding.kind == BINDING_IP_PORT
    assert binding.port == 9090
    assert binding.route == "203.0.113.10:9090"


def test_the_port_of_the_route_and_the_port_of_the_field_may_not_disagree():
    with pytest.raises(DeploymentBindingError):
        parse_binding("203.0.113.10:9090", 8080)


def test_a_domain_name_may_run_on_a_port_of_its_own():
    binding = parse_binding("app.example.com", 8080)

    assert binding.kind == BINDING_DOMAIN
    assert binding.port == 8080
    assert binding.route == "app.example.com:8080"
    assert binding.vhost_key == "app-example-com-8080"
    assert binding.listen_directives == ["8080", "[::]:8080"]
    # The certificate of a name is issued on the standard HTTP port, so a
    # dedicated port cannot receive one.
    assert binding.supports_tls is False


def test_the_ports_of_the_web_server_are_reserved():
    for port in (80, 443):
        with pytest.raises(DeploymentBindingError):
            parse_binding("203.0.113.10", port)
        with pytest.raises(DeploymentBindingError):
            parse_binding("app.example.com", port)


def test_the_port_has_to_be_in_the_unprivileged_range():
    with pytest.raises(DeploymentBindingError):
        parse_binding("203.0.113.10", 80 + 1 - 1)
    with pytest.raises(DeploymentBindingError):
        parse_binding("203.0.113.10", 70000)


def test_an_invalid_domain_is_refused():
    with pytest.raises(DeploymentBindingError):
        parse_binding("not a domain; rm -rf /")
    with pytest.raises(DeploymentBindingError):
        parse_binding("")


def test_the_route_type_may_not_contradict_the_value():
    with pytest.raises(DeploymentBindingError):
        parse_binding("203.0.113.10", 8080, kind=BINDING_DOMAIN)
    with pytest.raises(DeploymentBindingError):
        parse_binding("app.example.com", kind=BINDING_IP_PORT)
    with pytest.raises(DeploymentBindingError):
        parse_binding("app.example.com", kind="unknown")


def test_an_unspecified_or_multicast_address_is_refused():
    with pytest.raises(DeploymentBindingError):
        parse_binding("0.0.0.0", 8080)
    with pytest.raises(DeploymentBindingError):
        parse_binding("224.0.0.1", 8080)


def test_the_route_of_a_stored_deployment_is_derived_from_its_columns():
    class Row:
        domain = "203.0.113.10"
        binding_type = BINDING_IP_PORT
        bind_port = 8080

    binding = binding_of(Row())

    assert binding.kind == BINDING_IP_PORT
    assert binding.route == "203.0.113.10:8080"


def test_a_deployment_without_the_route_columns_keeps_its_domain():
    class Row:
        domain = "app.example.com"

    binding = binding_of(Row())

    assert binding.kind == BINDING_DOMAIN
    assert binding.port == 0
    assert binding.route == "app.example.com"


# ---------------------------------------------------------------------------
# The configuration of the web server
# ---------------------------------------------------------------------------
def _render(config: VhostConfig) -> str:
    from app.drivers.distro import get_distro_driver

    return NginxProvider(get_distro_driver()).render_vhost(config)


def test_the_configuration_of_an_address_route_binds_its_own_socket():
    binding = parse_binding("203.0.113.10", 8080)
    rendered = _render(
        VhostConfig(
            domain=binding.host,
            aliases=[],
            document_root="/var/www/acme-challenge",
            runtime_type="proxy",
            proxy_upstream="http://127.0.0.1:18000",
            vhost_name=binding.vhost_key,
            listen_directives=binding.listen_directives,
            ssl_listen_directives=[],
        )
    )

    assert "listen 203.0.113.10:8080 default_server;" in rendered
    assert "server_name 203.0.113.10;" in rendered
    # The log of the route carries the port, so two applications on the
    # same address do not share a log file.
    assert "/var/log/nginx/203-0-113-10-8080.access.log" in rendered
    assert "listen 80;" not in rendered


def test_the_proxy_of_a_route_on_a_port_carries_the_port_in_the_host_header():
    """The application builds its links from the host it was called with.

    A host without the port would send the visitor to the standard web
    port of the node instead of the port of the application.
    """
    binding = parse_binding("203.0.113.10", 8080)
    rendered = _render(
        VhostConfig(
            domain=binding.host,
            aliases=[],
            document_root="/var/www/acme-challenge",
            runtime_type="proxy",
            proxy_upstream="http://127.0.0.1:18000",
            vhost_name=binding.vhost_key,
            listen_directives=binding.listen_directives,
            ssl_listen_directives=[],
            proxy_host_header=binding.host_header,
        )
    )

    assert "proxy_set_header Host 203.0.113.10:8080;" in rendered
    assert "proxy_set_header Host $host;" not in rendered


def test_the_proxy_of_a_route_on_the_standard_ports_forwards_the_request_host():
    """A route on the standard web ports keeps the host of the request."""
    binding = parse_binding("app.example.com")
    rendered = _render(
        VhostConfig(
            domain=binding.host,
            aliases=[],
            document_root="/var/www/acme-challenge",
            runtime_type="proxy",
            proxy_upstream="http://127.0.0.1:18000",
            vhost_name=binding.vhost_key,
            listen_directives=binding.listen_directives,
        )
    )

    assert "proxy_set_header Host $host;" in rendered


def test_the_host_header_of_a_route_carries_its_port():
    """The value of the host header of a route."""
    assert parse_binding("203.0.113.10", 8080).host_header == "203.0.113.10:8080"
    assert parse_binding("app.example.com", 8080).host_header == "app.example.com:8080"
    assert parse_binding("app.example.com").host_header == "app.example.com"
    # An IPv6 literal is written in brackets.
    assert (
        parse_binding("2001:db8::1", 8080).host_header == "[2001:db8::1]:8080"
    )


def test_the_configuration_of_a_name_route_keeps_the_standard_ports():
    binding = parse_binding("app.example.com")
    rendered = _render(
        VhostConfig(
            domain=binding.host,
            aliases=[],
            document_root="/var/www/acme-challenge",
            runtime_type="proxy",
            proxy_upstream="http://127.0.0.1:18000",
            vhost_name=binding.vhost_key,
            listen_directives=binding.listen_directives,
        )
    )

    assert "listen 80;" in rendered
    assert "listen [::]:80;" in rendered
    assert "server_name app.example.com;" in rendered
    assert "/var/log/nginx/app.example.com.access.log" in rendered


# ---------------------------------------------------------------------------
# The Laravel options of a plan
# ---------------------------------------------------------------------------
def _laravel_plan(**overrides) -> DeploymentPlan:
    values = {
        "runtime": "laravel-rust",
        "runtime_version": "stable",
        "build_commands": ["cargo build --release"],
        "start_command": "/app/bin/application",
        "binary_name": "application",
        "cargo_features": ["database-mysql"],
        "container_port": 3000,
        "health_check_path": "/up",
        "database": {"enabled": True, "engine": "mariadb"},
    }
    values.update(overrides)
    return DeploymentPlan.model_validate(values)


def test_the_laravel_options_build_the_commands_of_the_framework():
    plan = _laravel_plan(
        laravel={
            "run_migrations": True,
            "optimize": True,
            "storage_link": True,
            "log_level": "debug",
            "cache_store": "redis",
            "session_driver": "database",
            "queue_connection": "database",
        }
    )

    commands = _laravel_deploy_commands(plan)

    # The Laravel Rust framework compiles its configuration, its routes and
    # its views while it starts, so it has no cache commands and no
    # storage:link command. A shared Redis cache is never flushed by a
    # release.
    assert commands == [
        "/app/bin/application migrate --force",
    ]


def test_the_laravel_options_clear_the_cache_of_the_release():
    plan = _laravel_plan(
        laravel={
            "run_migrations": True,
            "optimize": True,
            "storage_link": True,
            "cache_store": "database",
            "session_driver": "database",
            "queue_connection": "database",
        }
    )

    assert _laravel_deploy_commands(plan) == [
        "/app/bin/application migrate --force",
        "/app/bin/application cache:clear",
    ]


def test_the_laravel_options_may_switch_the_commands_off():
    plan = _laravel_plan(
        laravel={
            "run_migrations": False,
            "optimize": False,
            "storage_link": False,
        }
    )

    assert _laravel_deploy_commands(plan) == []


def test_the_migrations_only_run_when_the_release_has_a_database():
    plan = _laravel_plan(
        database={"enabled": False, "engine": "mariadb"},
        laravel={"run_migrations": True, "optimize": True, "cache_store": "memory"},
    )

    assert _laravel_deploy_commands(plan) == [
        "/app/bin/application cache:clear",
    ]


def test_the_database_cache_is_only_cleared_when_the_migrations_run():
    plan = _laravel_plan(
        laravel={
            "run_migrations": False,
            "optimize": True,
            "cache_store": "database",
        }
    )

    assert _laravel_deploy_commands(plan) == []


def test_the_laravel_options_are_ignored_by_the_other_runtimes():
    plan = DeploymentPlan.model_validate(
        {
            "runtime": "nodejs",
            "runtime_version": "20.11.0",
            "start_command": "npm run start",
            "laravel": {"run_migrations": True, "optimize": True},
        }
    )

    assert _laravel_deploy_commands(plan) == []


def test_an_invalid_laravel_driver_is_refused():
    with pytest.raises(ValueError):
        _laravel_plan(laravel={"cache_store": "file; rm -rf /"})


def test_a_cache_store_the_framework_does_not_know_is_refused():
    # The Laravel Rust framework has no `file` store and no `array` store;
    # it refuses an unknown store while the application boots.
    with pytest.raises(ValueError, match="cache store"):
        _laravel_plan(laravel={"cache_store": "file"})

    with pytest.raises(ValueError, match="cache store"):
        _laravel_plan(laravel={"cache_store": "array"})


def test_an_unknown_session_driver_is_refused():
    with pytest.raises(ValueError, match="session driver"):
        _laravel_plan(laravel={"session_driver": "array"})


def test_an_unknown_queue_connection_is_refused():
    with pytest.raises(ValueError, match="queue connection"):
        _laravel_plan(laravel={"queue_connection": "beanstalkd"})


def test_the_drivers_of_the_framework_are_accepted():
    plan = _laravel_plan(
        laravel={
            "cache_store": "failover",
            "session_driver": "memory",
            "queue_connection": "discard",
        }
    )

    assert plan.laravel.cache_store == "failover"
    assert plan.laravel.session_driver == "memory"
    assert plan.laravel.queue_connection == "discard"


# ---------------------------------------------------------------------------
# The API contract
# ---------------------------------------------------------------------------
async def test_a_deployment_may_be_published_under_a_server_address(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={
            "name": "Address Bound",
            "domain": "127.0.0.1",
            "binding_type": "ip_port",
            "bind_port": "45871",
        },
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert create.status_code == 201, create.text
    deployment = create.json()
    assert deployment["binding_type"] == "ip_port"
    assert deployment["bind_port"] == 45871
    assert deployment["route"] == "127.0.0.1:45871"
    assert deployment["url"] == "http://127.0.0.1:45871"
    assert deployment["domain"] == "127.0.0.1"


async def test_a_deployment_may_be_published_under_a_domain_name(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={"name": "Named", "domain": "named.example.com"},
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert create.status_code == 201, create.text
    deployment = create.json()
    assert deployment["binding_type"] == "domain"
    assert deployment["bind_port"] == 0
    assert deployment["route"] == "named.example.com"


async def test_a_deployment_may_be_published_under_a_domain_name_and_a_port(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    # The route of the form "domain name and port" is a name based route
    # with a port of its own.
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={
            "name": "Named On A Port",
            "domain": "named-port.example.com",
            "binding_type": "domain",
            "bind_port": "45873",
        },
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert create.status_code == 201, create.text
    deployment = create.json()
    assert deployment["binding_type"] == "domain"
    assert deployment["bind_port"] == 45873
    assert deployment["route"] == "named-port.example.com:45873"
    assert deployment["url"] == "http://named-port.example.com:45873"


async def test_a_domain_name_and_a_port_may_not_be_taken_twice(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    data = {
        "name": "Named On A Port",
        "domain": "named-port.example.com",
        "binding_type": "domain",
        "bind_port": "45874",
    }
    first = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data=data,
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert first.status_code == 201, first.text

    second = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={**data, "name": "Second"},
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert second.status_code == 409, second.text


async def test_a_domain_name_on_a_port_cannot_receive_a_certificate(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={
            "name": "Named On A Port",
            "domain": "named-tls.example.com",
            "binding_type": "domain",
            "bind_port": "45875",
        },
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert create.status_code == 201, create.text
    deployment = create.json()

    plan = dict(deployment["plan"])
    plan["enable_tls"] = True
    update = await client.put(
        f"/api/v1/deployments/{deployment['id']}/plan",
        headers=admin_headers,
        json={
            "plan": plan,
            "expected_plan_hash": deployment["plan_hash"],
        },
    )
    assert update.status_code == 422, update.text
    assert "certificate" in update.json()["detail"].lower()


async def test_an_address_without_a_port_is_refused(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={"name": "No Port", "domain": "127.0.0.1", "binding_type": "ip_port"},
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert create.status_code == 422, create.text


async def test_a_reserved_port_is_refused(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={
            "name": "Reserved Port",
            "domain": "127.0.0.1",
            "binding_type": "ip_port",
            "bind_port": "80",
        },
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert create.status_code == 422, create.text


async def test_an_address_that_does_not_belong_to_the_node_is_refused(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={
            "name": "Foreign Address",
            "domain": "203.0.113.10",
            "binding_type": "ip_port",
            "bind_port": "45872",
        },
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert create.status_code == 422, create.text
    assert "not assigned to this node" in create.json()["detail"]


def test_an_ipv6_address_is_written_in_brackets() -> None:
    binding = parse_binding("::1", 8080)

    assert binding.kind == BINDING_IP_PORT
    assert binding.host == "::1"
    # The brackets tell the port apart from the last group of the address.
    assert binding.route == "[::1]:8080"
    assert binding.url == "http://[::1]:8080"
    assert binding.listen_directives == ["[::1]:8080 default_server"]
    # The key carries the family of the address, so it cannot be read as
    # the parts of a name.
    assert binding.vhost_key == "ipv6-1-8080"


async def test_the_same_route_may_not_be_published_twice(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    first = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={
            "name": "First",
            "domain": "127.0.0.1",
            "binding_type": "ip_port",
            "bind_port": "45873",
        },
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert first.status_code == 201, first.text

    second = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={
            "name": "Second",
            "domain": "127.0.0.1",
            "binding_type": "ip_port",
            "bind_port": "45873",
        },
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert second.status_code == 409, second.text


async def test_two_applications_may_share_an_address_on_different_ports(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    for index, port in enumerate((45874, 45875)):
        create = await client.post(
            "/api/v1/deployments/archive",
            headers=admin_headers,
            data={
                "name": f"Shared {index}",
                "domain": "127.0.0.1",
                "binding_type": "ip_port",
                "bind_port": str(port),
            },
            files={"file": ("sample.zip", _application_archive(), "application/zip")},
        )
        assert create.status_code == 201, create.text
        assert create.json()["bind_port"] == port


async def test_the_route_of_a_deployment_is_part_of_its_approval(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={
            "name": "Approved Route",
            "domain": "127.0.0.1",
            "binding_type": "ip_port",
            "bind_port": "45876",
        },
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert create.status_code == 201, create.text
    deployment = create.json()

    # The plan of an address route cannot ask for a certificate.
    plan = dict(deployment["plan"])
    plan["enable_tls"] = True
    plan["force_https"] = True
    update = await client.put(
        f"/api/v1/deployments/{deployment['id']}/plan",
        headers=admin_headers,
        json={"plan": plan, "expected_plan_hash": deployment["plan_hash"]},
    )
    assert update.status_code == 422, update.text
    assert "cannot receive a certificate" in update.json()["detail"]


async def test_the_route_of_a_deployment_may_be_changed(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={
            "name": "Moved Route",
            "domain": "127.0.0.1",
            "binding_type": "ip_port",
            "bind_port": "45880",
        },
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert create.status_code == 201, create.text
    deployment = create.json()

    moved = await client.put(
        f"/api/v1/deployments/{deployment['id']}/route",
        headers=admin_headers,
        json={
            "domain": "127.0.0.1",
            "binding_type": "ip_port",
            "bind_port": 45881,
            "expected_plan_hash": deployment["plan_hash"],
        },
    )
    assert moved.status_code == 200, moved.text
    result = moved.json()
    assert result["bind_port"] == 45881
    assert result["route"] == "127.0.0.1:45881"
    assert result["url"] == "http://127.0.0.1:45881"
    # The route is part of the approval, so the plan has to be approved
    # again before the release is published under the new route.
    assert result["status"] == "review"
    assert result["approved_plan_hash"] == ""
    assert result["plan_hash"] != deployment["plan_hash"]


async def test_a_stale_plan_digest_does_not_change_the_route(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={
            "name": "Stale Route",
            "domain": "127.0.0.1",
            "binding_type": "ip_port",
            "bind_port": "45882",
        },
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert create.status_code == 201, create.text
    deployment = create.json()

    moved = await client.put(
        f"/api/v1/deployments/{deployment['id']}/route",
        headers=admin_headers,
        json={
            "domain": "127.0.0.1",
            "binding_type": "ip_port",
            "bind_port": 45883,
            "expected_plan_hash": "0" * 64,
        },
    )
    assert moved.status_code == 409, moved.text

    unchanged = await client.get(
        f"/api/v1/deployments/{deployment['id']}",
        headers=admin_headers,
    )
    assert unchanged.json()["bind_port"] == 45882


async def test_a_route_that_another_deployment_owns_is_refused(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    first = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={
            "name": "First",
            "domain": "127.0.0.1",
            "binding_type": "ip_port",
            "bind_port": "45884",
        },
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert first.status_code == 201, first.text
    second = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={
            "name": "Second",
            "domain": "127.0.0.1",
            "binding_type": "ip_port",
            "bind_port": "45885",
        },
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert second.status_code == 201, second.text

    moved = await client.put(
        f"/api/v1/deployments/{second.json()['id']}/route",
        headers=admin_headers,
        json={
            "domain": "127.0.0.1",
            "binding_type": "ip_port",
            "bind_port": 45884,
            "expected_plan_hash": second.json()["plan_hash"],
        },
    )
    assert moved.status_code == 409, moved.text


async def test_a_route_that_cannot_receive_a_certificate_switches_the_tls_off(
    client: AsyncClient,
    admin_headers: dict[str, str],
) -> None:
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={"name": "Named", "domain": "named-move.example.com"},
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert create.status_code == 201, create.text
    deployment = create.json()

    plan = dict(deployment["plan"])
    plan["enable_tls"] = True
    plan["force_https"] = True
    update = await client.put(
        f"/api/v1/deployments/{deployment['id']}/plan",
        headers=admin_headers,
        json={"plan": plan, "expected_plan_hash": deployment["plan_hash"]},
    )
    assert update.status_code == 200, update.text
    approved = update.json()

    moved = await client.put(
        f"/api/v1/deployments/{deployment['id']}/route",
        headers=admin_headers,
        json={
            "domain": "127.0.0.1",
            "binding_type": "ip_port",
            "bind_port": 45886,
            "expected_plan_hash": approved["plan_hash"],
        },
    )
    assert moved.status_code == 200, moved.text
    result = moved.json()
    assert result["bind_port"] == 45886
    # A route under an address cannot receive a certificate, so the plan
    # never asks for one.
    assert result["plan"]["enable_tls"] is False
    assert result["plan"]["force_https"] is False
    assert result["plan"]["create_dns_record"] is False

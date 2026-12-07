"""Tests for the application hosting plane.

The suite covers the three layers of the plane:

* the API (``/api/v1/websites``) - the contract the panel UI uses,
* the provisioner - the atomic staging, validation and rollback of every
  change of the host,
* the renderers and the validators - the last line of defence against a
  configuration injection.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from app.db.models import Website
from app.services.executor import ExecutionResult, LocalNodeExecutor
from app.services.hosting import databases, php_fpm, python_app, ssl
from app.services.hosting.domains import DomainError
from app.services.hosting.provisioner import (
    SitePlan,
    apply_site,
    switch_php_version,
)
from app.services.hosting.spec import HostingError, PhpSpec, PythonSpec

# ---------------------------------------------------------------------------
# A fake executor that keeps the host configuration in memory
# ---------------------------------------------------------------------------
class FakeExecutor(LocalNodeExecutor):
    """An executor that stores every file in a dictionary.

    The tests use it to verify the rollback of the provisioner: the content
    of a file before a failed change has to survive the failure.
    """

    def __init__(self, *, failing: list[list[str]] | None = None) -> None:
        super().__init__(use_mock=True)
        self.files: dict[str, str] = {}
        self.directories: set[str] = set()
        self.links: dict[str, str] = {}
        self.commands: list[list[str]] = []
        self.failing = [list(item) for item in (failing or [])]

    def _is_failing(self, args: list[str]) -> bool:
        for pattern in self.failing:
            if args == pattern or args[: len(pattern)] == pattern:
                return True
        return False

    def _marker_for(self, host: str) -> str:
        """The marker of the server block that answers a host name.

        The fake stores the rendered configurations, so the probe can be
        answered the same way the real host answers it: the block whose
        ``server_name`` matches the host name is the one that responds.
        """
        fallback = ""
        for content in self.files.values():
            marker = ""
            for line in content.splitlines():
                if "X-NexoPanel-Site" in line and '"' in line:
                    marker = line.split('"')[1].strip()
                    break
            if not marker:
                continue
            for line in content.splitlines():
                if "server_name" not in line:
                    continue
                names = line.split("server_name", 1)[1].split(";")[0].split()
                for name in names:
                    if name == host or (
                        name.startswith("*.")
                        and host.endswith(name[1:])
                        and host != name[2:]
                    ):
                        return marker
            if "server_name _;" in content:
                fallback = marker
        return fallback

    async def run_command(
        self,
        args: list[str],
        timeout: int = 120,
        stdin: str | None = None,
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecutionResult:
        self.commands.append(list(args))
        if self._is_failing(list(args)):
            return ExecutionResult(
                returncode=1, stdout="", stderr="rejected by the test"
            )
        if args and args[0] == "/usr/bin/curl":
            # The readiness probe of the provisioner asks the host which
            # configuration answered the request.
            host = ""
            for index, argument in enumerate(args):
                if argument == "--header" and index + 1 < len(args):
                    host = args[index + 1].split(":", 1)[-1].strip()
                    break
            return ExecutionResult(
                returncode=0, stdout=f"200 {self._marker_for(host)}", stderr=""
            )
        return ExecutionResult(returncode=0, stdout="", stderr="")

    async def write_privileged_file(
        self,
        path: str,
        content: str,
        mode: int = 0o644,
        *,
        owner: str | None = None,
        group: str | None = None,
    ) -> ExecutionResult:
        self.files[path] = content
        return ExecutionResult(returncode=0, stdout="", stderr="")

    async def read_bytes(self, path: str, max_bytes: int = 32 * 1024 * 1024) -> bytes:
        content = self.files.get(path)
        return content.encode("utf-8") if content is not None else b""

    async def read_hosting_file(self, path: str) -> bytes | None:
        content = self.files.get(path)
        return content.encode("utf-8") if content is not None else None

    async def create_symlink(self, target: str, link_path: str) -> ExecutionResult:
        self.links[link_path] = target
        return ExecutionResult(returncode=0, stdout="", stderr="")

    async def remove_file(self, path: str) -> ExecutionResult:
        self.files.pop(path, None)
        self.links.pop(path, None)
        return ExecutionResult(returncode=0, stdout="", stderr="")

    async def remove_app_tree(self, path: str) -> ExecutionResult:
        self.files.pop(path, None)
        self.directories.discard(path)
        return ExecutionResult(returncode=0, stdout="", stderr="")

    async def ensure_directory(
        self,
        path: str,
        owner: str = "www-data",
        group: str = "www-data",
        mode: int = 0o755,
    ) -> ExecutionResult:
        self.directories.add(path)
        return ExecutionResult(returncode=0, stdout="", stderr="")


def php_plan(**overrides) -> SitePlan:
    """A plan of a PHP site."""
    values = {
        "slug": "shop",
        "runtime_type": "php",
        "primary_domain": "shop.example.com",
        "php_version": "8.2",
        "document_root": "/srv/apps/shop/public",
        "static_root": "/srv/apps/shop/public/static",
    }
    values.update(overrides)
    return SitePlan(**values)


# ---------------------------------------------------------------------------
# The API
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_the_list_of_sites_requires_an_authentication(client):
    response = await client.get("/api/v1/websites")
    assert response.status_code in (401, 403)


@pytest.mark.asyncio
async def test_a_php_site_is_created_and_appears_in_the_list(client, admin_headers):
    response = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "Shop.Example.COM",
            "runtime_type": "php",
            "runtime_version": "8.2",
            "aliases": [{"domain": "www.shop.example.com", "type": "alias"}],
        },
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["primary_domain"] == "shop.example.com"
    assert payload["domain_aliases"] == [
        {"domain": "www.shop.example.com", "type": "alias"}
    ]
    assert payload["php_version"] == "8.2"
    assert payload["app_slug"] == "shop-example-com"
    assert payload["app_user"] == "panel-shop-example-com"

    listing = await client.get("/api/v1/websites", headers=admin_headers)
    assert listing.status_code == 200
    assert any(site["primary_domain"] == "shop.example.com" for site in listing.json())


@pytest.mark.asyncio
async def test_a_python_site_is_created_with_its_runtime(client, admin_headers):
    response = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "api.example.com",
            "runtime_type": "python",
            "runtime_version": "3.12",
            "entry_point": "app:application",
            "python_server_mode": "gunicorn_wsgi",
        },
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["runtime_type"] == "python"
    assert payload["runtime_version"] == "3.12"
    assert payload["python_server_mode"] == "gunicorn_wsgi"


@pytest.mark.asyncio
async def test_an_invalid_domain_is_refused(client, admin_headers):
    response = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "example.com; return 200"},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_a_domain_that_is_already_in_use_is_refused(client, admin_headers):
    first = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "taken.example.com", "runtime_type": "php"},
    )
    assert first.status_code == 201

    second = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "taken.example.com", "runtime_type": "php"},
    )
    assert second.status_code == 409


@pytest.mark.asyncio
async def test_an_alias_of_another_site_is_refused(client, admin_headers):
    await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "first.example.com",
            "runtime_type": "php",
            "aliases": [{"domain": "shared.example.com", "type": "alias"}],
        },
    )
    response = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "second.example.com",
            "runtime_type": "php",
            "aliases": [{"domain": "shared.example.com", "type": "alias"}],
        },
    )
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_a_wildcard_primary_domain_is_accepted(client, admin_headers):
    response = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "*.example.com", "runtime_type": "php"},
    )
    assert response.status_code == 201, response.text
    assert response.json()["primary_domain"] == "*.example.com"


@pytest.mark.asyncio
async def test_a_domain_is_added_removed_and_changed(client, admin_headers):
    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "domains.example.com", "runtime_type": "php"},
    )
    site_id = created.json()["id"]

    added = await client.post(
        f"/api/v1/websites/{site_id}/domains",
        headers=admin_headers,
        json={"domain": "www.domains.example.com", "type": "alias"},
    )
    assert added.status_code == 201, added.text
    assert added.json()["domain_aliases"] == [
        {"domain": "www.domains.example.com", "type": "alias"}
    ]

    changed = await client.patch(
        f"/api/v1/websites/{site_id}/domains/www.domains.example.com",
        headers=admin_headers,
        json={"domain": "www.domains.example.com", "type": "redirect_301"},
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["domain_aliases"][0]["type"] == "redirect_301"

    removed = await client.delete(
        f"/api/v1/websites/{site_id}/domains/www.domains.example.com",
        headers=admin_headers,
    )
    assert removed.status_code == 200, removed.text
    assert removed.json()["domain_aliases"] == []


@pytest.mark.asyncio
async def test_the_environment_of_a_site_is_never_returned_in_plain_text(
    client, admin_headers
):
    response = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "secretive.example.com",
            "runtime_type": "python",
            "env_vars": {"API_TOKEN": "super-secret-value"},
        },
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["env_var_names"] == ["API_TOKEN"]
    assert "super-secret-value" not in response.text


@pytest.mark.asyncio
async def test_the_php_version_of_a_site_is_switched(client, admin_headers):
    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "switch.example.com",
            "runtime_type": "php",
            "runtime_version": "8.2",
        },
    )
    site_id = created.json()["id"]

    response = await client.post(
        f"/api/v1/websites/{site_id}/php/switch",
        headers=admin_headers,
        json={"version": "8.3"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["php_version"] == "8.3"


@pytest.mark.asyncio
async def test_an_unsupported_php_version_is_refused(client, admin_headers):
    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "oldphp.example.com", "runtime_type": "php"},
    )
    site_id = created.json()["id"]
    response = await client.post(
        f"/api/v1/websites/{site_id}/php/switch",
        headers=admin_headers,
        json={"version": "4.2"},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_the_type_of_a_domain_is_changed_without_the_domain_in_the_body(
    client, admin_headers
):
    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "typechange.example.com",
            "runtime_type": "php",
            "aliases": [{"domain": "www.typechange.example.com", "type": "alias"}],
        },
    )
    site_id = created.json()["id"]

    response = await client.patch(
        f"/api/v1/websites/{site_id}/domains/www.typechange.example.com",
        headers=admin_headers,
        json={"type": "redirect_301"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["domain_aliases"][0]["type"] == "redirect_301"


@pytest.mark.asyncio
async def test_the_certificate_is_issued_with_the_challenge_of_the_request(
    client, admin_headers
):
    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "certificate.example.com", "runtime_type": "php"},
    )
    site_id = created.json()["id"]

    response = await client.post(
        f"/api/v1/websites/{site_id}/ssl",
        headers=admin_headers,
        json={"mode": "http01", "email": "admin@example.com"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ssl_mode"] == "http01"
    assert payload["ssl_enabled"] is True


@pytest.mark.asyncio
async def test_only_one_site_is_the_catch_all(client, admin_headers):
    first = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "catchall-one.example.com",
            "runtime_type": "php",
            "is_catchall_fallback": True,
        },
    )
    assert first.status_code == 201, first.text
    assert first.json()["is_catchall_fallback"] is True

    second = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "catchall-two.example.com",
            "runtime_type": "php",
            "is_catchall_fallback": True,
        },
    )
    assert second.status_code == 201, second.text

    listing = await client.get("/api/v1/websites", headers=admin_headers)
    catchalls = [site for site in listing.json() if site["is_catchall_fallback"]]
    assert len(catchalls) == 1
    assert catchalls[0]["primary_domain"] == "catchall-two.example.com"


@pytest.mark.asyncio
async def test_the_health_check_of_a_site_is_reported(client, admin_headers):
    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "healthy.example.com", "runtime_type": "php"},
    )
    site_id = created.json()["id"]
    response = await client.get(
        f"/api/v1/websites/{site_id}/health", headers=admin_headers
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert "checks" in payload
    assert isinstance(payload["ok"], bool)


@pytest.mark.asyncio
async def test_a_site_is_deleted(client, admin_headers):
    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "temporary.example.com", "runtime_type": "php"},
    )
    site_id = created.json()["id"]

    response = await client.delete(
        f"/api/v1/websites/{site_id}", headers=admin_headers
    )
    assert response.status_code == 200, response.text

    detail = await client.get(f"/api/v1/websites/{site_id}", headers=admin_headers)
    assert detail.status_code == 404


@pytest.mark.asyncio
async def test_the_runtimes_of_the_host_are_reported(client, admin_headers):
    response = await client.get("/api/v1/websites/runtimes", headers=admin_headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert "8.2" in payload["php_versions"]
    assert "gunicorn_wsgi" in payload["server_modes"]
    assert "http01" in payload["ssl_modes"]


# ---------------------------------------------------------------------------
# The provisioner
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_applying_a_site_writes_the_pool_and_the_vhost():
    executor = FakeExecutor()
    result = await apply_site(executor, php_plan())

    assert result.ok, result.message
    pool = str(php_fpm.pool_path("8.2", "shop"))
    assert pool in executor.files
    assert "listen = /run/php/php8.2-fpm-shop.sock" in executor.files[pool]
    assert "listen.owner = www-data" in executor.files[pool]
    assert "listen.group = www-data" in executor.files[pool]
    assert "listen.mode = 0660" in executor.files[pool]
    assert "php_admin_value[open_basedir] = /srv/apps/shop/:/tmp/:/var/tmp/" in (
        executor.files[pool]
    )

    vhost = "/etc/nginx/sites-available/shop.conf"
    assert vhost in executor.files
    assert "server_name shop.example.com;" in executor.files[vhost]
    assert executor.links["/etc/nginx/sites-enabled/shop.conf"] == vhost


@pytest.mark.asyncio
async def test_a_rejected_nginx_configuration_restores_the_previous_one():
    executor = FakeExecutor(failing=[["/usr/sbin/nginx", "-t"]])
    vhost = "/etc/nginx/sites-available/shop.conf"
    executor.files[vhost] = "# the previous configuration\n"

    result = await apply_site(executor, php_plan())

    assert not result.ok
    assert "rejected by the test" in (result.stderr or "")
    assert executor.files[vhost] == "# the previous configuration\n"


@pytest.mark.asyncio
async def test_a_rejected_pool_removes_the_new_pool():
    executor = FakeExecutor(failing=[["/usr/sbin/php-fpm8.2", "-t"]])
    result = await apply_site(executor, php_plan())

    assert not result.ok
    assert str(php_fpm.pool_path("8.2", "shop")) not in executor.files


@pytest.mark.asyncio
async def test_the_php_switch_keeps_the_old_pool_until_the_new_one_is_live():
    executor = FakeExecutor()
    old_pool = str(php_fpm.pool_path("8.2", "shop"))
    executor.files[old_pool] = "; the old pool\n"

    result = await switch_php_version(
        executor, php_plan(), new_version="8.3", old_version="8.2"
    )

    assert result.ok, result.message
    new_pool = str(php_fpm.pool_path("8.3", "shop"))
    assert new_pool in executor.files
    assert old_pool not in executor.files
    vhost = executor.files["/etc/nginx/sites-available/shop.conf"]
    assert "fastcgi_pass unix:/run/php/php8.3-fpm-shop.sock;" in vhost


@pytest.mark.asyncio
async def test_a_failed_php_switch_keeps_the_old_pool_and_the_old_vhost():
    executor = FakeExecutor(failing=[["/usr/sbin/nginx", "-t"]])
    old_pool = str(php_fpm.pool_path("8.2", "shop"))
    executor.files[old_pool] = "; the old pool\n"
    vhost = "/etc/nginx/sites-available/shop.conf"
    executor.files[vhost] = "# the previous configuration\n"

    result = await switch_php_version(
        executor, php_plan(), new_version="8.3", old_version="8.2"
    )

    assert not result.ok
    assert executor.files[old_pool] == "; the old pool\n"
    assert executor.files[vhost] == "# the previous configuration\n"
    assert str(php_fpm.pool_path("8.3", "shop")) not in executor.files


# ---------------------------------------------------------------------------
# The renderers and the validators
# ---------------------------------------------------------------------------
def test_the_pool_of_an_application_carries_its_overrides():
    spec = PhpSpec(
        slug="shop",
        app_user="panel-shop",
        app_group="panel-shop",
        primary_domain="shop.example.com",
        document_root="/srv/apps/shop/public",
        php_version="8.2",
        socket_path="/run/php/php8.2-fpm-shop.sock",
        php_settings={
            "memory_limit": "512M",
            "upload_max_filesize": "128M",
            "post_max_size": "128M",
            "max_execution_time": "120",
        },
    )
    pool = php_fpm.render_pool(spec, app_root="/srv/apps/shop")
    assert "php_admin_value[memory_limit] = 512M" in pool
    assert "php_admin_value[upload_max_filesize] = 128M" in pool
    assert "php_admin_value[post_max_size] = 128M" in pool
    assert "php_admin_value[max_execution_time] = 120" in pool


def test_an_unknown_php_setting_is_refused():
    with pytest.raises(HostingError):
        php_fpm.validate_php_settings({"disable_functions": "exec"})


def test_an_invalid_php_memory_limit_is_refused():
    with pytest.raises(HostingError):
        php_fpm.validate_php_settings({"memory_limit": "512 megabytes"})


def test_the_environment_file_carries_the_database_and_the_mount_path():
    spec = PythonSpec(
        slug="pyapp",
        app_user="panel-pyapp",
        app_group="panel-pyapp",
        primary_domain="api.example.com",
        document_root="/srv/apps/pyapp/public",
        static_root="/srv/apps/pyapp/public/static",
        app_socket="/run/apps/pyapp/app.sock",
        runtime_version="3.12",
        server_mode="gunicorn_wsgi",
        entry_point="app:application",
        mount_path="/api",
    )
    content = python_app.render_env_file(
        spec,
        {
            "DB_HOST": "127.0.0.1",
            "DB_PORT": "3307",
            "DB_SOCKET": "",
            "DB_DATABASE": "pyapp",
            "DB_USERNAME": "pyapp",
            "DB_PASSWORD": "secret",
        },
    )
    assert "ROOT_PATH=/api" in content
    assert "DB_PORT=3307" in content
    assert "DB_DATABASE=pyapp" in content
    assert "APP_SOCKET=/run/apps/pyapp/app.sock" in content


def test_the_reserved_environment_prefix_is_refused():
    with pytest.raises(HostingError):
        python_app.validate_env_vars({"APP_SECRET": "value"})


def test_an_environment_value_with_a_line_break_is_refused():
    with pytest.raises(HostingError):
        python_app.validate_env_vars({"TOKEN": "a\nb"})


def test_the_certificate_command_uses_the_webroot_for_http01():
    command = ssl._certbot_command(
        mode="http01",
        name="example.com",
        domains=["example.com", "www.example.com"],
        email="admin@example.com",
    )
    assert "--webroot" in command
    assert "-w" in command
    assert "-d" in command
    assert "example.com" in command
    assert "www.example.com" in command


def test_the_certificate_command_uses_the_hook_for_dns01():
    command = ssl._certbot_command(
        mode="dns01",
        name="example.com",
        domains=["*.example.com"],
        email="admin@example.com",
    )
    assert "--manual" in command
    assert "--manual-auth-hook" in command
    assert "--preferred-challenges" in command


def test_a_wildcard_certificate_also_covers_the_zone():
    domains = ssl.certificate_domains("*.example.com", [])
    assert "*.example.com" in domains
    assert "example.com" in domains


# ---------------------------------------------------------------------------
# The database instances
# ---------------------------------------------------------------------------
def test_the_listening_instances_are_parsed():
    output = (
        'LISTEN 0 128 127.0.0.1:3306 0.0.0.0:* users:(("mariadbd",pid=1234,fd=4))\n'
        'LISTEN 0 128 127.0.0.1:3307 0.0.0.0:* users:(("mariadbd",pid=1234,fd=8))\n'
        'LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=99,fd=3))\n'
    )
    servers = databases.parse_listening_instances(output)
    assert list(servers) == ["1234"]
    assert servers["1234"]["endpoints"] == [
        {"host": "127.0.0.1", "port": 3306},
        {"host": "127.0.0.1", "port": 3307},
    ]


def test_the_socket_instances_are_parsed():
    output = (
        'u_str STR /var/run/mysqld/mysqld.sock 2048 0 1234 users:(("mysqld",pid=4321,fd=7))\n'
    )
    servers = databases.parse_socket_instances(output)
    assert servers["4321"]["sockets"] == ["/var/run/mysqld/mysqld.sock"]


def test_an_invalid_database_name_is_refused():
    with pytest.raises(HostingError):
        databases.validate_db_name("db; DROP DATABASE other")


def test_an_invalid_database_user_is_refused():
    with pytest.raises(HostingError):
        databases.validate_db_user("root'--")


def test_the_environment_of_a_binding_carries_every_connection_parameter():
    binding = databases.DatabaseBinding(
        instance_key="mariadb-3307",
        db_name="shop",
        db_user="shop",
        db_password="secret",
    )
    instance = databases.DatabaseInstance(
        key="mariadb-3307",
        engine="mariadb",
        version="10.11.6-MariaDB",
        host="127.0.0.1",
        port=3307,
        socket_path="/run/mysqld/mysqld.sock",
    )
    environment = binding.environment(instance)
    assert environment["DB_HOST"] == "127.0.0.1"
    assert environment["DB_PORT"] == "3307"
    assert environment["DB_SOCKET"] == "/run/mysqld/mysqld.sock"
    assert environment["DB_DATABASE"] == "shop"
    assert environment["DB_USERNAME"] == "shop"
    assert environment["DB_PASSWORD"] == "secret"


# ---------------------------------------------------------------------------
# The privileged daemon
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_the_daemon_only_runs_python_commands_as_an_application():
    daemon = _load_daemon_module()
    assert daemon._validate_app_user_command(["/usr/bin/python3", "-m", "venv", "/srv/apps/x/venv"]) is None
    assert daemon._validate_app_user_command(["/bin/bash", "-c", "id"]) is not None
    assert daemon._validate_app_user_command(["/usr/bin/python3", "-c", "import os"]) is not None
    assert daemon._validate_app_user_command(["/usr/bin/python3", "-m", "pip", "install", "evil"]) is not None
    assert daemon._validate_app_user_command(["/usr/bin/python3", "-m", "venv", "/etc/evil"]) is not None


def test_the_daemon_refuses_an_invalid_account_name():
    daemon = _load_daemon_module()
    assert daemon.APP_ACCOUNT_RE.match("panel-shop")
    assert not daemon.APP_ACCOUNT_RE.match("../etc")
    assert not daemon.APP_ACCOUNT_RE.match("Panel-Shop")
    assert not daemon.APP_ACCOUNT_RE.match("a" * 40)


def test_the_daemon_accepts_the_certbot_actions_of_the_panel():
    daemon = _load_daemon_module()
    assert daemon._validate_certbot(["certonly", "--webroot", "-w", "/var/www/_letsencrypt"]) is None
    assert daemon._validate_certbot(["renew", "--cert-name", "example.com"]) is None
    assert daemon._validate_certbot(["revoke", "--cert-name", "example.com"]) is None
    assert daemon._validate_certbot(["delete", "--cert-name", "example.com"]) is None
    # A web root outside the published directories is refused.
    assert (
        daemon._validate_certbot(["certonly", "--webroot", "-w", "/etc/evil"]) is not None
    )
    # An unknown action is refused.
    assert daemon._validate_certbot(["import", "--cert-name", "example.com"]) is not None


def test_the_daemon_accepts_the_systemd_actions_of_the_panel():
    daemon = _load_daemon_module()
    assert daemon._validate_systemctl(["daemon-reload"]) is None
    assert daemon._validate_systemctl(["restart", "panel-py@shop.service"]) is None
    assert daemon._validate_systemctl(["enable", "panel-py@shop.socket"]) is None
    # `--now` starts or stops the unit together with the action.
    assert daemon._validate_systemctl(["enable", "--now", "panel-py@shop.socket"]) is None
    assert daemon._validate_systemctl(["disable", "--now", "panel-py@shop.socket"]) is None
    # An unknown action or a unit that is not a unit is refused.
    assert daemon._validate_systemctl(["poweroff", "panel-py@shop.service"]) is not None
    assert daemon._validate_systemctl(["restart", "../../etc/passwd"]) is not None
    assert daemon._validate_systemctl(["restart", "panel-py@shop.service", "extra"]) is not None


@pytest.mark.asyncio
async def test_the_certificate_of_a_site_is_revoked(client, admin_headers):
    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "revoke.example.com",
            "runtime_type": "php",
            "ssl_mode": "http01",
        },
    )
    site_id = created.json()["id"]

    # The certificate is issued by the mock executor, but the panel only
    # trusts a certificate it could read back - so the site stays without one.
    response = await client.post(
        f"/api/v1/websites/{site_id}/ssl/revoke", headers=admin_headers
    )
    assert response.status_code == 422


def _load_daemon_module():
    """Import the privileged daemon as a module."""
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "daemon" / "nexopanel_daemon.py"
    spec = importlib.util.spec_from_file_location("nexopanel_daemon_under_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module

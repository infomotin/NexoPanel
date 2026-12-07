"""Tests for the atomic provisioning of the hosting plane.

The provisioner writes a configuration, validates it and only then reloads
the services.  When a validation fails, the previous configuration has to be
restored - that is what these tests verify.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from app.services.executor import ExecutionResult
from app.services.hosting.provisioner import (
    ApplyResult,
    ConfigFile,
    ProvisioningError,
    SitePlan,
    apply_catchall,
    apply_site,
    build_spec,
    publish_config,
    remove_site,
)
from app.services.hosting.spec import DomainAlias


@dataclass
class FakeExecutor:
    """A executor that records every privileged operation."""

    files: dict[str, str] = field(default_factory=dict)
    removed: list[str] = field(default_factory=list)
    links: list[tuple[str, str]] = field(default_factory=list)
    commands: list[list[str]] = field(default_factory=list)
    directories: list[str] = field(default_factory=list)
    accounts: list[tuple[str, str, list[str]]] = field(default_factory=list)
    failing: list[str] = field(default_factory=list)
    use_mock: bool = False

    async def read_bytes(self, path: str, max_bytes: int = 32 * 1024 * 1024) -> bytes:
        content = self.files.get(path)
        return content.encode("utf-8") if content is not None else b""

    async def read_hosting_file(self, path: str) -> bytes | None:
        content = self.files.get(path)
        return content.encode("utf-8") if content is not None else None

    async def path_exists(self, path: str) -> bool:
        if path in self.files:
            return True
        return any(link_path == path for _, link_path in self.links)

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
        return ExecutionResult(returncode=0, stdout="written", stderr="")

    async def remove_file(self, path: str) -> ExecutionResult:
        self.removed.append(path)
        self.files.pop(path, None)
        return ExecutionResult(returncode=0, stdout="removed", stderr="")

    async def remove_app_tree(self, path: str) -> ExecutionResult:
        self.removed.append(path)
        return ExecutionResult(returncode=0, stdout="removed", stderr="")

    async def create_symlink(self, target: str, link_path: str) -> ExecutionResult:
        self.links.append((target, link_path))
        return ExecutionResult(returncode=0, stdout="linked", stderr="")

    async def ensure_directory(
        self,
        path: str,
        owner: str = "www-data",
        group: str = "www-data",
        mode: int = 0o755,
        scope: str | None = None,
    ) -> ExecutionResult:
        self.directories.append(path)
        return ExecutionResult(returncode=0, stdout="created", stderr="")

    async def ensure_app_user(
        self,
        username: str,
        *,
        group: str = "",
        home: str = "",
        member_groups: list[str] | None = None,
    ) -> ExecutionResult:
        self.accounts.append((username, group, list(member_groups or [])))
        return ExecutionResult(returncode=0, stdout="created", stderr="")

    def _marker_for(self, host: str) -> str:
        """The marker of the server block that answers a host name."""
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
        if any(failure in " ".join(args) for failure in self.failing):
            return ExecutionResult(returncode=1, stdout="", stderr="the command failed")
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
        return ExecutionResult(returncode=0, stdout="ok", stderr="")


def php_plan(**overrides) -> SitePlan:
    values = {
        "slug": "shop",
        "runtime_type": "php",
        "primary_domain": "shop.example.com",
        "php_version": "8.2",
        "app_user": "panel-shop",
        "app_group": "panel-shop",
        "document_root": "/srv/apps/shop/public",
        "static_root": "/srv/apps/shop/public",
    }
    values.update(overrides)
    return SitePlan(**values)


def python_plan(**overrides) -> SitePlan:
    values = {
        "slug": "pyapp",
        "runtime_type": "python",
        "primary_domain": "api.example.com",
        "python_version": "3.12",
        "server_mode": "gunicorn_wsgi",
        "entry_point": "app:application",
        "app_user": "panel-pyapp",
        "app_group": "panel-pyapp",
        "document_root": "/srv/apps/pyapp/public",
        "static_root": "/srv/apps/pyapp/public",
    }
    values.update(overrides)
    return SitePlan(**values)


# ---------------------------------------------------------------------------
# The specification
# ---------------------------------------------------------------------------
def test_build_spec_for_php():
    spec = build_spec(php_plan())
    assert spec.is_php
    assert spec.socket_path == "/run/php/php8.2-fpm-shop.sock"
    assert spec.primary_domain == "shop.example.com"


def test_build_spec_for_python():
    spec = build_spec(python_plan())
    assert spec.is_python
    assert spec.app_socket == "/run/apps/pyapp/app.sock"
    assert spec.server_mode == "gunicorn_wsgi"


def test_build_spec_rejects_an_unknown_runtime():
    with pytest.raises(Exception):
        build_spec(php_plan(runtime_type="cobol"))


# ---------------------------------------------------------------------------
# Applying a site
# ---------------------------------------------------------------------------
async def test_apply_site_writes_validates_and_reloads():
    executor = FakeExecutor()
    result = await apply_site(executor, php_plan())

    assert isinstance(result, ApplyResult)
    assert result.ok, result.message
    config = executor.files["/etc/nginx/sites-available/shop.conf"]
    assert "server_name shop.example.com;" in config
    assert ("/etc/nginx/sites-available/shop.conf", "/etc/nginx/sites-enabled/shop.conf") in executor.links

    commands = [" ".join(command) for command in executor.commands]
    assert any("php-fpm8.2 -t" in command for command in commands)
    assert any(command == "/usr/sbin/nginx -t" for command in commands)
    # The validation has to happen before the reload.
    assert commands.index("/usr/sbin/nginx -t") < commands.index(
        "/bin/systemctl reload nginx"
    )


async def test_apply_site_creates_the_account_and_the_directories():
    executor = FakeExecutor()
    await apply_site(executor, php_plan())

    assert executor.accounts
    username, group, members = executor.accounts[0]
    assert username == "panel-shop"
    assert group == "panel-shop"
    # The web server has to be a member of the group of the application, so it
    # can use the socket of the application.
    assert "www-data" in members
    assert "/srv/apps/shop/public" in executor.directories
    assert "/var/log/panel/shop" in executor.directories


async def test_apply_site_rolls_back_when_nginx_rejects_the_configuration():
    executor = FakeExecutor()
    executor.files["/etc/nginx/sites-available/shop.conf"] = "# the previous configuration\n"
    executor.failing.append("/usr/sbin/nginx -t")

    result = await apply_site(executor, php_plan())

    assert not result.ok
    assert "nginx" in result.message
    # The previous configuration is restored and the site is not enabled.
    assert executor.files["/etc/nginx/sites-available/shop.conf"] == "# the previous configuration\n"
    assert "/etc/nginx/sites-enabled/shop.conf" in executor.removed


async def test_apply_site_removes_a_new_pool_that_does_not_validate():
    executor = FakeExecutor()
    executor.failing.append("php-fpm8.2 -t")

    result = await apply_site(executor, php_plan())

    assert not result.ok
    assert "/etc/php/8.2/fpm/pool.d/shop.conf" in executor.removed


async def test_apply_site_waits_until_the_new_configuration_is_live():
    """The reload of nginx is graceful, so the panel waits for the workers."""
    executor = FakeExecutor()
    result = await apply_site(executor, php_plan())

    assert result.ok, result.message
    assert "nginx:live" in result.steps
    probes = [
        command
        for command in executor.commands
        if command and command[0] == "/usr/bin/curl"
    ]
    assert probes, "the provisioner has to probe the site"
    assert "Host: shop.example.com" in probes[0]


async def test_apply_site_fails_when_the_new_configuration_never_answers():
    """A configuration that does not become live is rolled back."""
    executor = FakeExecutor()
    executor.failing.append("/usr/bin/curl")

    result = await apply_site(executor, php_plan())

    assert not result.ok
    assert "did not become active" in result.message
    # The previous configuration is restored and the site is not enabled.
    assert "/etc/nginx/sites-enabled/shop.conf" in executor.removed


async def test_the_probe_of_a_wildcard_uses_a_host_of_the_wildcard():
    """A wildcard server name does not match its own apex."""
    executor = FakeExecutor()
    result = await apply_site(
        executor, php_plan(primary_domain="*.shop.example.com")
    )

    assert result.ok, result.message
    probes = [
        command
        for command in executor.commands
        if command and command[0] == "/usr/bin/curl"
    ]
    assert probes
    assert any(
        argument.startswith("Host: shop.") and argument.endswith(".shop.example.com")
        for argument in probes[0]
    )


async def test_the_redirect_aliases_are_enabled_for_nginx():
    """A configuration that is not enabled is never read by nginx."""
    executor = FakeExecutor()
    result = await apply_site(
        executor,
        php_plan(
            aliases=[DomainAlias(domain="old.shop.example.com", type="redirect_301")]
        ),
    )

    assert result.ok, result.message
    assert "/etc/nginx/sites-available/shop.redirects.conf" in executor.files
    assert any(
        link_path == "/etc/nginx/sites-enabled/shop.redirects.conf"
        for _, link_path in executor.links
    )


async def test_apply_site_starts_a_python_application():
    executor = FakeExecutor()
    result = await apply_site(executor, python_plan())

    assert result.ok, result.message
    assert "/etc/systemd/system/panel-py@pyapp.service.d/10-application.conf" in executor.files
    assert "/srv/apps/pyapp/.env" in executor.files
    commands = [" ".join(command) for command in executor.commands]
    assert any("panel-py@pyapp.service" in command for command in commands)


async def test_apply_site_writes_the_environment_file_with_the_database_password():
    executor = FakeExecutor()
    await apply_site(
        executor,
        python_plan(env_vars={"DB_DATABASE": "shop", "DB_PASSWORD": "s3cret"}),
    )
    environment = executor.files["/srv/apps/pyapp/.env"]
    assert "DB_DATABASE=shop" in environment
    assert "DB_PASSWORD=s3cret" in environment
    assert "APP_ENTRY=app:application" in environment
    assert "ROOT_PATH=/" in environment


# ---------------------------------------------------------------------------
# The catch-all server
# ---------------------------------------------------------------------------
async def test_apply_catchall_installs_the_default_server():
    executor = FakeExecutor()
    result = await apply_catchall(executor, document_root="/srv/apps/shop/public")
    assert result.ok, result.message
    assert "/etc/nginx/sites-available/00-panel-catchall.conf" in executor.files
    assert "default_server" in executor.files["/etc/nginx/sites-available/00-panel-catchall.conf"]


async def test_apply_catchall_can_be_removed():
    executor = FakeExecutor()
    executor.files["/etc/nginx/sites-available/00-panel-catchall.conf"] = "server {}\n"
    result = await apply_catchall(executor, document_root="", enabled=False)
    assert result.ok, result.message
    assert "/etc/nginx/sites-available/00-panel-catchall.conf" in executor.removed
    assert "/etc/nginx/sites-enabled/00-panel-catchall.conf" in executor.removed


# ---------------------------------------------------------------------------
# Removing a site
# ---------------------------------------------------------------------------
async def test_remove_site_removes_the_configuration_and_the_pool():
    executor = FakeExecutor()
    result = await remove_site(executor, php_plan())

    assert result.ok, result.message
    assert "/etc/nginx/sites-available/shop.conf" in executor.removed
    assert "/etc/nginx/sites-enabled/shop.conf" in executor.removed
    assert "/etc/php/8.2/fpm/pool.d/shop.conf" in executor.removed


async def test_remove_site_restores_the_configuration_when_nginx_rejects_it():
    executor = FakeExecutor()
    executor.files["/etc/nginx/sites-available/shop.conf"] = "# the previous configuration\n"
    executor.failing.append("/usr/sbin/nginx -t")

    result = await remove_site(executor, php_plan())

    assert not result.ok
    assert executor.files["/etc/nginx/sites-available/shop.conf"] == "# the previous configuration\n"


# ---------------------------------------------------------------------------
# The generic publishing helper
# ---------------------------------------------------------------------------
async def test_publish_config_restores_the_previous_state_on_a_failing_validator():
    executor = FakeExecutor()
    executor.files["/etc/nginx/sites-available/test.conf"] = "old\n"
    executor.failing.append("/usr/sbin/nginx -t")

    with pytest.raises(ProvisioningError):
        await publish_config(
            executor,
            [ConfigFile(path="/etc/nginx/sites-available/test.conf", content="new\n")],
            validators=[["/usr/sbin/nginx", "-t"]],
        )

    assert executor.files["/etc/nginx/sites-available/test.conf"] == "old\n"


async def test_publish_config_removes_a_file_that_did_not_exist_before():
    executor = FakeExecutor()
    executor.failing.append("/usr/sbin/nginx -t")

    with pytest.raises(ProvisioningError):
        await publish_config(
            executor,
            [ConfigFile(path="/etc/nginx/sites-available/new.conf", content="new\n")],
            validators=[["/usr/sbin/nginx", "-t"]],
        )

    assert "/etc/nginx/sites-available/new.conf" in executor.removed


async def test_publish_config_refuses_a_path_outside_the_allowed_roots():
    executor = FakeExecutor()
    with pytest.raises(ProvisioningError):
        await publish_config(executor, [ConfigFile(path="/etc/passwd", content="x")])

"""Tests for the availability of the curated packages on the host.

A distribution carries one version of a runtime in its archive, and a third
party repository only covers the releases it has published a build for.  The
panel therefore asks APT what the host offers and refuses an installation
that the repositories cannot deliver.
"""
from __future__ import annotations

import pytest
from httpx import AsyncClient

from app.api.v1 import packages as packages_module
from app.api.v1 import system as system_module
from app.services import apt_index
from app.services.executor import ExecutionResult


def _policy_output(packages: list[str], available: list[str]) -> str:
    """The output of ``apt-cache policy`` for the given packages."""
    lines = []
    for name in packages:
        lines.append(f"{name}:")
        if name in available:
            lines.append("  Installed: (none)")
            lines.append("  Candidate: 1.0")
            lines.append("  Version table:")
            lines.append("     500 http://archive.ubuntu.com/ubuntu noble/main amd64 Packages")
        else:
            lines.append("  Installed: (none)")
            lines.append("  Candidate: (none)")
    return "\n".join(lines) + "\n"


class _FakeExecutor:
    """An executor that answers like a host with a single PHP version."""

    def __init__(self, package_names: list[str], installed: list[str]) -> None:
        self.package_names = package_names
        self.installed = installed
        self.commands: list[list[str]] = []

    async def run_command(self, args: list[str], timeout: int = 120, **kwargs):
        self.commands.append(list(args))
        if args[:2] == ["/usr/bin/apt-cache", "policy"]:
            return ExecutionResult(
                returncode=0,
                stdout=_policy_output(args[2:], self.package_names),
                stderr="",
            )
        if args[:2] == ["/usr/bin/dpkg-query", "-W"]:
            lines = [f"{name}\t1.0\tinstall ok installed" for name in self.installed]
            return ExecutionResult(returncode=0, stdout="\n".join(lines), stderr="")
        if args[:2] == ["/usr/bin/add-apt-repository", "-y"]:
            return ExecutionResult(returncode=0, stdout="", stderr="")
        if args[:2] == ["/usr/bin/apt-get", "update"]:
            return ExecutionResult(returncode=0, stdout="", stderr="")
        if args[:2] == ["/usr/bin/apt-get", "install"]:
            return ExecutionResult(returncode=0, stdout="", stderr="")
        return ExecutionResult(returncode=0, stdout="", stderr="")


@pytest.fixture(autouse=True)
def _clear_apt_index_cache():
    """The index of APT is cached, so every test starts with a clean one."""
    apt_index._cache = None
    yield
    apt_index._cache = None


def _php_package_names() -> list[str]:
    """The package names of a host that offers PHP 8.5 only."""
    names = [
        "nginx",
        "apache2",
        "mariadb",
        "mysql-server",
        "postgresql",
        "redis-server",
        "memcached",
        "pure-ftpd",
        "nodejs",
        "python3.13",
        "python3.12",
        "fail2ban",
        "ufw",
    ]
    for suffix in (
        "-fpm",
        "-cli",
        "-mysql",
        "-curl",
        "-mbstring",
        "-xml",
        "-zip",
        "-gd",
        "-opcache",
    ):
        names.append(f"php8.5{suffix}")
    names.extend([f"unrelated-package-{index}" for index in range(10)])
    return names


def test_php_versions_are_sorted_by_their_number():
    candidates = {
        "php8.5-fpm": "8.5.0",
        "php8.4-fpm": "8.4.0",
        "php8.10-fpm": "8.10.0",
        "php7.4-fpm": "(none)",
    }
    assert apt_index.php_versions(candidates) == ["8.4", "8.5", "8.10"]


def test_an_unreadable_index_leaves_the_availability_unknown():
    assert apt_index.is_available({}, "php8.4-fpm") is None
    assert apt_index.is_available({"php8.4-fpm": "(none)"}, "php8.4-fpm") is False
    assert apt_index.is_available({"php8.5-fpm": "8.5.0"}, "php8.5-fpm") is True


async def test_the_catalog_marks_the_versions_the_host_does_not_offer(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor(_php_package_names(), ["php8.5-fpm"])
    monkeypatch.setattr(packages_module, "get_node_executor", lambda: executor)

    response = await client.get(
        "/api/v1/system/packages/catalog?category=PHP",
        headers=admin_headers,
    )
    assert response.status_code == 200
    items = {item["slug"]: item for item in response.json()}

    assert items["php8.5"]["is_available"] is True
    assert items["php8.5"]["availability_note"] == ""

    assert items["php8.4"]["is_available"] is False
    assert "not offered" in items["php8.4"]["availability_note"]
    assert "PHP 8.5" in items["php8.4"]["availability_note"]


async def test_the_catalog_keeps_the_availability_unknown_without_an_index(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    class _FailingExecutor(_FakeExecutor):
        async def run_command(self, args: list[str], timeout: int = 120, **kwargs):
            if args[:2] == ["/usr/bin/apt-cache", "policy"]:
                return ExecutionResult(returncode=1, stdout="", stderr="broken")
            return await super().run_command(args, timeout=timeout, **kwargs)

    executor = _FailingExecutor([], [])
    monkeypatch.setattr(packages_module, "get_node_executor", lambda: executor)

    response = await client.get(
        "/api/v1/system/packages/catalog?category=PHP",
        headers=admin_headers,
    )
    assert response.status_code == 200
    items = {item["slug"]: item for item in response.json()}
    assert items["php8.4"]["is_available"] is None
    assert items["php8.4"]["availability_note"] == ""


async def test_the_install_of_a_version_the_host_does_not_offer_is_refused(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor(_php_package_names(), ["php8.5-fpm"])
    monkeypatch.setattr(packages_module, "get_node_executor", lambda: executor)

    response = await client.post(
        "/api/v1/system/packages/curated/php8.4/install",
        headers=admin_headers,
    )
    assert response.status_code == 200
    body = response.text

    assert "cannot be installed" in body
    assert "PHP 8.5" in body
    assert "Unable to locate package" not in body

    installs = [
        command
        for command in executor.commands
        if command[:2] == ["/usr/bin/apt-get", "install"]
        and any(pkg.startswith("php8.4") for pkg in command)
    ]
    assert installs == []


async def test_python_runtimes_mark_versions_the_host_does_not_offer(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor(["python3.14"], ["python3.14"])
    monkeypatch.setattr(system_module, "get_node_executor", lambda: executor)

    response = await client.get(
        "/api/v1/system/runtimes/python",
        headers=admin_headers,
    )
    assert response.status_code == 200
    items = {item["version"]: item for item in response.json()}

    assert items["3.14"]["is_installed"] is True
    assert items["3.14"]["is_available"] is True

    assert items["3.13"]["is_installed"] is False
    assert items["3.13"]["is_available"] is False
    assert "not offered" in items["3.13"]["availability_note"]

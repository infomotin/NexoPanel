"""Tests for the PHP runtimes of the host.

A distribution carries one PHP version in its archive, and the repository of
Ondřej Surý carries a build of every version the panel may offer.  The panel
therefore enables that repository when a version is missing, and it removes
it again when the last version of it is uninstalled.
"""
from __future__ import annotations

import pytest
from httpx import AsyncClient

from app.api.v1 import packages as packages_module
from app.api.v1 import system as system_module
from app.core.os_gate import OSReleaseInfo
from app.services import php_runtime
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

    def __init__(
        self,
        package_names: list[str],
        installed: list[str],
        *,
        installed_versions: dict[str, str] | None = None,
        available_after_refresh: set[str] | None = None,
    ) -> None:
        self.package_names = package_names
        self.installed = installed
        self.installed_versions = installed_versions or {}
        self.available_after_refresh = set(available_after_refresh or [])
        self.refreshed = False
        self.commands: list[list[str]] = []
        self.written: dict[str, str] = {}
        self.removed: list[str] = []

    async def run_command(self, args: list[str], timeout: int = 120, **kwargs):
        self.commands.append(list(args))
        if args[:2] == ["/usr/bin/apt-cache", "policy"]:
            names = list(self.package_names)
            if self.refreshed:
                names = sorted(set(names) | self.available_after_refresh)
            return ExecutionResult(
                returncode=0,
                stdout=_policy_output(args[2:], names),
                stderr="",
            )
        if args[:2] == ["/usr/bin/dpkg-query", "-W"]:
            lines = []
            for name in self.installed:
                version = self.installed_versions.get(name, "1.0")
                lines.append(f"{name}\t{version}\tinstall ok installed")
            return ExecutionResult(returncode=0, stdout="\n".join(lines), stderr="")
        if args[:2] == ["/usr/bin/apt-get", "update"]:
            # The index of the host knows the packages of the repository that
            # was enabled before the refresh.
            self.refreshed = True
            return ExecutionResult(returncode=0, stdout="", stderr="")
        if args[:2] == ["/usr/bin/apt-get", "purge"]:
            purged = set(args[4:])
            self.installed = [name for name in self.installed if name not in purged]
            return ExecutionResult(returncode=0, stdout="", stderr="")
        if len(args) > 2 and args[:2] == ["/bin/systemctl", "is-active"]:
            return ExecutionResult(returncode=0, stdout="active\n", stderr="")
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
        self.written[path] = content
        return ExecutionResult(returncode=0, stdout="written", stderr="")

    async def remove_file(self, path: str) -> ExecutionResult:
        self.removed.append(path)
        self.written.pop(path, None)
        return ExecutionResult(returncode=0, stdout="removed", stderr="")


@pytest.fixture(autouse=True)
def _clear_repository_cache():
    """The index of the repositories is cached, so every test starts clean."""
    php_runtime.clear_index_cache()
    yield
    php_runtime.clear_index_cache()


@pytest.fixture(autouse=True)
def _host_release(monkeypatch):
    """The tests run on a host of Ubuntu 26.04."""
    release = OSReleaseInfo(
        distro_id="ubuntu",
        version_id="26.04",
        pretty_name="Ubuntu 26.04.1 LTS",
        arch="x86_64",
        codename="resolute",
    )
    monkeypatch.setattr(php_runtime, "host_release", lambda: release)
    monkeypatch.setattr(php_runtime, "host_codename", lambda: "resolute")
    return release


def test_the_versions_of_the_panel_are_the_versions_of_the_hosting_plane():
    assert php_runtime.supported_versions() == tuple(
        php_runtime.settings.HOSTING_PHP_VERSIONS
    )
    assert "7.0" in php_runtime.supported_versions()


def test_a_version_outside_the_panel_is_refused():
    with pytest.raises(php_runtime.PhpRuntimeError):
        php_runtime.validate_version("9.9")
    with pytest.raises(php_runtime.PhpRuntimeError):
        php_runtime.validate_version("seven")
    assert php_runtime.validate_version("7.0") == "7.0"


def test_the_suite_of_the_host_comes_first():
    repositories = php_runtime.candidate_repositories()
    assert repositories[0].suite == "resolute"
    assert [repository.suite for repository in repositories[1:]] == [
        "noble",
        "jammy",
        "focal",
    ]


def test_the_source_of_a_repository_carries_the_key_and_the_archive():
    repository = php_runtime.Repository("ubuntu", "noble", "24.04")
    source = php_runtime.source_content(repository)
    assert "URIs: https://ppa.launchpadcontent.net/ondrej/php/ubuntu" in source
    assert "Suites: noble" in source
    assert f"Signed-By: {php_runtime.KEY_PATH}" in source
    # The archive of the release carries the runtime libraries that the
    # release of the host no longer ships.
    assert "URIs: http://archive.ubuntu.com/ubuntu" in source
    assert "Components: main universe" in source

    debian = php_runtime.Repository("debian", "bookworm", "12")
    debian_source = php_runtime.source_content(debian)
    assert "URIs: https://packages.sury.org/php" in debian_source
    assert "archive.ubuntu.com" not in debian_source


def test_the_pins_keep_the_packages_of_the_host_above_the_suite():
    repository = php_runtime.Repository("ubuntu", "noble", "24.04")
    preferences = php_runtime.preferences_content(repository)
    assert "Pin: release n=noble" in preferences
    # Every package of the suite stays below the packages of the host ...
    assert "Package: *\nPin: release n=noble\nPin-Priority: 100" in preferences
    # ... but the shared package of PHP moves above them, because the package
    # of the distribution breaks the shared files of every other version.
    assert "Package: php-common\nPin: release n=noble\nPin-Priority: 600" in preferences


def test_the_key_of_the_repository_has_the_expected_fingerprint():
    repository = php_runtime.Repository("ubuntu", "noble", "24.04")
    assert "BEGIN PGP PUBLIC KEY BLOCK" in repository.key
    assert repository.fingerprint == php_runtime.UBUNTU_KEY_FINGERPRINT
    assert php_runtime.Repository(
        "debian", "bookworm", "12"
    ).fingerprint == php_runtime.DEBIAN_KEY_FINGERPRINT


async def test_a_version_is_resolved_to_the_suite_that_publishes_it(monkeypatch):
    async def fake_packages(repository):
        if repository.suite == "resolute":
            return frozenset({"php8.5-fpm"})
        if repository.suite == "noble":
            return frozenset({"php7.0-fpm", "php7.4-fpm"})
        return frozenset()

    monkeypatch.setattr(php_runtime, "repository_packages", fake_packages)

    resolved = await php_runtime.resolve_repositories(["8.5", "7.4", "7.0", "6.0"])
    assert resolved["8.5"].suite == "resolute"
    assert resolved["7.4"].suite == "noble"
    assert resolved["7.0"].suite == "noble"
    assert "6.0" not in resolved


async def test_the_listing_names_the_repository_of_a_missing_version(monkeypatch):
    async def fake_packages(repository):
        if repository.suite == "noble":
            return frozenset({"php7.0-fpm"})
        return frozenset()

    monkeypatch.setattr(php_runtime, "repository_packages", fake_packages)

    executor = _FakeExecutor(["php8.5-fpm"], ["php8.5-fpm"])
    runtimes = await php_runtime.collect_runtimes(executor)
    by_version = {runtime.version: runtime for runtime in runtimes}

    assert by_version["8.5"].installed is True
    assert by_version["8.5"].available is True

    assert by_version["7.0"].installed is False
    assert by_version["7.0"].available is True
    assert by_version["7.0"].repository is not None
    assert by_version["7.0"].repository.suite == "noble"
    assert "Ubuntu 24.04" in by_version["7.0"].note

    # A version that no suite publishes stays unavailable.
    assert by_version["7.2"].available is False
    assert "not published" in by_version["7.2"].note


async def test_the_installation_enables_the_repository_and_installs_the_packages(
    monkeypatch,
):
    async def fake_packages(repository):
        if repository.suite == "noble":
            return frozenset({"php7.0-fpm"})
        return frozenset()

    monkeypatch.setattr(php_runtime, "repository_packages", fake_packages)

    executor = _FakeExecutor(
        [],
        [],
        available_after_refresh={
            "php7.0-fpm",
            "php7.0-cli",
            "php7.0-common",
            "php7.0-mysql",
            "php7.0-curl",
            "php7.0-mbstring",
            "php7.0-xml",
            "php7.0-zip",
            "php7.0-gd",
        },
    )
    messages: list[str] = []

    async def report(message: str) -> None:
        messages.append(message)

    runtime = await php_runtime.install_version(executor, "7.0", report=report)

    # The repository of the version is enabled before the packages are
    # installed, and the index of the host is refreshed afterwards.
    assert php_runtime.KEY_PATH in executor.written
    assert "/etc/apt/sources.list.d/nexopanel-php-noble.sources" in executor.written
    assert "/etc/apt/preferences.d/nexopanel-php-noble.pref" in executor.written
    assert any(command[:2] == ["/usr/bin/apt-get", "update"] for command in executor.commands)

    installs = [
        command
        for command in executor.commands
        if command[:2] == ["/usr/bin/apt-get", "install"]
    ]
    assert installs, "the packages of the version were not installed"
    assert "php7.0-fpm" in installs[0]
    assert "php7.0-cli" in installs[0]
    assert "--no-install-recommends" in installs[0]

    assert any(command[:2] == ["/bin/systemctl", "restart"] for command in executor.commands)
    assert any("enables that repository" in message for message in messages)
    assert runtime.version == "7.0"


async def test_the_installation_of_a_version_the_host_does_not_offer_is_refused(
    monkeypatch,
):
    async def fake_packages(repository):
        return frozenset()

    monkeypatch.setattr(php_runtime, "repository_packages", fake_packages)

    executor = _FakeExecutor([], [])
    with pytest.raises(php_runtime.PhpRuntimeError):
        await php_runtime.install_version(executor, "7.0")

    installs = [
        command
        for command in executor.commands
        if command[:2] == ["/usr/bin/apt-get", "install"]
    ]
    assert installs == []


async def test_the_removal_keeps_the_repository_while_a_version_uses_it(monkeypatch):
    async def fake_packages(repository):
        return frozenset()

    monkeypatch.setattr(php_runtime, "repository_packages", fake_packages)

    executor = _FakeExecutor(
        ["php7.0-fpm", "php7.0-cli", "php8.3-fpm"],
        ["php7.0-fpm", "php7.0-cli", "php8.3-fpm"],
        installed_versions={
            "php7.0-fpm": "7.0.33-97+ubuntu24.04.1+deb.sury.org+1",
            "php7.0-cli": "7.0.33-97+ubuntu24.04.1+deb.sury.org+1",
            "php8.3-fpm": "8.3.37-2+ubuntu24.04.1+deb.sury.org+1",
        },
    )
    await php_runtime.uninstall_version(executor, "7.0")

    purges = [
        command for command in executor.commands if command[:2] == ["/usr/bin/apt-get", "purge"]
    ]
    assert purges
    assert "php7.0-fpm" in purges[0]
    # The other version of the repository keeps the repository alive.
    assert executor.removed == []


async def test_the_removal_of_the_last_version_removes_the_repository(monkeypatch):
    async def fake_packages(repository):
        return frozenset()

    monkeypatch.setattr(php_runtime, "repository_packages", fake_packages)

    executor = _FakeExecutor(
        ["php7.0-fpm", "php7.0-cli"],
        ["php7.0-fpm", "php7.0-cli"],
        installed_versions={
            "php7.0-fpm": "7.0.33-97+ubuntu24.04.1+deb.sury.org+1",
            "php7.0-cli": "7.0.33-97+ubuntu24.04.1+deb.sury.org+1",
        },
    )
    # The repository of the version is removed with the version, and the
    # package of the host takes its place again.
    messages: list[str] = []

    async def report(message: str) -> None:
        messages.append(message)

    await php_runtime.uninstall_version(executor, "7.0", report=report)

    assert "/etc/apt/sources.list.d/nexopanel-php-noble.sources" in executor.removed
    assert "/etc/apt/preferences.d/nexopanel-php-noble.pref" in executor.removed
    restores = [
        command
        for command in executor.commands
        if command[:2] == ["/usr/bin/apt-get", "install"] and "php-common" in command
    ]
    assert restores
    assert "--allow-downgrades" in restores[0]


async def test_the_api_installs_a_version(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    async def fake_packages(repository):
        if repository.suite == "noble":
            return frozenset({"php7.0-fpm"})
        return frozenset()

    monkeypatch.setattr(php_runtime, "repository_packages", fake_packages)

    executor = _FakeExecutor(
        [],
        [],
        available_after_refresh={
            "php7.0-fpm",
            "php7.0-cli",
            "php7.0-common",
            "php7.0-mysql",
            "php7.0-curl",
            "php7.0-mbstring",
            "php7.0-xml",
            "php7.0-zip",
            "php7.0-gd",
        },
    )
    monkeypatch.setattr(packages_module, "get_node_executor", lambda: executor)
    monkeypatch.setattr(php_runtime, "get_node_executor", lambda: executor, raising=False)

    response = await client.post(
        "/api/v1/system/packages/php/install",
        json={"version": "7.0"},
        headers=admin_headers,
    )
    assert response.status_code == 200
    body = response.text

    assert "Installing PHP 7.0" in body
    assert "enables that repository" in body
    assert '"done": true' in body
    assert any(
        command[:2] == ["/usr/bin/apt-get", "install"] and "php7.0-fpm" in command
        for command in executor.commands
    )


async def test_the_api_refuses_a_version_the_panel_does_not_manage(
    client: AsyncClient,
    admin_headers: dict[str, str],
):
    response = await client.post(
        "/api/v1/system/packages/php/install",
        json={"version": "9.9"},
        headers=admin_headers,
    )
    assert response.status_code == 400


async def test_the_api_reports_the_runtimes_of_the_host(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    async def fake_packages(repository):
        if repository.suite == "noble":
            return frozenset({"php7.0-fpm"})
        return frozenset()

    monkeypatch.setattr(php_runtime, "repository_packages", fake_packages)

    executor = _FakeExecutor(
        ["php8.5-fpm"],
        ["php8.5-fpm"],
        installed_versions={"php8.5-fpm": "8.5.4-0ubuntu1.6"},
    )
    monkeypatch.setattr(system_module, "get_node_executor", lambda: executor)

    response = await client.get(
        "/api/v1/system/runtimes/php",
        headers=admin_headers,
    )
    assert response.status_code == 200
    items = {item["version"]: item for item in response.json()}

    assert items["8.5"]["is_installed"] is True
    assert items["8.5"]["from_repository"] is False

    assert items["7.0"]["is_installed"] is False
    assert items["7.0"]["is_available"] is True
    assert items["7.0"]["repository_suite"] == "noble"
    assert "Ubuntu 24.04" in items["7.0"]["repository"]


async def test_the_api_controls_an_installed_php_version_outside_the_catalog(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    """PHP 7.0 is managed by the PHP tab even though it has no catalogue entry."""
    executor = _FakeExecutor(
        [],
        ["php7.0-fpm"],
        installed_versions={"php7.0-fpm": "7.0.33-97+ubuntu24.04.1+deb.sury.org+1"},
    )
    monkeypatch.setattr(packages_module, "get_node_executor", lambda: executor)

    response = await client.post(
        "/api/v1/system/packages/curated/php7.0/control",
        headers=admin_headers,
        json={"service": "php7.0", "action": "restart"},
    )
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert ["/bin/systemctl", "restart", "php7.0-fpm"] in executor.commands


async def test_the_api_refuses_an_unknown_php_slug_for_service_control(
    client: AsyncClient,
    admin_headers: dict[str, str],
):
    response = await client.post(
        "/api/v1/system/packages/curated/php9.9/control",
        headers=admin_headers,
        json={"service": "php9.9", "action": "restart"},
    )
    assert response.status_code == 400

"""Tests for the per-application PHP-FPM pools."""
from __future__ import annotations

import pytest

from app.services.executor import ExecutionResult
from app.services.hosting.php_fpm import (
    fpm_binary,
    fpm_service,
    pool_path,
    render_pool,
    socket_path,
    supports_decorate_workers_output,
    validate_php_settings,
    validate_php_version,
)
from app.services.hosting.spec import HostingError, PhpSpec


def php_spec(**overrides) -> PhpSpec:
    values = {
        "slug": "shop",
        "app_user": "panel-shop",
        "app_group": "panel-shop",
        "primary_domain": "shop.example.com",
        "document_root": "/srv/apps/shop/public",
        "php_version": "8.2",
        "socket_path": "/run/php/php8.2-fpm-shop.sock",
        "error_log": "/var/log/panel/shop/php-error.log",
    }
    values.update(overrides)
    return PhpSpec(**values)


@pytest.mark.parametrize("version", ["7.0", "7.4", "8.0", "8.2", "8.4"])
def test_supported_versions_are_accepted(version: str):
    assert validate_php_version(version) == version


@pytest.mark.parametrize(
    "version",
    ["", "8", "8.2.1", "8.2-fpm", "abc", "8.2; rm -rf /", "../8.2", "9.9"],
)
def test_invalid_versions_are_rejected(version: str):
    with pytest.raises(HostingError):
        validate_php_version(version)


def test_pool_path_and_socket_follow_the_version():
    assert str(pool_path("8.2", "shop")) == "/etc/php/8.2/fpm/pool.d/shop.conf"
    assert socket_path("8.2", "shop") == "/run/php/php8.2-fpm-shop.sock"
    assert fpm_binary("8.2") == "/usr/sbin/php-fpm8.2"
    assert fpm_service("8.2") == "php8.2-fpm"


def test_pool_path_rejects_a_traversal_in_the_slug():
    with pytest.raises(HostingError):
        pool_path("8.2", "../../etc")


def test_render_pool_contains_the_isolated_socket():
    pool = render_pool(php_spec(), app_root="/srv/apps/shop")
    assert "[shop]" in pool
    assert "listen = /run/php/php8.2-fpm-shop.sock" in pool
    assert "listen.owner = www-data" in pool
    assert "listen.group = www-data" in pool
    assert "listen.mode = 0660" in pool
    assert "user = panel-shop" in pool
    assert "group = panel-shop" in pool
    assert "php_admin_value[open_basedir] = /srv/apps/shop/:/tmp/:/var/tmp/" in pool


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("7.0", False),
        ("7.3", False),
        ("7.4", False),
        ("8.0", True),
        ("8.2", True),
        ("8.5", True),
    ],
)
def test_only_the_new_versions_know_the_directive_of_the_output(
    version: str, expected: bool
):
    """The directive ``decorate_workers_output`` arrived with PHP 8.0."""
    assert supports_decorate_workers_output(version) is expected


@pytest.mark.parametrize("version", ["7.0", "7.4"])
def test_the_pool_of_an_old_version_carries_no_unknown_directive(version: str):
    """A pool of an old version is refused by the runtime when it carries a
    directive the runtime does not know."""
    pool = render_pool(
        php_spec(
            php_version=version,
            socket_path=f"/run/php/php{version}-fpm-shop.sock",
        ),
        app_root="/srv/apps/shop",
    )
    assert "decorate_workers_output" not in pool
    assert "catch_workers_output = yes" in pool
    assert "clear_env = yes" in pool


def test_the_pool_of_a_new_version_carries_the_directive():
    pool = render_pool(php_spec(), app_root="/srv/apps/shop")
    assert "decorate_workers_output = no" in pool
    assert "clear_env = yes" in pool


def test_render_pool_uses_the_overrides():
    pool = render_pool(
        php_spec(
            php_settings={
                "memory_limit": "512M",
                "upload_max_filesize": "32M",
                "post_max_size": "32M",
                "max_execution_time": "120",
            }
        ),
        app_root="/srv/apps/shop",
    )
    assert "php_admin_value[memory_limit] = 512M" in pool
    assert "php_admin_value[upload_max_filesize] = 32M" in pool
    assert "php_admin_value[post_max_size] = 32M" in pool
    assert "php_admin_value[max_execution_time] = 120" in pool


def test_render_pool_accepts_an_extra_open_basedir_entry():
    pool = render_pool(
        php_spec(php_settings={"open_basedir": "/srv/apps/shop/storage/"}),
        app_root="/srv/apps/shop",
    )
    assert "/srv/apps/shop/storage/" in pool


@pytest.mark.parametrize(
    "settings",
    [
        {"unknown_setting": "1"},
        {"memory_limit": "512M; phpinfo()"},
        {"memory_limit": "512 M"},
        {"max_execution_time": "30s"},
        {"error_log": "/var/log/panel/shop/php.log; rm -rf /"},
        {"error_log": "../../etc/passwd"},
        {"open_basedir": "/srv/apps/shop/../../etc"},
    ],
)
def test_dangerous_php_settings_are_rejected(settings: dict[str, str]):
    with pytest.raises(HostingError):
        validate_php_settings(settings)


async def test_discover_versions_falls_back_to_the_configured_versions():
    class Executor:
        use_mock = True

        async def run_command(self, args, timeout=120, stdin=None, *, cwd=None, env=None):
            return ExecutionResult(returncode=0, stdout="", stderr="")

    from app.services.hosting.php_fpm import discover_versions

    versions = await discover_versions(Executor())
    assert "8.2" in versions
    assert versions == sorted(versions, key=lambda item: tuple(int(p) for p in item.split(".")))

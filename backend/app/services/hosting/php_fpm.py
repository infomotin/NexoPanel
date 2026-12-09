"""Per-application PHP-FPM pools.

Every application gets its own pool, its own Unix socket and its own
resource limits.  Two applications may therefore run different PHP versions
on the same host without influencing each other.

The module also implements the zero-downtime version switch: the new pool is
written and validated first, only then the new PHP-FPM service is reloaded,
afterwards nginx is switched over and validated, and the old pool is removed
last.  Every step that can fail has a defined rollback.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.services.executor import NodeExecutor
from app.services.hosting.spec import HostingError, PhpSpec
from app.services.hosting.templates import render, validate_slug

#: The PHP versions the panel may provision.
SUPPORTED_VERSIONS: tuple[str, ...] = tuple(settings.HOSTING_PHP_VERSIONS)

#: A PHP version is always ``MAJOR.MINOR``.
VERSION_RE = re.compile(r"^\d{1,2}\.\d{1,2}$")

#: The directives an operator may override per application.
OVERRIDABLE_SETTINGS: tuple[str, ...] = (
    "memory_limit",
    "upload_max_filesize",
    "post_max_size",
    "max_execution_time",
    "error_log",
    "open_basedir",
)

MEMORY_RE = re.compile(r"^\d{1,5}[KMG]?$")
INTEGER_RE = re.compile(r"^\d{1,5}$")

#: The PHP-FPM service unit of a version.
SERVICE_TEMPLATE = "php{version}-fpm"

#: The first PHP version that knows the directive ``decorate_workers_output``.
#: The older versions of the runtime refuse a pool that carries it.
DECORATE_WORKERS_OUTPUT_SINCE = "8.0"


def _version_tuple(value: str) -> tuple[int, ...]:
    """A PHP version as a tuple of numbers."""
    return tuple(int(part) for part in value.split("."))


def supports_decorate_workers_output(version: str) -> bool:
    """Does the version of the runtime know the directive?

    ``decorate_workers_output`` was introduced in PHP 8.0.  A pool of an
    older version that carries the directive is refused by the runtime, so
    the panel only writes it when the version understands it.
    """
    return _version_tuple(version) >= _version_tuple(DECORATE_WORKERS_OUTPUT_SINCE)


def validate_php_version(value: str) -> str:
    """Validate a PHP version such as ``8.2``."""
    version = (value or "").strip()
    if not VERSION_RE.match(version):
        raise HostingError(f"'{value}' is not a valid PHP version")
    if version not in SUPPORTED_VERSIONS:
        raise HostingError(f"PHP {version} is not supported by this panel")
    return version


def fpm_binary(version: str) -> str:
    """The path of the PHP-FPM binary of a version."""
    return f"/usr/sbin/php-fpm{validate_php_version(version)}"


def fpm_service(version: str) -> str:
    """The systemd unit of the PHP-FPM service of a version."""
    return SERVICE_TEMPLATE.format(version=validate_php_version(version))


def pool_directory(version: str) -> Path:
    """The directory that holds the pools of a PHP version."""
    return Path(f"/etc/php/{validate_php_version(version)}/fpm/pool.d")


def pool_path(version: str, slug: str) -> Path:
    """The pool file of an application."""
    return pool_directory(version) / f"{validate_slug(slug)}.conf"


def socket_path(version: str, slug: str) -> str:
    """The Unix socket of the pool of an application."""
    return (
        f"{settings.HOSTING_PHP_FPM_SOCKET_DIR.rstrip('/')}"
        f"/php{validate_php_version(version)}-fpm-{validate_slug(slug)}.sock"
    )


def default_open_basedir(app_root: str, extra: list[str] | None = None) -> str:
    """The ``open_basedir`` of a pool.

    The application may only reach its own root and the temporary directories
    of the system.
    """
    paths = [f"{app_root.rstrip('/')}/", "/tmp/", "/var/tmp/"]
    for item in extra or []:
        candidate = item.strip()
        if not candidate:
            continue
        if not candidate.startswith("/") or ".." in Path(candidate).parts:
            raise HostingError(f"'{item}' is not a valid open_basedir entry")
        if any(char in candidate for char in ("\x00", "\r", "\n", ":", ";", " ")):
            raise HostingError(f"'{item}' is not a valid open_basedir entry")
        paths.append(candidate if candidate.endswith("/") else candidate + "/")
    return ":".join(paths)


def validate_php_settings(settings_map: dict[str, Any] | None) -> dict[str, str]:
    """Validate the per-application PHP overrides."""
    validated: dict[str, str] = {}
    for key, value in (settings_map or {}).items():
        if key not in OVERRIDABLE_SETTINGS:
            raise HostingError(f"'{key}' is not an overridable PHP setting")
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        if key in ("memory_limit", "upload_max_filesize", "post_max_size"):
            if not MEMORY_RE.match(text):
                raise HostingError(f"'{text}' is not a valid value for {key}")
        elif key == "max_execution_time":
            if not INTEGER_RE.match(text):
                raise HostingError(f"'{text}' is not a valid value for max_execution_time")
        elif key == "error_log":
            if not text.startswith("/") or ".." in Path(text).parts:
                raise HostingError("The PHP error log must be an absolute path")
            if any(char in text for char in ("\x00", "\r", "\n", ";", " ")):
                raise HostingError("The PHP error log path is invalid")
        elif key == "open_basedir":
            for entry in text.split(":"):
                entry = entry.strip()
                if not entry:
                    continue
                if not entry.startswith("/") or ".." in Path(entry).parts:
                    raise HostingError(f"'{entry}' is not a valid open_basedir entry")
                if any(char in entry for char in ("\x00", "\r", "\n", ";", " ")):
                    raise HostingError(f"'{entry}' is not a valid open_basedir entry")
        validated[key] = text
    return validated


def render_pool(spec: PhpSpec, *, app_root: str) -> str:
    """Render the pool file of an application."""
    overrides = validate_php_settings(spec.php_settings)
    open_basedir = overrides.get("open_basedir")
    extra_entries = (
        [entry for entry in open_basedir.split(":") if entry.strip()] if open_basedir else []
    )
    return render(
        "php_fpm_pool.conf.j2",
        slug=spec.slug,
        pool_name=spec.slug,
        app_user=spec.app_user,
        app_group=spec.app_group,
        socket_path=spec.socket_path,
        listen_owner=spec.listen_owner,
        listen_group=spec.listen_group,
        listen_mode=spec.listen_mode,
        pm=spec.pm,
        pm_max_children=spec.pm_max_children,
        pm_start_servers=spec.pm_start_servers,
        pm_min_spare_servers=spec.pm_min_spare_servers,
        pm_max_spare_servers=spec.pm_max_spare_servers,
        pm_max_requests=spec.pm_max_requests,
        request_terminate_timeout=spec.request_terminate_timeout,
        open_basedir=default_open_basedir(app_root, extra_entries),
        memory_limit=overrides.get("memory_limit", "256M"),
        upload_max_filesize=overrides.get("upload_max_filesize", "64M"),
        post_max_size=overrides.get("post_max_size", "64M"),
        max_execution_time=overrides.get("max_execution_time", "300"),
        error_log=overrides.get("error_log", spec.error_log),
        php_version=spec.php_version,
        decorate_workers_output=supports_decorate_workers_output(spec.php_version),
    )


@dataclass
class PoolState:
    """The result of a pool operation."""

    ok: bool
    message: str = ""
    stdout: str = ""
    stderr: str = ""


async def write_pool(
    executor: NodeExecutor,
    spec: PhpSpec,
    *,
    app_root: str,
) -> PoolState:
    """Write the pool file of an application.

    The file is written but not activated: the caller validates the pool and
    reloads the service only when the validation succeeded.
    """
    content = render_pool(spec, app_root=app_root)
    path = pool_path(spec.php_version, spec.slug)
    await executor.ensure_directory(str(path.parent), owner="root", group="root", mode=0o755)

    # The error log of the pool is opened by the worker of the application,
    # so the file has to belong to the account of the application.
    if spec.error_log:
        log = await executor.write_privileged_file(
            spec.error_log, "", mode=0o640, owner=spec.app_user, group=spec.app_group
        )
        if not log.ok:
            return PoolState(
                ok=False,
                message="The error log of the application could not be prepared",
                stdout=log.stdout,
                stderr=log.stderr,
            )

    result = await executor.write_privileged_file(
        str(path), content, mode=0o644, owner="root", group="root"
    )
    if not result.ok:
        return PoolState(
            ok=False,
            message="The PHP-FPM pool could not be written",
            stdout=result.stdout,
            stderr=result.stderr,
        )
    return PoolState(ok=True, message=f"The PHP-FPM pool {path} was written")


async def validate_pool(executor: NodeExecutor, version: str) -> PoolState:
    """Validate the configuration of a PHP-FPM installation."""
    result = await executor.run_command([fpm_binary(version), "-t"], timeout=60)
    return PoolState(
        ok=result.ok,
        message=(
            f"The configuration of PHP-FPM {version} is valid"
            if result.ok
            else f"The configuration of PHP-FPM {version} is invalid"
        ),
        stdout=result.stdout,
        stderr=result.stderr,
    )


async def reload_service(executor: NodeExecutor, version: str, action: str = "reload") -> PoolState:
    """Reload (or start) the PHP-FPM service of a version."""
    result = await executor.run_command(
        ["/bin/systemctl", action, fpm_service(version)], timeout=90
    )
    return PoolState(
        ok=result.ok,
        message=(
            f"php{version}-fpm {action} succeeded"
            if result.ok
            else f"php{version}-fpm {action} failed"
        ),
        stdout=result.stdout,
        stderr=result.stderr,
    )


async def remove_pool(executor: NodeExecutor, version: str, slug: str) -> PoolState:
    """Remove the pool file of an application."""
    path = pool_path(version, slug)
    result = await executor.remove_file(str(path))
    if not result.ok:
        return PoolState(
            ok=False,
            message=f"The PHP {version} pool could not be removed",
            stdout=result.stdout,
            stderr=result.stderr,
        )
    return PoolState(ok=True, message=f"The PHP {version} pool for {slug} was removed")


async def discover_versions(executor: NodeExecutor) -> list[str]:
    """Discover the PHP versions that are installed on the host.

    The panel only offers a version that is really installed: a pool of a
    missing version would never start.
    """
    # The privileged daemon only accepts a package listing without a
    # positional pattern, so the packages are filtered here.
    result = await executor.run_command(
        ["/usr/bin/dpkg-query", "-W", "-f=${Package}\n"], timeout=30
    )
    versions: list[str] = []
    if result.ok:
        for line in result.stdout.splitlines():
            match = re.match(r"^php(\d+\.\d+)-fpm$", line.strip())
            if not match:
                continue
            version = match.group(1)
            if version in SUPPORTED_VERSIONS and version not in versions:
                versions.append(version)
    if not versions:
        # A host without dpkg (or a mocked executor) still gets the versions
        # the panel is configured for, so the operator can pick one.
        versions = [version for version in SUPPORTED_VERSIONS]
    return sorted(versions, key=lambda item: tuple(int(part) for part in item.split(".")))

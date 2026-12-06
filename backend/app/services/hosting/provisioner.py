"""Atomic staging, validation and rollback of every host configuration change.

Every change of the hosting plane follows the same three steps:

1. the new content is written and the previous content is snapshotted,
2. the configuration is validated (``nginx -t``, ``php-fpm<version> -t``),
3. the services are reloaded.

If step 2 or step 3 fails, the snapshot is restored, the services are
reloaded again and the caller receives the error output of the failed
command.  A site therefore never stays behind with a configuration that the
services rejected.
"""
from __future__ import annotations

import posixpath
from dataclasses import dataclass, field, replace
from typing import Sequence

from app.core.config import settings
from app.services.executor import NodeExecutor
from app.services.hosting import php_fpm, python_app
from app.services.hosting.domains import DomainError, normalize_hostname, normalize_slug
from app.services.hosting.spec import (
    DomainAlias,
    HostingError,
    PhpSpec,
    PythonSpec,
    SiteSpec,
)
from app.services.hosting.templates import (
    ALLOWED_LOG_ROOTS,
    catchall_config_path,
    catchall_enabled_path,
    render_catchall,
    render_redirect_aliases,
    render_vhost,
    vhost_config_path,
    vhost_enabled_path,
)

#: The directories the provisioner may write to.  The privileged daemon
#: enforces a similar allowlist; this list is the first line of defence and
#: keeps a programming error from writing into an unexpected place.
ALLOWED_WRITE_ROOTS: tuple[str, ...] = (
    "/etc/nginx/",
    "/etc/php/",
    "/etc/systemd/system/",
    "/srv/apps/",
    "/usr/lib/nexopanel/",
    "/var/log/panel/",
    "/var/www/",
)

#: The directories a symlink may point into.
ALLOWED_LINK_ROOTS: tuple[str, ...] = (
    "/etc/nginx/sites-available/",
    "/etc/nginx/snippets/",
)

#: The web server account that has to reach the sockets of the applications.
WEB_USER = "www-data"


class ProvisioningError(HostingError):
    """Raised when a configuration change could not be completed.

    The message contains the output of the failed command, so an operator can
    see *why* the host refused the configuration without opening a log file.
    """

    def __init__(self, message: str, *, stdout: str = "", stderr: str = "") -> None:
        super().__init__(message)
        self.stdout = stdout
        self.stderr = stderr


@dataclass(frozen=True)
class ConfigFile:
    """One file the provisioner writes."""

    path: str
    content: str
    mode: int = 0o644
    owner: str | None = None
    group: str | None = None


@dataclass
class Snapshot:
    """The previous state of one file."""

    path: str
    existed: bool
    content: bytes = b""
    mode: int = 0o644


@dataclass
class SitePlan:
    """Everything the panel wants to be true on the host for one site."""

    slug: str
    runtime_type: str = "php"
    primary_domain: str = ""
    aliases: list[DomainAlias] = field(default_factory=list)
    mount_path: str = "/"
    app_user: str = ""
    app_group: str = ""
    document_root: str = ""
    static_root: str = ""
    php_version: str = ""
    php_settings: dict[str, object] = field(default_factory=dict)
    python_version: str = ""
    server_mode: str = "gunicorn_wsgi"
    entry_point: str = ""
    workers: int = 2
    ssl_enabled: bool = False
    ssl_cert_path: str = ""
    ssl_key_path: str = ""
    force_https: bool = False
    hsts: bool = False
    custom_directives: str = ""
    env_vars: dict[str, str] = field(default_factory=dict)
    is_catchall_fallback: bool = False
    requirements: str | None = None
    pyproject: bool = False
    install_dependencies: bool = False


@dataclass
class ApplyResult:
    """The outcome of a host operation."""

    ok: bool = True
    message: str = ""
    steps: list[str] = field(default_factory=list)
    stdout: str = ""
    stderr: str = ""

    def add_step(self, step: str) -> None:
        self.steps.append(step)


# ---------------------------------------------------------------------------
# Paths and validation
# ---------------------------------------------------------------------------
def validate_target_path(path: str) -> str:
    """Validate the destination of a configuration file."""
    raw = (path or "").strip()
    if not raw.startswith("/"):
        raise ProvisioningError(f"The configuration path must be absolute: {path!r}")
    if any(char in raw for char in ("\x00", "\r", "\n")):
        raise ProvisioningError(f"The configuration path is invalid: {path!r}")
    normalized = posixpath.normpath(raw)
    if normalized != raw.rstrip("/"):
        raise ProvisioningError(f"The configuration path is not normalised: {path!r}")
    if not any(normalized.startswith(root) for root in ALLOWED_WRITE_ROOTS):
        raise ProvisioningError(f"The configuration path is not allowed: {path!r}")
    return normalized


def validate_link_path(path: str) -> str:
    """Validate the destination of a symlink."""
    raw = (path or "").strip()
    if not raw.startswith("/"):
        raise ProvisioningError(f"The link path must be absolute: {path!r}")
    if any(char in raw for char in ("\x00", "\r", "\n")):
        raise ProvisioningError(f"The link path is invalid: {path!r}")
    normalized = posixpath.normpath(raw)
    if not any(normalized.startswith(root) for root in ALLOWED_LINK_ROOTS):
        raise ProvisioningError(f"The link path is not allowed: {path!r}")
    return normalized


def vhost_paths(slug: str) -> tuple[str, str]:
    """The nginx configuration paths of an application."""
    return vhost_config_path(slug), vhost_enabled_path(slug)


async def _snapshot(executor: NodeExecutor, path: str) -> Snapshot:
    """Read the current content of a file."""
    data = b""
    try:
        data = await executor.read_bytes(path)
    except Exception:
        # The file manager read is deliberately narrow; the hosting roots are
        # read through the dedicated operation of the executor.
        try:
            data = await executor.read_hosting_file(path) or b""
        except Exception:
            data = b""
    if not data:
        return Snapshot(path=path, existed=False)
    return Snapshot(path=path, existed=True, content=data)


async def _restore(executor: NodeExecutor, snapshots: Sequence[Snapshot]) -> list[str]:
    """Restore the previous state of every file."""
    restored: list[str] = []
    for snapshot in snapshots:
        if snapshot.existed:
            await executor.write_privileged_file(
                snapshot.path,
                snapshot.content.decode("utf-8", errors="replace"),
                mode=snapshot.mode,
            )
            restored.append(f"restore:{snapshot.path}")
        else:
            await executor.remove_file(snapshot.path)
            restored.append(f"remove:{snapshot.path}")
    return restored


async def _run(
    executor: NodeExecutor,
    command: Sequence[str],
    *,
    timeout: int = 120,
) -> tuple[bool, str, str]:
    """Run one command and return ``(ok, stdout, stderr)``."""
    result = await executor.run_command(list(command), timeout=timeout)
    return result.ok, result.stdout, result.stderr


# ---------------------------------------------------------------------------
# Specification building
# ---------------------------------------------------------------------------
def build_spec(plan: SitePlan) -> SiteSpec:
    """Build the runtime specification of a site plan."""
    try:
        slug = normalize_slug(plan.slug)
        primary_domain = normalize_hostname(plan.primary_domain)
    except DomainError as exc:
        raise ProvisioningError(str(exc)) from exc

    aliases = [
        alias if isinstance(alias, DomainAlias) else DomainAlias(**dict(alias))
        for alias in plan.aliases
    ]
    common = {
        "slug": slug,
        "app_user": plan.app_user or python_app.app_user(slug),
        "app_group": plan.app_group or python_app.app_group(slug),
        "primary_domain": primary_domain,
        "aliases": aliases,
        "mount_path": plan.mount_path or "/",
        "document_root": plan.document_root,
        "ssl_enabled": bool(plan.ssl_enabled),
        "ssl_cert_path": plan.ssl_cert_path,
        "ssl_key_path": plan.ssl_key_path,
        "force_https": bool(plan.force_https),
        "hsts": bool(plan.hsts),
        "custom_directives": plan.custom_directives,
        "access_log": f"/var/log/panel/{slug}/access.log",
        "error_log": f"/var/log/panel/{slug}/error.log",
        "acme_webroot": str(settings.HOSTING_ACME_WEBROOT),
        "is_catchall_fallback": bool(plan.is_catchall_fallback),
    }

    if plan.runtime_type == "php":
        version = php_fpm.validate_php_version(plan.php_version or "8.2")
        return PhpSpec(
            **common,
            runtime_type="php",
            runtime_version=version,
            php_version=version,
            socket_path=php_fpm.socket_path(version, slug),
            php_settings=dict(plan.php_settings or {}),
            entry_point="index.php",
        )
    if plan.runtime_type == "python":
        version = python_app.validate_python_version(plan.python_version or "3.12")
        return PythonSpec(
            **common,
            runtime_type="python",
            runtime_version=version,
            app_socket=python_app.socket_path(slug),
            static_root=plan.static_root or plan.document_root,
            server_mode=python_app.validate_server_mode(plan.server_mode),
            entry_point=python_app.validate_entry_point(plan.entry_point or "app:application"),
            workers=int(plan.workers or 2),
            socket_activated=plan.server_mode == "uvicorn_asgi",
        )
    raise ProvisioningError(f"Unsupported runtime type: {plan.runtime_type!r}")


# ---------------------------------------------------------------------------
# Applying a site
# ---------------------------------------------------------------------------
async def apply_site(executor: NodeExecutor, plan: SitePlan) -> ApplyResult:
    """Apply the configuration of a site to the host.

    The account, the directories, the runtime and the nginx configuration are
    prepared one after the other.  The nginx configuration is validated before
    nginx is reloaded; when the validation fails, the previous configuration is
    restored and the runtime of the site is left untouched.
    """
    result = ApplyResult()
    try:
        spec = build_spec(plan)
    except HostingError as exc:
        return ApplyResult(ok=False, message=str(exc), steps=result.steps)

    slug = spec.slug
    config_path = vhost_config_path(slug)
    enabled_path = vhost_enabled_path(slug)

    # 1. The account of the application and its directories.
    account = await python_app.ensure_account(executor, slug)
    if not account.ok:
        return ApplyResult(
            ok=False,
            message=account.message,
            steps=result.steps,
            stdout=account.stdout,
            stderr=account.stderr,
        )
    result.add_step(f"account:{spec.app_user}")

    directories = await python_app.ensure_directories(
        executor,
        slug,
        document_root=spec.document_root,
        static_root=getattr(spec, "static_root", "") or spec.document_root,
    )
    if not directories.ok:
        return ApplyResult(
            ok=False,
            message=directories.message,
            steps=result.steps,
            stdout=directories.stdout,
            stderr=directories.stderr,
        )
    result.add_step(f"directories:{spec.document_root}")

    # 2. The runtime of the application.
    if spec.is_php:
        environment = await python_app.write_application_environment(
            executor, slug, plan.env_vars
        )
        if not environment.ok:
            return ApplyResult(
                ok=False,
                message=environment.message,
                steps=result.steps,
                stdout=environment.stdout,
                stderr=environment.stderr,
            )
        pool = await php_fpm.write_pool(
            executor,
            spec,  # type: ignore[arg-type]
            app_root=str(python_app.app_root(slug)),
        )
        if not pool.ok:
            return ApplyResult(
                ok=False,
                message=pool.message,
                steps=result.steps,
                stdout=pool.stdout,
                stderr=pool.stderr,
            )
        validation = await php_fpm.validate_pool(executor, spec.php_version)
        if not validation.ok:
            await php_fpm.remove_pool(executor, spec.php_version, slug)
            return ApplyResult(
                ok=False,
                message=validation.message,
                steps=result.steps,
                stdout=validation.stdout,
                stderr=validation.stderr,
            )
        result.add_step(f"php-pool:{spec.php_version}")
    else:
        shared = await python_app.install_shared_files(executor)
        if not shared.ok:
            return ApplyResult(
                ok=False,
                message=shared.message,
                steps=result.steps,
                stdout=shared.stdout,
                stderr=shared.stderr,
            )
        environment = await python_app.write_environment(
            executor,
            spec,  # type: ignore[arg-type]
            plan.env_vars,
            requirements=plan.requirements or "requirements.txt",
            pyproject=bool(plan.pyproject),
        )
        if not environment.ok:
            return ApplyResult(
                ok=False,
                message=environment.message,
                steps=result.steps,
                stdout=environment.stdout,
                stderr=environment.stderr,
            )
        units = await python_app.write_units(executor, spec)  # type: ignore[arg-type]
        if not units.ok:
            return ApplyResult(
                ok=False,
                message=units.message,
                steps=result.steps,
                stdout=units.stdout,
                stderr=units.stderr,
            )
        result.add_step("python-unit")

    # 3. The nginx configuration.
    try:
        vhost = render_vhost(spec)
        redirects = render_redirect_aliases(spec)
    except HostingError as exc:
        return ApplyResult(ok=False, message=str(exc), steps=result.steps)

    snapshot = await _snapshot(executor, config_path)
    write = await executor.write_privileged_file(config_path, vhost, mode=0o644)
    if not write.ok:
        return ApplyResult(
            ok=False,
            message="The nginx configuration could not be written",
            steps=result.steps,
            stdout=write.stdout,
            stderr=write.stderr,
        )
    if redirects:
        redirect_path = f"{config_path}.redirects"
        redirect_snapshot = await _snapshot(executor, redirect_path)
        write = await executor.write_privileged_file(redirect_path, redirects, mode=0o644)
        if not write.ok:
            await _restore(executor, [snapshot])
            return ApplyResult(
                ok=False,
                message="The redirect configuration could not be written",
                steps=result.steps,
                stdout=write.stdout,
                stderr=write.stderr,
            )
    else:
        redirect_path = ""
        redirect_snapshot = None

    link = await executor.create_symlink(config_path, enabled_path)
    if not link.ok:
        await _restore(executor, [snapshot])
        if redirect_snapshot is not None:
            await _restore(executor, [redirect_snapshot])
        return ApplyResult(
            ok=False,
            message="The nginx configuration could not be enabled",
            steps=result.steps,
            stdout=link.stdout,
            stderr=link.stderr,
        )

    ok, stdout, stderr = await _run(executor, ["/usr/sbin/nginx", "-t"])
    if not ok:
        await _restore(executor, [snapshot])
        if redirect_snapshot is not None:
            await _restore(executor, [redirect_snapshot])
        await executor.remove_file(enabled_path)
        await _run(executor, ["/bin/systemctl", "reload", "nginx"])
        return ApplyResult(
            ok=False,
            message="The nginx configuration was rejected",
            steps=result.steps,
            stdout=stdout,
            stderr=stderr,
        )
    result.add_step("nginx:validated")

    ok, stdout, stderr = await _run(executor, ["/bin/systemctl", "reload", "nginx"])
    if not ok:
        await _restore(executor, [snapshot])
        if redirect_snapshot is not None:
            await _restore(executor, [redirect_snapshot])
        await _run(executor, ["/bin/systemctl", "reload", "nginx"])
        return ApplyResult(
            ok=False,
            message="nginx could not be reloaded",
            steps=result.steps,
            stdout=stdout,
            stderr=stderr,
        )
    result.add_step("nginx:reloaded")

    # 4. The application is started after the configuration is live.
    if spec.is_python:
        started = await python_app.start_application(
            executor, slug, socket_activated=bool(getattr(spec, "socket_activated", False))
        )
        if not started.ok:
            return ApplyResult(
                ok=False,
                message=started.message,
                steps=result.steps,
                stdout=started.stdout,
                stderr=started.stderr,
            )
        result.add_step("python:started")
    else:
        reloaded = await php_fpm.reload_service(executor, spec.php_version)
        if not reloaded.ok:
            return ApplyResult(
                ok=False,
                message=reloaded.message,
                steps=result.steps,
                stdout=reloaded.stdout,
                stderr=reloaded.stderr,
            )
        result.add_step(f"php:{spec.php_version}:reloaded")

    result.message = f"The configuration of {slug} was applied"
    return result


async def switch_php_version(
    executor: NodeExecutor,
    plan: SitePlan,
    *,
    new_version: str,
    old_version: str = "",
) -> ApplyResult:
    """Switch a site to another PHP version without downtime.

    The order of the steps matters:

    1. the pool of the new version is written and validated
       (``php-fpm<new> -t``) - the old pool keeps serving the requests,
    2. the new PHP-FPM service is reloaded,
    3. nginx is switched over to the new socket and validated
       (``nginx -t``),
    4. nginx is reloaded,
    5. the old pool is removed.

    When a step fails, the previous nginx configuration is restored, the new
    pool is removed and the site keeps serving requests with the old version.
    """
    result = ApplyResult()
    slug = plan.slug
    try:
        version = php_fpm.validate_php_version(new_version)
        previous_version = php_fpm.validate_php_version(old_version) if old_version else ""
    except HostingError as exc:
        return ApplyResult(ok=False, message=str(exc), steps=result.steps)

    switched = replace(plan, php_version=version, runtime_type="php")
    try:
        spec = build_spec(switched)
    except HostingError as exc:
        return ApplyResult(ok=False, message=str(exc), steps=result.steps)
    if not isinstance(spec, PhpSpec):  # pragma: no cover - defensive
        return ApplyResult(ok=False, message="The site does not run PHP", steps=result.steps)

    # 1. The new pool is written and validated while the old one is live.
    pool = await php_fpm.write_pool(
        executor, spec, app_root=str(python_app.app_root(slug))
    )
    if not pool.ok:
        return ApplyResult(
            ok=False,
            message=pool.message,
            steps=result.steps,
            stdout=pool.stdout,
            stderr=pool.stderr,
        )
    validation = await php_fpm.validate_pool(executor, version)
    if not validation.ok:
        await php_fpm.remove_pool(executor, version, slug)
        return ApplyResult(
            ok=False,
            message=validation.message,
            steps=result.steps,
            stdout=validation.stdout,
            stderr=validation.stderr,
        )
    result.add_step(f"php-pool:{version}:validated")

    # 2. The new service is activated before nginx points at it.
    reloaded = await php_fpm.reload_service(executor, version, "reload")
    if not reloaded.ok:
        reloaded = await php_fpm.reload_service(executor, version, "restart")
    if not reloaded.ok:
        await php_fpm.remove_pool(executor, version, slug)
        return ApplyResult(
            ok=False,
            message=f"php{version}-fpm could not be started",
            steps=result.steps,
            stdout=reloaded.stdout,
            stderr=reloaded.stderr,
        )
    result.add_step(f"php:{version}:reloaded")

    # 3. nginx is switched over to the new socket.
    config_path = vhost_config_path(slug)
    enabled_path = vhost_enabled_path(slug)
    redirect_path = f"{config_path}.redirects"

    snapshot = await _snapshot(executor, config_path)
    redirect_snapshot = await _snapshot(executor, redirect_path)
    try:
        vhost = render_vhost(spec)
        redirects = render_redirect_aliases(spec)
    except HostingError as exc:
        await php_fpm.remove_pool(executor, version, slug)
        return ApplyResult(ok=False, message=str(exc), steps=result.steps)

    write = await executor.write_privileged_file(config_path, vhost, mode=0o644)
    if not write.ok:
        await php_fpm.remove_pool(executor, version, slug)
        return ApplyResult(
            ok=False,
            message="The nginx configuration could not be written",
            steps=result.steps,
            stdout=write.stdout,
            stderr=write.stderr,
        )
    if redirects:
        write = await executor.write_privileged_file(
            redirect_path, redirects, mode=0o644
        )
    else:
        write = await executor.remove_file(redirect_path)
    if not write.ok:
        await _restore(executor, [snapshot, redirect_snapshot])
        await php_fpm.remove_pool(executor, version, slug)
        return ApplyResult(
            ok=False,
            message="The redirect configuration could not be written",
            steps=result.steps,
            stdout=write.stdout,
            stderr=write.stderr,
        )

    link = await executor.create_symlink(config_path, enabled_path)
    if not link.ok:
        await _restore(executor, [snapshot, redirect_snapshot])
        await php_fpm.remove_pool(executor, version, slug)
        return ApplyResult(
            ok=False,
            message="The nginx configuration could not be enabled",
            steps=result.steps,
            stdout=link.stdout,
            stderr=link.stderr,
        )

    ok, stdout, stderr = await _run(executor, ["/usr/sbin/nginx", "-t"])
    if not ok:
        await _restore(executor, [snapshot, redirect_snapshot])
        await executor.remove_file(enabled_path)
        await php_fpm.remove_pool(executor, version, slug)
        await _run(executor, ["/bin/systemctl", "reload", "nginx"])
        return ApplyResult(
            ok=False,
            message="The nginx configuration was rejected",
            steps=result.steps,
            stdout=stdout,
            stderr=stderr,
        )
    result.add_step("nginx:validated")

    ok, stdout, stderr = await _run(executor, ["/bin/systemctl", "reload", "nginx"])
    if not ok:
        await _restore(executor, [snapshot, redirect_snapshot])
        await php_fpm.remove_pool(executor, version, slug)
        await _run(executor, ["/bin/systemctl", "reload", "nginx"])
        return ApplyResult(
            ok=False,
            message="nginx could not be reloaded",
            steps=result.steps,
            stdout=stdout,
            stderr=stderr,
        )
    result.add_step("nginx:reloaded")

    # 4. The old pool is removed - the site runs on the new version now.
    if previous_version and previous_version != version:
        await php_fpm.remove_pool(executor, previous_version, slug)
        result.add_step(f"php-pool:{previous_version}:removed")

    result.message = f"The application {slug} now uses PHP {version}"
    return result


async def apply_catchall(
    executor: NodeExecutor,
    *,
    document_root: str,
    enabled: bool = True,
) -> ApplyResult:
    """Install or remove the default server of the host."""
    result = ApplyResult()
    config_path = catchall_config_path()
    enabled_path = catchall_enabled_path()

    if not enabled:
        snapshot = await _snapshot(executor, config_path)
        await executor.remove_file(config_path)
        await executor.remove_file(enabled_path)
        ok, stdout, stderr = await _run(executor, ["/usr/sbin/nginx", "-t"])
        if not ok:
            await _restore(executor, [snapshot])
            await _run(executor, ["/bin/systemctl", "reload", "nginx"])
            return ApplyResult(
                ok=False,
                message="The nginx configuration was rejected",
                steps=result.steps,
                stdout=stdout,
                stderr=stderr,
            )
        await _run(executor, ["/bin/systemctl", "reload", "nginx"])
        result.add_step("catchall:removed")
        result.message = "The default server was removed"
        return result

    try:
        content = render_catchall(
            _catchall_spec(document_root),
        )
    except HostingError as exc:
        return ApplyResult(ok=False, message=str(exc), steps=result.steps)

    snapshot = await _snapshot(executor, config_path)
    write = await executor.write_privileged_file(config_path, content, mode=0o644)
    if not write.ok:
        return ApplyResult(
            ok=False,
            message="The default server could not be written",
            steps=result.steps,
            stdout=write.stdout,
            stderr=write.stderr,
        )
    link = await executor.create_symlink(config_path, enabled_path)
    if not link.ok:
        await _restore(executor, [snapshot])
        return ApplyResult(
            ok=False,
            message="The default server could not be enabled",
            steps=result.steps,
            stdout=link.stdout,
            stderr=link.stderr,
        )
    ok, stdout, stderr = await _run(executor, ["/usr/sbin/nginx", "-t"])
    if not ok:
        await _restore(executor, [snapshot])
        await executor.remove_file(enabled_path)
        await _run(executor, ["/bin/systemctl", "reload", "nginx"])
        return ApplyResult(
            ok=False,
            message="The nginx configuration was rejected",
            steps=result.steps,
            stdout=stdout,
            stderr=stderr,
        )
    await _run(executor, ["/bin/systemctl", "reload", "nginx"])
    result.add_step("catchall:enabled")
    result.message = "The default server is active"
    return result


def _catchall_spec(document_root: str):
    """The specification of the default server."""
    from app.services.hosting.spec import CatchAllSpec

    return CatchAllSpec(
        document_root=document_root or "/var/www/panel-catchall",
        access_log="/var/log/panel/catchall/access.log",
        error_log="/var/log/panel/catchall/error.log",
        acme_webroot=str(settings.HOSTING_ACME_WEBROOT),
    )


async def remove_site(executor: NodeExecutor, plan: SitePlan) -> ApplyResult:
    """Remove the configuration of a site from the host.

    The nginx configuration is removed first and validated afterwards; when
    the remaining configuration is invalid, the previous configuration is
    restored.
    """
    result = ApplyResult()
    try:
        slug = normalize_slug(plan.slug)
    except DomainError as exc:
        return ApplyResult(ok=False, message=str(exc), steps=result.steps)

    config_path = vhost_config_path(slug)
    enabled_path = vhost_enabled_path(slug)
    redirect_path = f"{config_path}.redirects"

    snapshot = await _snapshot(executor, config_path)
    redirect_snapshot = await _snapshot(executor, redirect_path)

    await executor.remove_file(config_path)
    await executor.remove_file(redirect_path)
    await executor.remove_file(enabled_path)

    ok, stdout, stderr = await _run(executor, ["/usr/sbin/nginx", "-t"])
    if not ok:
        await _restore(executor, [snapshot])
        if redirect_snapshot.existed:
            await _restore(executor, [redirect_snapshot])
        await executor.create_symlink(config_path, enabled_path)
        await _run(executor, ["/bin/systemctl", "reload", "nginx"])
        return ApplyResult(
            ok=False,
            message="The nginx configuration was rejected",
            steps=result.steps,
            stdout=stdout,
            stderr=stderr,
        )
    await _run(executor, ["/bin/systemctl", "reload", "nginx"])
    result.add_step("nginx:removed")

    if plan.runtime_type == "php" and plan.php_version:
        await php_fpm.remove_pool(executor, plan.php_version, slug)
        result.add_step(f"php-pool:{plan.php_version}:removed")
    if plan.runtime_type == "python":
        await python_app.remove_application(
            executor,
            slug,
            socket_activated=plan.server_mode == "uvicorn_asgi",
        )
        result.add_step("python:stopped")

    result.message = f"The configuration of {slug} was removed"
    return result


# ---------------------------------------------------------------------------
# Generic publishing helpers
# ---------------------------------------------------------------------------
async def publish_config(
    executor: NodeExecutor,
    files: Sequence[ConfigFile],
    *,
    validators: Sequence[Sequence[str]] = (),
    reloads: Sequence[Sequence[str]] = (),
    rollback_validators: Sequence[Sequence[str]] = (),
    links: Sequence[tuple[str, str]] = (),
    timeout: int = 120,
) -> list[str]:
    """Publish a set of configuration files atomically.

    The files are written first, then the validators decide whether the new
    configuration is acceptable.  Only when every validator succeeded the
    services are reloaded.  A failing validator or a failing reload restores
    the previous state of every file and raises :class:`ProvisioningError`.
    """
    if not files and not links:
        raise ProvisioningError("There is nothing to publish")

    actions: list[str] = []
    snapshots: list[Snapshot] = []
    created_links: list[str] = []

    for config_file in files:
        path = validate_target_path(config_file.path)
        snapshots.append(await _snapshot(executor, path))

    try:
        for config_file in files:
            path = validate_target_path(config_file.path)
            result = await executor.write_privileged_file(
                path,
                config_file.content,
                mode=config_file.mode,
                owner=config_file.owner,
                group=config_file.group,
            )
            if not result.ok:
                raise ProvisioningError(
                    f"The configuration file {path} could not be written",
                    stdout=result.stdout,
                    stderr=result.stderr,
                )
            actions.append(f"write:{path}")

        for target, link_path in links:
            link = validate_link_path(link_path)
            link_target = validate_target_path(target)
            result = await executor.create_symlink(link_target, link)
            if not result.ok:
                raise ProvisioningError(
                    f"The configuration {link} could not be enabled",
                    stdout=result.stdout,
                    stderr=result.stderr,
                )
            created_links.append(link)
            actions.append(f"enable:{link}")

        for command in validators:
            ok, stdout, stderr = await _run(executor, command, timeout=timeout)
            if not ok:
                raise ProvisioningError(
                    f"The validation command {' '.join(command)} failed",
                    stdout=stdout,
                    stderr=stderr,
                )
            actions.append(f"validate:{' '.join(command)}")

        for command in reloads:
            ok, stdout, stderr = await _run(executor, command, timeout=timeout)
            if not ok:
                raise ProvisioningError(
                    f"The service command {' '.join(command)} failed",
                    stdout=stdout,
                    stderr=stderr,
                )
            actions.append(f"reload:{' '.join(command)}")
    except ProvisioningError:
        await _restore(executor, snapshots)
        for link in created_links:
            await executor.remove_file(link)
        for command in rollback_validators or validators:
            await _run(executor, command, timeout=timeout)
        for command in reloads:
            await _run(executor, command, timeout=timeout)
        raise

    return actions

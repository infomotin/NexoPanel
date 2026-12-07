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

import asyncio
import posixpath
from dataclasses import dataclass, field, replace
from pathlib import Path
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
    redirect_config_path,
    redirect_enabled_path,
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
    #: The additional ports the site is published on (besides 80 and 443).
    extra_ports: list[int] = field(default_factory=list)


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


#: The default server of the distribution.  It is the only configuration
#: outside of the panel that may claim the role of the default server, and
#: it is disabled while the catch-all of the panel is active.
STOCK_DEFAULT_SITE = "/etc/nginx/sites-available/default"
STOCK_DEFAULT_LINK = "/etc/nginx/sites-enabled/default"


async def _disable_competing_default_server(executor: NodeExecutor) -> bool:
    """Disable the default server of the distribution.

    nginx accepts exactly one ``default_server`` per address and port.  The
    stock site of the distribution claims the role, so the panel disables it
    (only the symlink - the file itself stays untouched) while its own
    catch-all is active.
    """
    if not await executor.path_exists(STOCK_DEFAULT_LINK):
        return False
    data = await executor.read_hosting_file(STOCK_DEFAULT_SITE)
    if not data:
        return False
    if b"default_server" not in data:
        return False
    removed = await executor.remove_file(STOCK_DEFAULT_LINK)
    return removed.ok


async def _restore_competing_default_server(executor: NodeExecutor) -> None:
    """Enable the default server of the distribution again."""
    if not await executor.path_exists(STOCK_DEFAULT_SITE):
        return
    if await executor.path_exists(STOCK_DEFAULT_LINK):
        return
    await executor.create_symlink(STOCK_DEFAULT_SITE, STOCK_DEFAULT_LINK)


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


async def wait_until_live(
    executor: NodeExecutor,
    domain: str,
    marker: str,
    *,
    timeout: float = 10.0,
    interval: float = 0.2,
) -> bool:
    """Wait until the configuration of a site answers on its domain.

    nginx reloads its workers gracefully: the old workers finish the requests
    they are serving and the new ones take over afterwards.  The reload
    command therefore returns before the new configuration is live, and a
    request that is sent immediately afterwards may still be answered by the
    previous configuration.

    Every managed server block sends the marker of its site in the
    ``X-NexoPanel-Site`` header, so the response tells which configuration
    answered the request.

    A host that cannot answer the probe at all (no ``curl``, a mocked
    executor) never blocks the change - the probe is a safety net, not a
    part of the transaction.
    """
    command = [
        "/usr/bin/curl",
        "--silent",
        "--show-error",
        "--output",
        "/dev/null",
        "--write-out",
        "%{http_code} %header{x-nexopanel-site}",
        "--max-time",
        "5",
        "--header",
        f"Host: {domain}",
        "http://127.0.0.1/",
    ]
    deadline = timeout
    waited = 0.0
    while True:
        result = await executor.run_command(command, timeout=30)
        if result.ok:
            parts = (result.stdout or "").strip().split(" ", 1)
            status = parts[0] if parts else ""
            if not status.isdigit() or len(status) != 3:
                # The host did not run the probe - the change is not blocked
                # by a check that could not be made.
                return True
            if len(parts) == 2 and parts[1].strip() == marker:
                return True
        elif not result.stdout and "not found" in (result.stderr or "").lower():
            return True
        if waited >= deadline:
            return False
        await asyncio.sleep(interval)
        waited += interval


def probe_host(domain: str, slug: str) -> str:
    """The host name that a probe of a site uses.

    A wildcard server name matches every host name below its apex, but not
    the apex itself, so the probe uses a host name of the wildcard.  Every
    other deployment is addressed by its own name.
    """
    raw = (domain or "").strip().lower()
    if raw.startswith("*."):
        apex = raw[2:]
        label = (slug or "probe").split("-")[0][:20] or "probe"
        return f"{label}.{apex}"
    return raw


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
        "extra_ports": list(plan.extra_ports or []),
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
        redirect_path = redirect_config_path(slug)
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

    # The redirect aliases have their own server blocks, so their file has
    # to be enabled as well - a configuration that is not enabled is never
    # read by nginx.
    if redirects:
        redirect_link = await executor.create_symlink(
            redirect_path, redirect_enabled_path(slug)
        )
        if not redirect_link.ok:
            await _restore(executor, [snapshot])
            if redirect_snapshot is not None:
                await _restore(executor, [redirect_snapshot])
            await executor.remove_file(enabled_path)
            return ApplyResult(
                ok=False,
                message="The redirect configuration could not be enabled",
                steps=result.steps,
                stdout=redirect_link.stdout,
                stderr=redirect_link.stderr,
            )
        result.add_step("nginx:redirects-enabled")
    else:
        await executor.remove_file(redirect_enabled_path(slug))
        await executor.remove_file(redirect_config_path(slug))

    ok, stdout, stderr = await _run(executor, ["/usr/sbin/nginx", "-t"])
    if not ok:
        await _restore(executor, [snapshot])
        if redirect_snapshot is not None:
            await _restore(executor, [redirect_snapshot])
        await executor.remove_file(enabled_path)
        await executor.remove_file(redirect_enabled_path(slug))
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

    # 4. The new configuration has to be live before the panel reports the
    #    change as applied - nginx reloads its workers gracefully, so the
    #    reload command returns a moment before the new workers serve.
    live = await wait_until_live(
        executor, probe_host(spec.primary_domain, spec.slug), spec.slug
    )
    if not live:
        await _restore(executor, [snapshot])
        if redirect_snapshot is not None:
            await _restore(executor, [redirect_snapshot])
        await executor.remove_file(enabled_path)
        await executor.remove_file(redirect_enabled_path(slug))
        await _run(executor, ["/bin/systemctl", "reload", "nginx"])
        return ApplyResult(
            ok=False,
            message=(
                f"The configuration of {slug} did not become active on "
                f"{spec.primary_domain}"
            ),
            steps=result.steps,
        )
    result.add_step("nginx:live")

    # 5. The application is started after the configuration is live.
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
    redirect_path = redirect_config_path(slug)
    redirect_link_path = redirect_enabled_path(slug)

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

    # The redirect aliases live in their own file, so it has to be enabled
    # as well.
    if redirects:
        redirect_link = await executor.create_symlink(redirect_path, redirect_link_path)
    else:
        redirect_link = await executor.remove_file(redirect_link_path)
    if not redirect_link.ok:
        await _restore(executor, [snapshot, redirect_snapshot])
        await executor.remove_file(enabled_path)
        await php_fpm.remove_pool(executor, version, slug)
        return ApplyResult(
            ok=False,
            message="The redirect configuration could not be enabled",
            steps=result.steps,
            stdout=redirect_link.stdout,
            stderr=redirect_link.stderr,
        )

    ok, stdout, stderr = await _run(executor, ["/usr/sbin/nginx", "-t"])
    if not ok:
        await _restore(executor, [snapshot, redirect_snapshot])
        await executor.remove_file(enabled_path)
        await executor.remove_file(redirect_link_path)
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

    # 4. The new configuration has to be live before the switch is reported
    #    as done - nginx reloads its workers gracefully, so the reload
    #    command returns a moment before the new workers serve.
    live = await wait_until_live(
        executor, probe_host(spec.primary_domain, spec.slug), spec.slug
    )
    if not live:
        await _restore(executor, [snapshot, redirect_snapshot])
        await executor.remove_file(enabled_path)
        await executor.remove_file(redirect_link_path)
        await php_fpm.remove_pool(executor, version, slug)
        await _run(executor, ["/bin/systemctl", "reload", "nginx"])
        return ApplyResult(
            ok=False,
            message=(
                f"The configuration of {slug} did not become active on "
                f"{spec.primary_domain}"
            ),
            steps=result.steps,
        )
    result.add_step("nginx:live")

    # 5. The old pool is removed - the site runs on the new version now.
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
    runtime_type: str = "",
    php_socket: str = "",
    python_socket: str = "",
    static_root: str = "",
    ssl_enabled: bool = False,
    ssl_cert_path: str = "",
    ssl_key_path: str = "",
) -> ApplyResult:
    """Install or remove the default server of the host.

    The default server is the only server block of the host that carries the
    ``default_server`` parameter, so there is never more than one of them.
    It forwards the requests to the site that owns the role.
    """
    result = ApplyResult()
    config_path = catchall_config_path()
    enabled_path = catchall_enabled_path()

    if not enabled:
        snapshot = await _snapshot(executor, config_path)
        await executor.remove_file(config_path)
        await executor.remove_file(enabled_path)
        # The default server of the distribution takes the role back.
        await _restore_competing_default_server(executor)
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
            _catchall_spec(
                document_root,
                runtime_type=runtime_type,
                php_socket=php_socket,
                python_socket=python_socket,
                static_root=static_root,
                ssl_enabled=ssl_enabled,
                ssl_cert_path=ssl_cert_path,
                ssl_key_path=ssl_key_path,
            ),
        )
    except HostingError as exc:
        return ApplyResult(ok=False, message=str(exc), steps=result.steps)

    # nginx refuses to start when the log directory or the document root of
    # the default server does not exist.
    await executor.ensure_directory(
        "/var/log/panel/catchall", owner="www-data", group="www-data", mode=0o755
    )
    if document_root.startswith("/srv/apps/") or document_root.startswith("/var/www/"):
        await executor.ensure_directory(
            document_root, owner="www-data", group="www-data", mode=0o755
        )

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

    # nginx accepts exactly one default server per address and port: the
    # default server of the distribution gives the role back to the panel.
    disabled_stock = await _disable_competing_default_server(executor)
    if disabled_stock:
        result.add_step("catchall:stock-disabled")

    ok, stdout, stderr = await _run(executor, ["/usr/sbin/nginx", "-t"])
    if not ok:
        await _restore(executor, [snapshot])
        await executor.remove_file(enabled_path)
        if disabled_stock:
            await _restore_competing_default_server(executor)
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

    # The default server has to be live before the panel reports the change
    # as applied: nginx reloads its workers gracefully, so the reload
    # command returns a moment before the new workers serve.
    live = await wait_until_live(executor, "catchall.nexopanel.invalid", "catchall")
    if not live:
        await _restore(executor, [snapshot])
        await executor.remove_file(enabled_path)
        if disabled_stock:
            await _restore_competing_default_server(executor)
        await _run(executor, ["/bin/systemctl", "reload", "nginx"])
        return ApplyResult(
            ok=False,
            message="The default server did not become active",
            steps=result.steps,
        )
    result.add_step("catchall:live")
    result.message = "The default server is active"
    return result


def _catchall_spec(
    document_root: str,
    *,
    runtime_type: str = "",
    php_socket: str = "",
    python_socket: str = "",
    static_root: str = "",
    ssl_enabled: bool = False,
    ssl_cert_path: str = "",
    ssl_key_path: str = "",
):
    """The specification of the default server."""
    from app.services.hosting.spec import CatchAllSpec

    return CatchAllSpec(
        document_root=document_root or "/var/www/panel-catchall",
        access_log="/var/log/panel/catchall/access.log",
        error_log="/var/log/panel/catchall/error.log",
        acme_webroot=str(settings.HOSTING_ACME_WEBROOT),
        runtime_type=runtime_type,
        php_socket=php_socket,
        python_socket=python_socket,
        static_root=static_root,
        ssl_enabled=ssl_enabled,
        ssl_cert_path=ssl_cert_path,
        ssl_key_path=ssl_key_path,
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
    redirect_path = redirect_config_path(slug)
    redirect_link_path = redirect_enabled_path(slug)

    snapshot = await _snapshot(executor, config_path)
    redirect_snapshot = await _snapshot(executor, redirect_path)

    await executor.remove_file(config_path)
    await executor.remove_file(redirect_path)
    await executor.remove_file(redirect_link_path)
    await executor.remove_file(enabled_path)

    ok, stdout, stderr = await _run(executor, ["/usr/sbin/nginx", "-t"])
    if not ok:
        await _restore(executor, [snapshot])
        if redirect_snapshot.existed:
            await _restore(executor, [redirect_snapshot])
        await executor.create_symlink(config_path, enabled_path)
        if redirect_snapshot.existed:
            await executor.create_symlink(redirect_path, redirect_link_path)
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

    # The files of the site and its log directory are removed as well: a
    # website that is gone from the panel must not leave its data behind,
    # and the root of the application has to be free for the next site.
    for path in (
        str(python_app.app_root(slug)),
        str(Path(settings.HOSTING_LOG_ROOT) / slug),
    ):
        removal = await executor.remove_app_tree(path)
        if removal.ok:
            result.add_step(f"removed:{path}")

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

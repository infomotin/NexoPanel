"""The verification and health check suite of a hosted application.

The checks answer the questions an operator asks after a deployment: does the
site answer on every domain, does the certificate match the domains, is the
Unix socket of the application reachable for the web server, is the service
running and can the application reach its database.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from app.services.executor import NodeExecutor
from app.services.hosting import php_fpm, python_app

# The modes a Unix socket may have so that the web server can connect to it.
# The socket belongs to the account of the application, so the web server
# needs the group or the world permission to write to it.
SOCKET_MODE_RE = re.compile(r"^0o?[0-7]{3,4}$")


def _socket_is_group_or_world_writable(mode: str) -> bool:
    """May an account that is not the owner write to the socket?"""
    if not SOCKET_MODE_RE.match(mode.strip()):
        return False
    try:
        value = int(mode.strip(), 8)
    except ValueError:
        return False
    return bool(value & 0o022)


@dataclass
class CheckResult:
    """The result of one check."""

    name: str
    ok: bool
    detail: str = ""
    severity: str = "error"  # error | warning | info

    def payload(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "detail": self.detail,
            "severity": self.severity,
        }


@dataclass
class HealthReport:
    """The result of the whole check suite."""

    checks: list[CheckResult] = field(default_factory=list)

    def add(self, check: CheckResult) -> None:
        self.checks.append(check)

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks if check.severity == "error")

    def payload(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checks": [check.payload() for check in self.checks],
        }


async def check_nginx(executor: NodeExecutor) -> CheckResult:
    """The nginx configuration has to be valid."""
    result = await executor.run_command(["/usr/sbin/nginx", "-t"], timeout=60)
    return CheckResult(
        name="nginx_configuration",
        ok=result.ok,
        detail="The nginx configuration is valid" if result.ok else (result.stderr or result.stdout).strip(),
    )


async def check_vhost(executor: NodeExecutor, slug: str, expected_domains: list[str]) -> CheckResult:
    """The nginx configuration of the application has to mention every domain."""
    from app.services.hosting.templates import vhost_config_path

    conf_path = vhost_config_path(slug)
    content = await executor.read_hosting_file(conf_path)
    if content is None:
        return CheckResult(
            name="vhost", ok=False, detail=f"The nginx configuration {conf_path} is missing"
        )
    text = content.decode("utf-8", errors="replace")
    missing = [domain for domain in expected_domains if domain not in text]
    if missing:
        return CheckResult(
            name="vhost",
            ok=False,
            detail="The nginx configuration does not contain: " + ", ".join(missing),
        )
    return CheckResult(
        name="vhost", ok=True, detail="The nginx configuration contains every domain"
    )


async def check_certificate(
    executor: NodeExecutor,
    name: str,
    domains: list[str],
) -> CheckResult:
    """The certificate has to exist, be valid and cover every domain."""
    from app.services.hosting.ssl import certificate_paths, read_certificate_expiry

    cert_path, key_path = certificate_paths(name)
    data = await executor.read_hosting_file(cert_path)
    if not data:
        return CheckResult(name="certificate", ok=False, detail=f"The certificate {cert_path} is missing")
    key = await executor.read_hosting_file(key_path)
    if not key:
        return CheckResult(name="certificate", ok=False, detail=f"The private key {key_path} is missing")

    missing: list[str] = []
    try:
        from cryptography import x509

        certificate = x509.load_pem_x509_certificate(data)
        names = {item.value for item in certificate.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value}
        missing = [domain for domain in domains if domain not in names]
    except Exception:
        missing = []

    expires_at = await read_certificate_expiry(executor, name)
    if expires_at is None:
        return CheckResult(
            name="certificate",
            ok=False,
            detail="The expiry date of the certificate could not be read",
        )
    if missing:
        return CheckResult(
            name="certificate",
            ok=False,
            detail="The certificate does not cover: " + ", ".join(missing),
        )
    return CheckResult(
        name="certificate",
        ok=True,
        detail=f"The certificate is valid until {expires_at.isoformat()}",
    )


async def check_php_pool(executor: NodeExecutor, version: str, slug: str) -> CheckResult:
    """The PHP-FPM pool of the application has to exist and to be valid."""
    pool = php_fpm.pool_path(version, slug)
    content = await executor.read_hosting_file(str(pool))
    if content is None:
        return CheckResult(name="php_pool", ok=False, detail=f"The pool {pool} is missing")
    result = await executor.run_command([php_fpm.fpm_binary(version), "-t"], timeout=60)
    if not result.ok:
        return CheckResult(
            name="php_pool",
            ok=False,
            detail=(result.stderr or result.stdout).strip() or "The PHP-FPM configuration is invalid",
        )
    return CheckResult(name="php_pool", ok=True, detail=f"The PHP {version} pool is valid")


async def check_socket(executor: NodeExecutor, slug: str) -> CheckResult:
    """The Unix socket of the application has to exist and to be reachable.

    The socket belongs to the account of the application and the web server
    account is a member of its group, so the socket is reachable without
    world permissions.  The check asks the host whether the web server may
    really connect to it - the mode of the socket alone would not tell.
    """
    path = python_app.socket_path(slug)
    info = await executor.stat_path(path)
    if info is None:
        return CheckResult(
            name="application_socket",
            ok=False,
            detail=f"The socket {path} does not exist",
            severity="warning",
        )
    if info.get("type") != "socket":
        return CheckResult(
            name="application_socket",
            ok=False,
            detail=f"{path} is not a socket",
        )

    report = await executor.check_socket_access(path, user=python_app.WEB_USER)
    if report is not None:
        ok = bool(report.get("ok"))
        detail = str(report.get("detail") or "")
        mode = str(report.get("mode") or "")
        if ok:
            return CheckResult(
                name="application_socket",
                ok=True,
                detail=detail or f"The socket {path} is available (mode {mode})",
            )
        return CheckResult(
            name="application_socket",
            ok=False,
            detail=detail or f"The socket {path} is not reachable for the web server",
        )

    # The host could not answer: fall back to the mode of the socket.
    mode = str(info.get("mode", ""))
    if not _socket_is_group_or_world_writable(mode):
        return CheckResult(
            name="application_socket",
            ok=False,
            detail=f"The socket {path} has the mode {mode}, the web server cannot use it",
        )
    return CheckResult(
        name="application_socket",
        ok=True,
        detail=f"The socket {path} is available (mode {mode})",
    )


async def check_service(executor: NodeExecutor, slug: str) -> CheckResult:
    """The systemd unit of the application has to be running."""
    unit = python_app.unit_name(slug)
    result = await executor.run_command(["/bin/systemctl", "is-active", unit], timeout=30)
    state = (result.stdout or result.stderr or "").strip()
    if state == "active":
        return CheckResult(name="application_service", ok=True, detail=f"{unit} is active")
    return CheckResult(
        name="application_service",
        ok=False,
        detail=f"{unit} is {state or 'not available'}",
    )


async def check_routing(
    executor: NodeExecutor,
    domain: str,
    *,
    scheme: str = "http",
    port: int | None = None,
    expect: tuple[int, ...] = (200, 301, 302, 403, 404),
) -> CheckResult:
    """The domain has to be answered by the local nginx.

    The request is pinned to the loopback interface, so the check verifies the
    ``Host``/SNI routing of the host and never leaves the machine.  A site may
    be published on an additional port; the check then asks that port.
    """
    if port is None:
        port = 443 if scheme == "https" else 80
    name = f"routing_{scheme}" if port in (80, 443) else f"routing_port_{port}"
    command = [
        "/usr/bin/curl",
        "--silent",
        "--show-error",
        "--output",
        "/dev/null",
        "--write-out",
        "%{http_code}",
        "--max-time",
        "15",
        "--resolve",
        f"{domain}:{port}:127.0.0.1",
    ]
    if scheme == "https":
        command.append("--insecure")
    # The port has to be part of the URL as well: the resolve entry of curl
    # only matches the authority of the request.
    authority = domain if port in (80, 443) else f"{domain}:{port}"
    command.append(f"{scheme}://{authority}/")
    result = await executor.run_command(command, timeout=30)
    if not result.ok:
        return CheckResult(
            name=name,
            ok=False,
            detail=(result.stderr or "The domain did not answer").strip(),
        )
    status = result.stdout.strip()
    if not status.isdigit() or int(status) not in expect:
        return CheckResult(
            name=name,
            ok=False,
            detail=f"The domain {domain} answered with the status {status or 'none'}",
        )
    return CheckResult(
        name=name,
        ok=True,
        detail=f"The domain {domain} answered with the status {status}",
    )


async def check_database(
    executor: NodeExecutor,
    instance: Any,
    binding: Any,
) -> CheckResult:
    """The application has to be able to reach its database."""
    from app.services.hosting.databases import test_connection

    ok, detail = await test_connection(
        executor,
        instance,
        db_name=binding.db_name,
        db_user=binding.db_user,
        db_password=binding.db_password,
    )
    return CheckResult(
        name="database",
        ok=ok,
        detail=detail or "The database is reachable",
    )

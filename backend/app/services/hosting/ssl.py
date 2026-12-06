"""The ACME certificate lifecycle of a hosted application.

Certificates are issued with certbot:

* ``http01`` uses the shared web root ``/var/www/_letsencrypt``.  The nginx
  configuration of every site publishes ``/.well-known/acme-challenge/`` so
  the validation files are reachable for every domain of the host.
* ``dns01`` is used for wildcard certificates.  certbot calls the hook that
  the panel installs, the hook publishes the TXT record through the DNS
  provider of the operator and removes it again afterwards.
* ``custom`` uses a certificate the operator manages themselves; the panel
  only references its paths.

Renewal is performed by certbot itself (its timer calls ``certbot renew``),
the panel additionally exposes an explicit renewal action and reads the real
expiry date from the issued certificate.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from app.core.config import settings
from app.services.executor import NodeExecutor
from app.services.hosting.domains import is_wildcard
from app.services.hosting.spec import HostingError

CERTBOT_BINARY = "/usr/bin/certbot"

# The challenge types the panel supports.
SSL_MODES: tuple[str, ...] = ("none", "http01", "dns01", "custom")

# The status a certificate may have.
SSL_STATUSES: tuple[str, ...] = ("none", "pending", "active", "failed", "expiring")

CERT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def validate_ssl_mode(value: str) -> str:
    mode = (value or "none").strip().lower()
    if mode not in SSL_MODES:
        raise HostingError(f"'{value}' is not a supported SSL mode")
    return mode


def certificate_name(primary_domain: str) -> str:
    """The name certbot stores a certificate under.

    A wildcard certificate lives in the directory of its zone, because
    ``*.example.com`` and ``example.com`` share one certificate.
    """
    domain = (primary_domain or "").strip().lower()
    if is_wildcard(domain):
        domain = domain[2:]
    if not CERT_NAME_RE.match(domain):
        raise HostingError(f"'{primary_domain}' cannot be used as a certificate name")
    return domain


def certificate_paths(name: str) -> tuple[str, str]:
    """The paths of a certificate and its private key."""
    return (
        f"/etc/letsencrypt/live/{name}/fullchain.pem",
        f"/etc/letsencrypt/live/{name}/privkey.pem",
    )


def certificate_domains(primary_domain: str, aliases: list[str]) -> list[str]:
    """Every domain a certificate has to cover.

    A wildcard certificate does not cover the zone itself, so the zone is
    added explicitly when the primary domain is a wildcard.
    """
    domains: list[str] = []
    for domain in [primary_domain, *aliases]:
        if not domain:
            continue
        if domain not in domains:
            domains.append(domain)
    if primary_domain and is_wildcard(primary_domain):
        zone = primary_domain[2:]
        if zone not in domains:
            domains.append(zone)
    return domains


@dataclass
class CertificateResult:
    """The outcome of an issuance or a renewal."""

    ok: bool
    message: str = ""
    stdout: str = ""
    stderr: str = ""
    expires_at: datetime | None = None
    certificate_name: str = ""

    def payload(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "message": self.message,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "certificate_name": self.certificate_name,
        }


async def ensure_webroot(executor: NodeExecutor) -> None:
    """Create the shared ACME web root."""
    root = Path(settings.HOSTING_ACME_WEBROOT)
    challenge = root / ".well-known" / "acme-challenge"
    for path in (root, root / ".well-known", challenge):
        result = await executor.ensure_directory(
            str(path), owner="www-data", group="www-data", mode=0o755
        )
        if not result.ok:
            raise HostingError("The ACME challenge directory could not be created")


def _certbot_command(
    *,
    mode: str,
    name: str,
    domains: list[str],
    email: str,
    expand: bool = False,
) -> list[str]:
    """Build the certbot command line for an issuance."""
    command = [
        CERTBOT_BINARY,
        "certonly",
        "--non-interactive",
        "--agree-tos",
        "-m",
        email,
        "--cert-name",
        name,
    ]
    if mode == "dns01":
        command += [
            "--manual",
            "--preferred-challenges",
            "dns",
            "--manual-auth-hook",
            settings.HOSTING_ACME_HOOK_PATH,
            "--manual-cleanup-hook",
            settings.HOSTING_ACME_HOOK_PATH,
            "--manual-public-ip-logging-ok",
        ]
    else:
        command += ["--webroot", "-w", str(settings.HOSTING_ACME_WEBROOT)]
    if expand:
        command.append("--expand")
    for domain in domains:
        command += ["-d", domain]
    return command


async def read_certificate_expiry(executor: NodeExecutor, name: str) -> datetime | None:
    """Read the expiry date of an issued certificate."""
    cert_path, _ = certificate_paths(name)
    data = await executor.read_hosting_file(cert_path)
    if not data:
        return None
    try:
        from cryptography import x509

        certificate = x509.load_pem_x509_certificate(data)
        not_after = certificate.not_valid_after_utc
        return not_after if not_after.tzinfo else not_after.replace(tzinfo=timezone.utc)
    except Exception:
        return None


async def issue_certificate(
    executor: NodeExecutor,
    *,
    primary_domain: str,
    aliases: list[str],
    mode: str = "http01",
    email: str = "",
    expand: bool = False,
) -> CertificateResult:
    """Issue the certificate of an application."""
    ssl_mode = validate_ssl_mode(mode)
    if ssl_mode in ("none", "custom"):
        raise HostingError("This SSL mode does not issue a certificate")

    name = certificate_name(primary_domain)
    domains = certificate_domains(primary_domain, aliases)
    contact = (email or settings.HOSTING_CERTBOT_EMAIL or "").strip()
    if not contact:
        raise HostingError(
            "A contact address is required to issue a certificate; set it in the panel settings"
        )
    if "@" not in contact or len(contact) > 254:
        raise HostingError("The contact address of the certificate is invalid")

    if ssl_mode == "http01":
        await ensure_webroot(executor)

    command = _certbot_command(
        mode=ssl_mode, name=name, domains=domains, email=contact, expand=expand
    )
    result = await executor.run_command(command, timeout=600)
    if not result.ok:
        return CertificateResult(
            ok=False,
            message="The certificate could not be issued",
            stdout=result.stdout,
            stderr=result.stderr,
            certificate_name=name,
        )

    expires_at = await read_certificate_expiry(executor, name)
    return CertificateResult(
        ok=True,
        message=f"The certificate for {name} was issued",
        stdout=result.stdout,
        stderr=result.stderr,
        expires_at=expires_at,
        certificate_name=name,
    )


async def renew_certificate(executor: NodeExecutor, name: str) -> CertificateResult:
    """Renew a certificate."""
    certificate = certificate_name(name)
    result = await executor.run_command(
        [CERTBOT_BINARY, "renew", "--cert-name", certificate], timeout=600
    )
    if not result.ok:
        return CertificateResult(
            ok=False,
            message=f"The certificate for {certificate} could not be renewed",
            stdout=result.stdout,
            stderr=result.stderr,
            certificate_name=certificate,
        )
    expires_at = await read_certificate_expiry(executor, certificate)
    return CertificateResult(
        ok=True,
        message=f"The certificate for {certificate} was renewed",
        stdout=result.stdout,
        stderr=result.stderr,
        expires_at=expires_at,
        certificate_name=certificate,
    )


async def revoke_certificate(executor: NodeExecutor, name: str) -> CertificateResult:
    """Revoke a certificate and remove its renewal configuration.

    The certificate is revoked first (the ACME server withdraws it), then the
    renewal configuration of certbot is deleted, so the timer does not try to
    renew a certificate that the operator removed.
    """
    certificate = certificate_name(name)
    result = await executor.run_command(
        [
            CERTBOT_BINARY,
            "revoke",
            "--cert-name",
            certificate,
            "--non-interactive",
        ],
        timeout=600,
    )
    if not result.ok:
        return CertificateResult(
            ok=False,
            message=f"The certificate for {certificate} could not be revoked",
            stdout=result.stdout,
            stderr=result.stderr,
            certificate_name=certificate,
        )
    await executor.run_command(
        [
            CERTBOT_BINARY,
            "delete",
            "--cert-name",
            certificate,
            "--non-interactive",
        ],
        timeout=120,
    )
    return CertificateResult(
        ok=True,
        message=f"The certificate for {certificate} was revoked",
        stdout=result.stdout,
        stderr=result.stderr,
        certificate_name=certificate,
    )


def certificate_status(expires_at: datetime | None, *, enabled: bool) -> str:
    """Derive the status of a certificate from its expiry date."""
    if not enabled:
        return "none"
    if expires_at is None:
        return "pending"
    now = datetime.now(timezone.utc)
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= now:
        return "failed"
    if (expires_at - now).days <= 14:
        return "expiring"
    return "active"

"""System package manager service layer.

This module holds the *policy* of the package module so that the HTTP layer
stays thin and every rule is unit-testable without a host package manager:

* package-name validation and bulk-operation limits;
* the critical-package list that protects the panel and the hosted sites;
* APT command construction for every supported bulk action;
* parsers for the ``apt-get --simulate`` and ``apt list --upgradable`` output;
* validation of the source-build requests (download URL, Git URL and the
  build/install command), and
* the catalogue of one-click source build presets.

Everything here is deliberately side-effect free: the functions only build
commands and parse output. Performing the operation is the caller's job.
"""
from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from app.core.config import settings
from app.core.validators import validate_package_name

# A single request may not change an unbounded number of packages.
MAX_PACKAGES_PER_OPERATION = 200

# The bulk actions the module understands. ``autoremove`` is the only action
# that does not take an explicit package list.
BULK_ACTIONS: tuple[str, ...] = (
    "install",
    "remove",
    "purge",
    "upgrade",
    "dist-upgrade",
    "hold",
    "unhold",
    "autoremove",
)

# Removing one of these packages takes the panel itself, the SSH access, the
# web server or a hosted site's database down with it. The removal is refused
# unless the operator explicitly confirms it.
CRITICAL_PACKAGES: frozenset[str] = frozenset(
    {
        "apt",
        "ca-certificates",
        "certbot",
        "containerd",
        "dpkg",
        "docker.io",
        "fail2ban",
        "libc6",
        "libssl3",
        "mariadb-server",
        "mysql-server",
        "nginx",
        "nginx-core",
        "openssh-server",
        "postgresql",
        "python3",
        "python3-minimal",
        "pure-ftpd",
        "sudo",
        "supervisor",
        "systemd",
        "systemd-sysv",
        "ufw",
    }
)

# The programs a source build may execute. The build runs untrusted upstream
# code, so the install step may only ever call one of these well-known
# installers. Absolute paths are rejected: a build may not smuggle in a
# different binary.
SOURCE_BUILD_PROGRAMS: frozenset[str] = frozenset(
    {
        "cmake",
        "make",
        "ninja",
        "pip",
        "pip3",
        "python3",
    }
)

# A staged source installation is published below this prefix and nowhere
# else. The privileged daemon refuses every other destination, so a build
# can never overwrite the panel, the operating system or a hosted site.
SOURCE_INSTALL_PREFIXES: tuple[str, ...] = ("/usr/local",)

# A build command is a program plus simple arguments. Shell operators,
# redirections, substitutions and globbing are not part of the grammar.
# An argument may carry a leading ``-``/``--`` so that the standard build
# flags (``--prefix=...``, ``--install``, ``-j4``) remain usable.
_SOURCE_COMMAND_RE = re.compile(
    r"^[A-Za-z0-9_][A-Za-z0-9_.-]*"
    r"(?:\s+-{0,2}[A-Za-z0-9_][A-Za-z0-9_.,=:+%/-]*)*$"
)

_PACKAGE_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9+.:=~*-]*$")

_UPGRADABLE_RE = re.compile(
    r"^(?P<name>[a-z0-9][a-z0-9+.-]*)/(?P<suite>\S+)\s+"
    r"(?P<candidate>\S+)\s+(?P<arch>\S+)\s+"
    r"\[upgradable from:\s*(?P<installed>[^\]]+)\]"
)

_SIZE_RE = re.compile(r"(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>[kKmMgGtT]?)(?:i?B)")

_SIZE_MULTIPLIERS = {
    "": 1,
    "k": 1024,
    "m": 1024**2,
    "g": 1024**3,
    "t": 1024**4,
}

# The URL schemes a source download may use. ``file://``, ``ftp://`` and
# ``data:`` would turn the panel into a local file reader or an exfiltration
# channel.
_ALLOWED_DOWNLOAD_SCHEMES = frozenset({"http", "https"})

_ALLOWED_GIT_SCHEMES = frozenset({"https"})


class PackageServiceError(Exception):
    """Raised when a package request is invalid, unsafe or unsupported."""


# --------------------------------------------------------------------------
# Package names and bulk actions
# --------------------------------------------------------------------------
def validate_package_list(packages: list[str]) -> list[str]:
    """Validate and de-duplicate a list of Debian package specifications.

    A specification may pin a version (``nginx=1.24.0-1``), which is why the
    underlying grammar is a little wider than a plain package name.
    """
    if not packages:
        raise PackageServiceError("At least one package is required")
    if len(packages) > MAX_PACKAGES_PER_OPERATION:
        raise PackageServiceError(
            f"At most {MAX_PACKAGES_PER_OPERATION} packages can be changed at once"
        )
    validated: list[str] = []
    seen: set[str] = set()
    for raw in packages:
        name = str(raw).strip()
        if not name:
            raise PackageServiceError("Package names may not be empty")
        try:
            validate_package_name(name)
        except ValueError as exc:
            raise PackageServiceError(str(exc)) from exc
        if name not in seen:
            seen.add(name)
            validated.append(name)
    return validated


def base_package_name(specification: str) -> str:
    """Return the package name without its version constraint."""
    return specification.split("=", 1)[0].split(":", 1)[0]


def protected_packages(packages: list[str]) -> list[str]:
    """Return the critical packages a removal would touch."""
    protected: list[str] = []
    for package in packages:
        name = base_package_name(package)
        if name in CRITICAL_PACKAGES and name not in protected:
            protected.append(name)
    return protected


def assert_removal_allowed(packages: list[str], *, force: bool) -> None:
    """Refuse to remove a critical package without an explicit confirmation."""
    if force:
        return
    protected = protected_packages(packages)
    if protected:
        raise PackageServiceError(
            "Refusing to remove critical system packages: "
            + ", ".join(sorted(protected))
            + ". Repeat the request with force enabled if this is intentional."
        )


def build_bulk_command(action: str, packages: list[str]) -> list[str]:
    """Return the APT command for a bulk action.

    ``hold``/``unhold`` use ``apt-mark`` because APT itself has no hold
    sub-command. Every other action maps onto ``apt-get``.
    """
    if action not in BULK_ACTIONS:
        raise PackageServiceError(f"Unsupported package action: {action}")
    if action == "autoremove":
        return ["/usr/bin/apt-get", "autoremove", "-y", "-q"]
    if action == "hold":
        return ["/usr/bin/apt-mark", "hold", *packages]
    if action == "unhold":
        return ["/usr/bin/apt-mark", "unhold", *packages]
    if action == "install":
        return ["/usr/bin/apt-get", "install", "-y", "-q", *packages]
    if action == "remove":
        return ["/usr/bin/apt-get", "remove", "-y", "-q", *packages]
    if action == "purge":
        return ["/usr/bin/apt-get", "purge", "-y", "-q", *packages]
    if action == "dist-upgrade":
        # A distribution upgrade may install and remove packages, so the
        # critical-package guard applies to it as well.
        return ["/usr/bin/apt-get", "dist-upgrade", "-y", "-q"]
    return ["/usr/bin/apt-get", "install", "--only-upgrade", "-y", "-q", *packages]


def build_simulation_command(action: str, packages: list[str]) -> list[str]:
    """Return the dry-run command for a bulk action.

    The simulation never touches the package database: ``apt-get -s`` only
    resolves the dependency graph and reports what *would* happen.
    """
    if action == "autoremove":
        return ["/usr/bin/apt-get", "-s", "autoremove"]
    if action == "hold":
        return ["/usr/bin/apt-mark", "show", *packages]
    if action == "unhold":
        return ["/usr/bin/apt-mark", "show", *packages]
    if action == "install":
        return ["/usr/bin/apt-get", "-s", "install", *packages]
    if action == "remove":
        return ["/usr/bin/apt-get", "-s", "remove", *packages]
    if action == "purge":
        return ["/usr/bin/apt-get", "-s", "purge", *packages]
    if action == "dist-upgrade":
        return ["/usr/bin/apt-get", "-s", "dist-upgrade"]
    return ["/usr/bin/apt-get", "-s", "install", "--only-upgrade", *packages]


# --------------------------------------------------------------------------
# Output parsing
# --------------------------------------------------------------------------
def parse_size_bytes(text: str) -> int:
    """Parse an APT size such as ``25.4 MB`` into a byte count."""
    match = _SIZE_RE.search(text or "")
    if not match:
        return 0
    try:
        value = float(match.group("value"))
    except ValueError:
        return 0
    multiplier = _SIZE_MULTIPLIERS.get(match.group("unit").lower(), 1)
    return int(value * multiplier)


def _collect_section_packages(lines: list[str], header: str) -> list[str]:
    """Return the package names listed below a simulation section header.

    ``apt-get --simulate`` prints the affected packages as an indented block
    directly below a header line.  The block ends at the first line that is
    not an indented package list.
    """
    packages: list[str] = []
    collecting = False
    for raw in lines:
        if not collecting:
            if raw.strip().startswith(header):
                collecting = True
            continue
        if not raw.strip():
            if packages:
                break
            continue
        if not raw.startswith((" ", "\t")):
            break
        tokens = raw.split()
        if not tokens or not all(_PACKAGE_TOKEN_RE.match(token) for token in tokens):
            break
        for token in tokens:
            name = token.split(":")[0]
            if name and name not in packages:
                packages.append(name)
    return packages


def parse_simulation_output(output: str) -> dict[str, Any]:
    """Parse the output of ``apt-get --simulate`` into a structured summary."""
    text = output or ""
    lines = text.splitlines()
    new_packages = _collect_section_packages(lines, "The following additional packages will be installed")
    if not new_packages:
        new_packages = _collect_section_packages(lines, "The following NEW packages will be installed")
    upgraded = _collect_section_packages(lines, "The following packages will be upgraded")
    removed = _collect_section_packages(lines, "The following packages will be REMOVED")
    held = _collect_section_packages(lines, "The following packages will be held back")
    if not held:
        held = _collect_section_packages(lines, "The following packages have been kept back")

    summary = ""
    for raw in lines:
        line = raw.strip()
        # ``0 upgraded, 2 newly installed, 1 to remove and 0 not upgraded.``
        if re.match(r"^\d+\s+upgraded,", line):
            summary = line
            break

    download_bytes = 0
    disk_bytes = 0
    for raw in lines:
        line = raw.strip()
        if line.startswith("Need to get "):
            download_bytes = parse_size_bytes(line)
        elif line.startswith("After this operation,"):
            disk_bytes = parse_size_bytes(line)

    return {
        "new_packages": new_packages,
        "upgraded_packages": upgraded,
        "removed_packages": removed,
        "held_packages": held,
        "summary": summary,
        "download_bytes": download_bytes,
        "disk_bytes": disk_bytes,
        "changed": bool(new_packages or upgraded or removed),
    }


def parse_upgradable_output(output: str) -> list[dict[str, str]]:
    """Parse ``apt list --upgradable`` into a list of update records."""
    updates: list[dict[str, str]] = []
    for raw in (output or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("Listing"):
            continue
        match = _UPGRADABLE_RE.match(line)
        if not match:
            continue
        updates.append(
            {
                "name": match.group("name"),
                "suite": match.group("suite"),
                "candidate_version": match.group("candidate"),
                "installed_version": match.group("installed").strip(),
                "architecture": match.group("arch"),
            }
        )
    return updates


# --------------------------------------------------------------------------
# Source build validation
# --------------------------------------------------------------------------
def validate_source_command(command: str, *, label: str = "command") -> list[str]:
    """Validate a build/install command and return its argument vector.

    The command is executed without a shell, so only the grammar matters:
    a program from :data:`SOURCE_BUILD_PROGRAMS` followed by simple
    arguments. Everything else - shell operators, redirections, command
    substitution, absolute paths and relative paths - is rejected.
    """
    cleaned = (command or "").strip()
    if not cleaned:
        raise PackageServiceError(f"The {label} may not be empty")
    if len(cleaned) > 1_024:
        raise PackageServiceError(f"The {label} is too long")
    if any(character in cleaned for character in "\x00\r\n\t"):
        raise PackageServiceError(f"The {label} may not contain control characters")
    if not _SOURCE_COMMAND_RE.match(cleaned):
        raise PackageServiceError(
            f"The {label} must be a program and simple arguments; "
            "shell operators, redirections and substitutions are not allowed"
        )
    parts = cleaned.split()
    program = parts[0]
    if program not in SOURCE_BUILD_PROGRAMS:
        raise PackageServiceError(
            f"The {label} may only run one of: "
            + ", ".join(sorted(SOURCE_BUILD_PROGRAMS))
        )
    return parts


@dataclass(frozen=True)
class StagedInstall:
    """An install command that writes into a staging root instead of ``/usr``.

    ``argv`` is the command that is actually executed, ``env`` holds the
    additional environment variables it needs and ``mode`` records which
    staging mechanism was used (``destdir``, ``pip-root`` or ``prefix``).
    """

    argv: tuple[str, ...]
    env: dict[str, str] = field(default_factory=dict)
    mode: str = "destdir"


def plan_staged_install(install_argv: Sequence[str], stage_root: Path) -> StagedInstall:
    """Redirect an install command into a private staging root.

    Upstream build systems are never executed with root privileges: the
    install step runs unprivileged and is redirected into a staging
    directory that the privileged daemon later publishes:

    * ``make``/``ninja``/``cmake`` honour ``DESTDIR``;
    * ``pip`` (also ``python3 -m pip``) honours ``--root``;
    * ``python3 setup.py install`` honours ``--prefix``.

    A command that honours none of these simply fails with a permission
    error instead of writing to the live system, which is the safe
    outcome.
    """
    argv = [str(item) for item in install_argv]
    if not argv:
        raise PackageServiceError("The install command may not be empty")
    program = argv[0].lower()
    lowered = [item.lower() for item in argv]

    is_pip = program in ("pip", "pip3") or (
        program == "python3" and "pip" in lowered
    )
    if is_pip:
        return StagedInstall(
            argv=tuple(argv + [f"--root={stage_root}"]),
            env={},
            mode="pip-root",
        )

    is_setuptools = (
        program == "python3"
        and any(item.endswith("setup.py") for item in argv)
        and "install" in lowered
    )
    if is_setuptools:
        return StagedInstall(
            argv=tuple(argv + [f"--prefix={stage_root / 'usr' / 'local'}"]),
            env={},
            mode="prefix",
        )

    return StagedInstall(
        argv=tuple(argv),
        env={"DESTDIR": str(stage_root)},
        mode="destdir",
    )


def _resolve_source_host(host: str, allowed_hosts: set[str] | None = None) -> list[str]:
    """Resolve a source host and refuse addresses that are not public."""
    normalized = host.lower().rstrip(".")
    allowed = allowed_hosts if allowed_hosts is not None else {
        str(item).lower().rstrip(".") for item in settings.PACKAGE_SOURCE_ALLOWED_HOSTS
    }
    if not normalized:
        raise PackageServiceError("The source host is invalid")
    if normalized in allowed:
        try:
            ipaddress.ip_address(normalized)
        except ValueError:
            pass
        else:
            raise PackageServiceError("The source host may not be a literal address")
    try:
        address_info = socket.getaddrinfo(normalized, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise PackageServiceError("The source host could not be resolved") from exc
    addresses: list[str] = []
    for info in address_info:
        raw = info[4][0]
        try:
            address = ipaddress.ip_address(raw)
        except ValueError:
            continue
        if normalized not in allowed and not address.is_global:
            raise PackageServiceError(
                "The source host resolves to a non-public address; "
                "add it to NEXOPANEL_PACKAGE_SOURCE_ALLOWED_HOSTS to allow it"
            )
        if raw not in addresses:
            addresses.append(raw)
    if not addresses:
        raise PackageServiceError("The source host could not be resolved")
    return addresses


def resolve_source_addresses(host: str, port: int) -> list[str]:
    """Return the validated public addresses of a source host.

    The caller connects to one of these addresses directly and keeps the
    original host name for the ``Host`` header and TLS SNI.  Pinning the
    address closes the DNS-rebinding window between the policy check and
    the connection.
    """
    return _resolve_source_host(host)


def package_source_allowed_hosts() -> set[str]:
    """Return the configured source-host allowlist in canonical form."""
    return {
        str(item).lower().rstrip(".")
        for item in settings.PACKAGE_SOURCE_ALLOWED_HOSTS
        if str(item).strip()
    }


def validate_source_download_url(url: str) -> str:
    """Validate the *syntax* of a source tarball URL.

    Only ``http``/``https`` are accepted and the URL may not embed
    credentials.  The host is resolved separately (see
    :func:`resolve_source_addresses`) when the download actually starts, so
    that a request is never rejected merely because DNS is temporarily
    unavailable.
    """
    cleaned = (url or "").strip()
    if not cleaned:
        raise PackageServiceError("The source URL is required")
    if len(cleaned) > 1_000:
        raise PackageServiceError("The source URL is too long")
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_DOWNLOAD_SCHEMES:
        raise PackageServiceError(
            "The source URL must use http or https"
        )
    if not parsed.hostname:
        raise PackageServiceError("The source URL does not contain a host")
    if parsed.username or parsed.password:
        raise PackageServiceError("The source URL may not contain credentials")
    if any(character in cleaned for character in "\x00\r\n\t"):
        raise PackageServiceError("The source URL contains control characters")
    return cleaned


def validate_source_git_url(url: str) -> str:
    """Validate the *syntax* of a Git source URL.

    ``file://``, ``ext::`` and other transports are refused: the clone runs
    on the host and must not be able to read local paths or execute an
    arbitrary helper.  Only public ``https://`` repositories are accepted
    here; the package builder has no credential store, so an SSH source
    would otherwise silently fall back to the worker's private keys.
    """
    cleaned = (url or "").strip()
    if not cleaned:
        raise PackageServiceError("The Git URL is required")
    if len(cleaned) > 1_000:
        raise PackageServiceError("The Git URL is too long")
    if "://" not in cleaned:
        raise PackageServiceError(
            "The Git URL must use https; SSH sources require the deployment credential manager"
        )
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_GIT_SCHEMES:
        raise PackageServiceError(
            "The Git URL must use https; SSH sources require the deployment credential manager"
        )
    if not parsed.hostname:
        raise PackageServiceError("The Git URL does not contain a host")
    if parsed.username or parsed.password:
        raise PackageServiceError("The Git URL may not contain credentials")
    if any(character in cleaned for character in "\x00\r\n\t"):
        raise PackageServiceError("The Git URL contains control characters")
    return cleaned


def validate_source_ref(ref: str | None) -> str:
    """Validate an optional branch or tag name."""
    cleaned = (ref or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) > 255:
        raise PackageServiceError("The branch or tag is too long")
    if cleaned.startswith("-"):
        raise PackageServiceError("The branch or tag may not start with an option")
    if any(character in cleaned for character in "\x00\r\n\t ~^:?*[\\"):
        raise PackageServiceError("The branch or tag contains unsupported characters")
    if ".." in cleaned or cleaned.endswith(".lock") or "//" in cleaned:
        raise PackageServiceError("The branch or tag is invalid")
    return cleaned


# --------------------------------------------------------------------------
# Source build presets
# --------------------------------------------------------------------------
SOURCE_BUILD_PRESETS: list[dict[str, Any]] = [
    {
        "name": "Redis Stable",
        "description": "High-performance in-memory database built from the latest stable source tarball.",
        "source_type": "tarball",
        "url": "https://download.redis.io/redis-stable.tar.gz",
        "branch_or_tag": "",
        "configure_flags": "",
        "build_tool": "make",
        "install_command": "make install",
    },
    {
        "name": "Nginx Mainline",
        "description": "Nginx HTTP server compiled with SSL, HTTP/2 and the standard optimizations.",
        "source_type": "tarball",
        "url": "https://nginx.org/download/nginx-1.27.4.tar.gz",
        "branch_or_tag": "",
        "configure_flags": "--prefix=/usr/local/nginx --with-http_ssl_module --with-http_v2_module",
        "build_tool": "make",
        "install_command": "make install",
    },
    {
        "name": "Python 3.13 Source",
        "description": "Official Python 3.13 source build compiled with full LTO optimizations.",
        "source_type": "tarball",
        "url": "https://www.python.org/ftp/python/3.13.2/Python-3.13.2.tar.xz",
        "branch_or_tag": "",
        "configure_flags": "--enable-optimizations --with-lto",
        "build_tool": "make",
        "install_command": "make altinstall",
    },
    {
        "name": "Node.js LTS Source",
        "description": "Node.js V22 LTS JavaScript runtime compiled from the official source archive.",
        "source_type": "tarball",
        "url": "https://nodejs.org/dist/v22.14.0/node-v22.14.0.tar.gz",
        "branch_or_tag": "",
        "configure_flags": "",
        "build_tool": "make",
        "install_command": "make install",
    },
    {
        "name": "PostgreSQL Source",
        "description": "PostgreSQL relational database server compiled from the official release tarball.",
        "source_type": "tarball",
        "url": "https://ftp.postgresql.org/pub/source/v16.4/postgresql-16.4.tar.bz2",
        "branch_or_tag": "",
        "configure_flags": "--prefix=/usr/local/postgresql",
        "build_tool": "make",
        "install_command": "make install",
    },
    {
        "name": "Git from Source",
        "description": "Git SCM compiled from the official release archive.",
        "source_type": "tarball",
        "url": "https://www.kernel.org/pub/software/scm/git/git-2.49.0.tar.gz",
        "branch_or_tag": "",
        "configure_flags": "--prefix=/usr/local",
        "build_tool": "make",
        "install_command": "make install",
    },
]

"""System package manager API: curated stacks, APT store, bulk operations,
update detection, source builds and a persisted operation history.

Every route lives under ``/system/packages`` so the package module owns its
whole URL space. The HTTP layer stays thin: the policy (validation, command
construction, parsing) lives in :mod:`app.services.packages`.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
from collections import deque
from collections.abc import AsyncIterator, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_event
from app.core.config import settings
from app.core.rbac import require_permission
from app.core.validators import validate_package_name
from app.db.models import PackageOperation, User
from app.db.session import get_db
from app.drivers.distro import get_distro_driver
from app.services import apt_index
from app.services import php_runtime
from app.services.deployment_source import (
    DeploymentSourceError,
    clone_repository,
    ingest_archive,
)
from app.services.executor import NodeExecutor, get_node_executor
from app.services.packages import (
    BULK_ACTIONS,
    CRITICAL_PACKAGES,
    SOURCE_BUILD_PRESETS,
    SOURCE_INSTALL_PREFIXES,
    PackageServiceError,
    assert_removal_allowed,
    build_bulk_command,
    build_simulation_command,
    package_source_allowed_hosts,
    parse_simulation_output,
    parse_upgradable_output,
    plan_staged_install,
    protected_packages,
    resolve_source_addresses,
    validate_package_list,
    validate_source_command,
    validate_source_download_url,
    validate_source_git_url,
    validate_source_ref,
)

router = APIRouter(prefix="/system/packages", tags=["System Package Manager"])


class PackageActionRequest(BaseModel):
    packages: list[str] = Field(min_length=1)


class ServiceControlRequest(BaseModel):
    service: str = Field(min_length=1, max_length=64)
    action: str = Field(pattern="^(start|stop|restart|reload)$")


class RemovalConfirmationRequest(BaseModel):
    """Optional body for a removal that may touch critical packages."""

    force: bool = False


class BulkPackageRequest(BaseModel):
    action: Literal[
        "install", "remove", "purge", "upgrade", "dist-upgrade",
        "hold", "unhold", "autoremove",
    ]
    packages: list[str] = Field(default_factory=list)
    force: bool = False


class SourceInstallRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9_.-]+$")
    source_type: Literal["tarball", "git"] = "tarball"
    url: str = Field(min_length=5, max_length=1000)
    branch_or_tag: str | None = None
    configure_flags: str | None = None
    build_tool: Literal["make", "cmake", "python", "custom"] = "make"
    custom_build_command: str | None = None
    install_command: str = "make install"
    checksum_sha256: str | None = None


# --- Curated software catalogue -------------------------------------------

CURATED_STACK_CATALOG: list[dict[str, Any]] = [
    {
        "slug": "nginx",
        "name": "Nginx Web Server",
        "category": "Web Server",
        "description": "High performance asynchronous HTTP server, reverse proxy, and SSL/TLS terminator.",
        "apt_packages": ["nginx"],
        "service": "nginx",
        "icon": "globe",
    },
    {
        "slug": "apache2",
        "name": "Apache HTTP Server",
        "category": "Web Server",
        "description": "Traditional Apache2 web server with .htaccess support and modular architecture.",
        "apt_packages": ["apache2"],
        "service": "apache2",
        "icon": "globe",
    },
    {
        "slug": "php8.5",
        "name": "PHP 8.5 (FPM)",
        "category": "PHP",
        "description": "Next-generation PHP 8.5 runtime with PHP-FPM and standard extensions (mysql, curl, mbstring, xml, zip, gd; OPcache is built in and enabled).",
        "apt_packages": ["php8.5-fpm", "php8.5-cli", "php8.5-mysql", "php8.5-curl", "php8.5-mbstring", "php8.5-xml", "php8.5-zip", "php8.5-gd"],
        "service": "php8.5-fpm",
        "php_version": "8.5",
        "icon": "file-code",
    },
    {
        "slug": "php8.4",
        "name": "PHP 8.4 (FPM)",
        "category": "PHP",
        "description": "Latest PHP 8.4 runtime with PHP-FPM and standard extensions (mysql, curl, mbstring, xml, zip, gd; OPcache is built in and enabled).",
        "apt_packages": ["php8.4-fpm", "php8.4-cli", "php8.4-mysql", "php8.4-curl", "php8.4-mbstring", "php8.4-xml", "php8.4-zip", "php8.4-gd"],
        "service": "php8.4-fpm",
        "php_version": "8.4",
        "icon": "file-code",
    },
    {
        "slug": "php8.3",
        "name": "PHP 8.3 (FPM)",
        "category": "PHP",
        "description": "LTS PHP 8.3 runtime with PHP-FPM and the standard extension set.",
        "apt_packages": ["php8.3-fpm", "php8.3-cli", "php8.3-mysql", "php8.3-curl", "php8.3-mbstring", "php8.3-xml", "php8.3-zip", "php8.3-gd"],
        "service": "php8.3-fpm",
        "php_version": "8.3",
        "icon": "file-code",
    },
    {
        "slug": "php8.2",
        "name": "PHP 8.2 (FPM)",
        "category": "PHP",
        "description": "Widely deployed PHP 8.2 runtime with PHP-FPM and the standard extension set.",
        "apt_packages": ["php8.2-fpm", "php8.2-cli", "php8.2-mysql", "php8.2-curl", "php8.2-mbstring", "php8.2-xml", "php8.2-zip", "php8.2-gd"],
        "service": "php8.2-fpm",
        "php_version": "8.2",
        "icon": "file-code",
    },
    {
        "slug": "php8.1",
        "name": "PHP 8.1 (FPM)",
        "category": "PHP",
        "description": "PHP 8.1 runtime with PHP-FPM and the standard extension set.",
        "apt_packages": ["php8.1-fpm", "php8.1-cli", "php8.1-mysql", "php8.1-curl", "php8.1-mbstring", "php8.1-xml", "php8.1-zip", "php8.1-gd"],
        "service": "php8.1-fpm",
        "php_version": "8.1",
        "icon": "file-code",
    },
    {
        "slug": "php8.0",
        "name": "PHP 8.0 (FPM)",
        "category": "PHP",
        "description": "PHP 8.0 runtime for legacy web applications.",
        "apt_packages": ["php8.0-fpm", "php8.0-cli", "php8.0-mysql", "php8.0-curl", "php8.0-mbstring", "php8.0-xml", "php8.0-zip"],
        "service": "php8.0-fpm",
        "php_version": "8.0",
        "icon": "file-code",
    },
    {
        "slug": "php7.4",
        "name": "PHP 7.4 (FPM)",
        "category": "PHP",
        "description": "Legacy PHP 7.4 runtime for older WordPress plugins and codebases.",
        "apt_packages": ["php7.4-fpm", "php7.4-cli", "php7.4-mysql", "php7.4-curl", "php7.4-mbstring", "php7.4-xml", "php7.4-zip"],
        "service": "php7.4-fpm",
        "php_version": "7.4",
        "icon": "file-code",
    },
    {
        "slug": "mariadb",
        "name": "MariaDB Server",
        "category": "Database",
        "description": "High-performance drop-in replacement for MySQL relational database server.",
        "apt_packages": ["mariadb-server", "mariadb-client"],
        "service": "mariadb",
        "icon": "database",
    },
    {
        "slug": "mysql",
        "name": "MySQL Server",
        "category": "Database",
        "description": "Oracle MySQL relational database management system.",
        "apt_packages": ["mysql-server"],
        "service": "mysql",
        "icon": "database",
    },
    {
        "slug": "postgresql",
        "name": "PostgreSQL",
        "category": "Database",
        "description": "Advanced open-source object-relational database management system.",
        "apt_packages": ["postgresql"],
        "service": "postgresql",
        "icon": "database",
    },
    {
        "slug": "redis",
        "name": "Redis In-Memory Cache",
        "category": "Database",
        "description": "In-memory data structure store used as a database, cache, and message broker.",
        "apt_packages": ["redis-server"],
        "service": "redis-server",
        "icon": "database",
    },
    {
        "slug": "memcached",
        "name": "Memcached Object Store",
        "category": "Database",
        "description": "High-performance distributed memory caching system for accelerating dynamic web apps.",
        "apt_packages": ["memcached"],
        "service": "memcached",
        "icon": "database",
    },
    {
        "slug": "pure-ftpd",
        "name": "Pure-FTPd Server",
        "category": "FTP",
        "description": "Secure production-grade FTP daemon with virtual database isolation and TLS encryption.",
        "apt_packages": ["pure-ftpd"],
        "service": "pure-ftpd",
        "icon": "hard-drive",
    },
    {
        "slug": "nodejs",
        "name": "Node.js & NPM",
        "category": "Runtime",
        "description": "Event-driven JavaScript runtime and package manager for SSR and microservices.",
        "apt_packages": ["nodejs", "npm"],
        "service": None,
        "icon": "cpu",
    },
    {
        "slug": "python3.14",
        "name": "Python 3.14 (Latest Stable)",
        "category": "Python",
        "description": "Latest Python 3.14 runtime with the free-threaded build and the JIT compiler.",
        "apt_packages": ["python3.14", "python3.14-venv", "python3.14-dev"],
        "service": None,
        "python_version": "3.14",
        "icon": "cpu",
    },
    {
        "slug": "python3.13",
        "name": "Python 3.13 (Latest Stable)",
        "category": "Python",
        "description": "Latest Python 3.13 runtime with optional Free-threaded GIL and JIT performance compiler.",
        "apt_packages": ["python3.13", "python3.13-venv", "python3.13-dev"],
        "service": None,
        "python_version": "3.13",
        "icon": "cpu",
    },
    {
        "slug": "python3.12",
        "name": "Python 3.12 (Production Recommended)",
        "category": "Python",
        "description": "Production recommended Python 3.12 runtime with isolated subinterpreters and standard tooling.",
        "apt_packages": ["python3.12", "python3.12-venv", "python3.12-dev"],
        "service": None,
        "python_version": "3.12",
        "icon": "cpu",
    },
    {
        "slug": "python3.11",
        "name": "Python 3.11 (High Performance)",
        "category": "Python",
        "description": "Optimized Python 3.11 runtime featuring Faster CPython execution optimizations.",
        "apt_packages": ["python3.11", "python3.11-venv", "python3.11-dev"],
        "service": None,
        "python_version": "3.11",
        "icon": "cpu",
    },
    {
        "slug": "python3.10",
        "name": "Python 3.10 (Ubuntu LTS Stable)",
        "category": "Python",
        "description": "Standard Ubuntu LTS Python 3.10 runtime environment with structural pattern matching.",
        "apt_packages": ["python3.10", "python3.10-venv", "python3.10-dev"],
        "service": None,
        "python_version": "3.10",
        "icon": "cpu",
    },
    {
        "slug": "python3",
        "name": "Python 3 & venv",
        "category": "Runtime",
        "description": "Python 3 programming environment with pip package installer and virtual environments.",
        "apt_packages": ["python3", "python3-pip", "python3-venv"],
        "service": None,
        "icon": "cpu",
    },
    {
        "slug": "composer",
        "name": "Composer PHP Manager",
        "category": "Tools",
        "description": "Standard dependency and library manager for PHP projects and frameworks.",
        "apt_packages": ["composer"],
        "service": None,
        "icon": "tool",
    },
    {
        "slug": "supervisor",
        "name": "Supervisor Process Manager",
        "category": "Tools",
        "description": "System for monitoring and controlling background daemon processes and worker queues.",
        "apt_packages": ["supervisor"],
        "service": "supervisor",
        "icon": "cpu",
    },
    {
        "slug": "docker",
        "name": "Docker Engine",
        "category": "Tools",
        "description": "Container runtime platform for running Docker containers and Compose environments.",
        "apt_packages": ["docker.io"],
        "service": "docker",
        "icon": "container",
    },
    {
        "slug": "ufw",
        "name": "UFW Firewall",
        "category": "Security",
        "description": "Host-based packet filtering firewall configuration tool.",
        "apt_packages": ["ufw"],
        "service": "ufw",
        "icon": "flame",
    },
    {
        "slug": "fail2ban",
        "name": "Fail2ban Defense",
        "category": "Security",
        "description": "Automated brute-force intrusion prevention analyzing system and authentication logs.",
        "apt_packages": ["fail2ban"],
        "service": "fail2ban",
        "icon": "shield",
    },
    {
        "slug": "certbot",
        "name": "Certbot (Let's Encrypt)",
        "category": "Security",
        "description": "Automated ACME client for issuing and renewing free SSL/TLS certificates.",
        "apt_packages": ["certbot", "python3-certbot-nginx"],
        "service": None,
        "icon": "key",
    },
    {
        "slug": "git",
        "name": "Git SCM",
        "category": "Tools",
        "description": "Fast and distributed version control system for web deployments.",
        "apt_packages": ["git"],
        "service": None,
        "icon": "tool",
    },
]


# --- Helpers ---------------------------------------------------------------


def _sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload)}\n\n"


def _sse_line(line: str) -> str:
    return _sse({"line": line})


def _sse_done(returncode: int) -> str:
    return _sse({"done": True, "returncode": returncode})


def _serialize_operation(operation: PackageOperation, *, include_log: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": operation.id,
        "action": operation.action,
        "packages": list(operation.packages or []),
        "status": operation.status,
        "command": operation.command,
        "detail": dict(operation.detail or {}),
        "returncode": operation.returncode,
        "actor_name": operation.actor_name,
        "started_at": operation.started_at.isoformat() if operation.started_at else None,
        "finished_at": operation.finished_at.isoformat() if operation.finished_at else None,
    }
    if include_log:
        payload["log"] = operation.log or ""
    return payload


class _LogBuffer:
    """A bounded log buffer that keeps the *newest* output.

    APT and compiler output is unbounded, so the buffer drops the oldest
    lines once the byte budget is reached.  The size is tracked
    incrementally and the lines live in a deque, so appending stays O(1)
    even for a very chatty build.
    """

    def __init__(self, limit: int | None = None) -> None:
        self.limit = max(
            4_096,
            int(limit if limit is not None else settings.PACKAGE_OPERATION_LOG_MAX_BYTES),
        )
        self._lines: deque[str] = deque()
        self._size = 0

    def append(self, line: str) -> None:
        self._lines.append(line)
        self._size += len(line)
        while self._size > self.limit and len(self._lines) > 1:
            removed = self._lines.popleft()
            self._size -= len(removed)

    def render(self) -> str:
        return "\n".join(self._lines)

    @property
    def size(self) -> int:
        """Return the number of bytes currently buffered."""
        return self._size

    def __len__(self) -> int:
        return len(self._lines)


def _build_environment(home: Path) -> dict[str, str]:
    """Return a minimal environment for an unprivileged build step."""
    return {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": str(home),
        "TMPDIR": str(home),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "SOURCE_DATE_EPOCH": "1700000000",
    }


def _source_build_workspace() -> Path:
    """Create a private build workspace inside the daemon staging directory.

    The privileged daemon only accepts content that lives inside its own
    staging root, so the workspace has to be created there. ``mkdtemp``
    creates the directory with mode ``0700`` and refuses to reuse an
    existing path, which rules out a symlink planted by another account.
    """
    base = settings.DAEMON_TEMP_DIR
    try:
        base.mkdir(parents=True, exist_ok=True)
        os.chmod(base, 0o700)
    except OSError:
        base = Path(tempfile.gettempdir())
    return Path(tempfile.mkdtemp(prefix="np-srcbuild-", dir=str(base)))


async def _run_build_step(
    argv: Sequence[str],
    *,
    cwd: Path,
    home: Path,
    timeout: int,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, str]:
    """Run one unprivileged build step and return its exit code and output."""
    environment = _build_environment(home)
    if extra_env:
        environment.update(extra_env)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=environment,
        )
    except FileNotFoundError:
        return 127, f"Required build program is not installed: {argv[0]}"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, f"The build step timed out after {timeout} seconds: {' '.join(argv)}"
    return proc.returncode or 0, out.decode("utf-8", errors="replace")


async def _download_source_archive(
    url: str,
    destination: Path,
    *,
    max_bytes: int,
) -> int:
    """Download a source archive, validating every redirect target.

    The redirect is followed manually so that a public URL cannot bounce the
    download into the cloud metadata service or an internal management
    interface.  Each hop is pinned to a pre-validated IP address, which
    closes the DNS-rebinding window between the policy check and the
    connection.
    """
    current = url
    for _ in range(4):
        parsed = urlsplit(current)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            raise PackageServiceError("The source URL must use http or https")
        host = parsed.hostname or ""
        port = parsed.port or (443 if scheme == "https" else 80)
        addresses = resolve_source_addresses(host, port)
        if not addresses:
            raise PackageServiceError("The source host could not be resolved")
        address = addresses[0]

        # Keep the original authority in the Host header and the TLS SNI,
        # but connect to the address that was validated above.
        netloc = f"[{address}]" if ":" in address else address
        if port not in (80, 443):
            netloc = f"{netloc}:{port}"
        pinned = parsed._replace(netloc=netloc).geturl()

        timeout = httpx.Timeout(connect=20.0, read=60.0, write=60.0, pool=20.0)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            async with client.stream(
                "GET",
                pinned,
                headers={"Host": parsed.netloc},
                extensions={"sni_hostname": host},
            ) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        raise PackageServiceError("The source server returned an empty redirect")
                    current = validate_source_download_url(str(httpx.URL(current).join(location)))
                    continue
                if response.status_code >= 400:
                    raise PackageServiceError(
                        f"The source server responded with HTTP {response.status_code}"
                    )
                total = 0
                with destination.open("wb") as handle:
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > max_bytes:
                            raise PackageServiceError(
                                "The source archive exceeds the configured download limit"
                            )
                        handle.write(chunk)
                return total
    raise PackageServiceError("The source server redirected too many times")


def _detect_source_root(extract_dir: Path) -> Path:
    """Return the directory that holds the extracted upstream sources."""
    entries = [entry for entry in extract_dir.iterdir()]
    directories = [entry for entry in entries if entry.is_dir()]
    if len(directories) == 1 and not any(entry.is_file() for entry in entries):
        return directories[0]
    return extract_dir


async def _record_operation(
    db: AsyncSession,
    *,
    action: str,
    packages: list[str],
    command: list[str],
    actor: User,
    detail: dict[str, Any] | None = None,
) -> PackageOperation:
    operation = PackageOperation(
        action=action,
        packages=list(packages),
        status="running",
        command=" ".join(command),
        detail=detail or {},
        actor_id=getattr(actor, "id", None),
        actor_name=getattr(actor, "username", "") or "",
    )
    db.add(operation)
    await db.flush()
    return operation


# --- Curated catalogue -----------------------------------------------------


@router.get("/catalog")
async def get_curated_packages_catalog(
    category: str = Query(default="ALL"),
    search: str = Query(default=""),
    _: User = Depends(require_permission("packages:read")),
) -> list[dict]:
    executor = get_node_executor()
    distro = get_distro_driver()

    res = await executor.run_command(
        ["/usr/bin/dpkg-query", "-W", "-f=${Package}\t${Version}\t${Status}\n"]
    )
    installed_map: dict[str, dict[str, str]] = {}
    if res.ok:
        for line in res.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and "installed" in parts[2]:
                installed_map[parts[0]] = {"version": parts[1], "status": parts[2]}

    results = []
    primary_packages = [item["apt_packages"][0] for item in CURATED_STACK_CATALOG]
    candidates = await apt_index.candidates(executor, primary_packages)
    available_php = apt_index.php_versions(candidates)
    for item in CURATED_STACK_CATALOG:
        cat_match = category == "ALL" or category == "Installed" or item["category"].lower() == category.lower()
        if not cat_match:
            continue
        if search:
            s = search.lower()
            if s not in item["name"].lower() and s not in item["description"].lower() and s not in item["slug"].lower():
                continue

        primary_pkg = item["apt_packages"][0]
        is_installed = primary_pkg in installed_map
        version = installed_map[primary_pkg]["version"] if is_installed else None

        # A stack that the repositories of the host do not offer cannot be
        # installed.  The panel says so instead of letting APT fail with a
        # list of "Unable to locate package" lines.
        is_available = apt_index.is_available(candidates, primary_pkg)
        availability_note = ""
        if is_available is False and not is_installed:
            if item["category"] == "PHP":
                offered = ", ".join(f"PHP {version}" for version in available_php)
                availability_note = (
                    f"{item['name']} is not offered for {apt_index.host_description()}"
                    + (f"; this host offers {offered}." if offered else ".")
                )
            else:
                availability_note = (
                    f"{item['name']} is not offered by the repositories of "
                    f"{apt_index.host_description()}."
                )

        service_status = "none"
        if is_installed and item.get("service"):
            try:
                svc_cmd = distro.build_service_control_cmd(item["service"], "is-active")
                svc_res = await executor.run_command(svc_cmd)
                service_status = svc_res.stdout.strip() or ("active" if svc_res.ok else "inactive")
            except Exception:
                service_status = "inactive"

        if category == "Installed" and not is_installed:
            continue

        results.append({
            **item,
            "is_installed": is_installed,
            "version": version,
            "service_status": service_status,
            "is_critical": primary_pkg in CRITICAL_PACKAGES,
            "is_available": is_available,
            "availability_note": availability_note,
        })

    return results


def _availability_probe(packages: list[str], target: dict[str, Any]) -> list[str]:
    """The packages APT is asked about before an installation.

    The packages of the stack are always asked about.  For PHP the other
    versions are asked about as well, so that a refusal can name the
    versions the host really offers.
    """
    probe = list(packages)
    if target.get("category") == "PHP":
        probe.extend(f"php{version}-fpm" for version in apt_index.PHP_VERSIONS)
    return list(dict.fromkeys(probe))


def _missing_summary(missing: list[str]) -> str:
    """A short description of the packages a repository does not offer."""
    if not missing:
        return ""
    if len(missing) == 1:
        return missing[0]
    return f"{missing[0]} and {len(missing) - 1} more packages of the stack"


@router.post("/curated/{slug}/install")
async def install_curated_package(
    slug: str,
    request: Request,
    actor: User = Depends(require_permission("packages:write")),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    target = next((item for item in CURATED_STACK_CATALOG if item["slug"] == slug), None)
    if not target:
        raise HTTPException(status_code=404, detail="Curated software package not found")

    distro = get_distro_driver()
    executor = get_node_executor()
    validated = [validate_package_name(p) for p in target["apt_packages"]]
    cmd = distro.build_install_package_cmd(validated)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="packages:write",
        action=f"install_curated_{slug}",
        target_resource=slug,
    )
    operation = await _record_operation(
        db,
        action="curated-install",
        packages=validated,
        command=cmd,
        actor=actor,
        detail={"name": target["name"], "slug": slug},
    )
    await db.commit()

    pkg_name = target["name"]
    cmd_str = " ".join(cmd)
    log_buffer = _LogBuffer()

    async def event_stream() -> AsyncIterator[str]:
        yield _sse_line(f"=== NexoPanel Package Installer: Installing {pkg_name} ===")

        # A release ships one PHP version in its archive, and the third party
        # repository only covers the releases it has published a build for.
        # The panel asks APT what the host offers before it starts, so an
        # impossible installation is reported in one sentence instead of a
        # list of "Unable to locate package" lines.
        candidates = await apt_index.candidates(
            executor, _availability_probe(validated, target)
        )

        def missing_packages(answer: dict[str, str]) -> list[str]:
            """The packages the repositories do not offer, if that is known."""
            if not answer:
                return []
            return [pkg for pkg in validated if apt_index.is_available(answer, pkg) is False]

        missing = missing_packages(candidates)
        if missing:
            if target.get("category") == "PHP" and distro.family == "debian":
                yield _sse_line(
                    f"The repositories of {apt_index.host_description()} do not offer "
                    f"{_missing_summary(missing)}. Configuring Ondřej Surý PHP repository..."
                )
                await executor.run_command(["/usr/bin/apt-get", "install", "-y", "-q", "software-properties-common", "ca-certificates", "apt-transport-https"])
                ppa_res = await executor.run_command(["/usr/bin/add-apt-repository", "-y", "ppa:ondrej/php"])
                if not ppa_res.ok:
                    yield _sse_line(
                        "! The Ondřej Surý PHP repository could not be added: "
                        f"{ppa_res.stderr or ppa_res.stdout or 'unknown error'}"
                    )
                else:
                    yield _sse_line("✓ Added ppa:ondrej/php. Updating APT repository index...")
                    await executor.run_command(["/usr/bin/apt-get", "update", "-qq"])
                    candidates = await apt_index.candidates(
                        executor, _availability_probe(validated, target)
                    )
                    missing = missing_packages(candidates)
                    if not missing:
                        yield _sse_line(f"✓ The repository offers {pkg_name}.")
            elif target.get("category") == "Python" and distro.family == "debian":
                yield _sse_line(
                    f"The repositories of {apt_index.host_description()} do not offer "
                    f"{_missing_summary(missing)}. Configuring Deadsnakes Python repository..."
                )
                await executor.run_command(["/usr/bin/apt-get", "install", "-y", "-q", "software-properties-common", "ca-certificates"])
                ppa_res = await executor.run_command(["/usr/bin/add-apt-repository", "-y", "ppa:deadsnakes/ppa"])
                if not ppa_res.ok:
                    yield _sse_line(
                        "! The Deadsnakes Python repository could not be added: "
                        f"{ppa_res.stderr or ppa_res.stdout or 'unknown error'}"
                    )
                else:
                    yield _sse_line("✓ Added ppa:deadsnakes/ppa. Updating APT repository index...")
                    await executor.run_command(["/usr/bin/apt-get", "update", "-qq"])
                    candidates = await apt_index.candidates(executor, validated)
                    missing = missing_packages(candidates)
                    if not missing:
                        yield _sse_line(f"✓ The repository offers {pkg_name}.")

            if missing:
                offered = ""
                if target.get("category") == "PHP":
                    versions = apt_index.php_versions(candidates)
                    if versions:
                        offered = " This host offers " + ", ".join(
                            f"PHP {version}" for version in versions
                        ) + "."
                yield _sse_line(
                    f"✗ {pkg_name} cannot be installed on {apt_index.host_description()}: "
                    f"{_missing_summary(missing)} is not offered by the archive of the "
                    f"distribution nor by the third party repositories.{offered}"
                )
                log_buffer.append(f"✗ {pkg_name} is not available for this host.")
                operation.status = "failed"
                operation.returncode = 100
                operation.log = log_buffer.render()
                operation.finished_at = datetime.now(timezone.utc)
                await db.commit()
                yield _sse_done(100)
                return

        yield _sse_line(f"Running command: {cmd_str}")
        log_buffer.append(f"Running command: {cmd_str}")
        res = await executor.run_command(cmd, timeout=900)
        for line in (res.stdout + "\n" + res.stderr).splitlines():
            if line.strip():
                log_buffer.append(line)
                yield _sse_line(line)

        # If PHP package wasn't found in stock repo, attempt automatic Ondrej Sury PPA setup
        if not res.ok and target.get("category") == "PHP" and distro.family == "debian":
            yield _sse_line("Stock repositories do not have target PHP packages. Configuring Ondřej Surý PHP repository...")
            await executor.run_command(["/usr/bin/apt-get", "install", "-y", "-q", "software-properties-common", "ca-certificates", "apt-transport-https"])
            ppa_res = await executor.run_command(["/usr/bin/add-apt-repository", "-y", "ppa:ondrej/php"])
            if ppa_res.ok:
                yield _sse_line("✓ Added ppa:ondrej/php. Updating APT repository index...")
                await executor.run_command(["/usr/bin/apt-get", "update", "-qq"])
                yield _sse_line(f"Retrying installation of {pkg_name}...")
                res = await executor.run_command(cmd, timeout=900)
                for line in (res.stdout + "\n" + res.stderr).splitlines():
                    if line.strip():
                        log_buffer.append(line)
                        yield _sse_line(line)

        # If Python package wasn't found in stock repo, attempt automatic Deadsnakes PPA setup
        if not res.ok and target.get("category") == "Python" and distro.family == "debian":
            yield _sse_line("Stock repositories do not have target Python packages. Configuring Deadsnakes Python PPA...")
            await executor.run_command(["/usr/bin/apt-get", "install", "-y", "-q", "software-properties-common", "ca-certificates"])
            ppa_res = await executor.run_command(["/usr/bin/add-apt-repository", "-y", "ppa:deadsnakes/ppa"])
            if ppa_res.ok:
                yield _sse_line("✓ Added ppa:deadsnakes/ppa. Updating APT repository index...")
                await executor.run_command(["/usr/bin/apt-get", "update", "-qq"])
                yield _sse_line(f"Retrying installation of {pkg_name}...")
                res = await executor.run_command(cmd, timeout=900)
                for line in (res.stdout + "\n" + res.stderr).splitlines():
                    if line.strip():
                        log_buffer.append(line)
                        yield _sse_line(line)

        if res.ok:
            # The index of the host has changed: the cached package names are
            # no longer the answer for the next request.
            global _apt_index_cache
            _apt_index_cache = None
            yield _sse_line("✓ APT packages installed successfully.")
            log_buffer.append("✓ APT packages installed successfully.")
            svc = target.get("service")
            if svc:
                yield _sse_line(f"Configuring and starting systemd service: {svc}...")
                try:
                    enable_cmd = distro.build_service_control_cmd(svc, "enable")
                    start_cmd = distro.build_service_control_cmd(svc, "restart")
                    await executor.run_command(enable_cmd)
                    start_res = await executor.run_command(start_cmd)
                    if start_res.ok:
                        yield _sse_line(f"✓ Service {svc} is now active and operational.")
                    else:
                        yield _sse_line(f"! Service restart: {start_res.stderr or start_res.stdout}")
                except Exception as ex:
                    yield _sse_line(f"! Post-install service step: {ex}")

            yield _sse_line(f"🎉 Installation of {pkg_name} complete and integrated with NexoPanel!")
        else:
            yield _sse_line(f"✗ Installation failed with exit code {res.returncode}")

        operation.status = "succeeded" if res.ok else "failed"
        operation.returncode = res.returncode
        operation.log = log_buffer.render()
        operation.finished_at = datetime.now(timezone.utc)
        await db.commit()
        yield _sse_done(res.returncode)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@router.post("/curated/{slug}/uninstall")
async def uninstall_curated_package(
    slug: str,
    request: Request,
    body: RemovalConfirmationRequest | None = None,
    actor: User = Depends(require_permission("packages:write")),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    target = next((item for item in CURATED_STACK_CATALOG if item["slug"] == slug), None)
    if not target:
        raise HTTPException(status_code=404, detail="Curated software package not found")

    distro = get_distro_driver()
    executor = get_node_executor()
    validated = [validate_package_name(p) for p in target["apt_packages"]]
    try:
        assert_removal_allowed(validated, force=bool(body and body.force))
    except PackageServiceError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    cmd = distro.build_remove_package_cmd(validated)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="packages:write",
        action=f"uninstall_curated_{slug}",
        target_resource=slug,
    )
    operation = await _record_operation(
        db,
        action="curated-uninstall",
        packages=validated,
        command=cmd,
        actor=actor,
        detail={"name": target["name"], "slug": slug},
    )
    await db.commit()

    pkg_name = target["name"]
    cmd_str = " ".join(cmd)
    log_buffer = _LogBuffer()

    async def event_stream() -> AsyncIterator[str]:
        yield _sse_line(f"=== NexoPanel Package Manager: Removing {pkg_name} ===")
        svc = target.get("service")
        if svc:
            yield _sse_line(f"Stopping service: {svc}...")
            try:
                stop_cmd = distro.build_service_control_cmd(svc, "stop")
                await executor.run_command(stop_cmd)
            except Exception:
                pass

        yield _sse_line(f"Running command: {cmd_str}")
        log_buffer.append(f"Running command: {cmd_str}")
        res = await executor.run_command(cmd, timeout=300)
        for line in (res.stdout + "\n" + res.stderr).splitlines():
            if line.strip():
                log_buffer.append(line)
                yield _sse_line(line)

        if res.ok:
            yield _sse_line(f"✓ {pkg_name} was cleanly uninstalled.")
        else:
            yield _sse_line(f"✗ Removal exited with code {res.returncode}")

        operation.status = "succeeded" if res.ok else "failed"
        operation.returncode = res.returncode
        operation.log = log_buffer.render()
        operation.finished_at = datetime.now(timezone.utc)
        await db.commit()
        yield _sse_done(res.returncode)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


def _service_for_slug(slug: str) -> str:
    """Resolve the systemd service behind a catalogue slug.

    The curated catalogue lists the current PHP versions, while the PHP tab
    also manages older versions (7.0 to 7.3) that the panel may still have on
    the host.  A ``php<version>`` slug is therefore accepted with a validated
    version even when it has no catalogue entry of its own.
    """
    target = next((item for item in CURATED_STACK_CATALOG if item["slug"] == slug), None)
    if target and target.get("service"):
        return str(target["service"])
    match = re.fullmatch(r"php([0-9]+\.[0-9]+)", slug)
    if match:
        try:
            version = php_runtime.validate_version(match.group(1))
        except php_runtime.PhpRuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return f"php{version}-fpm"
    raise HTTPException(status_code=400, detail="Package has no associated system service")


@router.post("/curated/{slug}/control")
async def control_curated_package_service(
    slug: str,
    body: ServiceControlRequest,
    request: Request,
    actor: User = Depends(require_permission("packages:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    service = _service_for_slug(slug)
    distro = get_distro_driver()
    executor = get_node_executor()
    cmd = distro.build_service_control_cmd(service, body.action)
    res = await executor.run_command(cmd)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="packages:write",
        action=f"package_service_{body.action}",
        target_resource=f"{slug}:{service}",
        status="success" if res.ok else "failed",
    )
    await db.commit()
    return {"ok": res.ok, "stdout": res.stdout, "stderr": res.stderr}


# --- APT repository --------------------------------------------------------


@router.post("/update-cache")
async def update_package_cache(
    request: Request,
    actor: User = Depends(require_permission("packages:write")),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    executor = get_node_executor()
    cmd = ["/usr/bin/apt-get", "update", "-q"]
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="packages:write",
        action="apt_update_cache",
        target_resource="apt-cache",
    )
    operation = await _record_operation(
        db, action="update-cache", packages=[], command=cmd, actor=actor
    )
    await db.commit()
    log_buffer = _LogBuffer()

    async def event_stream() -> AsyncIterator[str]:
        yield _sse_line("=== Updating APT Package Repository Index (apt-get update) ===")
        res = await executor.run_command(cmd, timeout=300)
        for line in (res.stdout + "\n" + res.stderr).splitlines():
            if line.strip():
                log_buffer.append(line)
                yield _sse_line(line)
        yield _sse_line("✓ Package index update finished." if res.ok else "✗ Update failed.")
        operation.status = "succeeded" if res.ok else "failed"
        operation.returncode = res.returncode
        operation.log = log_buffer.render()
        operation.finished_at = datetime.now(timezone.utc)
        await db.commit()
        yield _sse_done(res.returncode)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@router.get("/search")
async def search_global_packages(
    query: str = Query(min_length=1, max_length=64),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _: User = Depends(require_permission("packages:read")),
) -> dict:
    executor = get_node_executor()
    dpkg_res = await executor.run_command(["/usr/bin/dpkg-query", "-W", "-f=${Package}\n"])
    installed_set = set(dpkg_res.stdout.splitlines()) if dpkg_res.ok else set()

    clean_q = re.sub(r"[^a-zA-Z0-9.+:=-]", "", query.strip())
    if not clean_q:
        return {"packages": [], "total": 0, "offset": offset}

    cache_res = await executor.run_command(["/usr/bin/apt-cache", "search", "--names-only", clean_q], timeout=30)
    if not cache_res.ok or not cache_res.stdout.strip():
        cache_res = await executor.run_command(["/usr/bin/apt-cache", "search", clean_q], timeout=30)

    packages = []
    if cache_res.ok:
        for line in cache_res.stdout.splitlines():
            line_str = line.strip()
            if not line_str:
                continue
            parts = line_str.split(" - ", 1)
            pkg_name = parts[0].strip()
            desc = parts[1].strip() if len(parts) > 1 else ""
            if not pkg_name:
                continue
            packages.append({
                "name": pkg_name,
                "description": desc,
                "is_installed": pkg_name in installed_set,
            })

    total = len(packages)
    return {
        "query": clean_q,
        "total": total,
        "offset": offset,
        "packages": packages[offset:offset + limit],
    }


@router.get("/info/{package_name}")
async def get_package_info(
    package_name: str,
    _: User = Depends(require_permission("packages:read")),
) -> dict:
    clean_pkg = validate_package_name(package_name)
    executor = get_node_executor()
    res = await executor.run_command(["/usr/bin/apt-cache", "show", clean_pkg], timeout=20)
    if not res.ok or not res.stdout.strip():
        raise HTTPException(status_code=404, detail="Package details not found in APT repository")

    info: dict[str, Any] = {"name": clean_pkg, "description": "", "raw": res.stdout}
    for line in res.stdout.splitlines():
        if line.startswith("Version: "):
            info["version"] = line[9:].strip()
        elif line.startswith("Installed-Size: "):
            info["installed_size_kb"] = line[16:].strip()
        elif line.startswith("Maintainer: "):
            info["maintainer"] = line[12:].strip()
        elif line.startswith("Homepage: "):
            info["homepage"] = line[10:].strip()
        elif line.startswith("Section: "):
            info["section"] = line[9:].strip()
        elif line.startswith("Depends: "):
            info["depends"] = [d.strip() for d in line[9:].split(",")][:20]
        elif line.startswith("Description: ") or line.startswith("Description-en: "):
            info["description"] = line.split(": ", 1)[1].strip()

    stat_res = await executor.run_command(["/usr/bin/dpkg-query", "-W", "-f=${Version}\t${Status}", clean_pkg])
    info["is_installed"] = stat_res.ok and "installed" in stat_res.stdout
    info["installed_version"] = stat_res.stdout.split("\t")[0].strip() if stat_res.ok else None

    # Reverse dependencies and the hold state make the detail view actionable.
    rdep_res = await executor.run_command(
        ["/usr/bin/apt-cache", "rdepends", "--installed", clean_pkg], timeout=20
    )
    if rdep_res.ok:
        reverse = []
        for line in rdep_res.stdout.splitlines():
            candidate = line.strip()
            if not candidate or candidate.lower().endswith(":"):
                continue
            if candidate.startswith("|"):
                candidate = candidate[1:].strip()
            if candidate and candidate != clean_pkg and candidate not in reverse:
                reverse.append(candidate)
        info["reverse_depends"] = reverse[:20]

    mark_res = await executor.run_command(["/usr/bin/apt-mark", "show", clean_pkg], timeout=20)
    info["is_held"] = bool(mark_res.ok and "hold" in (mark_res.stdout or "").lower())
    info["is_critical"] = clean_pkg in CRITICAL_PACKAGES
    return info


@router.get("/updates")
async def list_available_updates(
    _: User = Depends(require_permission("packages:read")),
) -> dict:
    """List the installed packages that have a newer candidate version."""
    executor = get_node_executor()
    listing = await executor.run_command(
        ["/usr/bin/apt", "list", "--upgradable"], timeout=120
    )
    updates = parse_upgradable_output(listing.stdout if listing.ok else "")

    simulation = await executor.run_command(
        ["/usr/bin/apt-get", "-s", "upgrade"], timeout=180
    )
    impact = parse_simulation_output(simulation.stdout if simulation.ok else "")

    return {
        "packages": updates,
        "total": len(updates),
        "impact": impact,
    }


@router.get("/presets")
async def list_source_build_presets(
    _: User = Depends(require_permission("packages:read")),
) -> dict:
    """Return the one-click source build presets."""
    return {"presets": SOURCE_BUILD_PRESETS}


# --- Bulk operations -------------------------------------------------------


@router.post("/simulate")
async def simulate_package_action(
    body: BulkPackageRequest,
    _: User = Depends(require_permission("packages:read")),
) -> dict:
    """Return the impact of an action without changing the system.

    The dry run resolves the dependency graph with ``apt-get -s`` and reports
    which packages would be added, upgraded or removed, together with the
    download and disk-space cost.
    """
    try:
        packages = validate_package_list(body.packages) if body.packages else []
        if body.action != "autoremove" and not packages:
            raise PackageServiceError("At least one package is required")
        if body.action in ("remove", "purge"):
            assert_removal_allowed(packages, force=body.force)
        command = build_simulation_command(body.action, packages)
    except PackageServiceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    executor = get_node_executor()
    res = await executor.run_command(command, timeout=180)
    output = (res.stdout or "") + ("\n" + res.stderr if res.stderr else "")
    impact = parse_simulation_output(output)
    impact.update(
        {
            "action": body.action,
            "packages": packages,
            "command": " ".join(command),
            "ok": res.ok,
            "output": output[-20_000:],
        }
    )
    if body.action in ("hold", "unhold"):
        impact["held_packages"] = packages if body.action == "hold" else []
        impact["summary"] = (
            f"{len(packages)} package(s) would be "
            f"{'held' if body.action == 'hold' else 'unheld'}"
        )
    return impact


@router.post("/bulk")
async def run_bulk_package_action(
    body: BulkPackageRequest,
    request: Request,
    actor: User = Depends(require_permission("packages:write")),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Install, remove, purge, upgrade, hold or unhold several packages."""
    try:
        packages = validate_package_list(body.packages) if body.packages else []
        if body.action != "autoremove" and not packages:
            raise PackageServiceError("At least one package is required")
        if body.action in ("remove", "purge"):
            assert_removal_allowed(packages, force=body.force)
        command = build_bulk_command(body.action, packages)
    except PackageServiceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="packages:write",
        action=f"apt_bulk_{body.action}",
        target_resource=",".join(packages) or "system",
    )
    operation = await _record_operation(
        db,
        action=body.action,
        packages=packages,
        command=command,
        actor=actor,
        detail={
            "force": body.force,
            "protected": protected_packages(packages),
            "source": "bulk",
        },
    )
    await db.commit()

    executor = get_node_executor()
    log_buffer = _LogBuffer()
    timeout = 1_800 if body.action in ("upgrade", "autoremove") else 900

    async def event_stream() -> AsyncIterator[str]:
        yield _sse_line(f"=== NexoPanel Bulk Operation: {body.action} ===")
        if packages:
            yield _sse_line(f"Packages: {', '.join(packages)}")
        yield _sse_line(f"Running command: {' '.join(command)}")
        log_buffer.append(f"Running command: {' '.join(command)}")
        res = await executor.run_command(command, timeout=timeout)
        for line in (res.stdout + "\n" + res.stderr).splitlines():
            if line.strip():
                log_buffer.append(line)
                yield _sse_line(line)

        if res.ok:
            yield _sse_line(f"✓ {body.action} completed successfully.")
        else:
            yield _sse_line(f"✗ {body.action} failed with exit code {res.returncode}")

        operation.status = "succeeded" if res.ok else "failed"
        operation.returncode = res.returncode
        operation.log = log_buffer.render()
        operation.finished_at = datetime.now(timezone.utc)
        await db.commit()
        yield _sse_done(res.returncode)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


class PhpVersionRequest(BaseModel):
    """The request of an installation or a removal of a PHP version."""

    version: str = Field(min_length=3, max_length=8, pattern=r"^\d{1,2}\.\d{1,2}$")


async def _run_php_operation(
    db: AsyncSession,
    executor: NodeExecutor,
    operation: PackageOperation,
    log_buffer: _LogBuffer,
    headline: str,
    work: Any,
) -> AsyncIterator[str]:
    """Run an operation of the package manager and report it as it happens.

    The work runs in a task, and its messages are read from a queue, so the
    operator sees the progress of a long installation while it runs.
    """
    queue: asyncio.Queue[str | None] = asyncio.Queue()

    async def report(message: str) -> None:
        await queue.put(message)

    async def worker() -> None:
        try:
            await work(report)
        except php_runtime.PhpRuntimeError as exc:
            await queue.put(f"✗ {exc}")
        except Exception as exc:  # pragma: no cover - defensive
            await queue.put(f"✗ The operation failed: {exc}")
        finally:
            await queue.put(None)

    task = asyncio.create_task(worker())
    yield _sse_line(headline)
    failure = ""
    while True:
        message = await queue.get()
        if message is None:
            break
        if message.startswith("✗"):
            failure = message
        log_buffer.append(message)
        yield _sse_line(message)
    await task

    operation.status = "failed" if failure else "succeeded"
    operation.returncode = 1 if failure else 0
    operation.log = log_buffer.render()
    operation.finished_at = datetime.now(timezone.utc)
    await db.commit()
    yield _sse_done(1 if failure else 0)


@router.post("/php/install")
async def install_php_runtime(
    body: PhpVersionRequest,
    request: Request,
    actor: User = Depends(require_permission("packages:write")),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Install a PHP version on the host.

    A distribution carries one PHP version in its archive, and the repository
    of Ondřej Surý carries a build of every version the panel may offer.  The
    repository is enabled when the host does not offer the version yet, so a
    version that the distribution does not ship can be installed as well.
    """
    executor = get_node_executor()
    try:
        version = php_runtime.validate_version(body.version)
    except php_runtime.PhpRuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="packages:write",
        action="install_php_runtime",
        target_resource=f"php{version}",
    )
    operation = await _record_operation(
        db,
        action="php-install",
        packages=php_runtime.package_names(version),
        command=["/usr/bin/apt-get", "install", f"php{version}-fpm"],
        actor=actor,
        detail={"version": version},
    )
    await db.commit()
    log_buffer = _LogBuffer()

    async def event_stream() -> AsyncIterator[str]:
        async def work(report: Any) -> None:
            await php_runtime.install_version(executor, version, report=report)

        async for line in _run_php_operation(
            db,
            executor,
            operation,
            log_buffer,
            f"=== NexoPanel: Installing PHP {version} ===",
            work,
        ):
            yield line

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@router.post("/php/uninstall")
async def uninstall_php_runtime(
    body: PhpVersionRequest,
    request: Request,
    actor: User = Depends(require_permission("packages:write")),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Remove a PHP version from the host.

    The repository of the version is removed again when it was the last
    version of that repository, so the host keeps only the packages it needs.
    """
    executor = get_node_executor()
    try:
        version = php_runtime.validate_version(body.version)
    except php_runtime.PhpRuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="packages:write",
        action="uninstall_php_runtime",
        target_resource=f"php{version}",
    )
    operation = await _record_operation(
        db,
        action="php-uninstall",
        packages=php_runtime.package_names(version),
        command=["/usr/bin/apt-get", "purge", f"php{version}-fpm"],
        actor=actor,
        detail={"version": version},
    )
    await db.commit()
    log_buffer = _LogBuffer()

    async def event_stream() -> AsyncIterator[str]:
        async def work(report: Any) -> None:
            await php_runtime.uninstall_version(executor, version, report=report)

        async for line in _run_php_operation(
            db,
            executor,
            operation,
            log_buffer,
            f"=== NexoPanel: Removing PHP {version} ===",
            work,
        ):
            yield line

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@router.post("/php/security-update")
async def update_php_security_versions(
    request: Request,
    actor: User = Depends(require_permission("packages:write")),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    executor = get_node_executor()
    distro = get_distro_driver()

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="packages:write",
        action="php_security_update",
        target_resource="php-runtimes",
    )
    cmd = ["/usr/bin/apt-get", "update", "-q"]
    operation = await _record_operation(
        db, action="php-security-update", packages=[], command=cmd, actor=actor
    )
    await db.commit()
    log_buffer = _LogBuffer()

    async def event_stream() -> AsyncIterator[str]:
        yield _sse_line("=== PHP Security Update: Refreshing Ondřej Surý Repository ===")
        res = await executor.run_command(cmd, timeout=300)
        for line in (res.stdout + "\n" + res.stderr).splitlines():
            if line.strip():
                log_buffer.append(line)
                yield _sse_line(line)

        installed = await executor.run_command(
            ["/usr/bin/dpkg-query", "-W", "-f=${Package}\t${Version}\n"]
        )
        php_packages: list[str] = []
        if installed.ok:
            for line in installed.stdout.splitlines():
                parts = line.split("\t")
                if parts and parts[0].startswith("php") and parts[0].endswith("-cli"):
                    php_packages.append(parts[0])

        if not php_packages:
            yield _sse_line("! No installed PHP runtime was detected; nothing to upgrade.")

        if php_packages:
            upgrade_cmd = distro.build_upgrade_package_cmd(php_packages)
            yield _sse_line(f"Upgrading: {', '.join(php_packages)}")
            upgrade_res = await executor.run_command(upgrade_cmd, timeout=900)
            for line in (upgrade_res.stdout + "\n" + upgrade_res.stderr).splitlines():
                if line.strip():
                    log_buffer.append(line)
                    yield _sse_line(line)
            res = upgrade_res if not upgrade_res.ok else res

        yield _sse_line("✓ PHP security update pass finished.")
        operation.status = "succeeded" if res.ok else "failed"
        operation.returncode = res.returncode
        operation.log = log_buffer.render()
        operation.finished_at = datetime.now(timezone.utc)
        await db.commit()
        yield _sse_done(res.returncode)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@router.post("/python/security-update")
async def update_python_security_versions(
    request: Request,
    actor: User = Depends(require_permission("packages:write")),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    executor = get_node_executor()
    distro = get_distro_driver()

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="packages:write",
        action="python_security_update",
        target_resource="python-runtimes",
    )
    cmd = ["/usr/bin/apt-get", "update", "-q"]
    operation = await _record_operation(
        db, action="python-security-update", packages=[], command=cmd, actor=actor
    )
    await db.commit()
    log_buffer = _LogBuffer()

    async def event_stream() -> AsyncIterator[str]:
        yield _sse_line("=== Python Security Update: Refreshing Package Index ===")
        res = await executor.run_command(cmd, timeout=300)
        for line in (res.stdout + "\n" + res.stderr).splitlines():
            if line.strip():
                log_buffer.append(line)
                yield _sse_line(line)

        installed = await executor.run_command(
            ["/usr/bin/dpkg-query", "-W", "-f=${Package}\t${Version}\n"]
        )
        python_packages: list[str] = []
        if installed.ok:
            for line in installed.stdout.splitlines():
                parts = line.split("\t")
                if parts and re.match(r"^python3(\.\d+)?$", parts[0]):
                    python_packages.append(parts[0])

        if not python_packages:
            yield _sse_line("! No installed Python runtime was detected; nothing to upgrade.")

        if python_packages:
            upgrade_cmd = distro.build_upgrade_package_cmd(python_packages)
            yield _sse_line(f"Upgrading: {', '.join(python_packages)}")
            upgrade_res = await executor.run_command(upgrade_cmd, timeout=900)
            for line in (upgrade_res.stdout + "\n" + upgrade_res.stderr).splitlines():
                if line.strip():
                    log_buffer.append(line)
                    yield _sse_line(line)
            res = upgrade_res if not upgrade_res.ok else res

        yield _sse_line("✓ Python security update pass finished.")
        operation.status = "succeeded" if res.ok else "failed"
        operation.returncode = res.returncode
        operation.log = log_buffer.render()
        operation.finished_at = datetime.now(timezone.utc)
        await db.commit()
        yield _sse_done(res.returncode)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


# --- Source builds ---------------------------------------------------------


@router.post("/source/install")
async def install_package_from_source(
    body: SourceInstallRequest,
    request: Request,
    actor: User = Depends(require_permission("packages:write")),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Compile and install software from an upstream source release.

    The request is validated up-front so an unsafe request fails with a 4xx
    instead of a half-finished build. The upstream code is downloaded and
    compiled **unprivileged** in a private staging directory, and the
    install step is redirected into that staging directory as well, so no
    upstream build system ever runs as root. Only the final publish step
    copies the staged files into the live filesystem, and it is performed by
    the privileged daemon.
    """
    try:
        if body.source_type == "git":
            source_url = validate_source_git_url(body.url)
        else:
            source_url = validate_source_download_url(body.url)
        ref = validate_source_ref(body.branch_or_tag)
        install_argv = validate_source_command(body.install_command, label="install command")
        custom_argv = (
            validate_source_command(body.custom_build_command, label="custom build command")
            if body.custom_build_command
            else []
        )
        configure_flags = (body.configure_flags or "").split()
        for flag in configure_flags:
            if not re.match(r"^-{0,2}[A-Za-z0-9_][A-Za-z0-9_.,=:+%/-]*$", flag):
                raise PackageServiceError(
                    "The configure flags contain an unsupported argument"
                )
        checksum = (body.checksum_sha256 or "").strip().lower()
        if checksum and not re.fullmatch(r"[0-9a-f]{64}", checksum):
            raise PackageServiceError("The SHA-256 checksum must be 64 hexadecimal characters")
    except PackageServiceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    safe_name = re.sub(r"[^a-zA-Z0-9_-]", "", body.name)[:32] or "custom"
    try:
        build_dir = _source_build_workspace()
    except OSError as exc:
        raise HTTPException(
            status_code=503, detail="The source build workspace could not be created"
        ) from exc

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="packages:write",
        action="install_from_source",
        target_resource=f"source:{safe_name}",
    )
    operation = await _record_operation(
        db,
        action="source-install",
        packages=[body.name],
        command=["source-build", *install_argv],
        actor=actor,
        detail={
            "url": source_url,
            "source_type": body.source_type,
            "build_tool": body.build_tool,
        },
    )
    await db.commit()

    executor = get_node_executor()
    log_buffer = _LogBuffer()
    timeout = max(60, int(settings.PACKAGE_SOURCE_BUILD_TIMEOUT_SECONDS))

    async def event_stream() -> AsyncIterator[str]:
        exit_code = 1
        try:
            yield _sse_line(f"=== NexoPanel Source Compiler: Building {body.name} from Source ===")
            yield _sse_line(f"Source URL: {source_url}")
            log_buffer.append(f"Source URL: {source_url}")

            # 1. Ensure compilation toolchain
            yield _sse_line("1. Checking compilation toolchain (make, gcc, g++, cmake, pkg-config, git, curl, tar)...")
            tc_pkgs = ["build-essential", "make", "gcc", "g++", "cmake", "pkg-config", "git", "curl", "tar"]
            tc_res = await executor.run_command(["/usr/bin/apt-get", "install", "-y", "-q", *tc_pkgs], timeout=300)
            if not tc_res.ok:
                yield _sse_line(f"! Toolchain preparation notice: {tc_res.stderr or tc_res.stdout}")

            # 2. Workspace setup
            yield _sse_line(f"2. Setting up build workspace in {build_dir}...")
            home = build_dir / "home"
            home.mkdir(parents=True, mode=0o700, exist_ok=True)

            # 3. Source acquisition
            if body.source_type == "git":
                yield _sse_line(f"3. Cloning Git repository: {source_url}...")
                src_root = build_dir / "src"
                try:
                    await asyncio.to_thread(
                        clone_repository,
                        source_url,
                        src_root,
                        ref or None,
                        allowed_hosts=package_source_allowed_hosts(),
                    )
                except DeploymentSourceError as exc:
                    yield _sse_line(f"✗ Clone failed: {exc}")
                    operation.status = "failed"
                    operation.returncode = 1
                    operation.log = log_buffer.render()
                    operation.finished_at = datetime.now(timezone.utc)
                    await db.commit()
                    yield _sse_done(1)
                    return
            else:
                yield _sse_line(f"3. Downloading source archive: {source_url}...")
                archive_file = build_dir / "archive"
                try:
                    downloaded = await _download_source_archive(
                        source_url,
                        archive_file,
                        max_bytes=int(settings.PACKAGE_SOURCE_MAX_DOWNLOAD_BYTES),
                    )
                except (PackageServiceError, httpx.HTTPError) as exc:
                    yield _sse_line(f"✗ Download failed: {exc}")
                    operation.status = "failed"
                    operation.returncode = 1
                    operation.log = log_buffer.render()
                    operation.finished_at = datetime.now(timezone.utc)
                    await db.commit()
                    yield _sse_done(1)
                    return
                yield _sse_line(f"✓ Downloaded {downloaded} bytes")

                if checksum:
                    import hashlib

                    digest = hashlib.sha256(archive_file.read_bytes()).hexdigest()
                    if digest != checksum:
                        yield _sse_line("✗ The archive checksum does not match the expected SHA-256 digest.")
                        operation.status = "failed"
                        operation.returncode = 1
                        operation.log = log_buffer.render()
                        operation.finished_at = datetime.now(timezone.utc)
                        await db.commit()
                        yield _sse_done(1)
                        return
                    yield _sse_line("✓ Archive checksum verified")

                extract_dir = build_dir / "src"
                try:
                    await asyncio.to_thread(ingest_archive, archive_file, extract_dir)
                except DeploymentSourceError as exc:
                    yield _sse_line(f"✗ The source archive could not be extracted safely: {exc}")
                    operation.status = "failed"
                    operation.returncode = 1
                    operation.log = log_buffer.render()
                    operation.finished_at = datetime.now(timezone.utc)
                    await db.commit()
                    yield _sse_done(1)
                    return
                src_root = _detect_source_root(extract_dir)

            yield _sse_line(f"✓ Source ready in {src_root}")

            # 4. Configure & compile (unprivileged)
            yield _sse_line("4. Compiling software from source...")
            if body.build_tool == "make":
                conf_script = src_root / "configure"
                if conf_script.exists():
                    yield _sse_line(f"Running ./configure {' '.join(configure_flags)}...")
                    code, output = await _run_build_step(
                        [str(conf_script), *configure_flags],
                        cwd=src_root,
                        home=home,
                        timeout=timeout,
                    )
                    for line in output.splitlines():
                        if line.strip():
                            log_buffer.append(line)
                            yield _sse_line(line)
                    if code != 0:
                        yield _sse_line(f"✗ ./configure failed with exit code {code}")
                        operation.status = "failed"
                        operation.returncode = code
                        operation.log = log_buffer.render()
                        operation.finished_at = datetime.now(timezone.utc)
                        await db.commit()
                        yield _sse_done(code)
                        return

                yield _sse_line("Running make compilation jobs...")
                code, output = await _run_build_step(
                    ["/usr/bin/make", f"-j{min(os.cpu_count() or 1, 8)}"],
                    cwd=src_root,
                    home=home,
                    timeout=timeout,
                )
                for line in output.splitlines():
                    if line.strip():
                        log_buffer.append(line)
                        yield _sse_line(line)
                if code != 0:
                    yield _sse_line(f"✗ Compilation failed with exit code {code}")
                    operation.status = "failed"
                    operation.returncode = code
                    operation.log = log_buffer.render()
                    operation.finished_at = datetime.now(timezone.utc)
                    await db.commit()
                    yield _sse_done(code)
                    return

            elif body.build_tool == "cmake":
                yield _sse_line("Configuring with CMake...")
                code, output = await _run_build_step(
                    ["/usr/bin/cmake", "-B", "build", *configure_flags],
                    cwd=src_root,
                    home=home,
                    timeout=timeout,
                )
                for line in output.splitlines():
                    if line.strip():
                        log_buffer.append(line)
                        yield _sse_line(line)
                if code != 0:
                    yield _sse_line(f"✗ CMake configuration failed with exit code {code}")
                    operation.status = "failed"
                    operation.returncode = code
                    operation.log = log_buffer.render()
                    operation.finished_at = datetime.now(timezone.utc)
                    await db.commit()
                    yield _sse_done(code)
                    return

                yield _sse_line("Compiling with CMake...")
                code, output = await _run_build_step(
                    ["/usr/bin/cmake", "--build", "build", f"-j{min(os.cpu_count() or 1, 8)}"],
                    cwd=src_root,
                    home=home,
                    timeout=timeout,
                )
                for line in output.splitlines():
                    if line.strip():
                        log_buffer.append(line)
                        yield _sse_line(line)
                if code != 0:
                    yield _sse_line(f"✗ Compilation failed with exit code {code}")
                    operation.status = "failed"
                    operation.returncode = code
                    operation.log = log_buffer.render()
                    operation.finished_at = datetime.now(timezone.utc)
                    await db.commit()
                    yield _sse_done(code)
                    return

            elif body.build_tool == "python":
                yield _sse_line("Building the Python distribution...")
                code, output = await _run_build_step(
                    ["/usr/bin/python3", "-m", "pip", "wheel", ".", "--no-deps", "-w", "dist"],
                    cwd=src_root,
                    home=home,
                    timeout=timeout,
                )
                for line in output.splitlines():
                    if line.strip():
                        log_buffer.append(line)
                        yield _sse_line(line)
                if code != 0:
                    yield _sse_line(f"✗ The Python wheel build failed with exit code {code}")
                    operation.status = "failed"
                    operation.returncode = code
                    operation.log = log_buffer.render()
                    operation.finished_at = datetime.now(timezone.utc)
                    await db.commit()
                    yield _sse_done(code)
                    return

            elif body.build_tool == "custom":
                if not custom_argv:
                    raise PackageServiceError(
                        "The custom build tool requires a custom build command"
                    )
                yield _sse_line(f"Running the custom build command: {' '.join(custom_argv)}")
                code, output = await _run_build_step(
                    custom_argv, cwd=src_root, home=home, timeout=timeout
                )
                for line in output.splitlines():
                    if line.strip():
                        log_buffer.append(line)
                        yield _sse_line(line)
                if code != 0:
                    yield _sse_line(f"✗ The custom build command failed with exit code {code}")
                    operation.status = "failed"
                    operation.returncode = code
                    operation.log = log_buffer.render()
                    operation.finished_at = datetime.now(timezone.utc)
                    await db.commit()
                    yield _sse_done(code)
                    return

            # 5. Install (unprivileged): the install command is redirected
            # into a staging root, so the upstream build system never runs
            # with root privileges and never writes to the live system.
            stage_root = build_dir / "stage"
            stage_root.mkdir(parents=True, mode=0o700, exist_ok=True)
            staged = plan_staged_install(install_argv, stage_root)
            yield _sse_line(
                f"5. Installing into the staging area with: {' '.join(staged.argv)}"
            )
            code, output = await _run_build_step(
                staged.argv,
                cwd=src_root,
                home=home,
                timeout=timeout,
                extra_env=staged.env,
            )
            for line in output.splitlines():
                if line.strip():
                    log_buffer.append(line)
                    yield _sse_line(line)
            if code != 0:
                yield _sse_line(
                    f"✗ The install step failed with exit code {code}. "
                    "The install command must support a staged installation "
                    "(DESTDIR, --root or --prefix)."
                )
                operation.status = "failed"
                operation.returncode = code
                operation.log = log_buffer.render()
                operation.finished_at = datetime.now(timezone.utc)
                await db.commit()
                yield _sse_done(code)
                return

            if not any(stage_root.iterdir()):
                yield _sse_line(
                    "✗ The install command did not produce a staged installation. "
                    "Use an install target that honours DESTDIR, --root or --prefix."
                )
                operation.status = "failed"
                operation.returncode = 1
                operation.log = log_buffer.render()
                operation.finished_at = datetime.now(timezone.utc)
                await db.commit()
                yield _sse_done(1)
                return

            # 6. Publish (privileged): the daemon only copies regular files
            # from the staging area into the allowed install prefix.
            destination = SOURCE_INSTALL_PREFIXES[0]
            yield _sse_line(f"6. Publishing the staged installation to {destination}...")
            publish_res = await executor.install_source_tree(str(stage_root), destination)
            for line in (publish_res.stdout + "\n" + publish_res.stderr).splitlines():
                if line.strip():
                    log_buffer.append(line)
                    yield _sse_line(line)
            if not publish_res.ok:
                yield _sse_line(
                    f"✗ Publishing failed with exit code {publish_res.returncode}"
                )
                operation.status = "failed"
                operation.returncode = publish_res.returncode
                operation.log = log_buffer.render()
                operation.finished_at = datetime.now(timezone.utc)
                await db.commit()
                yield _sse_done(publish_res.returncode)
                return

            yield _sse_line(f"🎉 Successfully compiled and installed {body.name} from source!")
            exit_code = 0
            operation.status = "succeeded"
            operation.returncode = 0
        except Exception as exc:  # pragma: no cover - defensive
            yield _sse_line(f"✗ Build error: {exc}")
            operation.status = "failed"
            operation.returncode = 1
            exit_code = 1
        finally:
            try:
                shutil.rmtree(build_dir, ignore_errors=True)
            except Exception:
                pass
            if operation.finished_at is None:
                operation.log = log_buffer.render()
                operation.finished_at = datetime.now(timezone.utc)
                await db.commit()
            yield _sse_done(exit_code)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


# --- Installed packages and operation history ------------------------------


@router.get("")
async def list_installed_packages(
    search: str = Query(default=""),
    limit: int = Query(default=200, ge=1, le=1_000),
    offset: int = Query(default=0, ge=0),
    _: User = Depends(require_permission("packages:read")),
) -> dict:
    executor = get_node_executor()
    res = await executor.run_command(
        ["/usr/bin/dpkg-query", "-W", "-f=${Package}\t${Version}\t${Status}\n"]
    )
    packages = []
    if res.ok:
        for line in res.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and "installed" in parts[2]:
                if search and search.lower() not in parts[0].lower():
                    continue
                packages.append({"name": parts[0], "version": parts[1], "status": parts[2]})
    total = len(packages)
    return {
        "packages": packages[offset:offset + limit],
        "total": total,
        "offset": offset,
    }


@router.get("/operations")
async def list_package_operations(
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _: User = Depends(require_permission("packages:read")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    rows = (
        await db.execute(
            select(PackageOperation)
            .order_by(PackageOperation.id.desc())
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()
    total = int(
        (
            await db.execute(select(func.count(PackageOperation.id)))
        ).scalar_one()
        or 0
    )
    return {
        "operations": [_serialize_operation(row) for row in rows],
        "total": total,
        "offset": offset,
    }


@router.get("/operations/{operation_id}")
async def get_package_operation(
    operation_id: int,
    _: User = Depends(require_permission("packages:read")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    operation = (
        await db.execute(
            select(PackageOperation).where(PackageOperation.id == operation_id)
        )
    ).scalar_one_or_none()
    if operation is None:
        raise HTTPException(status_code=404, detail="Package operation not found")
    return _serialize_operation(operation, include_log=True)


@router.post("/operations/clear")
async def clear_package_operations(
    request: Request,
    actor: User = Depends(require_permission("packages:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="packages:write",
        action="clear_package_operations",
        target_resource="package-operations",
    )
    result = await db.execute(delete(PackageOperation))
    await db.commit()
    return {"ok": True, "removed": int(result.rowcount or 0)}


@router.post("/{action}")
async def manage_packages(
    action: str,
    body: PackageActionRequest,
    request: Request,
    actor: User = Depends(require_permission("packages:write")),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Legacy single-action entry point kept for API compatibility."""
    if action not in ("install", "remove", "upgrade"):
        raise HTTPException(status_code=400, detail="Invalid package action")
    try:
        packages = validate_package_list(body.packages)
        if action == "remove":
            assert_removal_allowed(packages, force=False)
    except PackageServiceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    distro = get_distro_driver()
    if action == "install":
        cmd = distro.build_install_package_cmd(packages)
    elif action == "remove":
        cmd = distro.build_remove_package_cmd(packages)
    else:
        cmd = distro.build_upgrade_package_cmd(packages)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="packages:write",
        action=f"apt_{action}",
        target_resource=",".join(packages),
    )
    operation = await _record_operation(
        db, action=action, packages=packages, command=cmd, actor=actor,
        detail={"source": "legacy"},
    )
    await db.commit()

    executor = get_node_executor()
    log_buffer = _LogBuffer()

    async def event_stream() -> AsyncIterator[str]:
        res = await executor.run_command(cmd, timeout=600)
        for line in (res.stdout + "\n" + res.stderr).splitlines():
            if line.strip():
                log_buffer.append(line)
                yield _sse_line(line)
        operation.status = "succeeded" if res.ok else "failed"
        operation.returncode = res.returncode
        operation.log = log_buffer.render()
        operation.finished_at = datetime.now(timezone.utc)
        await db.commit()
        yield _sse_done(res.returncode)

    return StreamingResponse(event_stream(), media_type="text/event-stream")

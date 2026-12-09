"""Deployment orchestration pipeline for archive/Git applications.

The orchestrator deliberately separates three trust domains:

* source and build commands run only in a rootless Docker/Compose stack;
* Nginx, Certbot and managed database commands use the existing privilege-
  separated daemon; and
* metadata transitions are committed through the panel's async SQLAlchemy
  session.

No repository code is ever executed on the host.
"""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import os
import re
import secrets as secrets_module
import shlex
import shutil
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import yaml
from sqlalchemy import select

from app.core.config import settings
from app.core.security import secret_manager
from app.db.models import (
    Deployment,
    DeploymentJob,
    DeploymentSecret,
    DnsRecord,
    DnsZone,
    InstalledApp,
    ManagedDatabase,
    PanelSetting,
    SslCertificate,
    Website,
)
from app.db.session import AsyncSession
from app.drivers.distro import get_distro_driver
from app.drivers.webserver import NginxProvider, VhostConfig
from app.services import firewall
from app.services.databases import (
    provision_database,
    record_database_password,
)
from app.services.deployment_binding import DeploymentBinding, binding_of
from app.services.deployment_runtime import (
    DeploymentRuntime,
    MockDeploymentRuntime,
    get_deployment_runtime,
)
from app.services.deployment_scanner import inspect_rust_manifest
from app.services.deployment_schemas import DeploymentPlan, redact_deployment_text
from app.services.deployment_source import DeploymentSourceError, hash_source_tree
from app.services.executor import NodeExecutor, get_node_executor

Emit = Callable[[str, str], Awaitable[None]]


class DeploymentOrchestrationError(RuntimeError):
    """A deployment failed and compensating cleanup has been attempted."""


class DeploymentCancelledError(DeploymentOrchestrationError):
    """The operator cancelled a deployment."""


@dataclass(frozen=True, slots=True)
class VhostSnapshot:
    """The previous Nginx route captured before a deployment mutates it."""

    config: str | None
    enabled: bool


def _slug(value: str, limit: int = 32) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return (cleaned or "application")[:limit]


def _safe_identifier(value: str, limit: int = 40) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", value).strip("_")
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"a_{cleaned}"
    return cleaned[:limit]


def _allocate_loopback_port(start: int, end: int) -> int:
    """Reserve a currently-free loopback TCP port.

    The socket is closed immediately before Compose starts.  The deployment
    retry loop and the unique project name make the remaining race harmless;
    the application is never exposed beyond 127.0.0.1.
    """
    for port in range(start, end + 1):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
        except OSError:
            continue
        finally:
            sock.close()
        return port
    raise DeploymentOrchestrationError("No free loopback port is available for the application")


def _runtime_image(runtime: str, version: str) -> str:
    if runtime == "nodejs":
        return f"node:{version}-alpine"
    if runtime == "python":
        return f"python:{version}-slim"
    if runtime in {"php", "laravel"}:
        return f"php:{version}-cli-alpine"
    if runtime in {"rust", "laravel-rust"}:
        # The builder starts from the current stable 1.x image. A repository
        # pinned numeric toolchain is installed by rustup in the generated
        # Dockerfile before untrusted Cargo code is compiled.
        return "rust:1-bookworm"
    raise DeploymentOrchestrationError(f"Unsupported runtime: {runtime}")


def _docker_exec(command: str) -> str:
    """Render a reviewed command as a Dockerfile exec instruction.

    Using JSON exec form means the value is never interpreted by a Dockerfile
    shell.  The plan validator has already rejected shell operators and option
    prefixes, so a command cannot turn into a BuildKit flag or host command.
    """
    argv = shlex.split(command)
    if not argv or argv[0].startswith("-"):
        raise DeploymentOrchestrationError("The deployment build command is invalid")
    return "RUN " + json.dumps(argv, ensure_ascii=False, separators=(",", ":"))


def _rust_dockerfile(plan: DeploymentPlan) -> str:
    """Generate a multi-stage Rust image with a non-root build and runtime."""
    if not plan.binary_name:
        raise DeploymentOrchestrationError("The Rust plan has no binary name")
    if len(plan.build_commands) != 1:
        raise DeploymentOrchestrationError(
            "A Rust plan must contain exactly one Cargo build command"
        )
    cargo_command = plan.build_commands[0]
    cargo_argv = shlex.split(cargo_command)
    if cargo_argv != ["cargo", "build", "--release"]:
        raise DeploymentOrchestrationError(
            "A Rust plan must use the fixed cargo build --release command"
        )

    frontend_stage = ""
    builder_copy = "COPY --chown=app:app . ."
    if plan.frontend_build_commands:
        if not plan.node_version:
            raise DeploymentOrchestrationError(
                "The Rust frontend build requires an approved Node.js version"
            )
        frontend_image = f"node:{plan.node_version}-bookworm-slim"
        frontend_build = "\n".join(
            _docker_exec(command) for command in plan.frontend_build_commands
        )
        frontend_stage = f"""FROM {frontend_image} AS frontend
WORKDIR /app
COPY --chown=node:node . .
# The work directory itself belongs to root, so the build user could not
# create the node_modules directory of the project.
RUN chown node:node /app
USER node
{frontend_build}

"""
        builder_copy = "COPY --from=frontend --chown=app:app /app /app"

    toolchain = plan.runtime_version
    cargo_exec = json.dumps(
        cargo_argv, ensure_ascii=False, separators=(",", ":")
    )
    # Cargo compiles a crate per CPU by default. Every compiler process of a
    # large crate needs a lot of memory, so the unbounded default would let a
    # single deployment exhaust the memory of the node and kill unrelated
    # services. The reviewed build command stays the same; only the number of
    # parallel compiler processes is bounded.
    build_jobs = max(1, int(settings.DEPLOYMENT_BUILD_JOBS))
    toolchain_install = (
        ""
        if toolchain == "stable"
        else (
            f'RUN rustup toolchain install "{toolchain}" --profile minimal\n'
            f"ENV RUSTUP_TOOLCHAIN={toolchain}\n"
        )
    )
    version_check = ""
    storage_setup = (
        "RUN rm -rf /app/.cargo \\\n"
        "    && mkdir -p /app/data /app/storage \\\n"
        "    && chown -R app:app /app/data /app/storage \\\n"
        "    && chown app:app /app\n"
    )
    if plan.runtime == "laravel-rust":
        # Fail the build (never the host) when the selected toolchain is older
        # than the Laravel Rust minimum, even when the repository relies on
        # the moving ``stable`` channel.
        version_check = (
            "RUN rustc --version "
            "| grep -Eq 'rustc 1\\.([1-9][0-9]{2}|99)(\\.[0-9]+)?'\n"
        )
        # The framework has no ``storage:link`` command, so the public
        # storage directory is linked while the image is built.  The target
        # is a directory of the storage volume of the release, so the
        # published files survive a new deployment.
        storage_link = ""
        if plan.laravel.storage_link:
            storage_link = (
                "    && if [ ! -e /app/public/storage ] && [ ! -L /app/public/storage ]; "
                "then ln -s /app/storage/app/public /app/public/storage; fi \\\n"
            )
        storage_setup = (
            "RUN rm -rf /app/.cargo \\\n"
            "    && mkdir -p /app/data /app/public /app/storage/app/public \\\n"
            "        /app/storage/framework/cache /app/storage/framework/sessions \\\n"
            "        /app/storage/framework/views \\\n"
            f"{storage_link}"
            "    && chown -R app:app /app/data /app/storage \\\n"
            "    && chown app:app /app\n"
        )
    return f"""# syntax=docker/dockerfile:1.7
{frontend_stage}FROM rust:1-bookworm AS builder
ENV CARGO_HOME=/home/app/.cargo \\
    CARGO_TARGET_DIR=/build/target \\
    CARGO_BUILD_JOBS={build_jobs}
{toolchain_install}{version_check}RUN apt-get update && apt-get install -y --no-install-recommends \\
        build-essential ca-certificates cmake default-libmysqlclient-dev git \\
        libpq-dev libsqlite3-dev libssl-dev pkg-config zlib1g-dev \\
    && rm -rf /var/lib/apt/lists/* \\
    && groupadd --gid 10001 app \\
    && useradd --uid 10001 --gid app --create-home --home-dir /home/app app
WORKDIR /app
{builder_copy}
RUN mkdir -p /home/app/.cargo /build/target /app/bin /app/data /app/storage \\
    && chown -R app:app /home/app/.cargo /build /app/bin /app/data /app/storage \\
    && chown app:app /app
USER app
RUN --mount=type=cache,target=/home/app/.cargo/registry,uid=10001,gid=10001 \\
    --mount=type=cache,target=/home/app/.cargo/git,uid=10001,gid=10001 \\
    --mount=type=cache,id=cargo-target-{plan.binary_name},target=/build/target,uid=10001,gid=10001 \\
    {cargo_exec}
RUN --mount=type=cache,id=cargo-target-{plan.binary_name},target=/build/target,uid=10001,gid=10001 \\
    install -m 0755 /build/target/release/{plan.binary_name} /app/bin/{plan.binary_name} \\
    && rm -rf /app/node_modules

FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends \\
        ca-certificates curl libgcc-s1 libmariadb3 libpq5 libssl3 \\
    && rm -rf /var/lib/apt/lists/* \\
    && groupadd --gid 10001 app \\
    && useradd --uid 10001 --gid app --create-home --home-dir /home/app app
WORKDIR /app
ENV HOME=/home/app
COPY --from=builder --chown=app:app /app /app
{storage_setup}USER app
EXPOSE {plan.container_port}
CMD ["/app/bin/{plan.binary_name}"]
"""


def _laravel_dockerfile(plan: DeploymentPlan) -> str:
    """Generate the image of a Laravel application.

    A Laravel application is a PHP application whose frontend assets are built
    by a separate Node.js stage.  The PHP runtime serves the public directory
    of the framework, and the front controller of the framework answers every
    request that is not a static file.
    """
    image = _runtime_image(plan.runtime, plan.runtime_version)
    document_root = plan.document_root or "public"

    frontend_stage = ""
    builder_copy = "COPY --chown=www-data:www-data . ."
    if plan.frontend_build_commands:
        if not plan.node_version:
            raise DeploymentOrchestrationError(
                "The Laravel frontend build requires an approved Node.js version"
            )
        frontend_image = f"node:{plan.node_version}-alpine"
        frontend_build = "\n".join(
            _docker_exec(command) for command in plan.frontend_build_commands
        )
        frontend_stage = f"""FROM {frontend_image} AS frontend
WORKDIR /app
COPY --chown=node:node . .
# The work directory itself belongs to root, so the build user could not
# create the node_modules directory of the project.
RUN chown node:node /app
USER node
{frontend_build}
RUN rm -rf /app/node_modules

"""
        builder_copy = "COPY --from=frontend --chown=www-data:www-data /app /app"

    build_command = plan.build_command.strip()
    if build_command:
        dependency_step = _docker_exec(build_command)
    else:
        dependency_step = (
            "RUN if [ -f composer.json ]; then composer install --no-dev "
            "--no-interaction --prefer-dist --optimize-autoloader; fi"
        )

    return f"""# syntax=docker/dockerfile:1.7
{frontend_stage}FROM {image}
RUN apk add --no-cache --virtual .build-deps $PHPIZE_DEPS icu-dev libpq-dev \\
        libpng-dev libjpeg-turbo-dev freetype-dev libwebp-dev libzip-dev \\
    && docker-php-ext-install -j$(nproc) bcmath exif gd intl opcache pcntl \\
        pdo_mysql pdo_pgsql zip \\
    && apk add --no-cache icu-libs libjpeg-turbo libpng libpq libwebp libzip unzip \\
    && apk del .build-deps
COPY --from=composer:2 /usr/bin/composer /usr/local/bin/composer
WORKDIR /app
ENV HOME=/tmp \\
    COMPOSER_HOME=/tmp/composer \\
    COMPOSER_ALLOW_SUPERUSER=0 \\
    PHP_CLI_SERVER_WORKERS=4
{builder_copy}
# The work directory itself belongs to root, so the build user could not
# create the vendor directory or the writable directories of the framework.
RUN mkdir -p /app/data /app/storage/app/public /app/storage/framework/cache \\
        /app/storage/framework/sessions /app/storage/framework/views \\
        /app/storage/logs \\
    && chown -R www-data:www-data /app/data /app/storage /app/public \\
    && chown www-data:www-data /app \\
    && if [ ! -e /app/public/storage ] && [ ! -L /app/public/storage ]; \\
        then ln -s /app/storage/app/public /app/public/storage; fi
USER www-data
{dependency_step}
EXPOSE {plan.container_port}
CMD ["php","-S","0.0.0.0:{plan.container_port}","-t","{document_root}","/app/nexopanel-router.php"]
"""


def _laravel_router() -> str:
    """Return the front controller router of the PHP built-in server.

    The router is part of the panel, not of the application.  It serves the
    static files of the document root and hands every other request to the
    front controller of the framework.  A path that leaves the document root
    is never resolved.
    """
    return """<?php
// The front controller router of the NexoPanel deployment runtime.
$public = rtrim($_SERVER['DOCUMENT_ROOT'] ?? '/app/public', '/');
$uri = parse_url($_SERVER['REQUEST_URI'] ?? '/', PHP_URL_PATH);
$path = is_string($uri) ? urldecode($uri) : '/';
$candidate = realpath($public . $path);
if (
    $candidate !== false
    && is_file($candidate)
    && str_starts_with($candidate, $public . '/')
) {
    // A static file of the document root is served by the server itself.
    return false;
}
$_SERVER['SCRIPT_NAME'] = '/index.php';
$_SERVER['SCRIPT_FILENAME'] = $public . '/index.php';
require $public . '/index.php';
"""


def _dockerfile(plan: DeploymentPlan) -> str:
    """Generate a minimal runtime image with non-root build and execution."""
    image = _runtime_image(plan.runtime, plan.runtime_version)
    if plan.runtime in {"rust", "laravel-rust"}:
        return _rust_dockerfile(plan)
    if plan.runtime == "laravel":
        return _laravel_dockerfile(plan)

    if plan.runtime == "nodejs":
        build = f"{_docker_exec(plan.build_command)}\n" if plan.build_command else ""
        return f"""FROM {image}
WORKDIR /app
ENV NODE_ENV=production \\
    HOME=/tmp \\
    NPM_CONFIG_CACHE=/tmp/.npm
COPY --chown=node:node . .
# The work directory itself belongs to root, so the build user could not
# create the node_modules directory of the project.
RUN mkdir -p /app/data && chown node:node /app /app/data
USER node
RUN if [ -f package-lock.json ]; then npm ci; \\
    elif [ -f yarn.lock ]; then corepack yarn install --frozen-lockfile; \\
    elif [ -f pnpm-lock.yaml ]; then corepack pnpm install --frozen-lockfile; \\
    else npm install; fi
{build}EXPOSE {plan.container_port}
CMD ["npm", "run", "start"]
"""

    if plan.runtime == "python":
        build = f"{_docker_exec(plan.build_command)}\n" if plan.build_command else ""
        return f"""FROM {image}
RUN groupadd --gid 10001 app && useradd --uid 10001 --gid app --create-home --home-dir /home/app app
WORKDIR /app
ENV HOME=/home/app \\
    PYTHONUNBUFFERED=1 \\
    PATH=/home/app/.venv/bin:$PATH
COPY --chown=app:app . .
# The work directory itself belongs to root, so the build user could not
# write into the project directory.
RUN mkdir -p /app/data && chown app:app /app /app/data
USER app
RUN python -m venv /home/app/.venv && \\
    if [ -f requirements.txt ]; then /home/app/.venv/bin/pip install --no-cache-dir -r requirements.txt; \\
    elif [ -f pyproject.toml ]; then /home/app/.venv/bin/pip install --no-cache-dir .; \\
    else /home/app/.venv/bin/pip install --no-cache-dir --upgrade pip; fi
{build}EXPOSE {plan.container_port}
CMD ["gunicorn", "app:app", "--bind", "0.0.0.0:{plan.container_port}"]
"""

    build = f"{_docker_exec(plan.build_command)}\n" if plan.build_command else ""
    document_root = plan.document_root or "."
    return f"""FROM {image}
RUN apk add --no-cache libpq-dev icu-dev && docker-php-ext-install pdo_mysql pdo_pgsql
COPY --from=composer:2 /usr/bin/composer /usr/local/bin/composer
WORKDIR /app
ENV HOME=/tmp \\
    COMPOSER_HOME=/tmp/composer \\
    COMPOSER_ALLOW_SUPERUSER=0
COPY --chown=www-data:www-data . .
# The work directory itself belongs to root, so the build user could not
# create the vendor directory of the project.
RUN mkdir -p /app/data && chown www-data:www-data /app /app/data
USER www-data
RUN if [ -f composer.json ]; then composer install --no-dev --no-interaction --prefer-dist --optimize-autoloader; fi
{build}EXPOSE {plan.container_port}
CMD ["php", "-S", "0.0.0.0:{plan.container_port}", "-t", "{document_root}"]
"""


def _entrypoint(secret_names: list[str], runtime: str = "") -> str:
    lines = ["#!/bin/sh", "set -eu"]
    for name in secret_names:
        lines.extend(
            [
                f'if [ -r "/run/secrets/{name}" ]; then',
                f'  export {name}="$(cat "/run/secrets/{name}")"',
                "fi",
            ]
        )
    if runtime in {"laravel", "laravel-rust"}:
        # The storage directory of the release is a volume. Its content comes
        # from the image of the first deployment, so the writable directories
        # of the framework are created on every start. A volume that cannot
        # be written does not stop the application: its log goes to stderr.
        lines.append(
            "mkdir -p /app/storage/app/public /app/storage/framework/cache "
            "/app/storage/framework/sessions /app/storage/framework/views "
            "2>/dev/null || true"
        )
    lines.append('exec "$@"')
    return "\n".join(lines) + "\n"


def _write_secret_files(directory: Path, names: list[str], values: dict[str, str]) -> Path:
    """Materialize Compose secret files in a private, mode-0700 directory.

    Compose implements file-backed secrets as bind mounts, so the host file
    mode is the mode the container sees.  The application container always
    runs as an unprivileged user, therefore the files are created with
    read-only permissions for every user (0444).  The containing directory
    stays mode 0700 so no other host account can traverse it and read the
    secret values.
    """
    secret_dir = directory / "secrets"
    secret_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    secret_dir.chmod(0o700)
    for name in names:
        value = values.get(name)
        if value is None:
            raise DeploymentOrchestrationError(f"Required deployment secret {name} is unavailable")
        target = secret_dir / name
        if target.is_symlink():
            raise DeploymentOrchestrationError(
                f"Refusing to write deployment secret {name} through a symbolic link"
            )
        if target.exists():
            if not target.is_file():
                raise DeploymentOrchestrationError(
                    f"Deployment secret {name} is not a regular file"
                )
            target.unlink()
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(target, flags, 0o444)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(value)
        target.chmod(0o444)
    _verify_secret_files_readable(secret_dir, names)
    return secret_dir


def _verify_secret_files_readable(secret_dir: Path, names: list[str]) -> None:
    """Fail closed unless every secret file is readable by the container user.

    The application service runs as a fixed non-root user (``node``,
    ``app`` or ``www-data``) whose UID does not match the deployment
    worker's UID.  A file that is only readable by the worker would make the
    container start successfully and then fail at runtime when the entrypoint
    tries to read ``/run/secrets/<name>``.
    """
    for name in names:
        target = secret_dir / name
        try:
            file_stat = target.lstat()
        except OSError as exc:
            raise DeploymentOrchestrationError(
                f"Deployment secret {name} cannot be inspected"
            ) from exc
        if target.is_symlink() or not target.is_file():
            raise DeploymentOrchestrationError(
                f"Deployment secret {name} is not a regular file"
            )
        if not file_stat.st_mode & 0o004:
            # The container user has a different UID than the deployment
            # worker, so the file has to be readable by "other".
            raise DeploymentOrchestrationError(
                f"Deployment secret {name} is not readable by the application container"
            )


def _healthcheck(plan: DeploymentPlan) -> list[str]:
    port = plan.container_port
    path = plan.health_check_path
    if plan.runtime == "nodejs":
        script = (
            "const http=require('http');"
            f"http.get('http://127.0.0.1:{port}{path}',r=>process.exit(r.statusCode<500?0:1))"
            ".on('error',()=>process.exit(1))"
        )
        return ["CMD", "node", "-e", script]
    if plan.runtime == "python":
        script = (
            "import urllib.request;"
            f"r=urllib.request.urlopen('http://127.0.0.1:{port}{path}',timeout=3);"
            "raise SystemExit(0 if r.status<500 else 1)"
        )
        return ["CMD", "python", "-c", script]
    if plan.runtime in {"rust", "laravel-rust"}:
        return [
            "CMD",
            "curl",
            "--fail",
            "--silent",
            "--show-error",
            "--max-time",
            "3",
            f"http://127.0.0.1:{port}{path}",
        ]
    script = (
        "$s=@fsockopen('127.0.0.1',"
        f"{port},$e,$m,3);"
        "if(!$s){exit(1);}fwrite($s,\"GET "
        f"{path} HTTP/1.0\\r\\n\\r\\n\");"
        "exit(0);"
    )
    return ["CMD", "php", "-r", script]


def _runtime_command(plan: DeploymentPlan) -> list[str]:
    """Return the approved argv with deterministic listener adjustments.

    The reviewed container port is authoritative. Scanner defaults for
    Uvicorn, Gunicorn and PHP's built-in server name a concrete port, so an
    operator editing that port must not leave the process listening on the old
    value. These transformations only use values from the approved plan and
    never introduce shell syntax.
    """
    command = shlex.split(plan.start_command)
    if not command:
        raise DeploymentOrchestrationError("The start command may not be empty")
    if plan.runtime in {"php", "laravel"} and command[0] == "php" and "-S" in command:
        server_index = command.index("-S")
        if server_index + 1 >= len(command):
            raise DeploymentOrchestrationError(
                "The PHP start command has an invalid server option"
            )
        address = command[server_index + 1]
        if ":" not in address:
            raise DeploymentOrchestrationError(
                "The PHP start command must bind an explicit host and port"
            )
        host, _, _ = address.rpartition(":")
        command[server_index + 1] = f"{host}:{plan.container_port}"
        if plan.document_root:
            if "-t" in command:
                index = command.index("-t")
                if index + 1 >= len(command):
                    raise DeploymentOrchestrationError(
                        "The PHP start command has an invalid -t option"
                    )
                command[index + 1] = plan.document_root
            else:
                command.extend(["-t", plan.document_root])
        if plan.runtime == "laravel":
            # The front controller router of the panel answers every request
            # that is not a static file of the document root.
            router = "/app/nexopanel-router.php"
            if router not in command:
                command.append(router)
    elif plan.runtime == "python":
        if "--port" in command:
            index = command.index("--port")
            if index + 1 >= len(command):
                raise DeploymentOrchestrationError(
                    "The Python start command has an invalid --port option"
                )
            command[index + 1] = str(plan.container_port)
        for option in ("--bind", "-b"):
            if option in command:
                index = command.index(option)
                if index + 1 >= len(command):
                    raise DeploymentOrchestrationError(
                        "The Python start command has an invalid bind option"
                    )
                bind = command[index + 1]
                host, separator, _ = bind.rpartition(":")
                if not separator:
                    raise DeploymentOrchestrationError(
                        "The Python start command must bind an explicit host and port"
                    )
                command[index + 1] = f"{host}:{plan.container_port}"
    return command


def _validate_compose_policy(document: dict[str, Any]) -> None:
    """Reject a generated Compose document that violates the module policy."""
    if document.get("name") is None:
        raise DeploymentOrchestrationError("The generated Compose project has no name")
    services = document.get("services")
    if not isinstance(services, dict) or set(services) != {"app"}:
        raise DeploymentOrchestrationError("The generated Compose project must contain only the app service")
    app = services.get("app")
    if not isinstance(app, dict):
        raise DeploymentOrchestrationError("The generated Compose app service is invalid")

    forbidden_keys = {
        "privileged",
        "pid",
        "ipc",
        "network_mode",
        "devices",
        "cap_add",
        "volumes_from",
        "extends",
        "dockerfile_inline",
    }
    present_forbidden = sorted(forbidden_keys.intersection(app))
    if present_forbidden:
        raise DeploymentOrchestrationError(
            f"The generated Compose policy contains forbidden keys: {', '.join(present_forbidden)}"
        )
    if app.get("read_only") is not True:
        raise DeploymentOrchestrationError("The application container must use a read-only root filesystem")
    if app.get("cap_drop") != ["ALL"]:
        raise DeploymentOrchestrationError("The application container must drop all Linux capabilities")
    if "no-new-privileges:true" not in list(app.get("security_opt") or []):
        raise DeploymentOrchestrationError("The application container must enable no-new-privileges")
    if app.get("network_mode") == "host":
        raise DeploymentOrchestrationError("The application container may not share the host network namespace")
    extra_hosts = app.get("extra_hosts")
    if extra_hosts is not None and not _host_mapping_is_managed(extra_hosts):
        raise DeploymentOrchestrationError(
            "The application service may only use the managed host-gateway mapping"
        )
    if app.get("user") not in {"node:node", "app:app", "www-data:www-data"}:
        raise DeploymentOrchestrationError("The application container must use the runtime's non-root user")

    build = app.get("build")
    if not isinstance(build, dict):
        raise DeploymentOrchestrationError("The application service must declare its build context")
    if str(build.get("context") or "") != "./source" or str(
        build.get("dockerfile") or ""
    ) != "Dockerfile":
        raise DeploymentOrchestrationError(
            "The application service must build only the reviewed release source"
        )

    ports = app.get("ports")
    if not isinstance(ports, list) or not ports:
        raise DeploymentOrchestrationError("The application service must publish one loopback port")
    for published in ports:
        if not isinstance(published, str) or not published.startswith("127.0.0.1:"):
            raise DeploymentOrchestrationError("Application ports may only be published on loopback")

    volumes = app.get("volumes")
    if not isinstance(volumes, list) or not volumes:
        raise DeploymentOrchestrationError("The application service must use its named data volume")
    volume_names = [str(volume).split(":", 1)[0] for volume in volumes]
    if volume_names.count("app_data") != 1 or any(
        name not in {"app_data", "app_storage"} for name in volume_names
    ):
        raise DeploymentOrchestrationError(
            "The application service may only use its named data and storage volumes"
        )

    environment = app.get("environment")
    if not isinstance(environment, dict):
        raise DeploymentOrchestrationError("The application environment is invalid")
    if environment.get("SERVER_PORT") is not None:
        if (
            environment.get("SERVER_HOST") != "0.0.0.0"
            or environment.get("PORT") != environment.get("SERVER_PORT")
        ):
            raise DeploymentOrchestrationError("The Rust listener policy is incomplete")
    elif environment.get("HOST") not in {"0.0.0.0", "::"} or environment.get("PORT") is None:
        raise DeploymentOrchestrationError("The application listener policy is incomplete")
    if app.get("pids_limit") is None or app.get("mem_limit") is None or app.get("cpus") is None:
        raise DeploymentOrchestrationError("The application resource limits are incomplete")

    for name in app.get("secrets") or []:
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", str(name)):
            raise DeploymentOrchestrationError("A Compose secret name is invalid")
    secret_definitions = document.get("secrets") or {}
    for name in app.get("secrets") or []:
        definition = secret_definitions.get(name)
        if not isinstance(definition, dict) or definition.get("file") != f"./secrets/{name}":
            raise DeploymentOrchestrationError("A Compose secret has an invalid file source")


def _parse_compose_published_port(value: str) -> tuple[str, int | None]:
    """Return the bind address and container port of a published port.

    Compose may report a published port either as a long-syntax mapping or as
    a string such as ``127.0.0.1:18000:3000``. Both forms are parsed here so
    the effective-policy check can insist on an exact loopback bind and the
    approved container port.
    """
    text = str(value).strip()
    if "/" in text:
        text = text.split("/", 1)[0]
    parts = text.rsplit(":", 2)
    if len(parts) == 3:
        host_ip, _host_port, target = parts
    elif len(parts) == 2:
        # Short syntax: host_ip:container_port.
        host_ip, target = parts
    else:
        host_ip, target = parts[0], ""
    try:
        target_port = int(target)
    except (TypeError, ValueError):
        target_port = None
    return host_ip, target_port


def _validate_effective_build_context(app: dict[str, Any], release_root: Path) -> None:
    """Require the effective build to use only the reviewed release source.

    The Compose file is written by the worker, but it is re-read by Docker
    after the effective-model check. A changed build context could otherwise
    copy unrelated host files into the application image, which then receives
    the deployment's Docker secrets. The context must therefore stay inside
    the release directory and point at the reviewed source copy.
    """
    build = app.get("build")
    if not isinstance(build, dict):
        raise DeploymentOrchestrationError(
            "The effective Compose service must declare its build context"
        )
    raw_context = str(build.get("context") or "")
    if not raw_context:
        raise DeploymentOrchestrationError(
            "The effective Compose service must declare its build context"
        )
    context_path = Path(raw_context)
    if not context_path.is_absolute():
        context_path = release_root / context_path
    try:
        resolved_context = context_path.resolve()
    except OSError as exc:
        raise DeploymentOrchestrationError(
            "The effective Compose build context cannot be resolved"
        ) from exc
    try:
        resolved_context.relative_to(release_root)
    except ValueError as exc:
        raise DeploymentOrchestrationError(
            "The effective Compose build context escapes the release directory"
        ) from exc
    if resolved_context.name != "source":
        raise DeploymentOrchestrationError(
            "The effective Compose build context is not the reviewed source directory"
        )
    dockerfile = str(build.get("dockerfile") or "Dockerfile")
    dockerfile_path = Path(dockerfile)
    if not dockerfile_path.is_absolute():
        dockerfile_path = resolved_context / dockerfile_path
    if dockerfile_path.name != "Dockerfile":
        raise DeploymentOrchestrationError(
            "The effective Compose build must use the generated Dockerfile"
        )


#: The one host mapping the panel owns.  The managed database and the mail
#: gateway of the node are reached through the Docker host gateway, so the
#: mapping is added by the panel and cannot be changed by an operator.
_MANAGED_HOST_GATEWAY = "host.docker.internal"
_MANAGED_HOST_GATEWAY_TARGET = "host-gateway"


def _host_mapping_is_managed(extra_hosts: object) -> bool:
    """Is this the managed host-gateway mapping and nothing else?

    Compose rewrites the mapping of the effective model.  Depending on the
    version of Compose it is written as a map, as a list with a colon or as
    a list with an equals sign, so every shape of the one managed mapping
    is accepted and nothing else.
    """
    if isinstance(extra_hosts, dict):
        return extra_hosts == {
            _MANAGED_HOST_GATEWAY: _MANAGED_HOST_GATEWAY_TARGET
        }
    if not isinstance(extra_hosts, list) or len(extra_hosts) != 1:
        return False
    entry = extra_hosts[0]
    if isinstance(entry, str):
        for separator in (":", "="):
            host, _, target = entry.partition(separator)
            if (
                host.strip() == _MANAGED_HOST_GATEWAY
                and target.strip() == _MANAGED_HOST_GATEWAY_TARGET
            ):
                return True
        return False
    if isinstance(entry, dict):
        return (
            str(entry.get("host") or "").strip() == _MANAGED_HOST_GATEWAY
            and str(entry.get("ip") or "").strip() == _MANAGED_HOST_GATEWAY_TARGET
        )
    return False


def _allowed_volume_sources(document: dict[str, Any]) -> set[str]:
    """The volume names the effective model may mount.

    Compose reports a named volume in two ways: the logical key of the
    mount of the service and the resolved name of the volume.  Depending on
    the version of Compose the mount carries one of them, so both are
    accepted.  Only the volumes of the panel are allowed in either shape.
    """
    allowed: set[str] = set()
    volumes = document.get("volumes")
    if not isinstance(volumes, dict):
        return allowed
    for key, definition in volumes.items():
        name = str(key)
        if isinstance(definition, dict):
            name = str(definition.get("name") or key)
        if not name.startswith("np_dep_"):
            continue
        allowed.add(name)
        allowed.add(str(key))
    return allowed


def _validate_effective_compose_policy(
    document: dict[str, Any],
    *,
    expected_secret_names: list[str] | None = None,
    expected_container_port: int | None = None,
    expected_environment: dict[str, str] | None = None,
    secret_directory: Path | None = None,
) -> None:
    """Validate the effective model returned by ``docker compose config``.

    The effective model is checked again because Compose expands defaults and
    normalizes paths. In particular, this closes the gap where a file change
    between generation and execution could remove a read-only filesystem,
    capability drop, loopback bind, or isolated secret path while still
    producing a syntactically valid Compose document.
    """
    services = document.get("services")
    if not isinstance(services, dict) or set(services) != {"app"}:
        raise DeploymentOrchestrationError("The effective Compose project contains unexpected services")
    app = services.get("app") or {}
    if not isinstance(app, dict):
        raise DeploymentOrchestrationError("The effective Compose app service is invalid")
    if secret_directory is not None:
        try:
            release_root = secret_directory.parent.resolve()
        except OSError as exc:
            raise DeploymentOrchestrationError(
                "The effective Compose release directory cannot be resolved"
            ) from exc
        _validate_effective_build_context(app, release_root)
    if app.get("privileged"):
        raise DeploymentOrchestrationError("The effective Compose service is privileged")
    if app.get("network_mode") is not None:
        raise DeploymentOrchestrationError("The effective Compose service uses a host network mode")
    if app.get("read_only") is not True:
        raise DeploymentOrchestrationError(
            "The effective Compose service must use a read-only root filesystem"
        )
    if "ALL" not in list(app.get("cap_drop") or []):
        raise DeploymentOrchestrationError(
            "The effective Compose service must drop all Linux capabilities"
        )
    if app.get("cap_add"):
        raise DeploymentOrchestrationError(
            "The effective Compose service may not add Linux capabilities"
        )
    security_options = list(app.get("security_opt") or [])
    if security_options != ["no-new-privileges:true"]:
        raise DeploymentOrchestrationError(
            "The effective Compose service must use the exact no-new-privileges policy"
        )
    if app.get("user") not in {"node:node", "app:app", "www-data:www-data"}:
        raise DeploymentOrchestrationError(
            "The effective Compose service must use the runtime's non-root user"
        )

    extra_hosts = app.get("extra_hosts")
    if extra_hosts is not None:
        if not _host_mapping_is_managed(extra_hosts):
            raise DeploymentOrchestrationError(
                "The effective Compose service contains an unexpected host mapping"
            )

    for key in ("pid", "ipc", "devices", "volumes_from", "extends"):
        if app.get(key):
            raise DeploymentOrchestrationError(f"The effective Compose service contains forbidden key: {key}")

    published_ports = app.get("ports") or []
    if not isinstance(published_ports, list) or len(published_ports) != 1:
        raise DeploymentOrchestrationError(
            "The effective Compose service must publish exactly one loopback port"
        )
    for published in published_ports:
        if isinstance(published, str):
            host_ip, target_port = _parse_compose_published_port(published)
        elif isinstance(published, dict):
            host_ip = str(published.get("host_ip") or "")
            target_port = published.get("target")
        else:
            host_ip = ""
            target_port = None
        normalized_host = host_ip.strip().lower()
        if normalized_host.startswith("[") and normalized_host.endswith("]"):
            normalized_host = normalized_host[1:-1]
        if normalized_host not in {"127.0.0.1", "::1"}:
            raise DeploymentOrchestrationError(
                "The effective Compose service publishes a non-loopback port"
            )
        if expected_container_port is not None:
            try:
                actual_port = int(target_port)  # type: ignore[arg-type]
            except (TypeError, ValueError) as exc:
                raise DeploymentOrchestrationError(
                    "The effective Compose service publishes an unexpected container port"
                ) from exc
            if actual_port != expected_container_port:
                raise DeploymentOrchestrationError(
                    "The effective Compose service publishes an unexpected container port"
                )

    mounts = app.get("volumes") or []
    if not isinstance(mounts, list) or not mounts:
        raise DeploymentOrchestrationError(
            "The effective Compose service must use its named data volume"
        )
    targets: list[str] = []
    allowed_sources = _allowed_volume_sources(document)
    for mount in mounts:
        if not isinstance(mount, dict):
            raise DeploymentOrchestrationError(
                "The effective Compose service contains an invalid volume mount"
            )
        mount_type = str(mount.get("type") or "volume")
        source = str(mount.get("source") or "")
        target = str(mount.get("target") or "")
        if mount_type != "volume" or not (
            source.startswith("np_dep_") or source in allowed_sources
        ):
            raise DeploymentOrchestrationError(
                "The effective Compose service contains a forbidden host mount"
            )
        if target not in {"/app/data", "/app/storage"}:
            raise DeploymentOrchestrationError(
                "The effective Compose service contains an unexpected volume target"
            )
        targets.append(target)
    if targets.count("/app/data") != 1 or targets.count("/app/storage") > 1:
        raise DeploymentOrchestrationError(
            "The effective Compose service has an invalid named-volume layout"
        )

    environment = app.get("environment")
    if not isinstance(environment, dict):
        raise DeploymentOrchestrationError("The effective Compose environment is invalid")
    if environment.get("SERVER_PORT") is not None:
        if (
            environment.get("SERVER_HOST") != "0.0.0.0"
            or environment.get("PORT") != environment.get("SERVER_PORT")
        ):
            raise DeploymentOrchestrationError("The effective Rust listener policy is incomplete")
    elif environment.get("HOST") not in {"0.0.0.0", "::"} or environment.get("PORT") is None:
        raise DeploymentOrchestrationError("The effective application listener policy is incomplete")
    if expected_container_port is not None:
        effective_port = environment.get("PORT")
        try:
            if int(str(effective_port)) != expected_container_port:
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise DeploymentOrchestrationError(
                "The effective Compose service listens on an unexpected port"
            ) from exc
        server_port = environment.get("SERVER_PORT")
        if server_port is not None:
            try:
                if int(str(server_port)) != expected_container_port:
                    raise ValueError
            except (TypeError, ValueError) as exc:
                raise DeploymentOrchestrationError(
                    "The effective Compose service listens on an unexpected server port"
                ) from exc
    if expected_environment:
        for key, expected_value in expected_environment.items():
            actual = environment.get(key)
            if actual is None or str(actual) != str(expected_value):
                raise DeploymentOrchestrationError(
                    "The effective Compose environment does not match the approved plan"
                )

    if app.get("pids_limit") is None or app.get("mem_limit") is None or app.get("cpus") is None:
        raise DeploymentOrchestrationError(
            "The effective Compose resource limits are incomplete"
        )

    raw_app_secrets = app.get("secrets") or []
    if not isinstance(raw_app_secrets, list):
        raise DeploymentOrchestrationError("The effective Compose secret list is invalid")
    app_secrets: list[str] = []
    for entry in raw_app_secrets:
        if isinstance(entry, str):
            # Compose accepts the short syntax, where the secret is mounted at
            # ``/run/secrets/<name>``.
            source = entry
            target = entry
            mode: int | None = None
        elif isinstance(entry, dict):
            source = entry.get("source")
            target = entry.get("target")
            if not isinstance(source, str) or not source:
                raise DeploymentOrchestrationError(
                    "The effective Compose service references an invalid secret"
                )
            if target is None or target == "":
                target = source
            if not isinstance(target, str):
                raise DeploymentOrchestrationError(
                    "The effective Compose service references an invalid secret target"
                )
            raw_mode = entry.get("mode")
            if raw_mode is None:
                mode = None
            else:
                try:
                    mode = (
                        int(raw_mode, 8)
                        if isinstance(raw_mode, str)
                        else int(raw_mode)
                    )
                except (TypeError, ValueError) as exc:
                    raise DeploymentOrchestrationError(
                        "The effective Compose service references an invalid secret mode"
                    ) from exc
        else:
            raise DeploymentOrchestrationError(
                "The effective Compose service references an invalid secret"
            )
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", source):
            raise DeploymentOrchestrationError("The effective Compose secret name is invalid")
        mount_path = target if target.startswith("/") else f"/run/secrets/{target}"
        if mount_path != f"/run/secrets/{source}":
            raise DeploymentOrchestrationError(
                "The effective Compose service mounts a secret at an unexpected path"
            )
        if mode is not None and not mode & 0o444:
            raise DeploymentOrchestrationError(
                "The effective Compose service mounts a secret that is not readable"
            )
        app_secrets.append(source)
    if len(set(app_secrets)) != len(app_secrets):
        raise DeploymentOrchestrationError(
            "The effective Compose service references a duplicate secret"
        )
    secret_definitions = document.get("secrets") or {}
    if not isinstance(secret_definitions, dict):
        raise DeploymentOrchestrationError("The effective Compose secret definitions are invalid")
    if expected_secret_names is not None:
        expected = set(expected_secret_names)
        if set(app_secrets) != expected or set(secret_definitions) != expected:
            raise DeploymentOrchestrationError(
                "The effective Compose service contains an unexpected secret set"
            )
    for name in app_secrets:
        definition = secret_definitions.get(name)
        if not isinstance(definition, dict):
            raise DeploymentOrchestrationError(
                "The effective Compose service references an invalid secret"
            )
        file_name = definition.get("file")
        if not isinstance(file_name, str) or not file_name:
            raise DeploymentOrchestrationError(
                "The effective Compose service references a secret without a file"
            )
        if secret_directory is not None:
            expected_path = (secret_directory / name).resolve()
            try:
                actual_path = Path(file_name).resolve()
            except OSError as exc:
                raise DeploymentOrchestrationError(
                    "The effective Compose secret path cannot be resolved"
                ) from exc
            if actual_path != expected_path:
                raise DeploymentOrchestrationError(
                    "The effective Compose service references an unexpected secret path"
                )
            _verify_secret_files_readable(secret_directory, [name])
        elif Path(file_name).name != name or Path(file_name).parent.name != "secrets":
            raise DeploymentOrchestrationError(
                "The effective Compose service references an unexpected secret path"
            )
        if name in environment:
            raise DeploymentOrchestrationError(
                "The effective Compose service exposes a secret through its environment"
            )


_SYSTEM_OWNED_ENVIRONMENT_KEYS = (
    "APP_ENV",
    "APP_DEBUG",
    "APP_URL",
    "PORT",
    "HOST",
    "SERVER_HOST",
    "SERVER_PORT",
    "SERVER_SHUTDOWN_TIMEOUT",
    "LOG_CHANNEL",
    "LOG_LEVEL",
    "LOG_FORMAT",
)


def _system_owned_environment(compose: dict[str, Any]) -> dict[str, str]:
    """Return the system-owned environment values of a Compose document.

    Compose expands ``$$`` into a literal ``$`` when it renders the effective
    model, so the expected values are unescaped before they are compared with
    ``docker compose config`` output.
    """
    services = compose.get("services")
    app = services.get("app") if isinstance(services, dict) else None
    environment = app.get("environment") if isinstance(app, dict) else None
    if not isinstance(environment, dict):
        return {}
    return {
        key: str(environment.get(key, "")).replace("$$", "$")
        for key in _SYSTEM_OWNED_ENVIRONMENT_KEYS
        if key in environment
    }


def _escape_compose_interpolation(value: str) -> str:
    """Escape the interpolation markers of a value in a compose file.

    Docker Compose expands ``$VAR`` and ``${VAR}`` in every value of a
    compose file, not only in the environment of a service.  Escaping each
    dollar as ``$$`` preserves the literal value: Compose resolves the
    doubled dollar sign to a single one.
    """
    return str(value).replace("$", "$$")


def _compose_environment_value(value: str) -> str:
    """Escape Compose interpolation markers in an environment value.

    Docker Compose expands ``$VAR`` and ``${VAR}`` even in mapping values.
    Escaping each dollar as ``$$`` preserves the reviewed literal value and
    prevents a plan value from consulting the worker's environment.
    """
    return _escape_compose_interpolation(value)


def _laravel_deploy_commands(plan: DeploymentPlan) -> list[str]:
    """The deploy commands of the Laravel options.

    The commands are derived from the reviewed Laravel section of the plan,
    so the approval covers them.  They run before the operator's own deploy
    commands, because the framework caches have to be built after the
    migrations of the database.

    The Laravel Rust framework compiles its configuration, its routes and
    its views while it starts, so it has no ``config:cache``,
    ``route:cache`` or ``view:cache`` command and no ``storage:link``
    command either.  The release therefore runs the migrations and clears
    the application cache; the storage link is part of the image.
    """
    commands: list[str] = []
    if plan.runtime == "laravel":
        # The framework of a Laravel application migrates the database of the
        # release before it serves traffic.  The command is part of the
        # reviewed runtime contract, so the approval covers it.
        if plan.database.enabled:
            commands.append("php artisan migrate --force")
        return commands
    if plan.runtime != "laravel-rust":
        return []
    binary = plan.binary_name or "application"
    if plan.laravel.run_migrations and plan.database.enabled:
        commands.append(f"/app/bin/{binary} migrate --force")
    if plan.laravel.optimize and _laravel_cache_can_be_cleared(plan):
        commands.append(f"/app/bin/{binary} cache:clear")
    return commands


def _laravel_cache_can_be_cleared(plan: DeploymentPlan) -> bool:
    """Whether the cache of the release can be cleared safely.

    The in-process stores are cleared without any further infrastructure.
    The database store keeps its entries in the ``cache`` table, which only
    exists after the migrations of the release have run, so the clearing
    command is skipped when they do not run in the same deployment.  A
    Redis cache is shared with other applications and is never flushed by
    a release.
    """
    store = plan.laravel.cache_store
    if store in {"memory", "discard"}:
        return True
    if store in {"database", "failover"}:
        return plan.database.enabled and plan.laravel.run_migrations
    return False


def _compose_document(
    plan: DeploymentPlan,
    *,
    deployment_id: int,
    job_id: int,
    domain: str,
    host_port: int,
    secret_names: list[str],
    environment: dict[str, str] | None = None,
    app_url: str = "",
) -> dict[str, Any]:
    command = _runtime_command(plan)
    image_tag = f"nexopanel/app-{deployment_id}:job-{job_id}"
    # Plain values come from the approved public plan.  System-owned values
    # are applied last so an operator cannot replace the port/listener policy.
    compose_environment: dict[str, str] = {
        str(key): _compose_environment_value(str(value))
        for key, value in (environment or {}).items()
    }
    app_url_scheme = "https" if plan.enable_tls else "http"
    compose_environment.update(
        {
            "APP_ENV": "production",
            "APP_URL": app_url or f"{app_url_scheme}://{domain}",
            "PORT": str(plan.container_port),
        }
    )
    if plan.runtime == "rust":
        # Generic Rust applications follow the Laravel Cloud listener
        # contract: the application owns the bind address and reads PORT.
        # ``::`` accepts both IPv6 and IPv4 traffic on Linux.
        compose_environment["HOST"] = "::"
    elif plan.runtime != "laravel-rust":
        compose_environment["HOST"] = "0.0.0.0"
    if plan.runtime == "laravel":
        # The framework refuses to start without an application key and it
        # writes its diagnostics to the log of the container.  Both values are
        # system owned, so the reviewed plan cannot weaken them.
        compose_environment["APP_DEBUG"] = "false"
    if plan.runtime == "laravel-rust":
        compose_environment.update(
            {
                # Laravel Cloud supplies PORT. The standalone Laravel Rust
                # runtime uses SERVER_PORT, so both are pinned to the reviewed
                # container port to keep the framework and proxy in agreement.
                "PORT": str(plan.container_port),
                "SERVER_HOST": "0.0.0.0",
                "SERVER_PORT": str(plan.container_port),
                "SERVER_SHUTDOWN_TIMEOUT": "15",
                "LOG_CHANNEL": "stderr",
                "LOG_LEVEL": plan.laravel.log_level,
                "LOG_FORMAT": "text",
                # The drivers of the framework are part of the reviewed
                # Laravel options of the plan.
                "CACHE_STORE": plan.laravel.cache_store,
                "SESSION_DRIVER": plan.laravel.session_driver,
                "QUEUE_CONNECTION": plan.laravel.queue_connection,
            }
        )
    if plan.runtime == "laravel-rust":
        compose_environment["APP_DEBUG"] = "false"

    service_volumes = ["app_data:/app/data"]
    volume_definitions: dict[str, dict[str, str]] = {
        "app_data": {"name": f"np_dep_{deployment_id}_data"}
    }
    if plan.runtime in {"laravel", "laravel-rust"}:
        service_volumes.append("app_storage:/app/storage")
        volume_definitions["app_storage"] = {"name": f"np_dep_{deployment_id}_storage"}

    document: dict[str, Any] = {
        "name": f"np_dep_{deployment_id}_job_{job_id}",
        "services": {
            "app": {
                "build": {"context": "./source", "dockerfile": "Dockerfile"},
                "image": image_tag,
                "user": {
                    "nodejs": "node:node",
                    "python": "app:app",
                    "php": "www-data:www-data",
                    "laravel": "www-data:www-data",
                    "rust": "app:app",
                    "laravel-rust": "app:app",
                }[plan.runtime],
                "init": True,
                "restart": "unless-stopped",
                "read_only": True,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "pids_limit": settings.DEPLOYMENT_PIDS_LIMIT,
                "mem_limit": settings.DEPLOYMENT_MEMORY_LIMIT,
                "cpus": float(settings.DEPLOYMENT_CPU_LIMIT),
                "tmpfs": ["/tmp:rw,noexec,nosuid,size=64m"],
                "volumes": service_volumes,
                "ports": [f"127.0.0.1:{host_port}:{plan.container_port}"],
                "environment": compose_environment,
                "command": ["/app/nexopanel-entrypoint.sh", *command],
                "healthcheck": {
                    # The health check of a PHP release is a script with
                    # variables.  Compose would expand the dollar signs of
                    # the script and leave a broken program behind, so they
                    # are escaped the same way as the environment values are.
                    "test": [
                        _escape_compose_interpolation(value)
                        for value in _healthcheck(plan)
                    ],
                    "interval": "15s",
                    "timeout": "5s",
                    "retries": 4,
                    "start_period": "20s",
                },
                "stop_grace_period": "30s"
                if plan.runtime in {"rust", "laravel-rust"}
                else "20s",
                "logging": {
                    "driver": "local",
                    "options": {
                        "max-size": "10m",
                        "max-file": "3",
                        "compress": "true",
                    },
                },
                "secrets": secret_names,
                "networks": ["deployment"],
            }
        },
        "volumes": volume_definitions,
        "networks": {"deployment": {"name": f"np_dep_{deployment_id}_net_{job_id}"}},
    }
    # The administrator-managed database/MTA gateway is reached through the
    # Docker host gateway. This mapping is system-owned and exact; operators
    # cannot inject arbitrary extra host entries through the deployment plan.
    gateway_hosts = {
        settings.DEPLOYMENT_DATABASE_HOST.strip().lower(),
        settings.DEPLOYMENT_MAIL_HOST.strip().lower(),
    }
    if "host.docker.internal" in gateway_hosts:
        document["services"]["app"]["extra_hosts"] = [
            "host.docker.internal:host-gateway"
        ]
    if secret_names:
        document["secrets"] = {
            name: {"file": f"./secrets/{name}"} for name in secret_names
        }
    _validate_compose_policy(document)
    return document


def _dockerignore() -> str:
    # Docker's ignore syntax has no ``+`` prefix; negation uses ``!``. The
    # previous spelling silently failed to exclude .git, target and .cargo
    # from the build context.
    return """# NexoPanel deployment build context exclusions
.git
.gitignore
.env
.env.*
!.env.example
secrets
docker-compose.yml
Dockerfile
.dockerignore
*.log
__pycache__
*.pyc
.pytest_cache
.mypy_cache
node_modules
venv
.venv
target
.cargo
""".strip() + "\n"


def _safe_copy_source(source: Path, destination: Path) -> None:
    """Copy only regular files/directories, never following source links."""
    if not source.is_dir() or source.is_symlink():
        raise DeploymentOrchestrationError("The reviewed source directory is unavailable")

    def copy_entry(src: str, dst: str) -> str:
        source_path = Path(src)
        mode = source_path.lstat().st_mode
        if source_path.is_symlink():
            raise DeploymentOrchestrationError("The source tree contains a symbolic link")
        if not (source_path.is_dir() or source_path.is_file()):
            raise DeploymentOrchestrationError("The source tree contains a special file")
        shutil.copy2(source_path, dst, follow_symlinks=False)
        return dst

    if destination.exists():
        if destination.is_symlink():
            raise DeploymentOrchestrationError("The release destination is a symbolic link")
        shutil.rmtree(destination)
    shutil.copytree(source, destination, symlinks=False, copy_function=copy_entry)
    for path in destination.rglob("*"):
        if path.is_symlink():
            raise DeploymentOrchestrationError("The source tree contains a symbolic link")


def _verify_source_snapshot(source: Path, expected_digest: str) -> None:
    """Ensure the reviewed source tree is the same tree being built."""
    try:
        current_digest = hash_source_tree(source)
    except DeploymentSourceError as exc:
        raise DeploymentOrchestrationError("The reviewed source tree is no longer safe") from exc
    if not expected_digest or current_digest != expected_digest:
        raise DeploymentOrchestrationError(
            "The source tree changed after review; ingest the source again before deploying"
        )


def _validate_rust_plan_against_source(plan: DeploymentPlan, source: Path) -> None:
    """Verify source-derived Rust settings still match the approved plan."""
    if plan.runtime not in {"rust", "laravel-rust"}:
        return
    try:
        manifest = inspect_rust_manifest(source)
    except ValueError as exc:
        raise DeploymentOrchestrationError(str(exc)) from exc
    if not manifest.is_rust:
        raise DeploymentOrchestrationError("The reviewed source is not a Rust application")
    if plan.binary_name != manifest.binary_name:
        raise DeploymentOrchestrationError(
            "The approved Rust binary name does not match the source package"
        )
    if plan.runtime_version != manifest.toolchain_version:
        raise DeploymentOrchestrationError(
            "The approved Rust toolchain does not match rust-toolchain.toml"
        )
    if plan.runtime == "laravel-rust":
        if not manifest.is_laravel_rust:
            raise DeploymentOrchestrationError(
                "The approved plan requires a Laravel Rust dependency at the source root"
            )
        if sorted(plan.cargo_features) != sorted(manifest.cargo_features):
            raise DeploymentOrchestrationError(
                "The approved Cargo features do not match the source manifest"
            )
        if plan.database.enabled:
            feature = (
                "database-mysql"
                if plan.database.engine == "mariadb"
                else "database-postgres"
            )
            if feature not in manifest.cargo_features:
                raise DeploymentOrchestrationError(
                    f"The selected managed database requires the {feature} Cargo feature"
                )


async def _upsert_secret(
    db: AsyncSession,
    deployment_id: int,
    name: str,
    value: str,
) -> None:
    row = (
        await db.execute(
            select(DeploymentSecret).where(
                DeploymentSecret.deployment_id == deployment_id,
                DeploymentSecret.name == name,
            )
        )
    ).scalar_one_or_none()
    encrypted = secret_manager.encrypt(value)
    if row:
        row.encrypted_value = encrypted
    else:
        db.add(
            DeploymentSecret(
                deployment_id=deployment_id,
                name=name,
                encrypted_value=encrypted,
            )
        )
    await db.flush()


async def restore_release_secrets(
    db: AsyncSession,
    deployment: Deployment,
) -> list[str]:
    """Write the secret files of the active release back to the disk.

    Compose mounts the files of a release into the container, so they have to
    exist when the container is started again.  The panel removes the
    plaintext copies after a successful release, therefore the values are
    read back from the encrypted store of the panel and written again.

    Returns the names of the restored secrets.  A release without secrets
    returns an empty list.
    """
    job_id = deployment.active_job_id
    if not job_id:
        return []
    release_dir = (
        Path(settings.DEPLOYMENT_WORKSPACE_DIR)
        / f"deployment-{deployment.id}"
        / f"release-{job_id}"
    )
    compose_file = release_dir / "docker-compose.yml"
    if not compose_file.is_file():
        return []
    try:
        document = yaml.safe_load(compose_file.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return []
    names = sorted(str(name) for name in (document.get("secrets") or {}).keys())
    if not names:
        return []
    values = await _existing_secrets(db, deployment.id)
    missing = [name for name in names if name not in values]
    if missing:
        raise DeploymentOrchestrationError(
            "The secrets of the release are not available: " + ", ".join(missing)
        )
    _write_secret_files(release_dir, names, values)
    return names


async def _existing_secrets(db: AsyncSession, deployment_id: int) -> dict[str, str]:
    rows = (
        await db.execute(
            select(DeploymentSecret).where(DeploymentSecret.deployment_id == deployment_id)
        )
    ).scalars().all()
    result: dict[str, str] = {}
    for row in rows:
        try:
            result[row.name] = secret_manager.decrypt(row.encrypted_value)
        except ValueError as exc:
            raise DeploymentOrchestrationError(
                f"Stored deployment secret {row.name} cannot be decrypted"
            ) from exc
    return result


def _server_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(1.0)
            sock.connect(("1.1.1.1", 80))
            return str(sock.getsockname()[0])
    except OSError:
        return "127.0.0.1"


def _validate_private_gateway_host(host: str, label: str) -> None:
    """Require an administrator-managed, non-public gateway endpoint.

    ``host.docker.internal`` is the supported Docker host-gateway name. Any
    other literal address or hostname must resolve only to private/link-local
    space; a public fallback is rejected before a container is created.
    """
    value = host.strip().lower().rstrip(".")
    if not value:
        raise DeploymentOrchestrationError(
            f"The {label} gateway is not configured; no public-listener fallback is permitted"
        )
    if value == "host.docker.internal":
        return
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        try:
            results = socket.getaddrinfo(value, None, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise DeploymentOrchestrationError(
                f"The {label} gateway could not be resolved"
            ) from exc
        addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
        for result in results:
            try:
                addresses.append(ipaddress.ip_address(result[4][0]))
            except ValueError:
                raise DeploymentOrchestrationError(
                    f"The {label} gateway has an invalid address"
                )
        if not addresses:
            raise DeploymentOrchestrationError(
                f"The {label} gateway could not be resolved"
            )
    else:
        addresses = [address]
    if any(item.is_global for item in addresses):
        raise DeploymentOrchestrationError(
            f"The {label} gateway may not use a public address"
        )
    if any(item.is_unspecified or item.is_multicast or item.is_reserved for item in addresses):
        raise DeploymentOrchestrationError(
            f"The {label} gateway must use a concrete private or link-local address"
        )
    if any(item.is_loopback for item in addresses):
        raise DeploymentOrchestrationError(
            f"The {label} gateway may not use a container-local loopback address; "
            "use host.docker.internal for a service on the Docker host"
        )


def _managed_database_environment(
    *,
    runtime: str,
    engine: str,
    db_host: str,
    db_port: int,
    db_name: str,
    db_user: str,
    db_password: str,
) -> tuple[dict[str, str], str]:
    """Return the database environment and connection URL for the managed server.

    Laravel Rust reads ``DATABASE_URL`` and picks both its SQL driver and its
    dialect from the URL scheme. MySQL and MariaDB share a driver but not
    every statement, so the managed MariaDB server is addressed with the
    ``mariadb://`` scheme; a plain ``mysql://`` URL would make the framework
    emit MySQL-only SQL. Other runtimes keep the conventional ``mysql://``
    scheme, which is what their drivers accept.

    Laravel Rust also reads ``DB_CONNECTION`` as the *name* of the connection
    to use rather than as a driver name. Injecting a driver name there would
    repoint an application-defined connection that happens to use the same
    name at the managed database, so the variable is left to the application
    and ``DATABASE_URL`` selects the driver instead.
    """
    environment = {
        "DB_HOST": db_host,
        "DB_PORT": str(db_port),
        "DB_NAME": db_name,
        "DB_DATABASE": db_name,
        "DB_USER": db_user,
        "DB_USERNAME": db_user,
    }
    if runtime != "laravel-rust":
        # The framework of a Laravel application knows a ``mysql`` connection
        # that speaks the protocol of the managed MariaDB server.  The name of
        # the connection is part of the framework, so the driver name is used.
        environment["DB_CONNECTION"] = "mysql" if runtime == "laravel" else engine
    scheme = (
        "mariadb"
        if engine == "mariadb" and runtime == "laravel-rust"
        else ("mysql" if engine == "mariadb" else "postgresql")
    )
    url = (
        f"{scheme}://{quote(db_user, safe='')}:{quote(db_password, safe='')}"
        f"@{db_host}:{db_port}/{db_name}"
    )
    return environment, url


async def _create_managed_dns_record(
    db: AsyncSession,
    domain: str,
) -> int | None:
    zones = (await db.execute(select(DnsZone))).scalars().all()
    matching = sorted(
        (zone for zone in zones if domain == zone.domain or domain.endswith(f".{zone.domain}")),
        key=lambda zone: len(zone.domain),
        reverse=True,
    )
    if not matching:
        return None
    zone = matching[0]
    record_name = "@" if domain == zone.domain else domain.removesuffix(f".{zone.domain}")
    existing = (
        await db.execute(
            select(DnsRecord).where(
                DnsRecord.zone_id == zone.id,
                DnsRecord.name == record_name,
                DnsRecord.record_type == "A",
            )
        )
    ).scalar_one_or_none()
    if existing:
        return None
    public_ip = (
        await db.execute(select(PanelSetting).where(PanelSetting.key == "dns_public_ip"))
    ).scalar_one_or_none()
    value = public_ip.value if public_ip and public_ip.value else _server_ip()
    record = DnsRecord(
        zone_id=zone.id,
        name=record_name,
        record_type="A",
        value=value,
        ttl=300,
    )
    db.add(record)
    await db.flush()
    return record.id


async def _capture_vhost(
    provider: NginxProvider,
    vhost_key: str,
    *,
    stored_fallback: str = "",
) -> VhostSnapshot:
    """Capture the current route without assuming the worker can read /etc."""
    conf_path = Path(provider.vhost_config_path(vhost_key))
    enabled_path = Path(provider.vhost_enabled_path(vhost_key))
    config: str | None = None
    try:
        if conf_path.is_symlink():
            raise DeploymentOrchestrationError("The existing Nginx vhost must not be a symbolic link")
        if conf_path.exists():
            if not conf_path.is_file():
                raise DeploymentOrchestrationError("The existing Nginx vhost is not a regular file")
            config = conf_path.read_text(encoding="utf-8", errors="strict")
    except PermissionError as exc:
        if stored_fallback:
            config = stored_fallback
        else:
            raise DeploymentOrchestrationError(
                "The existing Nginx vhost cannot be read; deployment was not started"
            ) from exc
    except OSError as exc:
        raise DeploymentOrchestrationError("The existing Nginx vhost cannot be inspected") from exc
    enabled = enabled_path.exists() or enabled_path.is_symlink()
    return VhostSnapshot(config=config, enabled=enabled)


async def _restore_vhost(
    *,
    provider: NginxProvider,
    executor: NodeExecutor,
    vhost_key: str,
    snapshot: VhostSnapshot,
) -> None:
    """Restore and validate the exact previous Nginx route."""
    conf_path = provider.vhost_config_path(vhost_key)
    enabled_path = provider.vhost_enabled_path(vhost_key)
    if snapshot.config is None:
        await executor.remove_file(enabled_path)
        await executor.remove_file(conf_path)
    else:
        await executor.write_privileged_file(conf_path, snapshot.config, mode=0o644)
        if snapshot.enabled:
            await executor.remove_file(enabled_path)
            await executor.create_symlink(conf_path, enabled_path)
        else:
            await executor.remove_file(enabled_path)
    test_result = await executor.run_command(provider.test_config_command())
    if not test_result.ok:
        raise DeploymentOrchestrationError(
            f"Nginx rollback validation failed: {test_result.stderr or test_result.stdout}"
        )
    reload_result = await executor.run_command(provider.reload_command())
    if not reload_result.ok:
        raise DeploymentOrchestrationError(
            f"Nginx rollback reload failed: {reload_result.stderr or reload_result.stdout}"
        )


async def _apply_vhost(
    *,
    provider: NginxProvider,
    executor: NodeExecutor,
    binding: DeploymentBinding,
    host_port: int,
    ssl_enabled: bool,
    force_https: bool,
    previous_snapshot: VhostSnapshot,
) -> None:
    config = VhostConfig(
        domain=binding.host,
        aliases=[],
        document_root="/var/www/acme-challenge",
        runtime_type="proxy",
        proxy_upstream=f"http://127.0.0.1:{host_port}",
        ssl_enabled=ssl_enabled,
        ssl_cert_path=(
            f"/etc/letsencrypt/live/{binding.host}/fullchain.pem" if ssl_enabled else None
        ),
        ssl_key_path=(
            f"/etc/letsencrypt/live/{binding.host}/privkey.pem" if ssl_enabled else None
        ),
        force_https=force_https,
        vhost_name=binding.vhost_key,
        listen_directives=binding.listen_directives,
        ssl_listen_directives=(
            [] if binding.is_ip else ["443 ssl http2", "[::]:443 ssl http2"]
        ),
        # The application builds its links from the host it was called with.
        # A route on a port of its own has to carry the port, otherwise the
        # links of the application point at the standard web port of the
        # node.  A route on the standard web ports forwards the host of the
        # request, as before.
        proxy_host_header=(
            binding.host_header if binding.has_dedicated_port else "$host"
        ),
    )
    conf_path = provider.vhost_config_path(binding.vhost_key)
    enabled_path = provider.vhost_enabled_path(binding.vhost_key)
    rendered = provider.render_vhost(config)
    await executor.write_privileged_file(conf_path, rendered, mode=0o644)
    await executor.remove_file(enabled_path)
    await executor.create_symlink(conf_path, enabled_path)
    test_result = await executor.run_command(provider.test_config_command())
    if not test_result.ok:
        try:
            await _restore_vhost(
                provider=provider,
                executor=executor,
                vhost_key=binding.vhost_key,
                snapshot=previous_snapshot,
            )
        except Exception as rollback_exc:
            raise DeploymentOrchestrationError(
                "Nginx configuration validation failed and the previous route could not be restored"
            ) from rollback_exc
        raise DeploymentOrchestrationError(
            f"Nginx configuration validation failed: {test_result.stderr or test_result.stdout}"
        )
    reload_result = await executor.run_command(provider.reload_command())
    if not reload_result.ok:
        try:
            await _restore_vhost(
                provider=provider,
                executor=executor,
                vhost_key=binding.vhost_key,
                snapshot=previous_snapshot,
            )
        except Exception as rollback_exc:
            raise DeploymentOrchestrationError(
                "Nginx reload failed and the previous route could not be restored"
            ) from rollback_exc
        raise DeploymentOrchestrationError(
            f"Nginx reload failed: {reload_result.stderr or reload_result.stdout}"
        )


async def _wait_for_health(host_port: int, path: str) -> None:
    last_error = "no response"
    timeout = max(1, int(settings.DEPLOYMENT_HEALTH_TIMEOUT_SECONDS))
    deadline = asyncio.get_running_loop().time() + timeout
    async with httpx.AsyncClient(timeout=4.0, follow_redirects=False, trust_env=False) as client:
        while True:
            try:
                response = await client.get(f"http://127.0.0.1:{host_port}{path}")
                if 200 <= response.status_code < 400:
                    return
                last_error = f"HTTP {response.status_code}"
            except httpx.HTTPError as exc:
                last_error = str(exc)
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(2.0, remaining))
    raise DeploymentOrchestrationError(f"Application health check failed: {last_error}")


async def teardown_superseded_release(
    *,
    runtime: DeploymentRuntime,
    deployment_id: int,
    previous_job_id: int,
    secret_values: dict[str, str],
    emit_log: Emit,
) -> None:
    """Stop a superseded release after the new release is healthy and committed.

    The teardown runs *after* the deployment metadata has been committed, so a
    crash between the switch-over and the commit never leaves the domain
    pointing at a release that has already been removed.
    """
    release_dir = (
        settings.DEPLOYMENT_WORKSPACE_DIR
        / f"deployment-{deployment_id}"
        / f"release-{previous_job_id}"
    )
    compose_file = release_dir / "docker-compose.yml"
    if not compose_file.is_file():
        return
    project_name = f"np_dep_{deployment_id}_job_{previous_job_id}"
    try:
        document = yaml.safe_load(compose_file.read_text(encoding="utf-8")) or {}
        secret_names = sorted((document.get("secrets") or {}).keys())
        if secret_names:
            # ``compose down`` only needs the referenced files to exist; it
            # does not start the old application. An empty placeholder avoids
            # stranding a superseded release when an old secret name was
            # removed from the new approved plan.
            _write_secret_files(
                release_dir,
                secret_names,
                {name: secret_values.get(name, "") for name in secret_names},
            )
        result = await runtime.compose(
            str(compose_file),
            ["down", "--remove-orphans"],
            project_name=project_name,
            cwd=str(release_dir),
            timeout=180,
            on_output=emit_log,
        )
        if not result.ok:
            await emit_log(
                "stderr",
                f"! The previous release could not be stopped cleanly: {result.stderr or result.stdout}",
            )
    finally:
        shutil.rmtree(release_dir / "secrets", ignore_errors=True)


@dataclass(frozen=True, slots=True)
class DeploymentRunResult:
    """Information the API layer needs after a successful deployment."""

    superseded_job_id: int | None = None


async def run_deployment(
    *,
    db: AsyncSession,
    deployment: Deployment,
    job: DeploymentJob,
    plan: DeploymentPlan,
    emit_log: Emit,
    runtime: DeploymentRuntime | None = None,
    executor: NodeExecutor | None = None,
) -> DeploymentRunResult:
    """Execute one approved deployment.

    The function raises on failure after compensating cleanup.  The API layer
    owns the final job/deployment status transition and audit event.
    """
    runtime = runtime or get_deployment_runtime()
    executor = executor or get_node_executor(deployment.node_id)
    distro = get_distro_driver()
    provider = NginxProvider(distro)

    source = Path(deployment.source_path)
    try:
        resolved_source = source.resolve(strict=True)
        # The source of a deployment is published below the web root, so that
        # the file manager shows the files of the application.  The release is
        # built from a copy of that tree, and the copy is verified against
        # the digest of the reviewed source, so a change between the review
        # and the build is refused.
        permitted_roots = (
            settings.DEPLOYMENT_WORKSPACE_DIR.resolve(strict=True),
            Path(settings.WEB_ROOT_BASE).resolve(strict=True),
        )
        if not any(
            resolved_source == root or resolved_source.is_relative_to(root)
            for root in permitted_roots
        ):
            raise ValueError("the source tree is outside of the permitted roots")
    except (OSError, ValueError) as exc:
        raise DeploymentOrchestrationError("The reviewed source directory is unavailable") from exc
    release_dir = (
        settings.DEPLOYMENT_WORKSPACE_DIR
        / f"deployment-{deployment.id}"
        / f"release-{job.id}"
    )
    compose_file = release_dir / "docker-compose.yml"
    project_name = f"np_dep_{deployment.id}_job_{job.id}"
    container_name = f"np-dep-{deployment.id}-job-{job.id}"
    host_port = _allocate_loopback_port(settings.DEPLOYMENT_PORT_MIN, settings.DEPLOYMENT_PORT_MAX)
    previous_job_id = deployment.active_job_id

    # The route of the deployment: a domain name on the standard web ports
    # or a server address with its own port.
    binding = binding_of(deployment)

    previous_snapshot = await _capture_vhost(
        provider,
        binding.vhost_key,
        stored_fallback=deployment.previous_vhost,
    )

    database_provisioned = False
    db_engine: str | None = None
    db_name: str | None = None
    db_user: str | None = None
    vhost_applied = False
    up_attempted = False
    compose_run_attempted = False
    redaction_values: set[str] = set()

    async def safe_emit(stream: str, message: str) -> None:
        await emit_log(stream, redact_deployment_text(message, redaction_values))

    async def compensating_cleanup() -> None:
        """Undo host-facing mutations without destroying retained data."""
        if up_attempted or compose_run_attempted:
            try:
                cleanup_result = await runtime.compose(
                    str(compose_file),
                    ["down", "--remove-orphans"],
                    project_name=project_name,
                    cwd=str(release_dir),
                    timeout=180,
                    on_output=safe_emit,
                )
                if not cleanup_result.ok:
                    await safe_emit(
                        "stderr",
                        "! Compose cleanup warning: "
                        + (cleanup_result.stderr or cleanup_result.stdout or "compose down failed"),
                    )
            except Exception as cleanup_exc:
                await safe_emit("stderr", f"! Compose cleanup warning: {cleanup_exc}")
        if vhost_applied:
            try:
                await _restore_vhost(
                    provider=provider,
                    executor=executor,
                    vhost_key=binding.vhost_key,
                    snapshot=previous_snapshot,
                )
            except Exception as cleanup_exc:
                await safe_emit("stderr", f"! Nginx rollback warning: {cleanup_exc}")
                # The route still points at this deployment. The flag keeps
                # the deletion path aware of it so the operator can restore
                # the original route explicitly.
                deployment.vhost_managed = True
        if database_provisioned:
            await safe_emit(
                "stderr",
                "! The managed database was retained because automatic rollback never drops application data.",
            )
        shutil.rmtree(release_dir / "secrets", ignore_errors=True)

    async def run_cleanup_safely() -> None:
        cleanup_task = asyncio.create_task(compensating_cleanup())
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            # The cleanup task is deliberately independent of the cancelled
            # request so a disconnected browser cannot strand host changes.
            try:
                await cleanup_task
            except Exception:
                pass
            raise

    try:
        # Resolve all operator secrets before any build or host mutation. A
        # decryption failure is fatal and the values are registered with the
        # redactor before Docker can print them.
        secrets = await _existing_secrets(db, deployment.id)
        redaction_values.update(value for value in secrets.values() if value)

        await safe_emit("stdout", "=== NexoPanel automated deployment ===")
        await safe_emit("stdout", f"Deployment: {deployment.name} ({binding.route})")
        await safe_emit("stdout", f"Runtime: {plan.runtime} {plan.runtime_version}")

        await safe_emit("stdout", "[1/9] Running rootless Docker preflight...")
        security_options = await runtime.preflight()
        await safe_emit("stdout", f"Runtime security options: {', '.join(security_options) or 'reported by engine'}")

        await safe_emit("stdout", "[2/9] Preparing the immutable release context...")
        _verify_source_snapshot(resolved_source, deployment.source_digest)
        _validate_rust_plan_against_source(plan, resolved_source)
        release_dir.mkdir(parents=True, exist_ok=True)
        release_dir.chmod(0o700)
        _safe_copy_source(resolved_source, release_dir / "source")
        build_dir = release_dir / "source"
        # Verify the copied tree as well, closing a copy-time mutation race.
        _verify_source_snapshot(build_dir, deployment.source_digest)

        non_secret_env = dict(plan.environment)
        secret_values: dict[str, str] = {}

        # Provisioning values are generated before the image is built, but the
        # complete secret set is assembled before Compose is rendered.
        if plan.database.enabled:
            db_engine = plan.database.engine
            prefix = _safe_identifier(_slug(binding.vhost_key, 28), 28)
            db_name = f"np_{prefix}_{deployment.id}"[:63]
            db_user = f"u_{prefix}_{deployment.id}"[:63]
            db_host = settings.DEPLOYMENT_DATABASE_HOST.strip()
            _validate_private_gateway_host(db_host, "managed database")
            # Reuse a previously generated password so a retained database is
            # still reachable after a failed deployment or a later redeploy.
            generated_password = secrets.get("DB_PASSWORD") or secrets_module_token(24)
            secret_values["DB_PASSWORD"] = generated_password
            redaction_values.add(generated_password)
            db_port = (
                settings.DEPLOYMENT_MARIADB_PORT
                if db_engine == "mariadb"
                else settings.DEPLOYMENT_POSTGRESQL_PORT
            )
            db_environment, database_url = _managed_database_environment(
                runtime=plan.runtime,
                engine=db_engine,
                db_host=db_host,
                db_port=db_port,
                db_name=db_name,
                db_user=db_user,
                db_password=generated_password,
            )
            non_secret_env.update(db_environment)
            secret_values["DATABASE_URL"] = database_url
            redaction_values.add(secret_values["DATABASE_URL"])
            redaction_values.add(quote(generated_password, safe=""))

        if plan.mail.enabled:
            if plan.mail.mode == "local":
                mail_host = settings.DEPLOYMENT_MAIL_HOST
                _validate_private_gateway_host(mail_host, "local mail")
                mail_port = settings.DEPLOYMENT_LOCAL_MAIL_PORT
            else:
                mail_host = plan.mail.host
                mail_port = plan.mail.port
            non_secret_env.update(
                {
                    "MAIL_HOST": mail_host,
                    "MAIL_PORT": str(mail_port),
                    "MAIL_TRANSPORT": "smtp",
                    "SMTP_HOST": mail_host,
                    "SMTP_PORT": str(mail_port),
                    "SMTP_USERNAME": plan.mail.username,
                    "MAIL_USERNAME": plan.mail.username,
                }
            )

        if plan.runtime in {"laravel", "laravel-rust"}:
            app_key = secrets.get("APP_KEY") or ""
            if not app_key:
                # Laravel application keys use a base64-encoded 32-byte key.
                # The value is generated once and reused on later releases.
                app_key = "base64:" + base64.b64encode(
                    secrets_module.token_bytes(32)
                ).decode("ascii")
            secret_values["APP_KEY"] = app_key
            redaction_values.add(app_key)

        # Only the secret names in the approved plan may be materialized. A
        # missing operator-provided value is fatal before any build or host
        # mutation; generated managed values above are deterministic names and
        # remain reusable across retries.
        planned_secret_names = {
            str(name) for name in plan.secret_names if str(name)
        }
        managed_secret_names = (
            {"DB_PASSWORD", "DATABASE_URL"} if plan.database.enabled else set()
        )
        for name, value in secrets.items():
            if name not in planned_secret_names or name in managed_secret_names:
                continue
            secret_values[name] = value
        missing_secret_names = sorted(
            planned_secret_names.difference(secret_values)
        )
        if missing_secret_names:
            raise DeploymentOrchestrationError(
                "Required deployment secrets are unavailable: "
                + ", ".join(missing_secret_names)
            )
        secret_names = sorted(
            planned_secret_names.union(
                name for name in secret_values if name in managed_secret_names
            ).union({"APP_KEY"} if plan.runtime in {"laravel", "laravel-rust"} else set())
        )
        secret_dir = _write_secret_files(release_dir, secret_names, secret_values)
        if plan.runtime in {"laravel", "laravel-rust"}:
            await _upsert_secret(db, deployment.id, "APP_KEY", secret_values["APP_KEY"])
            secrets["APP_KEY"] = secret_values["APP_KEY"]

        (build_dir / "Dockerfile").write_text(_dockerfile(plan), encoding="utf-8")
        (build_dir / "Dockerfile").chmod(0o644)
        (build_dir / "nexopanel-entrypoint.sh").write_text(
            _entrypoint(secret_names, plan.runtime), encoding="utf-8"
        )
        (build_dir / "nexopanel-entrypoint.sh").chmod(0o755)
        if plan.runtime == "laravel":
            # The front controller router is part of the panel, so it is
            # written into the release instead of the reviewed source.
            (build_dir / "nexopanel-router.php").write_text(
                _laravel_router(), encoding="utf-8"
            )
            (build_dir / "nexopanel-router.php").chmod(0o644)
        (build_dir / ".dockerignore").write_text(_dockerignore(), encoding="utf-8")

        compose_path = release_dir / "docker-compose.yml"

        async def write_compose_document() -> dict[str, Any]:
            document = _compose_document(
                plan,
                deployment_id=deployment.id,
                job_id=job.id,
                domain=binding.host,
                host_port=host_port,
                secret_names=secret_names,
                environment=non_secret_env,
                app_url=binding.url,
            )
            compose_path.write_text(
                yaml.safe_dump(document, sort_keys=False, default_flow_style=False),
                encoding="utf-8",
            )
            compose_path.chmod(0o600)
            return document

        async def validate_effective_compose() -> None:
            config_result = await runtime.compose(
                str(compose_path),
                ["config", "--format", "json"],
                project_name=project_name,
                cwd=str(release_dir),
                timeout=60,
                on_output=safe_emit,
            )
            if not config_result.ok:
                raise DeploymentOrchestrationError(
                    config_result.stderr or "Generated Docker Compose configuration is invalid"
                )
            if isinstance(runtime, MockDeploymentRuntime):
                return
            try:
                effective_compose = json.loads(config_result.stdout or "{}")
            except json.JSONDecodeError as exc:
                raise DeploymentOrchestrationError(
                    "Docker Compose did not return a valid effective configuration"
                ) from exc
            _validate_effective_compose_policy(
                effective_compose,
                expected_secret_names=secret_names,
                expected_container_port=plan.container_port,
                expected_environment=_system_owned_environment(
                    yaml.safe_load(compose_path.read_text(encoding="utf-8")) or {}
                ),
                secret_directory=release_dir / "secrets",
            )

        await write_compose_document()

        await safe_emit("stdout", "[3/9] Validating the generated Compose policy...")
        await validate_effective_compose()

        await safe_emit("stdout", "[4/9] Building the application image (untrusted code stays in the container)...")
        build_result = await runtime.compose(
            str(compose_path),
            ["build", "--pull"],
            project_name=project_name,
            cwd=str(release_dir),
            timeout=settings.DEPLOYMENT_COMPOSE_TIMEOUT_SECONDS,
            on_output=safe_emit,
        )
        if not build_result.ok:
            raise DeploymentOrchestrationError(
                build_result.stderr or build_result.stdout or "Application image build failed"
            )

        if plan.database.enabled:
            assert db_engine and db_name and db_user
            await safe_emit("stdout", "[5/9] Provisioning the managed application database...")
            provision = await provision_database(
                executor,
                engine=db_engine,
                db_name=db_name,
                db_user=db_user,
                db_password=secret_values["DB_PASSWORD"],
                db_host=settings.DEPLOYMENT_DATABASE_ACCOUNT_HOST,
            )
            if not provision.ok:
                raise DeploymentOrchestrationError(
                    f"Managed database provisioning failed: {provision.stderr or provision.stdout}"
                )
            database_provisioned = True
            managed_database = (
                await db.execute(
                    select(ManagedDatabase).where(
                        ManagedDatabase.engine == db_engine,
                        ManagedDatabase.db_name == db_name,
                    )
                )
            ).scalar_one_or_none()
            if managed_database is None:
                db.add(
                    ManagedDatabase(
                        node_id=deployment.node_id,
                        engine=db_engine,
                        db_name=db_name,
                        db_user=db_user,
                        db_host=settings.DEPLOYMENT_DATABASE_ACCOUNT_HOST,
                    )
                )
            else:
                managed_database.db_user = db_user
                managed_database.db_host = settings.DEPLOYMENT_DATABASE_ACCOUNT_HOST
            await record_database_password(
                db,
                engine=db_engine,
                db_name=db_name,
                password=secret_values["DB_PASSWORD"],
                note=f"Automated deployment {deployment.id}: {binding.route}",
            )
            await _upsert_secret(db, deployment.id, "DB_PASSWORD", secret_values["DB_PASSWORD"])
            await _upsert_secret(db, deployment.id, "DATABASE_URL", secret_values["DATABASE_URL"])
            secrets["DB_PASSWORD"] = secret_values["DB_PASSWORD"]
            secrets["DATABASE_URL"] = secret_values["DATABASE_URL"]
        else:
            await safe_emit("stdout", "[5/9] No managed database requested; skipping database provisioning.")

        deploy_commands = _laravel_deploy_commands(plan)
        for command in plan.deploy_commands:
            if command not in deploy_commands:
                deploy_commands.append(command)
        if deploy_commands:
            await safe_emit("stdout", "[6/9] Running reviewed deploy commands in the application container...")
            for deploy_command in deploy_commands:
                deploy_argv = shlex.split(deploy_command)
                if not deploy_argv or deploy_argv[0].startswith("-"):
                    raise DeploymentOrchestrationError("The approved deploy command is invalid")
                # ``compose run`` creates a container that may outlive a
                # timeout or cancellation. Track the attempt so compensating
                # cleanup always tears the project down.
                compose_run_attempted = True
                deploy_result = await runtime.compose(
                    str(compose_path),
                    [
                        "run",
                        "--rm",
                        "--no-deps",
                        "app",
                        "/app/nexopanel-entrypoint.sh",
                        *deploy_argv,
                    ],
                    project_name=project_name,
                    cwd=str(release_dir),
                    timeout=settings.DEPLOYMENT_COMPOSE_TIMEOUT_SECONDS,
                    on_output=safe_emit,
                )
                if not deploy_result.ok:
                    raise DeploymentOrchestrationError(
                        deploy_result.stderr
                        or deploy_result.stdout
                        or "An approved deploy command failed"
                    )
        else:
            await safe_emit("stdout", "[6/9] No deploy commands were approved.")

        # A Laravel application that is installed for the first time needs the
        # accounts of its seeders: without them the login of the application
        # has nothing to check against.  The seeders run only while the
        # deployment has never completed, so the data of a running
        # application is never touched again.
        if previous_job_id is None and plan.runtime == "laravel" and plan.database.enabled:
            await safe_emit(
                "stdout",
                "Seeding the fresh database of the application...",
            )
            compose_run_attempted = True
            seed_result = await runtime.compose(
                str(compose_path),
                [
                    "run",
                    "--rm",
                    "--no-deps",
                    "app",
                    "/app/nexopanel-entrypoint.sh",
                    "php",
                    "artisan",
                    "db:seed",
                    "--force",
                ],
                project_name=project_name,
                cwd=str(release_dir),
                timeout=settings.DEPLOYMENT_COMPOSE_TIMEOUT_SECONDS,
                on_output=safe_emit,
            )
            if seed_result.ok:
                await safe_emit("stdout", "✓ The seeders of the application have run.")
            else:
                # An application without seeders is not an error: the panel
                # reports it and starts the release.
                await safe_emit(
                    "stdout",
                    "! The seeders of the application did not run: "
                    + (seed_result.stderr or seed_result.stdout or "unknown error"),
                )

        await safe_emit("stdout", "[7/9] Starting the application container...")
        # The loopback port was reserved before the build, which can take
        # minutes. Re-check it immediately before the container starts and
        # move to a different free port when another process claimed it in
        # the meantime.
        refreshed_port = _allocate_loopback_port(
            settings.DEPLOYMENT_PORT_MIN, settings.DEPLOYMENT_PORT_MAX
        )
        if refreshed_port != host_port:
            await safe_emit(
                "stdout",
                f"The reserved loopback port {host_port} was claimed by another process; "
                f"switching to {refreshed_port}.",
            )
            host_port = refreshed_port
            await write_compose_document()
            await validate_effective_compose()
        up_attempted = True
        up_result = await runtime.compose(
            str(compose_path),
            ["up", "-d", "--no-build"],
            project_name=project_name,
            cwd=str(release_dir),
            timeout=settings.DEPLOYMENT_COMPOSE_TIMEOUT_SECONDS,
            on_output=safe_emit,
        )
        if not up_result.ok:
            raise DeploymentOrchestrationError(
                up_result.stderr or up_result.stdout or "Application container failed to start"
            )

        await safe_emit("stdout", "[8/9] Verifying the application health endpoint...")
        if not isinstance(runtime, MockDeploymentRuntime):
            await _wait_for_health(host_port, plan.health_check_path)
        else:
            await safe_emit("stdout", "Mock runtime: skipping the live HTTP health probe.")

        await safe_emit("stdout", "[9/9] Applying Nginx routing and TLS policy...")
        if binding.has_dedicated_port:
            # A route on a port of its own is only reachable when the
            # firewall of the host allows that port.  The rule is opened
            # before the route is published, so the release never answers
            # on a port that the host drops.
            await safe_emit(
                "stdout", f"Opening port {binding.port} in the firewall of the host..."
            )
            allowed = await firewall.ensure_route_port_allowed(
                executor,
                port=binding.port,
                comment=firewall.route_rule_comment(deployment.id),
            )
            if not allowed:
                raise DeploymentOrchestrationError(
                    f"The firewall of the host could not be opened for port {binding.port}; "
                    "the route would not be reachable"
                )
        if plan.create_dns_record and binding.supports_tls:
            dns_record_id = await _create_managed_dns_record(db, binding.host)
            if dns_record_id is None:
                await safe_emit(
                    "stdout",
                    "! No new managed DNS A record was created. Ensure the public A/AAAA record points to this host before ACME validation.",
                )
            else:
                await safe_emit("stdout", "Managed DNS A record created for the application domain.")
        elif plan.create_dns_record:
            await safe_emit(
                "stdout",
                "! The route is published under a server address, so no DNS record was created.",
            )

        # Mark the route as mutatable before the first write. If Nginx
        # validation or reload fails after changing the files, compensating
        # cleanup must still retry restoration of the exact previous vhost.
        vhost_applied = True
        await _apply_vhost(
            provider=provider,
            executor=executor,
            binding=binding,
            host_port=host_port,
            ssl_enabled=False,
            force_https=False,
            previous_snapshot=previous_snapshot,
        )

        if plan.enable_tls and binding.supports_tls:
            acme_setting = (
                await db.execute(select(PanelSetting).where(PanelSetting.key == "acme_email"))
            ).scalar_one_or_none()
            email = acme_setting.value if acme_setting and acme_setting.value else "admin@localhost.localdomain"
            await safe_emit("stdout", "Requesting a Let's Encrypt certificate with HTTP-01...")
            cert_result = await executor.run_command(
                [
                    "/usr/bin/certbot",
                    "certonly",
                    "--non-interactive",
                    "--agree-tos",
                    "-m",
                    email,
                    "--webroot",
                    "-w",
                    "/var/www/acme-challenge",
                    "-d",
                    binding.host,
                ],
                timeout=300,
            )
            if not cert_result.ok:
                raise DeploymentOrchestrationError(
                    f"ACME HTTP-01 issuance failed: {cert_result.stderr or cert_result.stdout}"
                )
            await _apply_vhost(
                provider=provider,
                executor=executor,
                binding=binding,
                host_port=host_port,
                ssl_enabled=True,
                force_https=plan.force_https,
                previous_snapshot=previous_snapshot,
            )
            certificate = (
                await db.execute(
                    select(SslCertificate).where(SslCertificate.domain == binding.host)
                )
            ).scalar_one_or_none()
            if certificate is None:
                db.add(
                    SslCertificate(
                        node_id=deployment.node_id,
                        domain=binding.host,
                        san_domains=[],
                        challenge_type="http-01",
                        cert_path=f"/etc/letsencrypt/live/{binding.host}/fullchain.pem",
                        key_path=f"/etc/letsencrypt/live/{binding.host}/privkey.pem",
                        status="active",
                        expires_at=datetime.now(timezone.utc) + timedelta(days=90),
                    )
                )
            else:
                certificate.status = "active"
                certificate.challenge_type = "http-01"
                certificate.expires_at = datetime.now(timezone.utc) + timedelta(days=90)
        elif plan.enable_tls:
            await safe_emit(
                "stdout",
                "! The route is published under a server address, so no certificate was requested.",
            )
        else:
            await safe_emit("stdout", "TLS issuance was disabled in the approved plan.")

        if binding.supports_tls:
            existing_site = (
                await db.execute(select(Website).where(Website.domain == binding.host))
            ).scalar_one_or_none()
            if existing_site is None:
                db.add(
                    Website(
                        node_id=deployment.node_id,
                        domain=binding.host,
                        aliases=[],
                        document_root="/var/www/acme-challenge",
                        runtime_type="proxy",
                        proxy_upstream=f"http://127.0.0.1:{host_port}",
                        ssl_enabled=plan.enable_tls,
                        force_https=plan.force_https,
                        app_type=f"deployment-{deployment.id}",
                    )
                )
            else:
                existing_site.runtime_type = "proxy"
                existing_site.proxy_upstream = f"http://127.0.0.1:{host_port}"
                existing_site.ssl_enabled = plan.enable_tls
                existing_site.force_https = plan.force_https
                existing_site.app_type = f"deployment-{deployment.id}"
        else:
            # An address based route is not a website: it carries no name and
            # no certificate.  Only the installed application tracks it.
            await safe_emit(
                "stdout",
                f"The application is published at {binding.url}.",
            )
        installed = (
            await db.execute(
                select(InstalledApp).where(InstalledApp.domain == binding.route)
            )
        ).scalar_one_or_none()
        if installed is None:
            db.add(
                InstalledApp(
                    node_id=deployment.node_id,
                    app_slug=plan.runtime,
                    domain=binding.route,
                    install_path=str(build_dir),
                    db_name=db_name,
                    status="running",
                    metadata_json={
                        "deployment_id": deployment.id,
                        "job_id": job.id,
                        "runtime": plan.runtime,
                        "runtime_version": plan.runtime_version,
                        "proxy_upstream": f"http://127.0.0.1:{host_port}",
                        "container_name": container_name,
                        "binding_type": binding.kind,
                        "bind_port": binding.port,
                    },
                )
            )
        else:
            installed.status = "running"
            installed.install_path = str(build_dir)
            installed.db_name = db_name
            installed.metadata_json = {
                "deployment_id": deployment.id,
                "job_id": job.id,
                "runtime": plan.runtime,
                "runtime_version": plan.runtime_version,
                "proxy_upstream": f"http://127.0.0.1:{host_port}",
                "container_name": container_name,
                "binding_type": binding.kind,
                "bind_port": binding.port,
            }

        if not deployment.vhost_managed:
            # First successful takeover of this domain: remember the route
            # that existed before the deployment so a later deletion can
            # restore it exactly, even after several redeploys.
            deployment.original_vhost = previous_snapshot.config or ""
            deployment.original_vhost_enabled = previous_snapshot.enabled
        deployment.vhost_managed = True

        deployment.install_path = str(build_dir)
        deployment.previous_vhost = previous_snapshot.config or ""
        deployment.active_job_id = job.id
        deployment.container_name = container_name
        deployment.host_port = host_port
        deployment.database_engine = db_engine
        deployment.database_name = db_name
        deployment.error = None
        await db.flush()
        # Docker has consumed the secret files into the container's secret
        # mounts. Remove the plaintext release copies after a successful start.
        shutil.rmtree(secret_dir, ignore_errors=True)
        await safe_emit("stdout", "✓ Deployment completed successfully.")
        # The superseded release is stopped by the API layer *after* the new
        # deployment has been committed, so the previous stack keeps serving
        # traffic until the switch-over is durable.
        return DeploymentRunResult(
            superseded_job_id=(
                previous_job_id
                if previous_job_id is not None and previous_job_id != job.id
                else None
            )
        )
    except asyncio.CancelledError:
        await safe_emit("stderr", "! Deployment cancelled; compensating cleanup is running.")
        await run_cleanup_safely()
        raise
    except Exception as exc:
        safe_error = redact_deployment_text(str(exc), redaction_values)
        await safe_emit("stderr", f"! Deployment failed: {safe_error}")
        # Best-effort compensating cleanup. The original failure remains the
        # deployment error returned to the operator. Managed databases and DNS
        # records are intentionally retained because rollback must not destroy
        # application data or undo an already-published DNS change.
        await run_cleanup_safely()
        if isinstance(exc, DeploymentOrchestrationError):
            raise DeploymentOrchestrationError(safe_error) from exc
        raise DeploymentOrchestrationError(safe_error) from exc


def secrets_module_token(length: int) -> str:
    """Return a URL-safe generated secret without exposing it in argv."""
    return secrets_module.token_urlsafe(length)

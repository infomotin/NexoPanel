"""Application configuration using Pydantic Settings."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="NEXOPANEL_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_NAME: str = "NexoPanel"
    APP_VERSION: str = "1.0.0"
    ENVIRONMENT: Literal["production", "development", "testing"] = "production"
    DEBUG: bool = False

    # Bind & Network
    HOST: str = "0.0.0.0"
    PORT: int = 8443
    ALLOWED_ORIGINS: list[str] = Field(default_factory=lambda: ["http://localhost:3000", "https://localhost:8443"])

    @field_validator("ALLOWED_ORIGINS")
    @classmethod
    def check_allowed_origins(cls, v: list[str]) -> list[str]:
        # The API allows credentialed requests, so a reflected/wildcard origin
        # would let any website make authenticated cross-origin calls.
        cleaned = [origin.strip().rstrip("/") for origin in v if origin and origin.strip()]
        for origin in cleaned:
            if origin in {"*", "null"} or "*" in origin:
                raise ValueError(
                    "ALLOWED_ORIGINS must list explicit origins when credentials are allowed"
                )
        return cleaned

    # Database (Bundled SQLite 3 WAL)
    DATABASE_PATH: Path = Path("/var/lib/nexopanel/panel.db")
    DATABASE_URL: str | None = None

    # Secrets & Security
    MASTER_KEY_PATH: Path = Path("/etc/nexopanel/master.key")
    JWT_SECRET_KEY: str | None = None
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 30  # 30-day administrative session continuity
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30
    CSRF_COOKIE_NAME: str = "nexopanel_csrf"
    CSRF_HEADER_NAME: str = "X-CSRF-Token"

    # Rate Limiting & Lockout
    AUTH_RATE_LIMIT_WINDOW_SECONDS: int = 300
    AUTH_RATE_LIMIT_MAX_ATTEMPTS: int = 10
    AUTH_LOCKOUT_SECONDS: int = 900

    # Privilege-separated Root Daemon
    DAEMON_SOCKET_PATH: Path = Path("/run/nexopanel/daemon.sock")

    # Private staging directory shared with the privileged daemon: content that
    # the unprivileged worker prepares here (archives, extracted trees) may be
    # installed into the panel-owned roots.
    DAEMON_TEMP_DIR: Path = Path("/run/nexopanel/tmp")
    DAEMON_USE_MOCK_EXECUTOR: bool = False

    # Node Context (Single-Node default, Multi-Node ready)
    LOCAL_NODE_ID: str = "local-node-01"

    # OS Gate
    SKIP_OS_CHECK: bool = False

    # Paths
    LOG_DIR: Path = Path("/var/log/nexopanel")
    BACKUP_DIR: Path = Path("/var/backups/nexopanel")
    WEB_ROOT_BASE: Path = Path("/var/www")
    MAIL_DIR_BASE: Path = Path("/var/mail/vhosts")
    ALLOWED_FILE_ROOTS: list[str] = Field(default_factory=lambda: ["/var/www", "/var/backups/nexopanel", "/etc/nginx/sites-available"])

    # Terminal
    TERMINAL_IDLE_TIMEOUT_SECONDS: int = 900

    # DNS diagnostics (live resolution checks may be disabled on offline hosts)
    DNS_LIVE_CHECK_ENABLED: bool = True
    DNS_CHECK_TIMEOUT_SECONDS: float = 3.0

    # Update checks against the upstream Git repository
    UPDATE_CHECK_ENABLED: bool = True
    UPDATE_CHECK_TTL_SECONDS: int = 120
    GITHUB_REPO: str = "infomotin/NexoPanel"
    GITHUB_TOKEN: str | None = None

    # The built-in local llama.cpp inference engine. It is used as the
    # default AI engine whenever it is installed on the host.
    LOCAL_ENGINE_ENABLED: bool = True

    # The OpenCode CLI agent runs on demand: the service is stopped while
    # nothing needs it, a request that needs the agent starts it and it is
    # stopped again after the idle timeout.
    AI_AGENT_AUTOSTART: bool = True
    AI_AGENT_IDLE_STOP_SECONDS: int = 900
    AI_AGENT_START_TIMEOUT: int = 60

    # The OpenCode CLI agent (full agentic mode). It is used whenever it is
    # installed on the host and the operator enabled agentic mode.
    AGENT_ENGINE_ENABLED: bool = True

    # Scheduled task scripts. The panel writes them here as the unprivileged
    # `nexopanel` user; the privileged daemon executes them under the
    # operator-selected account (root / www-data / nexopanel).
    CRON_SCRIPT_DIR: Path = Path("/var/lib/nexopanel/cron/scripts")

    # Material the operator attaches to an AI prompt (images, PDFs and text
    # files). The directory is private to the panel: the chat turn reads it
    # and the coding agent receives the absolute paths it may read.
    AI_ATTACHMENT_DIR: Path = Path("/var/lib/nexopanel/ai-attachments")

    # Timezone used to interpret cron schedules. An empty value means "follow
    # the host's local timezone", which is what an operator expects when they
    # pick "Daily at 01:30".
    TIMEZONE: str = ""

    # Automated application deployments -------------------------------------
    # Source material is kept outside every web root. The worker owns this
    # private directory and only the panel's privilege-separated daemon can
    # install an approved tree into a managed application root.
    DEPLOYMENT_WORKSPACE_DIR: Path = Path("/var/lib/nexopanel/deployments")
    DEPLOYMENT_LOG_DIR: Path = Path("/var/log/nexopanel/deployments")

    # Archive ingestion is streamed and bounded before and during extraction.
    DEPLOYMENT_ARCHIVE_MAX_BYTES: int = 100 * 1024 * 1024
    DEPLOYMENT_EXTRACTED_MAX_BYTES: int = 500 * 1024 * 1024
    DEPLOYMENT_ARCHIVE_MAX_FILES: int = 10_000
    DEPLOYMENT_ARCHIVE_MAX_FILE_BYTES: int = 100 * 1024 * 1024
    DEPLOYMENT_ARCHIVE_MAX_RATIO: int = 100

    # Git acquisition is deliberately separate from the privileged daemon. It
    # runs as the unprivileged panel worker with prompts, hooks, submodules and
    # user/global Git configuration disabled.
    DEPLOYMENT_GIT_TIMEOUT_SECONDS: int = 300
    DEPLOYMENT_GIT_ALLOWED_HOSTS: list[str] = Field(default_factory=list)
    DEPLOYMENT_GIT_MAX_FILES: int = 10_000
    DEPLOYMENT_GIT_MAX_BYTES: int = 500 * 1024 * 1024

    # The deployment runtime must use a rootless Docker daemon. An empty
    # DOCKER_HOST means "discover $XDG_RUNTIME_DIR/docker.sock"; the rootful
    # /var/run/docker.sock is never used as a fallback.
    DEPLOYMENT_DOCKER_HOST: str = ""
    DEPLOYMENT_REQUIRE_ROOTLESS_DOCKER: bool = True
    DEPLOYMENT_DOCKER_BINARY: str = "/usr/bin/docker"
    DEPLOYMENT_COMPOSE_TIMEOUT_SECONDS: int = 1_800
    DEPLOYMENT_HEALTH_TIMEOUT_SECONDS: int = 120
    DEPLOYMENT_PORT_MIN: int = 18_000
    DEPLOYMENT_PORT_MAX: int = 19_999

    # Hard resource ceilings applied to every generated application stack.
    DEPLOYMENT_MEMORY_LIMIT: str = "512m"
    DEPLOYMENT_CPU_LIMIT: str = "1.0"
    DEPLOYMENT_PIDS_LIMIT: int = 256
    DEPLOYMENT_LOG_MAX_BYTES: int = 2 * 1024 * 1024

    # A build of untrusted source runs with a bounded parallelism. Every
    # compiler process of a large crate needs a lot of memory, so the
    # unbounded default of Cargo would let a single deployment exhaust the
    # memory of the node and kill unrelated services.
    DEPLOYMENT_BUILD_JOBS: int = 2

    # Rootless containers reach host-only services through an administrator-
    # managed gateway/forwarder. These defaults deliberately do not fall back
    # to exposing the database or MTA on a public interface.
    DEPLOYMENT_DATABASE_HOST: str = "host.docker.internal"
    # MariaDB account host observed by the local server after the administrator-
    # managed gateway forwards the connection. Keep this restricted instead of
    # granting the application user access from every network ("%").
    DEPLOYMENT_DATABASE_ACCOUNT_HOST: str = "localhost"
    DEPLOYMENT_MARIADB_PORT: int = 3_306
    DEPLOYMENT_POSTGRESQL_PORT: int = 5_432
    DEPLOYMENT_MAIL_HOST: str = "host.docker.internal"
    DEPLOYMENT_LOCAL_MAIL_PORT: int = 25

    # System package manager -----------------------------------------------
    # A source build downloads and compiles third-party code on the host. The
    # worker refuses a source host that resolves to a non-public address
    # unless the administrator explicitly allowlists that host.
    PACKAGE_SOURCE_ALLOWED_HOSTS: list[str] = Field(default_factory=list)
    PACKAGE_SOURCE_MAX_DOWNLOAD_BYTES: int = 256 * 1024 * 1024
    PACKAGE_SOURCE_BUILD_TIMEOUT_SECONDS: int = 1_800
    # Every package operation is persisted so the operator can review what
    # happened after the live stream is gone.
    PACKAGE_OPERATION_LOG_MAX_BYTES: int = 512 * 1024
    PACKAGE_OPERATION_HISTORY_LIMIT: int = 200

    # Application hosting plane ---------------------------------------------
    # Every hosted application lives in its own root and runs under its own
    # Linux account.  The roots are deliberately outside every web root so a
    # compromised site cannot reach the source of another site.
    HOSTING_APP_ROOT: Path = Path("/srv/apps")
    HOSTING_LOG_ROOT: Path = Path("/var/log/panel")
    HOSTING_RUNTIME_ROOT: Path = Path("/run/apps")
    HOSTING_PHP_FPM_SOCKET_DIR: str = "/run/php"
    HOSTING_ACME_WEBROOT: Path = Path("/var/www/_letsencrypt")
    HOSTING_RUNNER_PATH: str = "/usr/lib/nexopanel/panel-py-runner"
    HOSTING_ACME_HOOK_PATH: str = "/usr/lib/nexopanel/panel-acme-dns-hook"
    HOSTING_ACME_CREDENTIALS_FILE: str = "/etc/nexopanel/acme/dns-credentials.json"
    # The private directory the unprivileged worker prepares the sources of the
    # sites in (a template release, a Git clone or a backup archive).  Only the
    # privileged daemon may publish a tree from this directory into the root
    # of a site.
    HOSTING_SITE_STAGING_DIR: Path = Path("/var/lib/nexopanel/site-staging")

    # The PHP versions the panel may provision.  A version is only offered
    # when the matching ``php<version>-fpm`` package is installed on the host.
    HOSTING_PHP_VERSIONS: list[str] = Field(
        default_factory=lambda: [
            "7.0",
            "7.1",
            "7.2",
            "7.3",
            "7.4",
            "8.0",
            "8.1",
            "8.2",
            "8.3",
            "8.4",
            "8.5",
        ]
    )
    HOSTING_PYTHON_VERSIONS: list[str] = Field(
        default_factory=lambda: ["3.9", "3.10", "3.11", "3.12", "3.13", "3.14"]
    )

    # Resource ceilings of a hosted application.
    HOSTING_FPM_MAX_CHILDREN: int = 20
    HOSTING_PYTHON_WORKERS: int = 2
    HOSTING_PYTHON_START_TIMEOUT_SECONDS: int = 60
    HOSTING_MAX_UPLOAD_MB: int = 64
    HOSTING_PROXY_TIMEOUT_SECONDS: int = 300
    HOSTING_FPM_REQUEST_TIMEOUT_SECONDS: int = 300

    # The contact address certbot uses for the expiry notices.  A per-site
    # address overrides it.
    HOSTING_CERTBOT_EMAIL: str = ""

    @property
    def resolved_database_url(self) -> str:
        if self.DATABASE_URL:
            return self.DATABASE_URL
        return f"sqlite+aiosqlite:///{self.DATABASE_PATH}"


settings = Settings()

"""Typed deployment plan, validation, hashing, and redaction helpers.

The plan is the operator-visible contract for a deployment.  It is deliberately
separate from the encrypted secret store: secret *values* never live in the
JSON plan, while secret names may be used to select a value from the encrypted
store at runtime.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

RUNTIME_VERSIONS = {
    "nodejs": re.compile(r"^(?:18|20|22|24|26)(?:\.\d+){0,2}$"),
    "python": re.compile(r"^3\.(?:9|1[0-9])(?:\.\d+){0,2}$"),
    "php": re.compile(r"^8\.[1-4](?:\.\d+){0,2}$"),
    # A Laravel application runs on the PHP runtime of the framework.
    "laravel": re.compile(r"^8\.[1-4](?:\.\d+){0,2}$"),
    # Generic Rust applications may use any current 1.x release.  Laravel Rust
    # itself requires Rust 1.99 or newer and is checked in the plan validator.
    "rust": re.compile(r"^(?:stable|1\.\d+(?:\.\d+){0,2})$"),
    "laravel-rust": re.compile(r"^(?:stable|1\.\d+(?:\.\d+){0,2})$"),
}

#: The cache stores of the Laravel Rust framework.  The framework has no
#: ``file`` store; the in-process store of the other Laravel versions is
#: named ``memory`` here, and ``array`` is not a store of this framework.
LARAVEL_CACHE_STORES = ("memory", "database", "redis", "discard", "failover")
#: The session drivers of the Laravel Rust framework.
LARAVEL_SESSION_DRIVERS = ("file", "database", "redis", "cookie", "memory")
#: The queue connections of the Laravel Rust framework.
LARAVEL_QUEUE_CONNECTIONS = ("database", "redis", "sqs", "sync", "discard")

ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]{0,127}$")
COMMAND_RE = re.compile(r"^[A-Za-z0-9_@%+=:,./ -]+$")
DOCUMENT_ROOT_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
HEALTH_PATH_RE = re.compile(r"^/[A-Za-z0-9._~!$&()*+,;=:@/%-]*$")
NODE_VERSION_RE = re.compile(r"^\d+(?:\.\d+){0,2}$")
FEATURE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SHELL_META = set(";&|<>`$\n\r\0")
SECRET_ENV_RE = re.compile(
    r"(?:PASS|PASSWORD|PASSWD|SECRET|TOKEN|PRIVATE[_-]?KEY|API[_-]?KEY|APP[_-]?KEY|"
    r"CREDENTIAL|DATABASE[_-]?URL|DB[_-]?URL|REDIS[_-]?URL|CONNECTION[_-]?STRING|DSN|"
    r"SESSION[_-]?KEY|ENCRYPTION[_-]?KEY|AWS[_-]?SECRET[_-]?ACCESS[_-]?KEY)",
    re.IGNORECASE,
)

# Names which can change the meaning of a process before the application's
# entrypoint is reached.  They are rejected rather than silently allowing an
# operator to replace the runtime's loader/command policy.
RESERVED_ENV_NAMES = {
    "APP_DEBUG",
    "APP_ENV",
    "APP_URL",
    "BASH_ENV",
    "CARGO_HOME",
    "CARGO_NET_GIT_FETCH_WITH_CLI",
    "CARGO_NET_OFFLINE",
    "CARGO_TARGET_DIR",
    "CDPATH",
    "ENV",
    "GCONV_PATH",
    "HOST",
    "IFS",
    "LD_AUDIT",
    "LD_LIBRARY_PATH",
    "LD_PRELOAD",
    "NODE_OPTIONS",
    "PATH",
    "PORT",
    "PYTHONHOME",
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "RUSTFLAGS",
    "RUSTUP_TOOLCHAIN",
    "SERVER_HOST",
    "SERVER_PORT",
    "SERVER_SHUTDOWN_TIMEOUT",
    "SHELL",
}


def is_secret_environment_name(name: str) -> bool:
    """Return whether an environment variable should be stored encrypted."""
    return bool(SECRET_ENV_RE.search(name))


def canonical_deployment_secret_names(
    *,
    runtime: str,
    database_enabled: bool,
    environment: dict[str, str],
) -> list[str]:
    """Return the deterministic set of encrypted secret slots for a plan.

    Secret names are part of the approval envelope, but secret values never
    are.  Including generated names here keeps an approval valid when a
    database password, ``DATABASE_URL`` or Laravel Rust ``APP_KEY`` is created
    during the deployment.
    """
    names = {name for name in environment if is_secret_environment_name(name)}
    if database_enabled:
        names.update({"DB_PASSWORD", "DATABASE_URL"})
    if runtime in {"laravel", "laravel-rust"}:
        # The framework encrypts its cookies and its sessions with this key.
        # It is generated once and reused on later releases.
        names.add("APP_KEY")
    return sorted(names)


def _validate_laravel_driver(value: str, allowed: tuple[str, ...], label: str) -> str:
    """Validate a driver name of the Laravel Rust framework.

    The framework refuses an unknown driver while it boots, so the plan
    only accepts the names the framework knows.  The error names the valid
    values so an operator can correct the plan without reading the
    framework's documentation.
    """
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 64:
        raise ValueError(f"Invalid Laravel {label} name")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", cleaned):
        raise ValueError(f"Invalid Laravel {label} name")
    if cleaned not in allowed:
        raise ValueError(
            f"Unsupported Laravel {label} `{cleaned}`; "
            f"use one of: {', '.join(allowed)}"
        )
    return cleaned


class DeploymentDatabasePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    engine: Literal["mariadb", "postgresql"] = "mariadb"


class DeploymentMailPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    mode: Literal["local", "smtp"] = "local"
    host: str = Field(default="", max_length=255)
    port: int = Field(default=25, ge=1, le=65535)
    username: str = Field(default="", max_length=255)

    @field_validator("host")
    @classmethod
    def validate_host(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned and (any(ch in cleaned for ch in "\x00\r\n\t ") or len(cleaned) > 255):
            raise ValueError("Invalid SMTP host")
        # An SMTP endpoint is a hostname/address, never a URL.  Rejecting the
        # URL syntax here prevents an operator from accidentally putting
        # credentials or a second endpoint into the plan.
        if "://" in cleaned or "@" in cleaned or any(ch in cleaned for ch in "/\\"):
            raise ValueError("SMTP host must be a hostname or IP address")
        return cleaned

    @field_validator("username")
    @classmethod
    def validate_username(cls, value: str) -> str:
        cleaned = value.strip()
        if any(ch in cleaned for ch in "\x00\r\n"):
            raise ValueError("Invalid SMTP username")
        return cleaned


class DeploymentLaravelPlan(BaseModel):
    """The options of a Laravel application.

    The section is only meaningful for the ``laravel-rust`` runtime.  It
    carries the decisions an operator has to make for a Laravel release:
    the migrations of the framework, the caches it builds, the log
    verbosity and the drivers of the cache, the session and the queue.
    """

    model_config = ConfigDict(extra="forbid")

    #: Run the database migrations of the framework before the release
    #: serves traffic.
    run_migrations: bool = True
    #: Release the application with a fresh cache.  The Laravel Rust
    #: framework compiles its configuration, its routes and its views while
    #: it starts, so there is no cache to build; the release clears the
    #: application cache instead.
    optimize: bool = True
    #: Link the public storage directory of the framework.
    storage_link: bool = True
    #: The verbosity of the framework log.
    log_level: Literal[
        "debug", "info", "notice", "warning", "error", "critical"
    ] = "info"
    #: The cache store of the framework.
    cache_store: str = "memory"
    #: The session driver of the framework.
    session_driver: str = "cookie"
    #: The queue connection of the framework.
    queue_connection: str = "sync"

    @field_validator("cache_store")
    @classmethod
    def validate_cache_store(cls, value: str) -> str:
        return _validate_laravel_driver(value, LARAVEL_CACHE_STORES, "cache store")

    @field_validator("session_driver")
    @classmethod
    def validate_session_driver(cls, value: str) -> str:
        return _validate_laravel_driver(
            value, LARAVEL_SESSION_DRIVERS, "session driver"
        )

    @field_validator("queue_connection")
    @classmethod
    def validate_queue_connection(cls, value: str) -> str:
        return _validate_laravel_driver(
            value, LARAVEL_QUEUE_CONNECTIONS, "queue connection"
        )


class DeploymentPlan(BaseModel):
    """The complete, operator-reviewable application deployment policy."""

    model_config = ConfigDict(extra="forbid")

    runtime: Literal["nodejs", "python", "php", "laravel", "rust", "laravel-rust"]
    runtime_version: str = Field(min_length=1, max_length=16)
    document_root: str = Field(default="", max_length=512)
    # ``build_command`` is retained for the established single-command
    # runtimes.  Rust builds use the ordered command lists below so frontend
    # assets and the Cargo release build remain separate, reviewable steps.
    build_command: str = Field(default="", max_length=1_024)
    build_commands: list[str] = Field(default_factory=list, max_length=16)
    frontend_build_commands: list[str] = Field(default_factory=list, max_length=16)
    deploy_commands: list[str] = Field(default_factory=list, max_length=16)
    start_command: str = Field(min_length=1, max_length=1_024)
    # Rust applications are compiled to a named binary. Keeping the name in
    # the reviewed plan lets the image builder and the start command refer to
    # the same artifact without inspecting unapproved source at runtime.
    binary_name: str = Field(default="", max_length=128)
    cargo_features: list[str] = Field(default_factory=list, max_length=64)
    node_version: str = Field(default="", max_length=16)
    # Names are public approval metadata; values live only in the encrypted
    # DeploymentSecret table.  The model derives this list deterministically.
    secret_names: list[str] = Field(default_factory=list, max_length=256)
    container_port: int = Field(default=3_000, ge=1_000, le=65_535)
    health_check_path: str = Field(default="/", max_length=255)
    database: DeploymentDatabasePlan = Field(default_factory=DeploymentDatabasePlan)
    mail: DeploymentMailPlan = Field(default_factory=DeploymentMailPlan)
    # The options of a Laravel application.  They are ignored by the other
    # runtimes, which keep the reviewed plan free of framework details.
    laravel: DeploymentLaravelPlan = Field(default_factory=DeploymentLaravelPlan)
    enable_tls: bool = True
    force_https: bool = True
    create_dns_record: bool = True
    environment: dict[str, str] = Field(default_factory=dict)

    @field_validator("runtime_version")
    @classmethod
    def validate_runtime_version(cls, value: str, info) -> str:
        runtime = info.data.get("runtime")
        if runtime not in RUNTIME_VERSIONS or not RUNTIME_VERSIONS[runtime].fullmatch(value):
            raise ValueError(f"Unsupported {runtime or 'runtime'} version: {value}")
        if runtime == "laravel-rust" and value != "stable":
            parts = tuple(int(part) for part in value.split("."))
            if parts < (1, 99):
                raise ValueError("Laravel Rust requires Rust 1.99 or later")
        return value

    @field_validator("document_root")
    @classmethod
    def validate_document_root(cls, value: str) -> str:
        return validate_deployment_document_root(value)

    @field_validator("build_command")
    @classmethod
    def validate_build_command(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            return ""
        return validate_deployment_command(cleaned)

    @field_validator("start_command")
    @classmethod
    def validate_start_command(cls, value: str) -> str:
        cleaned = validate_deployment_command(value)
        if not cleaned:
            raise ValueError("A start command is required")
        return cleaned

    @field_validator("build_commands", "frontend_build_commands", "deploy_commands")
    @classmethod
    def validate_command_list(cls, value: list[str]) -> list[str]:
        if len(value) > 16:
            raise ValueError("Too many deployment commands")
        cleaned: list[str] = []
        for command in value:
            item = command.strip()
            if not item:
                raise ValueError("Deployment commands may not be empty")
            cleaned.append(validate_deployment_command(item))
        return cleaned

    @field_validator("binary_name")
    @classmethod
    def validate_binary_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            return ""
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", cleaned):
            raise ValueError("Binary name contains unsupported characters")
        return cleaned

    @field_validator("cargo_features")
    @classmethod
    def validate_cargo_features(cls, value: list[str]) -> list[str]:
        if len(value) > 64:
            raise ValueError("Too many Cargo features")
        cleaned = sorted({item.strip() for item in value if item.strip()})
        for feature in cleaned:
            if not FEATURE_NAME_RE.fullmatch(feature):
                raise ValueError(f"Invalid Cargo feature name: {feature}")
        return cleaned

    @field_validator("node_version")
    @classmethod
    def validate_node_version(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned and not NODE_VERSION_RE.fullmatch(cleaned):
            raise ValueError("Invalid Node.js version")
        if cleaned:
            major = int(cleaned.split(".", 1)[0])
            if major not in {18, 20, 22, 24, 26}:
                raise ValueError("Unsupported Node.js version")
        return cleaned

    @field_validator("secret_names")
    @classmethod
    def validate_secret_names(cls, value: list[str]) -> list[str]:
        if len(value) > 256:
            raise ValueError("Too many deployment secret names")
        cleaned = sorted({item.strip() for item in value if item.strip()})
        for name in cleaned:
            if not ENV_NAME_RE.fullmatch(name):
                raise ValueError(f"Invalid deployment secret name: {name}")
        return cleaned

    @field_validator("health_check_path")
    @classmethod
    def validate_health_path(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned.startswith("/") or any(ch in cleaned for ch in "\x00\r\n?#"):
            raise ValueError("Health check path must be an absolute path without a query or fragment")
        if not HEALTH_PATH_RE.fullmatch(cleaned):
            raise ValueError("Health check path contains unsupported characters")
        return cleaned

    @field_validator("environment")
    @classmethod
    def validate_environment(cls, value: dict[str, str]) -> dict[str, str]:
        cleaned: dict[str, str] = {}
        if len(value) > 256:
            raise ValueError("Too many environment variables")
        for key, item in value.items():
            if not ENV_NAME_RE.fullmatch(key):
                raise ValueError(f"Invalid environment variable name: {key}")
            if key in RESERVED_ENV_NAMES:
                raise ValueError(f"Environment variable {key} is reserved by the deployment runtime")
            if "\x00" in item or "\r" in item or "\n" in item:
                raise ValueError(f"Invalid environment value for {key}")
            if not is_secret_environment_name(key) and item == "********":
                raise ValueError(
                    f"Environment variable {key} cannot use the secret mask sentinel"
                )
            if len(item) > 65_536:
                raise ValueError(f"Environment value for {key} is too long")
            cleaned[key] = item
        return cleaned

    @model_validator(mode="after")
    def validate_cross_field_rules(self) -> "DeploymentPlan":
        if self.force_https and not self.enable_tls:
            raise ValueError("HTTPS redirection cannot be enabled without TLS")
        if self.mail.enabled and self.mail.mode == "smtp" and not self.mail.host:
            raise ValueError("An SMTP host is required when SMTP relay mode is selected")

        derived_secret_names = canonical_deployment_secret_names(
            runtime=self.runtime,
            database_enabled=self.database.enabled,
            environment=self.environment,
        )
        # A stored plan has secret values and their environment keys removed.
        # Preserve its approved secret-name set when the model is revalidated;
        # the API rewrites this field to the exact canonical set on every edit.
        self.secret_names = sorted(
            set(derived_secret_names).union(self.secret_names)
        )

        if self.runtime in {"rust", "laravel-rust"}:
            if not self.binary_name:
                raise ValueError("A Rust application requires a binary name")
            if self.build_command:
                raise ValueError("Rust build steps must use the ordered build_commands list")
            if len(self.build_commands) != 1 or not _is_cargo_release_command(
                self.build_commands[0]
            ):
                raise ValueError(
                    "A Rust build must contain exactly one cargo build --release command"
                )
            if self.frontend_build_commands and not self.node_version:
                raise ValueError(
                    "A Rust build with frontend commands requires a Node.js version"
                )

        if self.runtime == "laravel":
            # The frontend assets of a Laravel application are built by a
            # separate Node.js stage of the image.  The reviewed plan names the
            # Node.js release of that stage.
            if self.frontend_build_commands and not self.node_version:
                raise ValueError(
                    "A Laravel application with frontend commands requires a Node.js version"
                )
            if self.binary_name:
                raise ValueError("A Laravel application does not build a binary")
            if self.cargo_features:
                raise ValueError("A Laravel application does not use Cargo features")
            if self.build_commands:
                raise ValueError(
                    "A Laravel application uses the build_command and the frontend commands"
                )
            if not self.document_root:
                raise ValueError("A Laravel application requires its public document root")

        if self.runtime == "laravel-rust":
            if self.runtime_version != "stable":
                version_parts = tuple(int(part) for part in self.runtime_version.split("."))
                if version_parts < (1, 99):
                    raise ValueError("Laravel Rust requires Rust 1.99 or later")
            # The Laravel Rust runtime contract fixes the listener port and the
            # health endpoint. Allowing an operator to change them would break
            # the framework's own routing and the Compose health check.
            if self.container_port != 3_000:
                raise ValueError("Laravel Rust must listen on container port 3000")
            if self.health_check_path != "/up":
                raise ValueError("Laravel Rust must use the /up health check path")
            if self.database.enabled:
                feature = (
                    "database-mysql"
                    if self.database.engine == "mariadb"
                    else "database-postgres"
                )
                if feature not in self.cargo_features:
                    raise ValueError(
                        f"Laravel Rust requires the {feature} Cargo feature for the selected database"
                    )
        return self


def _is_cargo_release_command(command: str) -> bool:
    """Require the fixed source-derived Cargo build invocation.

    Cargo accepts options such as ``--features`` and ``--config`` that can
    change the effective feature set without changing the public plan. The
    scanner records the effective default feature graph, so allowing those
    options would make the source-derived Cargo feature validation bypassable.
    """
    return command.split() == ["cargo", "build", "--release"]


def validate_deployment_command(value: str) -> str:
    """Validate a simple program/argument command without shell syntax."""
    cleaned = value.strip()
    if "\x00" in cleaned or any(ch in cleaned for ch in "\r\n"):
        raise ValueError("Deployment commands may not contain control characters")
    if any(ch in SHELL_META for ch in cleaned) or not COMMAND_RE.fullmatch(cleaned):
        raise ValueError(
            "Deployment commands must be a simple program and arguments; shell operators are not allowed"
        )
    if cleaned.split(maxsplit=1)[0].startswith("-"):
        raise ValueError("Deployment commands may not begin with an option")
    if len(cleaned) > 1_024:
        raise ValueError("Deployment command is too long")
    return cleaned


def validate_deployment_document_root(value: str) -> str:
    """Validate a relative, traversal-free document root."""
    raw = value.strip().replace("\\", "/")
    if not raw:
        return ""
    if (
        raw.startswith("/")
        or re.match(r"^[A-Za-z]:/", raw)
        or "\x00" in raw
    ):
        raise ValueError("Document root must be relative to the application source")
    cleaned = raw.strip("/")
    parts = [part for part in cleaned.split("/") if part]
    # A current-directory component is harmless and is normalized away. Only
    # parent traversal is rejected.
    parts = [part for part in parts if part != "."]
    if any(part == ".." for part in parts):
        raise ValueError("Document root may not contain traversal components")
    if not DOCUMENT_ROOT_RE.fullmatch(cleaned):
        raise ValueError("Document root contains unsupported characters")
    return "/".join(parts)


def canonical_plan_hash(plan: dict[str, Any]) -> str:
    """Return a stable SHA-256 digest of a validated plan/envelope."""
    encoded = json.dumps(
        plan,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def split_plan_environment(
    plan: DeploymentPlan,
    existing_secrets: dict[str, str],
) -> tuple[dict[str, str], dict[str, str | None]]:
    """Separate secret values from the JSON plan.

    The returned storage plan contains only non-secret values.  The secret map
    contains new values or ``None`` for values the operator removed.  Existing
    secrets that were not included in the edit are preserved by the caller.
    """
    storage: dict[str, str] = {}
    secret_updates: dict[str, str | None] = {}
    for key, value in plan.environment.items():
        if is_secret_environment_name(key):
            if value == "********":
                if key in existing_secrets:
                    secret_updates[key] = existing_secrets[key]
                continue
            secret_updates[key] = value
        else:
            storage[key] = value
    return storage, secret_updates


def redact_deployment_text(value: str, secrets: set[str] | list[str] | tuple[str, ...]) -> str:
    """Redact known secret values and common credential-bearing log forms.

    The same function is used for persisted deployment logs and the live SSE
    stream, so a secret cannot be hidden from one transport while appearing in
    the other.
    """
    text = str(value)
    # Replace longer values first so a short secret that is a substring of a
    # longer one does not leave the remainder visible.
    for secret in sorted({str(item) for item in secrets if item}, key=len, reverse=True):
        text = text.replace(secret, "********")
    # Redact common URL/query/header forms even when a value was not supplied
    # to the plan's secret classifier.
    text = re.sub(
        r"(?i)(authorization\s*:\s*(?:bearer|basic)\s+)[^\s]+",
        r"\1********",
        text,
    )
    text = re.sub(
        r"(?i)((?:password|passwd|secret|token|api[_-]?key|private[_-]?key)\s*[=:]\s*)[^\s,;]+",
        r"\1********",
        text,
    )
    text = re.sub(r"(?i)([a-z][a-z0-9+.-]*://[^\s/:@]+:)[^\s@]+@", r"\1********@", text)
    return text

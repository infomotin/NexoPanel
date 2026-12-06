"""Rust toolchain detection and Rust runtime lifecycle management.

NexoPanel can build a Rust application (a plain Rust web service or a
`laravel-rust` project) for a hosted site and supervise the resulting binary
with systemd. The pipeline mirrors the Laravel Cloud deploy contract:

    git checkout -> npm ci -> npm run build -> cargo build --release
                 -> copy the binary into the site's release directory
                 -> install + start a systemd unit -> probe /up

Every Rust-specific decision lives in this module so the API layer stays
thin and the security rules are enforced in exactly one place:

* the toolchain must be reachable by the *site* runtime user, not only by
  root, otherwise a site's crate can never be compiled;
* a crate build executes arbitrary code (``build.rs``, proc macros) and npm
  runs package lifecycle scripts, so neither is ever run as root - the
  privileged daemon drops to the site's user first;
* every path used by a build is confined to the website's own root;
* the shared system cargo home (``/usr/local/cargo``) is root-owned and can
  therefore not be used by a site, so each site gets its own cargo home.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from app.services.executor import ExecutionResult, NodeExecutor

# System-wide rustup installation (see scripts/install-rust.sh / the panel's
# "Rust Runtimes" page). The shims in /usr/local/bin export these variables so
# the toolchain resolves without a login shell.
SYSTEM_RUSTUP_HOME = "/usr/local/rustup"
SYSTEM_CARGO_HOME = "/usr/local/cargo"

# Directories searched for the toolchain binaries, most specific first.
SYSTEM_BIN_DIRS = ("/usr/local/bin", "/usr/bin", "/opt/cargo/bin")
USER_CARGO_HOME_DIRS = ("/usr/local/cargo", "/opt/cargo", "/root/.cargo", "/home/nexopanel/.cargo")

# Workspace directory (relative to the website root) holding the per-site
# cargo home, target directory, npm cache and environment file.
WORKSPACE_DIRNAME = ".nexopanel"

# Directory (relative to the website root) holding the source checkout.
SOURCE_DIRNAME = "app"

# Directory (relative to the website root) the release binary is deployed to.
BIN_DIRNAME = "bin"

# Frameworks the panel knows how to build.
FRAMEWORKS: tuple[str, ...] = ("rust", "laravel-rust")

# The crate that marks a project as a "Laravel for Rust" application.
LARAVEL_RUST_CRATE = "laravel-rust"

# Default TCP port the runtime listens on (Laravel Cloud uses 3000).
DEFAULT_PORT = 3000

# Default health endpoint (Laravel Cloud probes /up).
DEFAULT_HEALTH_PATH = "/up"

# Graceful shutdown budget, mirroring Laravel Cloud's 20 second window.
SHUTDOWN_TIMEOUT_SECONDS = 20

# Upper bound for a single build step. Laravel Cloud aborts a build after
# 15 minutes; the panel is a little more generous but still bounded.
BUILD_TIMEOUT_SECONDS = 1800
GIT_TIMEOUT_SECONDS = 600
NPM_TIMEOUT_SECONDS = 900

# Cargo features that map onto a server-side resource the site must provide.
# A project that enables a feature without the matching resource fails at
# runtime, so the deploy is rejected with the missing feature named.
FEATURE_RESOURCE_REQUIREMENTS: dict[str, str] = {
    "database-mysql": "mysql",
    "database-postgres": "postgres",
    "redis": "redis",
    "sqs": "sqs",
}

# Human readable labels for the resources above.
RESOURCE_LABELS: dict[str, str] = {
    "mysql": "MySQL/MariaDB",
    "postgres": "PostgreSQL",
    "redis": "Redis",
    "sqs": "Amazon SQS",
}

_CRATE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_PACKAGE_NAME_RE = re.compile(r'^\s*name\s*=\s*"([^"]+)"', re.MULTILINE)
_ENV_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]{0,127}$")
# Characters that would break out of a systemd EnvironmentFile line.
_ENV_FORBIDDEN_RE = re.compile(r"[\n\r\x00\"'\\$`]")

# Repository URL schemes the build pipeline accepts. Anything else (notably
# the `ext::` transport, which executes a shell command) is refused.
_ALLOWED_REPO_SCHEMES = ("http://", "https://", "git://", "ssh://", "git@")


@dataclass(frozen=True)
class RustToolchain:
    """Snapshot of the Rust toolchain available on the node."""

    installed: bool = False
    rustc_path: str | None = None
    cargo_path: str | None = None
    rustup_path: str | None = None
    rustc_version: str = ""
    cargo_version: str = ""
    rustup_version: str = ""
    active_toolchain: str = ""
    targets: list[str] = field(default_factory=list)
    components: list[str] = field(default_factory=list)
    system_wide: bool = False
    site_user_ready: bool = False
    rustup_home: str | None = None
    cargo_home: str | None = None

    @property
    def label(self) -> str:
        if not self.installed:
            return "Rust Toolchain (Not Installed)"
        version = self.rustc_version.replace("rustc ", "") or "unknown"
        return f"Rust {version} ({'System-wide' if self.system_wide else 'User-scoped'})"

    def to_dict(self) -> dict:
        return {
            "installed": self.installed,
            "rustc_path": self.rustc_path,
            "cargo_path": self.cargo_path,
            "rustup_path": self.rustup_path,
            "rustc_version": self.rustc_version,
            "cargo_version": self.cargo_version,
            "rustup_version": self.rustup_version,
            "active_toolchain": self.active_toolchain,
            "targets": self.targets,
            "components": self.components,
            "system_wide": self.system_wide,
            "site_user_ready": self.site_user_ready,
            "rustup_home": self.rustup_home,
            "cargo_home": self.cargo_home,
            "label": self.label,
        }


@dataclass(frozen=True)
class CargoManifest:
    """The parts of a Cargo.toml the panel needs to build a project."""

    package_name: str | None = None
    is_laravel_rust: bool = False
    laravel_rust_features: tuple[str, ...] = ()
    binary_names: tuple[str, ...] = ()
    rust_version: str = ""
    edition: str = ""
    parse_error: str = ""

    def to_dict(self) -> dict:
        return {
            "package_name": self.package_name,
            "is_laravel_rust": self.is_laravel_rust,
            "laravel_rust_features": list(self.laravel_rust_features),
            "binary_names": list(self.binary_names),
            "rust_version": self.rust_version,
            "edition": self.edition,
            "parse_error": self.parse_error,
        }


@dataclass(frozen=True)
class RustWorkspace:
    """The on-disk layout the panel reserves for one site's Rust build."""

    site_root: str
    source_dir: str
    workspace_dir: str
    cargo_home: str
    target_dir: str
    home_dir: str
    npm_cache_dir: str
    bin_dir: str
    env_file: str

    def to_dict(self) -> dict:
        return {
            "site_root": self.site_root,
            "source_dir": self.source_dir,
            "workspace_dir": self.workspace_dir,
            "cargo_home": self.cargo_home,
            "target_dir": self.target_dir,
            "home_dir": self.home_dir,
            "npm_cache_dir": self.npm_cache_dir,
            "bin_dir": self.bin_dir,
            "env_file": self.env_file,
        }


@dataclass(frozen=True)
class BuildStep:
    """One command in the build pipeline."""

    name: str
    command: list[str]
    cwd: str
    env: dict[str, str] = field(default_factory=dict)
    timeout: int = BUILD_TIMEOUT_SECONDS


@dataclass
class BuildResult:
    """Outcome of a build pipeline run."""

    ok: bool = False
    status: str = "pending"
    log: str = ""
    binary_path: str = ""
    package_name: str | None = None
    manifest: CargoManifest | None = None
    error: str = ""


# ---------------------------------------------------------------------------
# Toolchain detection
# ---------------------------------------------------------------------------
def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def find_binary(name: str) -> str | None:
    """Locate a toolchain binary in the known system or user cargo homes."""
    candidates: list[str] = [f"{directory}/{name}" for directory in SYSTEM_BIN_DIRS]
    candidates += [f"{home}/bin/{name}" for home in USER_CARGO_HOME_DIRS]
    for candidate in candidates:
        path = Path(candidate)
        try:
            if path.is_file() and os.access(candidate, os.X_OK):
                return candidate
        except OSError:
            continue
    return None


def _is_system_wide(path: str | None) -> bool:
    """True when every local user can execute the given binary."""
    if not path:
        return False
    return any(path.startswith(f"{directory}/") for directory in SYSTEM_BIN_DIRS)


async def detect_toolchain(executor: NodeExecutor) -> RustToolchain:
    """Probe the node for a usable Rust toolchain.

    Detection is best-effort: a missing binary or a failing probe downgrades
    the reported capability instead of raising, so the panel UI can always
    render the current state.
    """
    rustc_path = find_binary("rustc")
    cargo_path = find_binary("cargo")
    rustup_path = find_binary("rustup")

    rustc_version = cargo_version = rustup_version = ""
    active_toolchain = ""
    targets: list[str] = []
    components: list[str] = []

    if rustc_path:
        res = await executor.run_command([rustc_path, "--version"], timeout=30)
        if res.ok:
            rustc_version = _first_line(res.stdout or res.stderr)

    if cargo_path:
        res = await executor.run_command([cargo_path, "--version"], timeout=30)
        if res.ok:
            cargo_version = _first_line(res.stdout or res.stderr)

    if rustup_path:
        res = await executor.run_command([rustup_path, "--version"], timeout=30)
        if res.ok:
            rustup_version = _first_line(res.stdout or res.stderr)

        res = await executor.run_command([rustup_path, "show", "active-toolchain"], timeout=30)
        if res.ok:
            active_toolchain = _first_line(res.stdout)

        res = await executor.run_command([rustup_path, "target", "list", "--installed"], timeout=30)
        if res.ok:
            targets = [line.strip() for line in res.stdout.splitlines() if line.strip()]

        res = await executor.run_command([rustup_path, "component", "list", "--installed"], timeout=30)
        if res.ok:
            components = [line.strip() for line in res.stdout.splitlines() if line.strip()]

    system_wide = _is_system_wide(cargo_path) and _is_system_wide(rustc_path)
    return RustToolchain(
        installed=bool(rustc_path and cargo_path),
        rustc_path=rustc_path,
        cargo_path=cargo_path,
        rustup_path=rustup_path,
        rustc_version=rustc_version,
        cargo_version=cargo_version,
        rustup_version=rustup_version,
        active_toolchain=active_toolchain,
        targets=targets,
        components=components,
        system_wide=system_wide,
        site_user_ready=system_wide,
        rustup_home=SYSTEM_RUSTUP_HOME if system_wide else None,
        cargo_home=SYSTEM_CARGO_HOME if system_wide else None,
    )


# ---------------------------------------------------------------------------
# Cargo manifest parsing
# ---------------------------------------------------------------------------
def _normalise_crate_name(name: str) -> str:
    return name.strip().lower().replace("_", "-")


def parse_cargo_manifest(cargo_toml: str) -> CargoManifest:
    """Extract the metadata the build pipeline needs from a Cargo.toml.

    The manifest is parsed with the standard library TOML reader. A manifest
    that cannot be parsed is reported through ``parse_error`` instead of
    raising, so the operator sees a useful message in the build log.
    """
    text = cargo_toml or ""
    try:
        data = tomllib.loads(text)
    except Exception as exc:  # pragma: no cover - depends on operator input
        fallback_name = _PACKAGE_NAME_RE.search(text)
        return CargoManifest(
            package_name=fallback_name.group(1).strip() if fallback_name else None,
            parse_error=f"Invalid Cargo.toml: {exc}",
        )

    package = data.get("package") if isinstance(data.get("package"), dict) else {}
    dependencies = data.get("dependencies") if isinstance(data.get("dependencies"), dict) else {}
    workspace = data.get("workspace") if isinstance(data.get("workspace"), dict) else {}
    workspace_deps = workspace.get("dependencies") if isinstance(workspace.get("dependencies"), dict) else {}
    merged = {**workspace_deps, **dependencies}

    laravel_entry = None
    for key, value in merged.items():
        if _normalise_crate_name(key) == LARAVEL_RUST_CRATE:
            laravel_entry = value
            break

    features: list[str] = []
    if isinstance(laravel_entry, dict):
        raw_features = laravel_entry.get("features")
        if isinstance(raw_features, list):
            features = [str(item) for item in raw_features if isinstance(item, (str, int, float))]

    binary_names: list[str] = []
    bins = data.get("bin")
    if isinstance(bins, list):
        for entry in bins:
            if isinstance(entry, dict):
                name = entry.get("name")
                if isinstance(name, str) and name.strip():
                    binary_names.append(name.strip())
    if not binary_names and isinstance(package.get("name"), str):
        binary_names.append(package["name"].strip())

    package_name = package.get("name")
    if not isinstance(package_name, str) or not package_name.strip():
        package_name = None
    elif not _CRATE_NAME_RE.match(package_name.strip()):
        package_name = None
    else:
        package_name = package_name.strip()

    rust_version = package.get("rust-version") if isinstance(package.get("rust-version"), str) else ""
    edition = package.get("edition") if isinstance(package.get("edition"), str) else ""

    return CargoManifest(
        package_name=package_name,
        is_laravel_rust=laravel_entry is not None,
        laravel_rust_features=tuple(features),
        binary_names=tuple(binary_names),
        rust_version=rust_version,
        edition=edition,
    )


def validate_cargo_features(
    features: list[str] | tuple[str, ...],
    *,
    has_mysql: bool = False,
    has_postgres: bool = False,
    has_redis: bool = False,
) -> list[str]:
    """Return the errors for Cargo features without a matching resource.

    Laravel Cloud refuses to deploy a project whose Cargo features do not
    match the resources attached to the application. The panel applies the
    same rule and names the offending feature so the operator knows exactly
    which resource to attach.
    """
    available = {
        "mysql": has_mysql,
        "postgres": has_postgres,
        "redis": has_redis,
        "sqs": False,
    }
    errors: list[str] = []
    for feature in features or ():
        resource = FEATURE_RESOURCE_REQUIREMENTS.get(str(feature))
        if resource is None:
            continue
        if not available.get(resource, False):
            label = RESOURCE_LABELS.get(resource, resource)
            errors.append(
                f"Cargo feature '{feature}' requires a {label} server attached to this site."
            )
    return errors


def validate_repo_url(repo_url: str) -> str:
    """Validate a repository URL and return it unchanged.

    Only the transports that behave like a normal git remote are accepted;
    the ``ext::`` transport executes an arbitrary shell command and is
    therefore refused.
    """
    url = (repo_url or "").strip()
    if not url:
        raise ValueError("A repository URL is required")
    if len(url) > 512 or any(ch in url for ch in "\n\r\x00 "):
        raise ValueError("Invalid repository URL")
    if url.startswith("ext::") or url.startswith("fd::") or url.startswith("-"):
        raise ValueError("Unsupported repository transport")
    if not url.startswith(_ALLOWED_REPO_SCHEMES):
        raise ValueError(
            "Repository URL must use http, https, git, ssh or the git@host:path form"
        )
    return url


# ---------------------------------------------------------------------------
# Workspace layout
# ---------------------------------------------------------------------------
def workspace_for_site(site_root: str) -> RustWorkspace:
    """Return the directory layout reserved for a site's Rust build."""
    root = Path(site_root).resolve()
    workspace = root / WORKSPACE_DIRNAME
    return RustWorkspace(
        site_root=str(root),
        source_dir=str(root / SOURCE_DIRNAME),
        workspace_dir=str(workspace),
        cargo_home=str(workspace / "cargo"),
        target_dir=str(workspace / "target"),
        home_dir=str(workspace / "home"),
        npm_cache_dir=str(workspace / "npm-cache"),
        bin_dir=str(root / BIN_DIRNAME),
        env_file=str(workspace / "env"),
    )


def rust_component_unit_name(domain: str) -> str:
    """Deterministic, systemd-safe unit name for a site's Rust component."""
    slug = re.sub(r"[^a-z0-9-]+", "-", domain.lower()).strip("-")[:24].strip("-")
    digest = hashlib.sha256(domain.encode("utf-8")).hexdigest()[:8]
    return f"nexopanel-rust-{slug}-{digest}.service"


def resolve_crate_dir(site_root: str, crate_path: str) -> Path:
    """Resolve *crate_path* inside *site_root*, rejecting traversal escapes."""
    root = Path(site_root).resolve()
    candidate = Path(crate_path)
    if candidate.is_absolute():
        resolved = candidate.resolve()
    else:
        resolved = (root / candidate).resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError("Rust crate path must stay inside the website root")
    return resolved


def parse_cargo_package_name(cargo_toml: str) -> str | None:
    """Extract the package name from a Cargo.toml manifest."""
    match = _PACKAGE_NAME_RE.search(cargo_toml or "")
    if not match:
        return None
    name = match.group(1).strip()
    return name if _CRATE_NAME_RE.match(name) else None


# ---------------------------------------------------------------------------
# Command composition
# ---------------------------------------------------------------------------
def privilege_wrapper(*, user: str, group: str, binary: str) -> list[str]:
    """Wrap *binary* so it runs as the site's account instead of as root."""
    return [
        "/usr/bin/setpriv",
        f"--reuid={user}",
        f"--regid={group}",
        "--init-groups",
        "--",
        binary,
    ]


def build_command(
    *,
    cargo_path: str,
    user: str,
    group: str,
    crate_dir: Path,
    target_dir: Path,
    release: bool = True,
    package: str | None = None,
) -> list[str]:
    """Compose the privilege-dropping cargo invocation for a crate build."""
    args = privilege_wrapper(user=user, group=group, binary=cargo_path)
    args.append("build")
    if release:
        args.append("--release")
    if package:
        args += ["--package", package]
    args += [
        "--manifest-path",
        str(crate_dir / "Cargo.toml"),
        "--target-dir",
        str(target_dir),
    ]
    return args


def npm_command(
    *,
    npm_path: str,
    user: str,
    group: str,
    sub_args: list[str],
) -> list[str]:
    """Compose the privilege-dropping npm invocation used by the build."""
    return privilege_wrapper(user=user, group=group, binary=npm_path) + list(sub_args)


def git_command(
    *,
    user: str,
    group: str,
    sub_args: list[str],
) -> list[str]:
    """Compose the privilege-dropping git invocation used by the build.

    Git executes repository hooks, so it must never run as root.
    """
    return privilege_wrapper(user=user, group=group, binary="/usr/bin/git") + list(sub_args)


def cargo_env(workspace: RustWorkspace, *, rustup_home: str = SYSTEM_RUSTUP_HOME) -> dict[str, str]:
    """Environment overrides for a cargo invocation."""
    return {
        "CARGO_HOME": workspace.cargo_home,
        "CARGO_TARGET_DIR": workspace.target_dir,
        "RUSTUP_HOME": rustup_home,
        "HOME": workspace.home_dir,
    }


def npm_env(workspace: RustWorkspace) -> dict[str, str]:
    """Environment overrides for an npm invocation."""
    return {
        "HOME": workspace.home_dir,
        "npm_config_cache": workspace.npm_cache_dir,
        "NODE_ENV": "production",
    }


# ---------------------------------------------------------------------------
# systemd unit & environment file rendering
# ---------------------------------------------------------------------------
def render_env_file(values: dict[str, str]) -> str:
    """Render a systemd ``EnvironmentFile`` payload.

    Only well formed ``KEY=value`` pairs are accepted; a value that could
    break out of its line is refused rather than quoted, because a systemd
    environment file has no portable escaping rules.
    """
    lines: list[str] = []
    for key, value in sorted((values or {}).items()):
        name = str(key).strip()
        if not _ENV_KEY_RE.match(name):
            raise ValueError(f"Invalid environment variable name: {name}")
        text = "" if value is None else str(value)
        if _ENV_FORBIDDEN_RE.search(text):
            raise ValueError(f"Invalid environment value for {name}")
        lines.append(f"{name}={text}")
    return "\n".join(lines) + ("\n" if lines else "")


def render_rust_unit(
    *,
    domain: str,
    binary_path: str,
    working_dir: str,
    user: str,
    group: str,
    cargo_home: str,
    target_dir: str,
    env_file: str | None = None,
    port: int = DEFAULT_PORT,
    site_root: str | None = None,
    rustup_home: str = SYSTEM_RUSTUP_HOME,
) -> str:
    """Render the systemd unit supervising a site's Rust binary."""
    writable = site_root or working_dir
    lines = [
        "[Unit]",
        f"Description=NexoPanel Rust runtime for {domain}",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"User={user}",
        f"Group={group}",
        f"WorkingDirectory={working_dir}",
        f"Environment=CARGO_HOME={cargo_home}",
        f"Environment=CARGO_TARGET_DIR={target_dir}",
        f"Environment=RUSTUP_HOME={rustup_home}",
        f"Environment=PORT={port}",
    ]
    if env_file:
        # The leading '-' keeps the unit startable even before the
        # environment file has been written for the first time.
        lines.append(f"EnvironmentFile=-{env_file}")
    lines += [
        f"ExecStart={binary_path}",
        "Restart=always",
        "RestartSec=5",
        # Laravel Cloud gives an application 20 seconds to shut down cleanly
        # after SIGTERM; the same window is applied here.
        "KillSignal=SIGTERM",
        f"TimeoutStopSec={SHUTDOWN_TIMEOUT_SECONDS}",
        "NoNewPrivileges=true",
        "PrivateTmp=true",
        "ProtectSystem=full",
        "ProtectHome=true",
        "ProtectKernelTunables=true",
        "ProtectControlGroups=true",
        "RestrictSUIDSGID=true",
        f"ReadWritePaths={writable}",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Workspace provisioning
# ---------------------------------------------------------------------------
async def ensure_workspace(
    executor: NodeExecutor,
    workspace: RustWorkspace,
    *,
    user: str,
    group: str,
) -> None:
    """Create the per-site build directories owned by the site's account."""
    for path in (
        workspace.workspace_dir,
        workspace.cargo_home,
        workspace.target_dir,
        workspace.home_dir,
        workspace.npm_cache_dir,
        workspace.bin_dir,
        # The source directory doubles as the unit's WorkingDirectory, so it
        # has to exist even when the source is uploaded through the file
        # manager instead of checked out from git. `git clone` accepts an
        # existing empty directory.
        workspace.source_dir,
    ):
        await executor.ensure_directory(path, owner=user, group=group, mode=0o755)


# ---------------------------------------------------------------------------
# Build pipeline
# ---------------------------------------------------------------------------
async def read_text_file(executor: NodeExecutor, path: str) -> str:
    """Read a UTF-8 text file through the privileged file manager."""
    try:
        data = await executor.read_bytes(path, max_bytes=4 * 1024 * 1024)
    except Exception:
        return ""
    try:
        return data.decode("utf-8", errors="replace")
    except Exception:  # pragma: no cover - defensive
        return ""


async def _package_json_scripts(package_json: str) -> dict:
    """Return the scripts declared in a package.json document."""
    try:
        parsed = json.loads(package_json or "{}")
    except Exception:
        return {}
    scripts = parsed.get("scripts")
    return scripts if isinstance(scripts, dict) else {}


async def plan_build(
    executor: NodeExecutor,
    *,
    workspace: RustWorkspace,
    repo_url: str,
    repo_ref: str,
    user: str,
    group: str,
    cargo_path: str,
    npm_path: str | None,
    crate_path: str,
    package: str | None = None,
    run_npm: bool = True,
) -> tuple[list[BuildStep], CargoManifest]:
    """Build the list of commands that turn the source tree into a binary.

    The manifest is inspected after the checkout so the npm steps can be
    skipped for a project that ships no JavaScript at all.
    """
    steps: list[BuildStep] = []
    source_exists = (Path(workspace.source_dir) / ".git").is_dir()

    if repo_url:
        if source_exists:
            fetch = git_command(user=user, group=group, sub_args=["fetch", "--depth", "1", "origin"])
            if repo_ref:
                fetch.append(repo_ref)
            steps.append(
                BuildStep(
                    name="Fetch source",
                    command=fetch,
                    cwd=workspace.source_dir,
                    env=cargo_env(workspace),
                    timeout=GIT_TIMEOUT_SECONDS,
                )
            )
            steps.append(
                BuildStep(
                    name="Checkout source",
                    command=git_command(
                        user=user,
                        group=group,
                        sub_args=["checkout", "--force", "FETCH_HEAD"],
                    ),
                    cwd=workspace.source_dir,
                    env=cargo_env(workspace),
                    timeout=GIT_TIMEOUT_SECONDS,
                )
            )
        else:
            clone = git_command(
                user=user,
                group=group,
                sub_args=["clone", "--depth", "1", "--single-branch"],
            )
            if repo_ref:
                clone += ["--branch", repo_ref]
            clone += [repo_url, workspace.source_dir]
            steps.append(
                BuildStep(
                    name="Clone source",
                    command=clone,
                    cwd=workspace.site_root,
                    env=cargo_env(workspace),
                    timeout=GIT_TIMEOUT_SECONDS,
                )
            )

    crate_dir = resolve_crate_dir(workspace.site_root, crate_path)
    manifest_text = await read_text_file(executor, str(crate_dir / "Cargo.toml"))
    manifest = parse_cargo_manifest(manifest_text)

    package_json = await read_text_file(executor, str(crate_dir / "package.json"))
    scripts = await _package_json_scripts(package_json)

    if run_npm and npm_path and package_json.strip():
        lockfile = await read_text_file(executor, str(crate_dir / "package-lock.json"))
        install_args = ["ci", "--audit=false", "--fund=false"] if lockfile.strip() else [
            "install",
            "--audit=false",
            "--fund=false",
            "--no-save",
        ]
        steps.append(
            BuildStep(
                name="Install npm dependencies",
                command=npm_command(
                    npm_path=npm_path,
                    user=user,
                    group=group,
                    sub_args=install_args,
                ),
                cwd=str(crate_dir),
                env=npm_env(workspace),
                timeout=NPM_TIMEOUT_SECONDS,
            )
        )
        if "build" in scripts:
            steps.append(
                BuildStep(
                    name="Build frontend assets",
                    command=npm_command(
                        npm_path=npm_path,
                        user=user,
                        group=group,
                        sub_args=["run", "build"],
                    ),
                    cwd=str(crate_dir),
                    env=npm_env(workspace),
                    timeout=NPM_TIMEOUT_SECONDS,
                )
            )

    steps.append(
        BuildStep(
            name="Compile Rust binary",
            command=build_command(
                cargo_path=cargo_path,
                user=user,
                group=group,
                crate_dir=crate_dir,
                target_dir=Path(workspace.target_dir),
                release=True,
                package=package,
            ),
            cwd=str(crate_dir),
            env=cargo_env(workspace),
            timeout=BUILD_TIMEOUT_SECONDS,
        )
    )
    return steps, manifest


async def run_build_pipeline(
    executor: NodeExecutor,
    *,
    workspace: RustWorkspace,
    repo_url: str,
    repo_ref: str,
    user: str,
    group: str,
    cargo_path: str,
    npm_path: str | None,
    crate_path: str,
    binary_name: str,
    package: str | None = None,
    run_npm: bool = True,
    log: Callable[[str], None] | None = None,
) -> BuildResult:
    """Run the full build pipeline and deploy the resulting binary.

    The function never raises for a build failure: the outcome is reported
    through the returned :class:`BuildResult` so the caller can persist it.
    """
    emit = log or (lambda _message: None)
    result = BuildResult(status="running")

    try:
        await ensure_workspace(executor, workspace, user=user, group=group)
    except Exception as exc:
        result.status = "failed"
        result.error = f"Could not prepare the build workspace: {exc}"
        emit(result.error)
        return result

    try:
        steps, manifest = await plan_build(
            executor,
            workspace=workspace,
            repo_url=repo_url,
            repo_ref=repo_ref,
            user=user,
            group=group,
            cargo_path=cargo_path,
            npm_path=npm_path,
            crate_path=crate_path,
            package=package,
            run_npm=run_npm,
        )
    except ValueError as exc:
        result.status = "failed"
        result.error = str(exc)
        emit(result.error)
        return result

    result.manifest = manifest
    result.package_name = manifest.package_name
    if manifest.parse_error:
        result.status = "failed"
        result.error = manifest.parse_error
        emit(result.error)
        return result

    for step in steps:
        emit(f"$ {' '.join(step.command)}")
        try:
            execution: ExecutionResult = await executor.run_command(
                step.command,
                timeout=step.timeout,
                cwd=step.cwd,
                env=step.env or None,
            )
        except Exception as exc:
            result.status = "failed"
            result.error = f"{step.name} could not be started: {exc}"
            emit(result.error)
            return result
        output = (execution.stdout or "") + (execution.stderr or "")
        if output.strip():
            emit(output.rstrip())
        if not execution.ok:
            result.status = "failed"
            result.error = f"{step.name} failed with exit code {execution.returncode}"
            emit(result.error)
            return result

    # Deploy the freshly built binary into the site's release directory.
    binary_file = Path(workspace.target_dir) / "release" / binary_name
    destination = Path(workspace.bin_dir) / binary_name
    if not binary_file.is_file():
        result.status = "failed"
        result.error = (
            f"The build succeeded but no binary named '{binary_name}' was produced "
            f"(expected {binary_file})."
        )
        emit(result.error)
        return result

    copy = await executor.copy_item(
        source=str(binary_file),
        destination=str(destination),
        owner=user,
        group=group,
    )
    if not copy.ok:
        result.status = "failed"
        result.error = f"Could not deploy the binary: {copy.stderr or copy.stdout}"
        emit(result.error)
        return result

    await executor.chmod_item(str(destination), 0o755)
    result.binary_path = str(destination)
    result.status = "built"
    result.ok = True
    emit(f"Binary deployed to {destination}")
    return result


# ---------------------------------------------------------------------------
# systemd lifecycle
# ---------------------------------------------------------------------------
SYSTEMCTL_BIN = "/usr/bin/systemctl"


async def install_unit(
    executor: NodeExecutor,
    *,
    unit_name: str,
    unit_content: str,
    enable: bool = True,
) -> ExecutionResult:
    """Write the unit file and reload systemd so it picks the unit up."""
    unit_path = f"/etc/systemd/system/{unit_name}"
    write = await executor.write_privileged_file(unit_path, unit_content, mode=0o644)
    if not write.ok:
        return write
    reload_res = await executor.run_command([SYSTEMCTL_BIN, "daemon-reload"], timeout=60)
    if not reload_res.ok:
        return reload_res
    if enable:
        enable_res = await executor.run_command([SYSTEMCTL_BIN, "enable", unit_name], timeout=60)
        if not enable_res.ok:
            return enable_res
    return ExecutionResult(returncode=0, stdout="unit installed", stderr="")


async def remove_unit(executor: NodeExecutor, *, unit_name: str) -> ExecutionResult:
    """Stop, disable and delete a runtime's unit file."""
    await executor.run_command([SYSTEMCTL_BIN, "stop", unit_name], timeout=60)
    await executor.run_command([SYSTEMCTL_BIN, "disable", unit_name], timeout=60)
    await executor.remove_file(f"/etc/systemd/system/{unit_name}")
    reload_res = await executor.run_command([SYSTEMCTL_BIN, "daemon-reload"], timeout=60)
    return reload_res


async def unit_action(executor: NodeExecutor, *, unit_name: str, action: str) -> ExecutionResult:
    """Start, stop or restart a runtime's unit."""
    if action not in {"start", "stop", "restart", "reload-or-restart", "status", "is-active"}:
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr=f"Unsupported systemd action: {action}",
        )
    return await executor.run_command([SYSTEMCTL_BIN, action, unit_name], timeout=120)


async def unit_is_active(executor: NodeExecutor, *, unit_name: str) -> bool:
    """Return True when the unit is currently active."""
    res = await executor.run_command([SYSTEMCTL_BIN, "is-active", unit_name], timeout=60)
    return res.ok and (res.stdout or "").strip() == "active"


async def read_unit_logs(executor: NodeExecutor, *, unit_name: str, lines: int = 200) -> str:
    """Return the most recent journal entries for a runtime."""
    res = await executor.run_command(
        ["/usr/bin/journalctl", "-u", unit_name, "-n", str(max(1, min(lines, 2000))), "--no-pager"],
        timeout=60,
    )
    output = (res.stdout or "") + (res.stderr or "")
    return output.strip()


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------
async def health_probe(*, port: int, health_path: str, timeout: float = 5.0) -> dict:
    """Probe the runtime's health endpoint.

    The probe never raises: the returned dictionary always carries the
    ``healthy`` flag so the UI can render the outcome.
    """
    path = health_path if health_path.startswith("/") else f"/{health_path}"
    url = f"http://127.0.0.1:{port}{path}"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(url)
        return {
            "healthy": response.status_code < 400,
            "status_code": response.status_code,
            "url": url,
            "detail": response.text[:500],
        }
    except Exception as exc:
        return {
            "healthy": False,
            "status_code": None,
            "url": url,
            "detail": str(exc)[:500],
        }

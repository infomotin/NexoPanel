"""Rust toolchain detection and Rust component lifecycle management.

NexoPanel can compile a Rust crate that ships alongside a hosted application
(typically a Laravel site) and supervise the resulting binary with systemd.
Every Rust-specific decision lives in this module so the API layer stays
thin and the security rules are enforced in exactly one place:

* the toolchain must be reachable by the *site* runtime user, not only by
  root, otherwise a site's crate can never be compiled;
* a crate build executes arbitrary code (``build.rs``, proc macros), so it is
  never run as root - the privileged daemon drops to the site's user first;
* every path used by a build is confined to the website's own root.
"""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from app.services.executor import NodeExecutor

# System-wide rustup installation (see scripts/install.sh / the panel's
# "Rust Runtimes" page). The shims in /usr/local/bin export these variables so
# the toolchain resolves without a login shell.
SYSTEM_RUSTUP_HOME = "/usr/local/rustup"
SYSTEM_CARGO_HOME = "/usr/local/cargo"

# Directories searched for the toolchain binaries, most specific first.
SYSTEM_BIN_DIRS = ("/usr/local/bin", "/usr/bin", "/opt/cargo/bin")
USER_CARGO_HOME_DIRS = ("/usr/local/cargo", "/opt/cargo", "/root/.cargo", "/home/nexopanel/.cargo")

# Workspace directory (relative to the website root) holding the per-site
# cargo home, target directory and build home.
WORKSPACE_DIRNAME = ".nexopanel"

_CRATE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_PACKAGE_NAME_RE = re.compile(r'^\s*name\s*=\s*"([^"]+)"', re.MULTILINE)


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


def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def _find_binary(name: str) -> str | None:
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
    rustc_path = _find_binary("rustc")
    cargo_path = _find_binary("cargo")
    rustup_path = _find_binary("rustup")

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
    args = [
        "/usr/bin/setpriv",
        f"--reuid={user}",
        f"--regid={group}",
        "--init-groups",
        "--",
        cargo_path,
        "build",
    ]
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


def render_rust_unit(
    *,
    domain: str,
    binary_path: str,
    working_dir: str,
    user: str,
    group: str,
    cargo_home: str,
    target_dir: str,
    rustup_home: str = SYSTEM_RUSTUP_HOME,
) -> str:
    """Render the systemd unit supervising a site's Rust binary."""
    return (
        "[Unit]\n"
        f"Description=NexoPanel Rust component for {domain}\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"User={user}\n"
        f"Group={group}\n"
        f"WorkingDirectory={working_dir}\n"
        f"Environment=CARGO_HOME={cargo_home}\n"
        f"Environment=CARGO_TARGET_DIR={target_dir}\n"
        f"Environment=RUSTUP_HOME={rustup_home}\n"
        f"ExecStart={binary_path}\n"
        "Restart=always\n"
        "RestartSec=5\n"
        "NoNewPrivileges=true\n"
        "PrivateTmp=true\n"
        "ProtectSystem=full\n"
        "ProtectHome=true\n"
        f"ReadWritePaths={target_dir}\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )

"""Static detection of deployment application stacks.

The scanner deliberately only reads manifest files.  It never imports project
code, evaluates package metadata, or runs a detected build/start command.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.services.deployment_schemas import (
    LARAVEL_CACHE_STORES,
    LARAVEL_QUEUE_CONNECTIONS,
    LARAVEL_SESSION_DRIVERS,
    canonical_deployment_secret_names,
    validate_deployment_command,
    validate_deployment_document_root,
)

__all__ = [
    "LaravelRustManifest",
    "canonical_plan_hash",
    "inspect_laravel_rust_manifest",
    "inspect_rust_manifest",
    "scan_source",
    "validate_command",
    "validate_document_root",
]

_MAX_MANIFEST_BYTES = 2 * 1024 * 1024
_IGNORED_DIRECTORIES = {
    ".cargo",
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "__pycache__",
    "node_modules",
    "target",
    "venv",
}
_NODE_VERSION_RE = re.compile(r"(?<!\d)(\d+)(?:\.(\d+))?(?:\.(\d+))?")
_PYTHON_VERSION_RE = re.compile(r"(?<!\d)(\d+)(?:\.(\d+))?(?:\.(\d+))?")
_PHP_VERSION_RE = re.compile(r"(?<!\d)(\d+)(?:\.(\d+))?(?:\.(\d+))?")
_REQUIREMENT_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9_.-]*)")
_COMMAND_RE = re.compile(r"^[A-Za-z0-9_@%+=:,./ -]+$")
_LARAVEL_RUST_CRATE = "laravel-rust"
_RUST_VERSION_RE = re.compile(r"^1\.\d+(?:\.\d+){0,2}$")
_RUST_BINARY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
#: The environment templates of a repository.  They declare the drivers the
#: application expects, so the detected plan can use the same ones.
_LARAVEL_ENV_FILES = (".env.example", ".env.sample", ".env.dist", ".env")

#: The approved Node.js release of every supported major.  The patch release is
#: the newest published Alpine image of the line, so a deployment always uses a
#: runtime that exists and still receives security updates.  A project that
#: requires an older major keeps that major; a project that requires nothing
#: uses the newest approved line.
APPROVED_NODE_RELEASES: dict[int, str] = {
    18: "18.20.8",
    20: "20.20.2",
    22: "22.23.5",
    24: "24.23.0",
    26: "26.14.0",
}
#: The Node.js line used when a project does not declare a usable version.
DEFAULT_NODE_MAJOR = 24

#: The approved PHP release of every supported minor.  The patch release is the
#: newest published CLI Alpine image of the line.
APPROVED_PHP_RELEASES: dict[str, str] = {
    "8.1": "8.1.33",
    "8.2": "8.2.29",
    "8.3": "8.3.37",
    "8.4": "8.4.28",
}

#: A version triple of a runtime release.
_Version = tuple[int, int, int]


def _neutral_laravel_options() -> dict[str, Any]:
    """The Laravel options of a plan that is not a Laravel application.

    The section is part of every plan, so the approval covers it and the
    editor always shows the same shape.  Its commands are only executed for
    the ``laravel-rust`` runtime.
    """
    return {
        "run_migrations": False,
        "optimize": True,
        "storage_link": True,
        "log_level": "info",
        "cache_store": "memory",
        "session_driver": "cookie",
        "queue_connection": "sync",
    }


def _laravel_environment_file(root: Path) -> Path | None:
    """Return the environment template of the repository, if it has one."""
    for name in _LARAVEL_ENV_FILES:
        candidate = root / name
        try:
            if candidate.is_file() and not candidate.is_symlink():
                return candidate
        except OSError:
            continue
    return None


def _read_env_assignments(path: Path) -> dict[str, str]:
    """Read the assignments of an environment file.

    Only the plain ``KEY=value`` assignments are read.  A value that refers
    to another variable, such as ``${APP_KEY}``, is kept as it is written;
    the scanner never expands a value.
    """
    values: dict[str, str] = {}
    for raw_line in _read_text(path).splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        values[key] = value
    return values


def _laravel_driver_options(
    root: Path,
    *,
    database_enabled: bool,
) -> tuple[dict[str, str], dict[str, str]]:
    """The drivers of the framework and the evidence of their detection.

    The Laravel Rust framework refuses an unknown driver while it boots, so
    the plan only carries the names the framework knows.  The drivers of the
    repository's environment template are preferred, because they are the
    ones the application was written for.  Without a template the drivers
    follow the release: a release with a database uses the shared stores of
    that database, a release without one keeps everything in the process.
    """
    environment_file = _laravel_environment_file(root)
    declared = (
        _read_env_assignments(environment_file) if environment_file is not None else {}
    )
    evidence: dict[str, str] = {}
    options: dict[str, str] = {}

    def _select(
        name: str,
        variable: str,
        allowed: tuple[str, ...],
        fallback: str,
    ) -> None:
        value = str(declared.get(variable, "")).strip()
        if value and value in allowed:
            options[name] = value
            evidence[name] = value
            return
        options[name] = fallback

    shared = "database" if database_enabled else "memory"
    _select(
        "cache_store",
        "CACHE_STORE",
        LARAVEL_CACHE_STORES,
        shared,
    )
    _select(
        "session_driver",
        "SESSION_DRIVER",
        LARAVEL_SESSION_DRIVERS,
        "database" if database_enabled else "cookie",
    )
    _select(
        "queue_connection",
        "QUEUE_CONNECTION",
        LARAVEL_QUEUE_CONNECTIONS,
        "database" if database_enabled else "sync",
    )
    if environment_file is not None:
        evidence["laravel_env_file"] = environment_file.name
    return options, evidence


@dataclass(frozen=True, slots=True)
class LaravelRustManifest:
    """Static metadata read from a root Rust package."""

    is_rust: bool
    is_laravel_rust: bool
    package_name: str
    binary_name: str
    cargo_features: tuple[str, ...]
    toolchain_version: str
    package_rust_version: str
    has_frontend: bool
    frontend_build_script: bool
    frontend_build_commands: tuple[str, ...]
    node_version: str
    has_cargo_lock: bool
    dependency_names: tuple[str, ...]
    warnings: tuple[str, ...]


def validate_command(command: str) -> str:
    """Validate and return a simple, non-shell deployment command.

    This compatibility wrapper delegates to the canonical deployment-plan
    validator so scanning and API review cannot drift apart.
    """
    if not isinstance(command, str):
        raise TypeError("command must be a string")
    if not command.strip():
        raise ValueError("command must not be empty")
    if len(command) > 512:
        raise ValueError("command is too long")
    try:
        return validate_deployment_command(command)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc


def validate_document_root(value: str) -> str:
    """Validate a relative, traversal-free POSIX document root."""
    if not isinstance(value, str):
        raise TypeError("document root must be a string")
    if not value.strip():
        raise ValueError("document root must not be empty")
    if len(value) > 1024:
        raise ValueError("document root is too long")
    try:
        normalized = validate_deployment_document_root(value)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    return normalized or "."


def canonical_plan_hash(plan: dict[str, Any]) -> str:
    """Return a stable SHA-256 digest of a deployment plan."""
    if not isinstance(plan, dict):
        raise TypeError("plan must be a dictionary")
    encoded = json.dumps(
        plan,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def scan_source(root: Path) -> dict[str, Any]:
    """Inspect *root* and return an editable deployment plan and detection data.

    The plan contains the fields consumed by the deployment API.  Detection
    metadata is returned under ``detection`` with a confidence score, warnings,
    and evidence gathered from manifests.  Unknown or conflicting manifests do
    not cause arbitrary source code to be executed.
    """
    root = Path(root)
    if not root.is_dir():
        raise ValueError("source root must be a directory")

    candidates = _find_manifests(root)
    node = _detect_node(root, candidates)
    python = _detect_python(root, candidates)
    php = _detect_php(root, candidates)
    laravel = _detect_laravel(root, candidates)
    rust = _detect_rust(root, candidates)

    detections = [
        item for item in (node, python, php, laravel, rust) if item is not None
    ]
    if laravel is not None:
        # The generic PHP detection describes the same application as the
        # Laravel detection.  The Laravel runtime is the more specific
        # runtime of that application, so it is not an alternative.
        detections = [
            item
            for item in detections
            if item is laravel or item["runtime"] != "php"
        ]
    if not detections:
        raise ValueError("could not detect a supported application runtime")
    detections.sort(key=lambda item: item["score"], reverse=True)
    selected = detections[0]
    warnings = list(selected["warnings"])
    evidence = dict(selected["evidence"])
    runtime = selected["runtime"]
    # A root package.json next to Cargo.toml is a frontend build input, not a
    # competing application runtime.  The same is true for the frontend assets
    # of a Laravel application.
    complementary_frontend = runtime in {"rust", "laravel-rust", "laravel"} and all(
        item["runtime"] == "nodejs" for item in detections[1:]
    )
    if len(detections) > 1 and not complementary_frontend:
        warnings.append("multiple runtimes were detected; the highest-confidence runtime was selected")

    plan: dict[str, Any] = {
        "runtime": runtime,
        "runtime_version": selected["runtime_version"],
        "document_root": (
            validate_document_root(selected["document_root"])
            if selected["document_root"]
            else ""
        ),
        "build_command": validate_command(selected["build_command"])
        if selected["build_command"]
        else "",
        "build_commands": list(selected.get("build_commands", [])),
        "frontend_build_commands": list(selected.get("frontend_build_commands", [])),
        "deploy_commands": list(selected.get("deploy_commands", [])),
        "start_command": validate_command(selected["start_command"]),
        "binary_name": selected.get("binary_name", ""),
        "cargo_features": list(selected.get("cargo_features", [])),
        "node_version": selected.get("node_version", ""),
        "secret_names": canonical_deployment_secret_names(
            runtime=runtime,
            database_enabled=bool(selected["database"].get("enabled")),
            environment=selected.get("environment") or {},
        ),
        "container_port": selected["container_port"],
        "health_check_path": selected["health_check_path"],
        "database": selected["database"],
        "mail": selected["mail"],
        "laravel": dict(selected.get("laravel") or _neutral_laravel_options()),
        "enable_tls": False,
        "force_https": False,
        "create_dns_record": False,
        "environment": dict(selected.get("environment") or {}),
    }

    confidence = selected["confidence"]
    if len(detections) > 1 and not complementary_frontend:
        confidence = min(confidence, 0.75)
    detection = {
        "confidence": round(confidence, 2),
        "warnings": warnings,
        "evidence": evidence,
        "detected_files": selected["detected_files"],
        "alternatives": [
            {"runtime": item["runtime"], "confidence": round(item["confidence"], 2)}
            for item in detections[1:]
        ],
    }
    return {"plan": plan, "detection": detection}


def _find_manifests(root: Path) -> dict[str, list[Path]]:
    names = {
        "package.json",
        "package-lock.json",
        "npm-shrinkwrap.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "requirements.txt",
        "requirements-dev.txt",
        "pyproject.toml",
        "Pipfile",
        "Pipfile.lock",
        "poetry.lock",
        "composer.json",
        "composer.lock",
        "Cargo.toml",
        "Cargo.lock",
        "rust-toolchain",
        "rust-toolchain.toml",
    }
    found: dict[str, list[Path]] = {}
    for candidate in _scanner_candidates(root):
        relative = candidate.relative_to(root)
        if any(part in _IGNORED_DIRECTORIES for part in relative.parts):
            continue
        if not candidate.is_file() or candidate.is_symlink():
            continue
        # Application manifests are normally in the root or an application
        # subdirectory.  Avoid walking deeply into generated source trees.
        if len(relative.parts) > 3:
            continue
        if candidate.name in names:
            found.setdefault(candidate.name, []).append(candidate)
    return found


def _scanner_candidates(root: Path) -> list[Path]:
    """List candidate files without following directory symlinks.

    ``Path.rglob`` follows directory symlinks on Python 3.11/3.12, so a
    self-referencing link inside a source tree could make the scanner walk
    forever. The explicit walk never descends into a symlink.
    """
    candidates: list[Path] = []
    pending = [Path(root)]
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as iterator:
                children = list(iterator)
        except OSError:
            continue
        for child in children:
            path = Path(child.path)
            try:
                relative = path.relative_to(root)
            except ValueError:
                continue
            candidates.append(path)
            try:
                is_directory = child.is_dir(follow_symlinks=False)
            except OSError:
                is_directory = False
            if is_directory and len(relative.parts) < 3:
                pending.append(path)
    return sorted(candidates)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        if path.stat().st_size > _MAX_MANIFEST_BYTES:
            return {}
        with path.open("rb") as handle:
            value = json.load(handle)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _read_text(path: Path) -> str:
    try:
        if path.stat().st_size > _MAX_MANIFEST_BYTES:
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _version_from_constraint(constraint: str, runtime: str) -> str | None:
    match = _NODE_VERSION_RE.search(constraint or "")
    if not match:
        return None
    major, minor, patch = match.groups()
    if runtime == "nodejs":
        return f"{major}.{minor or 0}.{patch or 0}"
    if runtime == "php":
        return f"{major}.{minor or 0}.{patch or 0}"
    return f"{major}.{minor or 0}.{patch or 0}"


def _parse_version_triple(value: str) -> _Version | None:
    """Parse a ``major.minor.patch`` version into a comparable triple."""
    match = re.fullmatch(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?", value.strip())
    if not match:
        return None
    major, minor, patch = match.groups()
    return (int(major), int(minor or 0), int(patch or 0))


def _constraint_clauses(constraint: str) -> list[list[tuple[str, _Version, bool]]]:
    """Split a version range into its alternatives and their clauses.

    The scanner only needs the lower bound of every alternative, because a
    range such as ``^20.19.0 || >=22.12.0`` accepts every version from its
    lowest accepted bound upwards.  Each clause is returned as its operator,
    its version and whether the bound is inclusive.
    """
    alternatives: list[list[tuple[str, _Version, bool]]] = []
    # Composer writes the alternatives of a range with ``|`` or ``||``; npm
    # uses ``||``.  A single pipe is not part of any operator.
    normalized = re.sub(r"(>=|<=|>|<|=|\^|~)\s+", r"\1", constraint)
    for alternative in re.split(r"\|\|?", normalized):
        alternative = alternative.strip()
        if not alternative:
            continue
        # A hyphen range such as ``8.2 - 8.6`` covers both ends.
        hyphen = re.fullmatch(
            r"(\d+(?:\.\d+){0,2})\s+-\s+(\d+(?:\.\d+){0,2})", alternative
        )
        if hyphen:
            lower = _parse_version_triple(hyphen.group(1)) or (0, 0, 0)
            upper = _parse_version_triple(hyphen.group(2)) or (0, 0, 0)
            alternatives.append(
                [
                    (">=", lower, True),
                    ("<=", upper, True),
                ]
            )
            continue
        clauses: list[tuple[str, _Version, bool]] = []
        for token in alternative.split():
            token = token.strip()
            if not token or token in {"*", "x", "X"}:
                # An unbounded alternative accepts every version.
                clauses.append((">=", (0, 0, 0), True))
                continue
            match = re.fullmatch(
                r"(>=|<=|>|<|=|\^|~)?\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?",
                token,
            )
            if not match:
                continue
            operator, major, minor, patch = match.groups()
            version = (int(major), int(minor or 0), int(patch or 0))
            if operator in {None, ""}:
                # A bare version is an exact range.  A partial version such as
                # ``20`` covers the whole major line.
                if minor is None:
                    clauses.append((">=", version, True))
                    clauses.append(("<", (version[0] + 1, 0, 0), False))
                elif patch is None:
                    clauses.append((">=", version, True))
                    clauses.append(("<", (version[0], version[1] + 1, 0), False))
                else:
                    clauses.append(("=", version, True))
                continue
            if operator == "^":
                if version[0] > 0 or version[1] == 0:
                    upper = (version[0] + 1, 0, 0)
                else:
                    upper = (version[0], version[1] + 1, 0)
                clauses.append((">=", version, True))
                clauses.append(("<", upper, False))
                continue
            if operator == "~":
                if version[1] == 0:
                    upper = (version[0] + 1, 0, 0)
                else:
                    upper = (version[0], version[1] + 1, 0)
                clauses.append((">=", version, True))
                clauses.append(("<", upper, False))
                continue
            if operator == ">":
                clauses.append((">", version, False))
                continue
            clauses.append((operator, version, True))
        if clauses:
            alternatives.append(clauses)
    return alternatives


def _constraint_lower_bound(constraint: str) -> _Version | None:
    """Return the lowest version a version range accepts.

    The alternatives of a range are joined with ``||``; a version satisfies the
    range when it satisfies one of them.  The lowest accepted version is
    therefore the lowest bound of the alternatives, not the highest.
    """
    alternatives = _constraint_clauses(constraint)
    if not alternatives:
        return None
    bounds: list[_Version] = []
    for clauses in alternatives:
        lower = (0, 0, 0)
        for operator, version, _inclusive in clauses:
            if operator == ">=":
                candidate = version
            elif operator == ">":
                candidate = (version[0], version[1], version[2] + 1)
            elif operator == "=":
                candidate = version
            else:
                continue
            if candidate > lower:
                lower = candidate
        bounds.append(lower)
    return min(bounds)


def _constraint_upper_bound(constraint: str) -> _Version | None:
    """Return the highest version a node-semver range accepts."""
    alternatives = _constraint_clauses(constraint)
    if not alternatives:
        return None
    bounds: list[_Version] = []
    for clauses in alternatives:
        upper: _Version | None = None
        for operator, version, _inclusive in clauses:
            if operator == "<":
                candidate = version
            elif operator == "<=":
                candidate = (version[0], version[1], version[2] + 1)
            else:
                continue
            if upper is None or candidate < upper:
                upper = candidate
        if upper is None:
            # One alternative is unbounded, so the whole range is unbounded.
            return None
        bounds.append(upper)
    if not bounds:
        return None
    return max(bounds)


def _version_satisfies(version: _Version, constraint: str) -> bool:
    """Return whether *version* is accepted by a node-semver range."""
    alternatives = _constraint_clauses(constraint)
    if not alternatives:
        return True
    for clauses in alternatives:
        accepted = True
        for operator, bound, _inclusive in clauses:
            if operator == ">=":
                ok = version >= bound
            elif operator == ">":
                ok = version > bound
            elif operator == "<":
                ok = version < bound
            elif operator == "<=":
                ok = version <= bound
            elif operator == "=":
                ok = version == bound
            else:
                ok = True
            if not ok:
                accepted = False
                break
        if accepted:
            return True
    return False


def _resolve_node_version(constraints: list[str]) -> str | None:
    """Return an approved Node.js release that satisfies every constraint.

    The lowest version accepted by all constraints decides the major line.  The
    approved release of that line is used, so the deployment always runs on a
    published image of a supported runtime.
    """
    usable = [item for item in constraints if item and item.strip() not in {"*", "x"}]
    if not usable:
        return APPROVED_NODE_RELEASES[DEFAULT_NODE_MAJOR]
    required: _Version | None = None
    for constraint in usable:
        lower = _constraint_lower_bound(constraint)
        if lower is None:
            continue
        if required is None or lower > required:
            required = lower
    if required is None:
        return APPROVED_NODE_RELEASES[DEFAULT_NODE_MAJOR]
    for major in sorted(APPROVED_NODE_RELEASES):
        if major < required[0]:
            continue
        candidate = _parse_version_triple(APPROVED_NODE_RELEASES[major])
        if candidate is None:
            continue
        if candidate < required:
            continue
        if all(_version_satisfies(candidate, constraint) for constraint in usable):
            return APPROVED_NODE_RELEASES[major]
    # A project that pins an exact release keeps that release.
    pinned = f"{required[0]}.{required[1]}.{required[2]}"
    if all(_version_satisfies(required, constraint) for constraint in usable):
        return pinned
    return None


def _lockfile_node_constraints(root: Path) -> list[str]:
    """Return the Node.js engine constraints declared by a lockfile.

    A lockfile pins the exact version of every dependency.  The engine
    constraints of those dependencies are therefore the version the project
    really needs; the root manifest alone often declares nothing at all.
    """
    constraints: list[str] = []
    for name in ("package-lock.json", "npm-shrinkwrap.json"):
        path = root / name
        if path.is_symlink() or not path.is_file():
            continue
        data = _read_json(path)
        packages = data.get("packages")
        if not isinstance(packages, dict):
            continue
        for entry in packages.values():
            if not isinstance(entry, dict):
                continue
            engines = entry.get("engines")
            if not isinstance(engines, dict):
                continue
            constraint = str(engines.get("node") or "").strip()
            if constraint:
                constraints.append(constraint)
        break
    return constraints


def _resolve_php_version(constraints: list[str]) -> str | None:
    """Return an approved PHP release that satisfies every constraint.

    The lowest version accepted by all constraints decides the release line.
    The approved patch release of that line is used, so a deployment always
    runs on a published image that carries the security updates of the line.
    """
    usable = [item for item in constraints if item and item.strip() not in {"*", "x"}]
    if not usable:
        return APPROVED_PHP_RELEASES.get("8.2")
    required: _Version | None = None
    for constraint in usable:
        lower = _constraint_lower_bound(constraint)
        if lower is None:
            continue
        if required is None or lower > required:
            required = lower
    if required is None:
        return APPROVED_PHP_RELEASES.get("8.2")
    line = f"{required[0]}.{required[1]}"
    approved = APPROVED_PHP_RELEASES.get(line)
    if approved is None:
        return None
    candidate = _parse_version_triple(approved)
    if candidate is None or candidate < required:
        return None
    if not all(_version_satisfies(candidate, constraint) for constraint in usable):
        # A project that pins an exact release keeps that release.
        pinned = f"{required[0]}.{required[1]}.{required[2]}"
        if all(_version_satisfies(required, constraint) for constraint in usable):
            return pinned
        return None
    return approved


def _composer_php_constraints(root: Path, files: dict[str, list[Path]]) -> list[str]:
    """Return the PHP version constraints of the locked dependencies.

    The manifest of a project declares the PHP version it was written for.
    The lockfile pins the exact dependency versions, and those dependencies
    declare the PHP version they really need.  A locked Symfony release, for
    example, requires a newer PHP than the manifest of the project.
    """
    constraints: list[str] = []
    locks = [path for path in files.get("composer.lock", []) if path.parent == root]
    if not locks:
        return constraints
    data = _read_json(locks[0])
    for section in ("packages", "packages-dev"):
        packages = data.get(section)
        if not isinstance(packages, list):
            continue
        for package in packages:
            if not isinstance(package, dict):
                continue
            require = package.get("require")
            if not isinstance(require, dict):
                continue
            constraint = str(require.get("php") or "").strip()
            if constraint:
                constraints.append(constraint)
    return constraints


def _detect_node(root: Path, files: dict[str, list[Path]]) -> dict[str, Any] | None:
    packages = [path for path in files.get("package.json", []) if path.parent == root]
    if not packages:
        return None
    package = _read_json(packages[0])
    if not package:
        return None
    scripts = package.get("scripts") if isinstance(package.get("scripts"), dict) else {}
    engines = package.get("engines") if isinstance(package.get("engines"), dict) else {}
    warnings: list[str] = []
    evidence: dict[str, Any] = {"package_json": True}

    # The root manifest rarely declares the Node.js version the project needs.
    # The lockfile pins the exact dependency versions, so the engine
    # constraints of those dependencies decide the runtime of the build.
    node_constraints = [str(engines.get("node") or "")]
    node_constraints.extend(_lockfile_node_constraints(root))
    runtime_version = _resolve_node_version(node_constraints)
    if runtime_version is None:
        runtime_version = APPROVED_NODE_RELEASES[DEFAULT_NODE_MAJOR]
        warnings.append(
            "the declared Node.js version is outside the approved runtime policy"
        )

    lock_name = next(
        (
            name
            for name in ("package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml")
            if files.get(name)
        ),
        None,
    )
    package_manager = "npm"
    if lock_name == "yarn.lock":
        package_manager = "yarn"
    elif lock_name == "pnpm-lock.yaml":
        package_manager = "pnpm"
    if lock_name:
        evidence["lockfile"] = lock_name
    evidence["package_manager"] = package_manager

    if "build" in scripts and isinstance(scripts["build"], str):
        build_command = f"{package_manager} run build"
    elif lock_name in {"package-lock.json", "npm-shrinkwrap.json"}:
        build_command = "npm ci"
    elif lock_name == "yarn.lock":
        build_command = "yarn install --frozen-lockfile"
    elif lock_name == "pnpm-lock.yaml":
        build_command = "pnpm install --frozen-lockfile"
    else:
        build_command = "npm install"
    if "start" in scripts and isinstance(scripts["start"], str):
        start_command = f"{package_manager} run start"
    elif "serve" in scripts and isinstance(scripts["serve"], str):
        start_command = f"{package_manager} run serve"
        warnings.append("the package has no start script; the serve script was used")
    else:
        start_command = f"{package_manager} start"
        warnings.append("the package has no detectable start script")

    dependencies: set[str] = set()
    for key in ("dependencies", "devDependencies", "optionalDependencies"):
        values = package.get(key)
        if isinstance(values, dict):
            dependencies.update(str(name).lower() for name in values)

    database = _infer_database(dependencies)
    mail = _infer_mail(dependencies)
    document_root = ""
    for candidate in ("public", "dist", "build"):
        if (root / candidate / "index.html").is_file():
            document_root = candidate
            evidence["document_root"] = candidate
            break

    confidence = 0.92 if lock_name else 0.86
    if "build" not in scripts:
        warnings.append("no package build script was detected")
    return {
        "runtime": "nodejs",
        "runtime_version": runtime_version,
        "document_root": document_root,
        "build_command": build_command,
        "start_command": start_command,
        "container_port": 3000,
        "health_check_path": "/",
        "database": database,
        "mail": mail,
        "confidence": confidence,
        "warnings": warnings,
        "evidence": evidence,
        "detected_files": [path.relative_to(root).as_posix() for path in packages],
        # A manifest without a start script cannot serve traffic on its own. It
        # is the frontend build input of another application runtime.
        "has_start_script": "start" in scripts or "serve" in scripts,
        "score": confidence + 0.1,
    }


def _python_requirement_names(
    root: Path,
    files: dict[str, list[Path]],
) -> tuple[set[str], list[str], str]:
    names: set[str] = set()
    detected: list[str] = []
    install_file = ""
    for filename in ("requirements.txt", "requirements-dev.txt"):
        for path in files.get(filename, []):
            # Only a manifest of the project root describes the application.
            # A requirements file of a subdirectory belongs to a helper or a
            # test fixture of the repository, not to the deployed service.
            if path.parent != root:
                continue
            text = _read_text(path)
            if text:
                detected.append(path.relative_to(root).as_posix())
                if not install_file:
                    install_file = path.relative_to(root).as_posix()
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line or line.startswith(("#", "-")):
                    continue
                match = _REQUIREMENT_NAME_RE.match(line)
                if match:
                    names.add(re.split(r"[<>=!~;\[]", match.group(1), maxsplit=1)[0].lower())
    for path in files.get("Pipfile", []):
        if path.parent != root:
            continue
        detected.append(path.relative_to(root).as_posix())
        try:
            data = _read_toml(path)
        except (OSError, tomllib.TOMLDecodeError):
            continue
        for section in ("packages", "dev-packages"):
            values = data.get(section, {})
            if isinstance(values, dict):
                names.update(str(name).lower() for name in values)
    return names, detected, install_file


def _read_toml(path: Path) -> dict[str, Any]:
    if path.stat().st_size > _MAX_MANIFEST_BYTES:
        return {}
    with path.open("rb") as handle:
        value = tomllib.load(handle)
    return value if isinstance(value, dict) else {}


def _detect_python(root: Path, files: dict[str, list[Path]]) -> dict[str, Any] | None:
    detected: list[str] = []
    dependencies: set[str] = set()
    runtime_version = "3.11.0"
    warnings: list[str] = []
    evidence: dict[str, Any] = {}

    pyprojects = [path for path in files.get("pyproject.toml", []) if path.parent == root]
    if pyprojects:
        detected.append(pyprojects[0].relative_to(root).as_posix())
        try:
            data = _read_toml(pyprojects[0])
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
            warnings.append("pyproject.toml could not be parsed")
        project = data.get("project", {}) if isinstance(data.get("project"), dict) else {}
        requires_python = project.get("requires-python")
        if isinstance(requires_python, str):
            version = _version_from_constraint(requires_python, "python")
            if version:
                runtime_version = version
        project_dependencies = project.get("dependencies", [])
        if isinstance(project_dependencies, list):
            for dependency in project_dependencies:
                match = _REQUIREMENT_NAME_RE.match(str(dependency))
                if match:
                    dependencies.add(match.group(1).lower())
        poetry = data.get("tool", {}).get("poetry", {}) if isinstance(data.get("tool"), dict) else {}
        if isinstance(poetry, dict) and isinstance(poetry.get("dependencies"), dict):
            dependencies.update(str(name).lower() for name in poetry["dependencies"])

    requirement_names, requirement_files, requirements_install_file = _python_requirement_names(
        root, files
    )
    dependencies.update(requirement_names)
    detected.extend(requirement_files)
    if not pyprojects and not requirement_files:
        return None

    evidence["python_manifest"] = True
    if requirement_files:
        evidence["requirements"] = sorted(set(requirement_files))

    framework = ""
    if "flask" in dependencies:
        framework = "flask"
    elif "django" in dependencies:
        framework = "django"
    elif "fastapi" in dependencies:
        framework = "fastapi"
    if framework:
        evidence["framework"] = framework

    has_requirements = bool(requirements_install_file)
    build_command = (
        f"pip install -r {requirements_install_file}"
        if has_requirements
        else "pip install ."
    )
    if framework == "fastapi":
        start_command = "uvicorn main:app --host 0.0.0.0 --port 8000"
    elif framework == "django":
        start_command = "gunicorn config.wsgi:application --bind 0.0.0.0:8000"
    elif framework == "flask" or "gunicorn" in dependencies:
        start_command = "gunicorn app:app --bind 0.0.0.0:8000"
    elif "uvicorn" in dependencies:
        start_command = "uvicorn main:app --host 0.0.0.0 --port 8000"
    else:
        start_command = "python main.py"
        warnings.append("no recognized Python web server or application entrypoint was detected")
    if framework == "fastapi" and "uvicorn" not in dependencies:
        warnings.append("FastAPI was detected but uvicorn was not listed as a dependency")
    if framework in {"flask", "django"} and "gunicorn" not in dependencies:
        warnings.append(f"{framework} was detected but gunicorn was not listed as a dependency")

    document_root = ""
    for candidate in ("public", "static", "templates"):
        if (root / candidate).is_dir():
            evidence.setdefault("static_directories", []).append(candidate)

    confidence = 0.9 if framework else 0.72
    return {
        "runtime": "python",
        "runtime_version": runtime_version,
        "document_root": document_root,
        "build_command": build_command,
        "start_command": start_command,
        "container_port": 8000,
        "health_check_path": "/",
        "database": _infer_database(dependencies),
        "mail": _infer_mail(dependencies),
        "confidence": confidence,
        "warnings": warnings,
        "evidence": evidence,
        "detected_files": sorted(set(detected)),
        "score": confidence + 0.1,
    }


def _detect_php(root: Path, files: dict[str, list[Path]]) -> dict[str, Any] | None:
    composers = [path for path in files.get("composer.json", []) if path.parent == root]
    if not composers:
        return None
    data = _read_json(composers[0])
    if not data:
        return None
    require = data.get("require") if isinstance(data.get("require"), dict) else {}
    constraints = require.get("php")
    runtime_version = "8.2.0"
    if isinstance(constraints, str):
        version = _version_from_constraint(constraints, "php")
        if version:
            runtime_version = version
    config = data.get("config") if isinstance(data.get("config"), dict) else {}
    platform = config.get("platform") if isinstance(config.get("platform"), dict) else {}
    if isinstance(platform.get("php"), str):
        version = _version_from_constraint(platform["php"], "php")
        if version:
            runtime_version = version

    dependencies = {str(name).lower() for name in require if str(name).lower() != "php"}
    detected = [composers[0].relative_to(root).as_posix()]
    if files.get("composer.lock"):
        detected.append("composer.lock")
    document_root = "public" if (root / "public").is_dir() else ""
    evidence: dict[str, Any] = {"composer_json": True, "document_root": document_root}
    warnings: list[str] = []
    if not document_root:
        warnings.append("no public directory was detected")
    return {
        "runtime": "php",
        "runtime_version": runtime_version,
        "document_root": document_root,
        "build_command": "composer install --no-dev --optimize-autoloader",
        "start_command": "php -S 0.0.0.0:8000 -t public" if document_root == "public" else "php -S 0.0.0.0:8000",
        "container_port": 8000,
        "health_check_path": "/",
        "database": _infer_database(dependencies),
        "mail": _infer_mail(dependencies),
        "confidence": 0.88,
        "warnings": warnings,
        "evidence": evidence,
        "detected_files": detected,
        "score": 0.98,
    }


def _laravel_framework_version(data: dict[str, Any]) -> str:
    """Return the Laravel framework constraint of a Composer manifest."""
    for key in ("require", "require-dev"):
        section = data.get(key)
        if not isinstance(section, dict):
            continue
        for name, constraint in section.items():
            if str(name).lower() == "laravel/framework":
                return str(constraint)
    return ""


def _detect_laravel(root: Path, files: dict[str, list[Path]]) -> dict[str, Any] | None:
    """Detect a Laravel application.

    A Laravel project is a PHP application whose HTTP entry point is the
    front controller of its ``public`` directory.  A ``package.json`` beside
    it describes the frontend asset build and is not a second application
    runtime, so the PHP application is the runtime of the deployment.
    """
    composers = [path for path in files.get("composer.json", []) if path.parent == root]
    if not composers:
        return None
    data = _read_json(composers[0])
    if not data:
        return None
    framework = _laravel_framework_version(data)
    if not framework:
        return None
    document_root = "public" if (root / "public").is_dir() else ""
    if not document_root:
        return None

    require = data.get("require") if isinstance(data.get("require"), dict) else {}
    php_constraints: list[str] = []
    constraints = require.get("php")
    if isinstance(constraints, str) and constraints.strip():
        php_constraints.append(constraints)
    config = data.get("config") if isinstance(data.get("config"), dict) else {}
    platform = config.get("platform") if isinstance(config.get("platform"), dict) else {}
    if isinstance(platform.get("php"), str) and platform["php"].strip():
        php_constraints.append(platform["php"])
    # The locked dependencies decide the PHP version the application really
    # needs; the manifest of the project only declares what it was written for.
    php_constraints.extend(_composer_php_constraints(root, files))
    runtime_version = _resolve_php_version(php_constraints)
    warnings: list[str] = []
    if runtime_version is None:
        runtime_version = "8.2.0"
        warnings.append(
            "the PHP version of the locked dependencies is outside the approved runtime policy"
        )

    dependencies = {str(name).lower() for name in require if str(name).lower() != "php"}
    detected = [composers[0].relative_to(root).as_posix()]
    if files.get("composer.lock"):
        detected.append("composer.lock")

    evidence: dict[str, Any] = {
        "composer_json": True,
        "document_root": document_root,
        "laravel_framework": framework,
    }

    frontend_commands, node_version, has_frontend, has_build_script, frontend_warnings = (
        _rust_frontend_metadata(root)
    )
    warnings.extend(frontend_warnings)
    if has_frontend:
        evidence["frontend_build"] = has_build_script

    environment = {
        "LOG_CHANNEL": "stderr",
        "LOG_LEVEL": "info",
        "CACHE_STORE": "file",
        "SESSION_DRIVER": "file",
        "QUEUE_CONNECTION": "sync",
    }

    return {
        "runtime": "laravel",
        "runtime_version": runtime_version,
        "document_root": document_root,
        "build_command": (
            "composer install --no-dev --no-interaction --prefer-dist "
            "--optimize-autoloader"
        ),
        "build_commands": [],
        "frontend_build_commands": frontend_commands,
        "deploy_commands": [],
        "start_command": (
            "php -S 0.0.0.0:8000 -t public /app/nexopanel-router.php"
        ),
        "node_version": node_version,
        "container_port": 8000,
        "health_check_path": "/",
        "database": _infer_database(dependencies),
        "mail": _infer_mail(dependencies),
        "environment": environment,
        "confidence": 0.94,
        "warnings": warnings,
        "evidence": evidence,
        "detected_files": detected,
        "score": 1.04,
    }


def inspect_rust_manifest(root: Path) -> LaravelRustManifest:
    """Inspect a root Cargo package without executing the project.

    A root ``Cargo.toml`` identifies a Rust application. The Laravel Rust
    runtime is identified by the ``laravel-rust`` dependency (including a
    renamed dependency whose ``package`` is ``laravel-rust``). Cargo features
    are resolved only from dependency features and default-enabled project
    features; no project code or Cargo command is executed.
    """
    root_path = Path(root)
    cargo_path = root_path / "Cargo.toml"
    if not cargo_path.is_file() or cargo_path.is_symlink():
        return _empty_rust_manifest()
    try:
        data = _read_toml(cargo_path)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError("Cargo.toml could not be parsed") from exc

    package = data.get("package") if isinstance(data.get("package"), dict) else {}
    workspace = data.get("workspace") if isinstance(data.get("workspace"), dict) else {}
    workspace_package = (
        workspace.get("package") if isinstance(workspace.get("package"), dict) else {}
    )
    package_name = str(package.get("name", "") or workspace_package.get("name", "")).strip()

    laravel_dependency = _find_laravel_rust_dependency(data)
    laravel_active = (
        laravel_dependency is not None
        and _laravel_dependency_is_active(data, laravel_dependency[0], laravel_dependency[1])
    )
    is_laravel_rust = laravel_active
    binary_name = _rust_binary_name(
        data,
        root_path,
        package_name=package_name,
        is_laravel_rust=is_laravel_rust,
    )
    cargo_features = (
        _effective_laravel_rust_features(data, laravel_dependency)
        if laravel_active
        else []
    )
    dependency_names = _cargo_dependency_names(data)

    package_rust_version = str(package.get("rust-version", "")).strip()
    if package_rust_version and not _RUST_VERSION_RE.fullmatch(package_rust_version):
        raise ValueError("Cargo.toml contains an invalid rust-version value")

    toolchain_version = _rust_toolchain_version(root_path)
    if is_laravel_rust:
        selected_version = (
            toolchain_version
            if toolchain_version != "stable"
            else package_rust_version
        )
        if selected_version:
            version_parts = tuple(int(part) for part in selected_version.split("."))
            if version_parts < (1, 99):
                raise ValueError("Laravel Rust requires Rust 1.99 or later")
    if toolchain_version != "stable" and package_rust_version:
        toolchain_parts = tuple(int(part) for part in toolchain_version.split("."))
        package_parts = tuple(int(part) for part in package_rust_version.split("."))
        if toolchain_parts < package_parts:
            raise ValueError(
                "The pinned Rust toolchain is older than the package rust-version requirement"
            )

    frontend_commands, node_version, has_frontend, frontend_build_script, warnings = (
        _rust_frontend_metadata(root_path)
    )
    cargo_lock_path = root_path / "Cargo.lock"
    has_cargo_lock = cargo_lock_path.is_file() and not cargo_lock_path.is_symlink()

    return LaravelRustManifest(
        is_rust=True,
        is_laravel_rust=is_laravel_rust,
        package_name=package_name,
        binary_name=binary_name,
        cargo_features=tuple(cargo_features),
        toolchain_version=toolchain_version,
        package_rust_version=package_rust_version,
        has_frontend=has_frontend,
        frontend_build_script=frontend_build_script,
        frontend_build_commands=tuple(frontend_commands),
        node_version=node_version,
        has_cargo_lock=has_cargo_lock,
        dependency_names=dependency_names,
        warnings=tuple(warnings),
    )


def inspect_laravel_rust_manifest(root: Path) -> LaravelRustManifest:
    """Compatibility wrapper for callers interested in Laravel Rust metadata."""
    return inspect_rust_manifest(root)


def _empty_rust_manifest() -> LaravelRustManifest:
    return LaravelRustManifest(
        is_rust=False,
        is_laravel_rust=False,
        package_name="",
        binary_name="",
        cargo_features=(),
        toolchain_version="stable",
        package_rust_version="",
        has_frontend=False,
        frontend_build_script=False,
        frontend_build_commands=(),
        node_version="",
        has_cargo_lock=False,
        dependency_names=(),
        warnings=(),
    )


def _rust_binary_name(
    data: dict[str, Any],
    root: Path,
    *,
    package_name: str,
    is_laravel_rust: bool,
) -> str:
    """Choose the binary produced by the approved Cargo build.

    Laravel Rust deliberately follows the documented Cargo package name. A
    generic Rust package uses Cargo's ``default-run`` target, then a binary
    built from ``src/main.rs``, then its only explicit binary.
    """
    package = data.get("package") if isinstance(data.get("package"), dict) else {}
    if is_laravel_rust:
        if not package_name:
            raise ValueError("The Laravel Rust package must declare a package name")
        binary_name = package_name
    else:
        default_run = str(package.get("default-run", "")).strip()
        explicit_bins: list[tuple[str, str]] = []
        raw_bins = data.get("bin") if isinstance(data.get("bin"), list) else []
        for entry in raw_bins:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name", "")).strip()
            path = str(entry.get("path", "")).strip()
            if name:
                explicit_bins.append((name, path))
        binary_name = default_run
        if not binary_name:
            main_bins = [
                name for name, path in explicit_bins if path in {"", "src/main.rs"}
            ]
            if main_bins:
                binary_name = main_bins[0]
            elif not explicit_bins and (root / "src" / "main.rs").is_file():
                binary_name = package_name
            elif len(explicit_bins) == 1:
                binary_name = explicit_bins[0][0]
        if not binary_name:
            raise ValueError(
                "The Rust package does not identify one runnable binary; set default-run in Cargo.toml"
            )
    if not _RUST_BINARY_RE.fullmatch(binary_name):
        raise ValueError("The Rust package does not declare a valid binary name")
    return binary_name


def _rust_toolchain_version(root: Path) -> str:
    """Read the repository-pinned Rust channel without executing rustup."""
    toml_path = root / "rust-toolchain.toml"
    plain_path = root / "rust-toolchain"
    channel = ""
    if toml_path.is_file() and not toml_path.is_symlink():
        try:
            toolchain_data = _read_toml(toml_path)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ValueError("rust-toolchain.toml could not be parsed") from exc
        toolchain = (
            toolchain_data.get("toolchain")
            if isinstance(toolchain_data.get("toolchain"), dict)
            else {}
        )
        channel = str(toolchain.get("channel", "")).strip()
    elif plain_path.is_file() and not plain_path.is_symlink():
        channel = _read_text(plain_path).strip()
    if not channel:
        return "stable"
    if channel == "stable":
        return "stable"
    if _RUST_VERSION_RE.fullmatch(channel):
        return channel
    raise ValueError("Rust deployments require a stable or numeric Rust toolchain")


def _cargo_dependency_names(data: dict[str, Any]) -> tuple[str, ...]:
    names: set[str] = set()
    for section in _dependency_tables(data):
        for key, value in section.items():
            normalized = str(key).lower().replace("_", "-")
            if isinstance(value, dict):
                package = str(value.get("package", "")).lower().replace("_", "-")
                if package:
                    normalized = package
            names.add(normalized)
    return tuple(sorted(names))


def _dependency_tables(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return every dependency table that applies to the root package.

    Cargo allows dependencies to be declared for a specific target (for
    example ``[target.'cfg(unix)'.dependencies]``). Those dependencies are
    part of the default build on the matching platform, so the scanner has
    to inspect them as well.
    """
    tables: list[dict[str, Any]] = []
    for section_name in ("dependencies", "dev-dependencies", "build-dependencies"):
        section = data.get(section_name)
        if isinstance(section, dict):
            tables.append(section)
    target_section = data.get("target")
    if isinstance(target_section, dict):
        for target in target_section.values():
            if not isinstance(target, dict):
                continue
            for section_name in ("dependencies", "dev-dependencies", "build-dependencies"):
                section = target.get(section_name)
                if isinstance(section, dict):
                    tables.append(section)
    return tables


def _find_laravel_rust_dependency(
    data: dict[str, Any],
) -> tuple[str, dict[str, Any]] | None:
    """Return the dependency alias and table for the Laravel Rust crate.

    Only the root package's own dependency tables are inspected. A workspace
    dependency is inherited through ``{ workspace = true }``; a workspace
    entry that the root package never references does not turn the root
    package into a Laravel Rust application.
    """
    workspace = data.get("workspace") if isinstance(data.get("workspace"), dict) else {}
    workspace_dependencies = (
        workspace.get("dependencies")
        if isinstance(workspace.get("dependencies"), dict)
        else {}
    )
    for section in _dependency_tables(data):
        for key, value in section.items():
            table = value if isinstance(value, dict) else {}
            normalized_key = str(key).lower().replace("_", "-")
            package_name = str(table.get("package", "")).lower().replace("_", "-")
            if table.get("workspace"):
                inherited = workspace_dependencies.get(key)
                if not isinstance(inherited, dict):
                    continue
                inherited_package = (
                    str(inherited.get("package", "")).lower().replace("_", "-")
                )
                if (
                    normalized_key != _LARAVEL_RUST_CRATE
                    and inherited_package != _LARAVEL_RUST_CRATE
                ):
                    continue
                merged = dict(inherited)
                for field, item in table.items():
                    if field == "workspace":
                        continue
                    merged[field] = item
                return str(key), merged
            if normalized_key == _LARAVEL_RUST_CRATE or package_name == _LARAVEL_RUST_CRATE:
                return str(key), table
    return None


def _enabled_project_features(data: dict[str, Any]) -> set[str]:
    """Return the project features enabled by the default Cargo build."""
    project_features = data.get("features") if isinstance(data.get("features"), dict) else {}
    raw_default_features = project_features.get("default")
    default_features = [
        str(item)
        for item in (raw_default_features if isinstance(raw_default_features, list) else [])
        if isinstance(item, str)
    ]
    enabled: set[str] = set()
    pending = list(default_features)
    while pending:
        feature_name = pending.pop()
        if feature_name == "default" or feature_name in enabled:
            continue
        enabled.add(feature_name)
        values = project_features.get(feature_name)
        if not isinstance(values, list):
            continue
        for value in values:
            if not isinstance(value, str):
                continue
            normalized = value.lower().replace("_", "-")
            if normalized.startswith("dep:") or "/" in value:
                continue
            if value in project_features:
                pending.append(value)
    return enabled


def _laravel_dependency_is_active(
    data: dict[str, Any],
    alias: str,
    dependency: dict[str, Any],
) -> bool:
    """Return whether the Laravel Rust dependency is part of the default build.

    A non-optional dependency is always compiled. An optional dependency is
    only compiled when a default-enabled project feature activates it, either
    through ``dep:<alias>`` or through a ``<alias>/<feature>`` edge. The weak
    ``<alias>?/<feature>`` syntax never activates the dependency itself.
    """
    if not dependency.get("optional"):
        return True
    project_features = data.get("features") if isinstance(data.get("features"), dict) else {}
    normalized_alias = alias.lower().replace("_", "-")
    for feature_name in _enabled_project_features(data):
        feature_values = project_features.get(feature_name)
        if not isinstance(feature_values, list):
            continue
        for feature_value in feature_values:
            if not isinstance(feature_value, str):
                continue
            normalized = feature_value.lower().replace("_", "-")
            if normalized in {f"dep:{normalized_alias}", normalized_alias}:
                return True
            if normalized.startswith(f"{normalized_alias}/"):
                return True
    return False


def _effective_laravel_rust_features(
    data: dict[str, Any],
    laravel_dependency: tuple[str, dict[str, Any]] | None,
) -> list[str]:
    """Resolve the Laravel Rust features enabled by the default Cargo build.

    Cargo features can be enabled directly on the dependency or through the
    project's default feature graph. The scanner records both kinds in the
    review plan so the operator can see exactly which database/cache/queue
    drivers the default build contains. No Cargo command is executed.
    """
    if laravel_dependency is None:
        return []
    alias, dependency = laravel_dependency
    features: set[str] = set()
    optional = bool(dependency.get("optional"))
    raw_dependency_features = dependency.get("features")
    dependency_feature_values = {
        str(item)
        for item in (raw_dependency_features if isinstance(raw_dependency_features, list) else [])
        if isinstance(item, str)
    }

    project_features = data.get("features") if isinstance(data.get("features"), dict) else {}
    enabled_project_features = _enabled_project_features(data)

    features.update(enabled_project_features)

    normalized_alias = alias.lower().replace("_", "-")
    dependency_activated = not optional
    weak_dependency_features: set[str] = set()
    for feature_name in enabled_project_features:
        feature_values = project_features.get(feature_name)
        if not isinstance(feature_values, list):
            continue
        for feature_value in feature_values:
            if not isinstance(feature_value, str):
                continue
            normalized = feature_value.lower().replace("_", "-")
            if normalized in {f"dep:{normalized_alias}", normalized_alias}:
                dependency_activated = True
            prefix = f"{normalized_alias}/"
            weak_prefix = f"{normalized_alias}?/"
            if normalized.startswith(prefix):
                dependency_activated = True
                features.add(normalized.removeprefix(prefix))
            elif normalized.startswith(weak_prefix):
                # Cargo's weak dependency-feature syntax enables a dependency
                # feature only when the dependency is activated elsewhere.
                weak_dependency_features.add(normalized.removeprefix(weak_prefix))

    # A non-optional dependency always contributes its declared features. An
    # optional dependency contributes them only after a default-enabled
    # project feature activates that dependency.
    if not optional or dependency_activated:
        features.update(dependency_feature_values)
        features.update(weak_dependency_features)
    return sorted(features)


def _rust_frontend_metadata(
    root: Path,
) -> tuple[list[str], str, bool, bool, list[str]]:
    package_json_path = root / "package.json"
    if not package_json_path.is_file() or package_json_path.is_symlink():
        return [], "", False, False, []

    package_json = _read_json(package_json_path)
    scripts = package_json.get("scripts") if isinstance(package_json.get("scripts"), dict) else {}
    engines = package_json.get("engines") if isinstance(package_json.get("engines"), dict) else {}
    node_constraints = [str(engines.get("node") or "")]
    node_constraints.extend(_lockfile_node_constraints(root))
    node_version = _resolve_node_version(node_constraints) or APPROVED_NODE_RELEASES[DEFAULT_NODE_MAJOR]
    warnings: list[str] = []

    if (root / "package-lock.json").is_file() or (root / "npm-shrinkwrap.json").is_file():
        manager = "npm"
        install_command = "npm ci --audit=false --fund=false"
    elif (root / "yarn.lock").is_file():
        manager = "yarn"
        install_command = "corepack yarn install --frozen-lockfile"
    elif (root / "pnpm-lock.yaml").is_file():
        manager = "pnpm"
        install_command = "corepack pnpm install --frozen-lockfile"
    else:
        manager = "npm"
        install_command = "npm install --audit=false --fund=false"
        warnings.append(
            "package.json has no supported lockfile; the frontend build will use npm install"
        )

    commands = [install_command]
    frontend_build_script = isinstance(scripts.get("build"), str)
    if frontend_build_script:
        if manager == "npm":
            commands.append("npm run build")
        elif manager == "yarn":
            commands.append("corepack yarn build")
        else:
            commands.append("corepack pnpm build")
    else:
        warnings.append("package.json has no build script; frontend assets will not be built")
    return commands, node_version, True, frontend_build_script, warnings


def _detect_rust(root: Path, files: dict[str, list[Path]]) -> dict[str, Any] | None:
    manifest = inspect_rust_manifest(root)
    if not manifest.is_rust:
        return None

    warnings: list[str] = list(manifest.warnings)
    evidence: dict[str, Any] = {
        "cargo_manifest": True,
        "binary_name": manifest.binary_name,
    }
    detected_files = ["Cargo.toml"]
    if manifest.has_cargo_lock:
        evidence["cargo_lock"] = True
        detected_files.append("Cargo.lock")
    else:
        warnings.append(
            "Cargo.lock is missing; commit it to make Cargo dependency caching reproducible"
        )
    if manifest.toolchain_version == "stable":
        evidence["rust_toolchain"] = "stable"
        warnings.append(
            "The repository does not pin a Rust toolchain; the current stable release will be used"
        )
    else:
        evidence["rust_toolchain"] = manifest.toolchain_version
        if (Path(root) / "rust-toolchain.toml").is_file():
            detected_files.append("rust-toolchain.toml")
        elif (Path(root) / "rust-toolchain").is_file():
            detected_files.append("rust-toolchain")
    if manifest.has_frontend:
        evidence["frontend_manifest"] = True
        evidence["node_version"] = manifest.node_version
        if manifest.frontend_build_script:
            evidence["frontend_build_script"] = True

    database = {"enabled": False, "engine": "mariadb"}
    deploy_commands: list[str] = []
    laravel_options = _neutral_laravel_options()
    if manifest.is_laravel_rust:
        runtime = "laravel-rust"
        confidence = 0.97
        evidence["laravel_rust_dependency"] = True
        evidence["cargo_features"] = list(manifest.cargo_features)
        health_check_path = "/up"

        mysql_enabled = "database-mysql" in manifest.cargo_features
        postgres_enabled = "database-postgres" in manifest.cargo_features
        if mysql_enabled and postgres_enabled:
            warnings.append(
                "both database-mysql and database-postgres are enabled; PostgreSQL will be selected"
            )
        if postgres_enabled:
            database = {"enabled": True, "engine": "postgresql"}
        elif mysql_enabled:
            database = {"enabled": True, "engine": "mariadb"}
        if "redis" in manifest.cargo_features:
            warnings.append(
                "the redis Cargo feature needs a separately managed Redis endpoint; "
                "configure REDIS_URL as a secret if the application uses the Redis cache"
            )
        if "sqs" in manifest.cargo_features:
            warnings.append(
                "the sqs Cargo feature needs a separately managed queue; "
                "NexoPanel does not provision SQS for this deployment"
            )
        if database["enabled"]:
            deploy_commands = [
                f"/app/bin/{manifest.binary_name} migrate --force"
            ]
            # The migrations of the framework only run when the release has
            # a database to migrate.
            laravel_options["run_migrations"] = True
        # The framework refuses an unknown driver while it boots, so the
        # drivers of the plan are the ones of the repository's environment
        # template, or the ones that match the release.
        driver_options, driver_evidence = _laravel_driver_options(
            root,
            database_enabled=bool(database["enabled"]),
        )
        laravel_options.update(driver_options)
        evidence.update(driver_evidence)
        if "laravel_env_file" in driver_evidence:
            detected_files.append(driver_evidence["laravel_env_file"])
    else:
        runtime = "rust"
        confidence = 0.93
        health_check_path = "/"
        database = _infer_rust_database(set(manifest.dependency_names))
        warnings.append(
            "Generic Rust applications must expose the configured health path themselves"
        )

    return {
        "runtime": runtime,
        "runtime_version": manifest.toolchain_version,
        "document_root": "",
        "build_command": "",
        "build_commands": ["cargo build --release"],
        "frontend_build_commands": list(manifest.frontend_build_commands),
        "deploy_commands": deploy_commands,
        "start_command": f"/app/bin/{manifest.binary_name}",
        "binary_name": manifest.binary_name,
        "cargo_features": list(manifest.cargo_features),
        "node_version": manifest.node_version,
        "container_port": 3000,
        "health_check_path": health_check_path,
        "database": database,
        "mail": _infer_rust_mail(set(manifest.dependency_names)),
        "laravel": laravel_options,
        "confidence": confidence,
        "warnings": warnings,
        "evidence": evidence,
        "detected_files": detected_files,
        "score": confidence + 0.25,
    }


def _has_dependency(dependencies: set[str], marker: str) -> bool:
    return marker in dependencies or any(
        dependency.startswith(f"{marker}/") for dependency in dependencies
    )


def _infer_database(dependencies: set[str]) -> dict[str, Any]:
    postgres_markers = {
        "psycopg",
        "psycopg2",
        "psycopg2-binary",
        "psycopg3",
        "asyncpg",
        "pg",
        "pg8000",
        "pdo_pgsql",
        "pdo-pgsql",
        "@vercel/postgres",
    }
    maria_markers = {
        "mysql",
        "mysql2",
        "mysqlclient",
        "mysql-connector-python",
        "pymysql",
        "aiomysql",
        "asyncmy",
        "mariadb",
        "pdo_mysql",
        "pdo-mysql",
    }
    if any(_has_dependency(dependencies, marker) for marker in postgres_markers):
        return {"enabled": True, "engine": "postgresql"}
    if any(_has_dependency(dependencies, marker) for marker in maria_markers):
        return {"enabled": True, "engine": "mariadb"}
    return {"enabled": False, "engine": "mariadb"}


def _infer_rust_database(dependencies: set[str]) -> dict[str, Any]:
    postgres_markers = {"sqlx", "postgres", "tokio-postgres", "diesel"}
    maria_markers = {"mysql", "mysql_async", "mysql-common"}
    if any(_has_dependency(dependencies, marker) for marker in postgres_markers):
        return {"enabled": True, "engine": "postgresql"}
    if any(_has_dependency(dependencies, marker) for marker in maria_markers):
        return {"enabled": True, "engine": "mariadb"}
    return {"enabled": False, "engine": "mariadb"}


def _infer_rust_mail(dependencies: set[str]) -> dict[str, Any]:
    smtp_markers = {"lettre", "mailer", "sendmail", "aws-sdk-ses", "aws-sdk-sesv2"}
    if any(_has_dependency(dependencies, marker) for marker in smtp_markers):
        return {
            "enabled": False,
            "mode": "smtp",
            "host": "",
            "port": 587,
            "username": "",
        }
    return {
        "enabled": False,
        "mode": "local",
        "host": "",
        "port": 25,
        "username": "",
    }


def _infer_mail(dependencies: set[str]) -> dict[str, Any]:
    smtp_markers = {
        "smtplib",
        "sendmail",
        "sendgrid",
        "mailgun",
        "postmark",
        "ses",
        "boto3",
        "nodemailer",
        "symfony/mailer",
        "symfony-mailer",
        "swiftmailer",
        "phpmailer",
    }
    if any(_has_dependency(dependencies, marker) for marker in smtp_markers):
        # The endpoint and credentials cannot be inferred safely. Keep the
        # deployment editable and require the operator to select SMTP and
        # provide the relay details during review.
        return {
            "enabled": False,
            "mode": "smtp",
            "host": "",
            "port": 587,
            "username": "",
        }
    return {
        "enabled": False,
        "mode": "local",
        "host": "",
        "port": 25,
        "username": "",
    }

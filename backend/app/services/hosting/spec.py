"""The declarative description of a hosted application.

The classes in this module are the only thing the renderers and the
provisioner work with.  They are plain data containers without any host
access, which keeps the configuration generation testable and makes the
transition between "what the operator asked for" and "what is written to the
host" explicit.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class HostingError(RuntimeError):
    """Raised when a hosting operation cannot be completed.

    The message is always safe to show to an operator: it never contains a
    secret, a password or the raw value of a rejected input.
    """


#: The runtime types the hosting plane supports.
RUNTIME_TYPES: tuple[str, ...] = ("static", "php", "python", "proxy")

#: The kinds of domain binding a site may own.
BINDING_TYPES: tuple[str, ...] = ("alias", "redirect_301", "redirect_302")


@dataclass(frozen=True)
class DomainAlias:
    """An additional domain of an application."""

    domain: str
    type: str = "alias"  # alias | redirect_301 | redirect_302

    @property
    def is_redirect(self) -> bool:
        return self.type in ("redirect_301", "redirect_302")

    @property
    def redirect_code(self) -> int:
        return 301 if self.type == "redirect_301" else 302

    def payload(self) -> dict[str, str]:
        return {"domain": self.domain, "type": self.type}


@dataclass
class SiteSpec:
    """The fields every runtime shares.

    A site is always bound to exactly one primary domain and may own any
    number of aliases.  Aliases of the type ``redirect_301``/``redirect_302``
    are served by their own server block that only redirects to the primary
    domain; every other alias is served by the application itself.
    """

    slug: str
    app_user: str
    app_group: str
    primary_domain: str
    aliases: list[DomainAlias] = field(default_factory=list)
    mount_path: str = "/"
    document_root: str = ""
    runtime_type: str = "static"
    runtime_version: str = ""
    entry_point: str = ""
    proxy_upstream: str = ""
    ssl_enabled: bool = False
    ssl_cert_path: str = ""
    ssl_key_path: str = ""
    force_https: bool = False
    hsts: bool = False
    custom_directives: str = ""
    access_log: str = ""
    error_log: str = ""
    acme_webroot: str = "/var/www/_letsencrypt"
    client_max_body_size: str = "64m"
    is_catchall_fallback: bool = False
    #: The additional ports the site is published on (besides 80 and 443).
    extra_ports: list[int] = field(default_factory=list)

    @property
    def server_names(self) -> str:
        """The ``server_name`` directive of the application."""
        names = [self.primary_domain]
        names.extend(alias.domain for alias in self.aliases if not alias.is_redirect)
        return " ".join(names)

    @property
    def redirect_aliases(self) -> list[DomainAlias]:
        """The aliases that only redirect to the primary domain."""
        return [alias for alias in self.aliases if alias.is_redirect]

    @property
    def certificate_domains(self) -> list[str]:
        """Every domain a certificate has to cover."""
        names = [self.primary_domain]
        names.extend(alias.domain for alias in self.aliases)
        return names

    @property
    def is_static(self) -> bool:
        return self.runtime_type == "static"

    @property
    def is_php(self) -> bool:
        return self.runtime_type == "php"

    @property
    def is_python(self) -> bool:
        return self.runtime_type == "python"

    @property
    def is_proxy(self) -> bool:
        return self.runtime_type == "proxy"


@dataclass
class PhpSpec(SiteSpec):
    """A PHP application with its own PHP-FPM pool."""

    runtime_type: str = "php"
    php_version: str = "8.2"
    socket_path: str = ""
    php_settings: dict[str, Any] = field(default_factory=dict)
    listen_owner: str = "www-data"
    listen_group: str = "www-data"
    listen_mode: str = "0660"
    pm: str = "dynamic"
    pm_max_children: int = 20
    pm_start_servers: int = 2
    pm_min_spare_servers: int = 2
    pm_max_spare_servers: int = 6
    pm_max_requests: int = 500
    request_terminate_timeout: int = 300
    fastcgi_timeout: int = 300


@dataclass
class PythonSpec(SiteSpec):
    """A Python (WSGI/ASGI) application behind a Unix socket."""

    runtime_type: str = "python"
    app_socket: str = ""
    static_root: str = ""
    server_mode: str = "gunicorn_wsgi"
    workers: int = 2
    proxy_timeout: int = 300
    socket_activated: bool = False


@dataclass
class CatchAllSpec:
    """The optional default server of the host.

    At most one site may be the catch-all: it answers every request for a
    host name that no other site owns.  The default server is always this
    separate configuration - the server block of a site never claims the
    role, so there is exactly one ``default_server`` on the host.
    """

    document_root: str
    access_log: str = ""
    error_log: str = ""
    acme_webroot: str = "/var/www/_letsencrypt"
    ssl_enabled: bool = False
    ssl_cert_path: str = ""
    ssl_key_path: str = ""
    primary_domain: str = ""
    # The runtime of the site that owns the role.  The default server
    # forwards the requests to the same socket as the site itself, so the
    # fallback behaves exactly like the site.
    runtime_type: str = "static"
    php_socket: str = ""
    python_socket: str = ""
    static_root: str = ""

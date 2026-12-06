"""Tests for the nginx configuration of the hosting plane.

The renderer is the last line of defence against a configuration injection:
every value that reaches the template has to survive the validation of
:mod:`app.services.hosting.templates`.
"""
from __future__ import annotations

import pytest

from app.services.hosting.spec import (
    CatchAllSpec,
    DomainAlias,
    HostingError,
    PhpSpec,
    PythonSpec,
)
from app.services.hosting.templates import (
    render_catchall,
    render_redirect_aliases,
    render_vhost,
    vhost_config_path,
    vhost_enabled_path,
)


def php_spec(**overrides) -> PhpSpec:
    values = {
        "slug": "shop",
        "app_user": "panel-shop",
        "app_group": "panel-shop",
        "primary_domain": "shop.example.com",
        "aliases": [DomainAlias(domain="www.shop.example.com", type="alias")],
        "document_root": "/srv/apps/shop/public",
        "php_version": "8.2",
        "socket_path": "/run/php/php8.2-fpm-shop.sock",
        "access_log": "/var/log/panel/shop/access.log",
        "error_log": "/var/log/panel/shop/error.log",
        "acme_webroot": "/var/www/_letsencrypt",
    }
    values.update(overrides)
    return PhpSpec(**values)


def python_spec(**overrides) -> PythonSpec:
    values = {
        "slug": "pyapp",
        "app_user": "panel-pyapp",
        "app_group": "panel-pyapp",
        "primary_domain": "api.example.com",
        "document_root": "/srv/apps/pyapp/public",
        "static_root": "/srv/apps/pyapp/public",
        "app_socket": "/run/apps/pyapp/app.sock",
        "runtime_version": "3.12",
        "server_mode": "gunicorn_wsgi",
        "entry_point": "app:application",
        "access_log": "/var/log/panel/pyapp/access.log",
        "error_log": "/var/log/panel/pyapp/error.log",
        "acme_webroot": "/var/www/_letsencrypt",
    }
    values.update(overrides)
    return PythonSpec(**values)


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
def test_vhost_paths_use_the_slug():
    assert vhost_config_path("shop") == "/etc/nginx/sites-available/shop.conf"
    assert vhost_enabled_path("shop") == "/etc/nginx/sites-enabled/shop.conf"


def test_vhost_paths_reject_a_traversal():
    with pytest.raises(HostingError):
        vhost_config_path("../../etc/passwd")


# ---------------------------------------------------------------------------
# The PHP vhost
# ---------------------------------------------------------------------------
def test_php_vhost_contains_every_domain():
    config = render_vhost(php_spec())
    assert "server_name shop.example.com www.shop.example.com;" in config
    assert "fastcgi_pass unix:/run/php/php8.2-fpm-shop.sock;" in config
    assert "root /srv/apps/shop/public;" in config
    assert "/var/log/panel/shop/access.log" in config


def test_php_vhost_publishes_the_acme_challenge():
    config = render_vhost(php_spec())
    assert "location ^~ /.well-known/acme-challenge/" in config
    assert "alias /var/www/_letsencrypt/.well-known/acme-challenge/;" in config


def test_php_vhost_hides_dot_files():
    config = render_vhost(php_spec())
    assert "location ~ /\\.(?!well-known)" in config
    assert "deny all;" in config


def test_redirect_alias_is_not_part_of_the_server_name():
    config = render_vhost(
        php_spec(aliases=[DomainAlias(domain="old.example.com", type="redirect_301")])
    )
    assert "old.example.com" not in config


def test_redirect_alias_block_returns_the_redirect_code():
    config = render_redirect_aliases(
        php_spec(
            aliases=[
                DomainAlias(domain="old.example.com", type="redirect_301"),
                DomainAlias(domain="new.example.com", type="redirect_302"),
            ]
        )
    )
    assert "server_name old.example.com;" in config
    assert "return 301 https://shop.example.com$request_uri;" in config
    assert "server_name new.example.com;" in config
    assert "return 302 https://shop.example.com$request_uri;" in config


def test_wildcard_primary_domain_is_accepted():
    config = render_vhost(php_spec(primary_domain="*.example.com"))
    assert "server_name *.example.com www.shop.example.com;" in config


def test_ssl_block_is_rendered_with_the_certificate():
    config = render_vhost(
        php_spec(
            ssl_enabled=True,
            ssl_cert_path="/etc/letsencrypt/live/shop.example.com/fullchain.pem",
            ssl_key_path="/etc/letsencrypt/live/shop.example.com/privkey.pem",
        )
    )
    assert "listen 443 ssl;" in config
    assert "ssl_certificate /etc/letsencrypt/live/shop.example.com/fullchain.pem;" in config
    assert "ssl_protocols TLSv1.2 TLSv1.3;" in config
    assert "http2 on;" in config


def test_force_https_redirects_the_http_block():
    config = render_vhost(
        php_spec(
            ssl_enabled=True,
            force_https=True,
            ssl_cert_path="/etc/letsencrypt/live/shop.example.com/fullchain.pem",
            ssl_key_path="/etc/letsencrypt/live/shop.example.com/privkey.pem",
        )
    )
    assert "return 301 https://$host$request_uri;" in config


def test_hsts_header_is_only_rendered_when_requested():
    without = render_vhost(
        php_spec(
            ssl_enabled=True,
            ssl_cert_path="/etc/letsencrypt/live/shop.example.com/fullchain.pem",
            ssl_key_path="/etc/letsencrypt/live/shop.example.com/privkey.pem",
        )
    )
    assert "Strict-Transport-Security" not in without
    with_hsts = render_vhost(
        php_spec(
            ssl_enabled=True,
            hsts=True,
            ssl_cert_path="/etc/letsencrypt/live/shop.example.com/fullchain.pem",
            ssl_key_path="/etc/letsencrypt/live/shop.example.com/privkey.pem",
        )
    )
    assert "Strict-Transport-Security" in with_hsts


def test_mount_path_is_honoured():
    config = render_vhost(php_spec(mount_path="/api"))
    assert "location = /api {" in config
    assert "return 301 /api/;" in config
    assert "location /api/ {" in config


def test_custom_directives_are_rendered():
    config = render_vhost(php_spec(custom_directives="client_max_body_size 32m;"))
    assert "client_max_body_size 32m;" in config


# ---------------------------------------------------------------------------
# The Python vhost
# ---------------------------------------------------------------------------
def test_python_vhost_proxies_to_the_socket():
    config = render_vhost(python_spec())
    assert "proxy_pass http://unix:/run/apps/pyapp/app.sock;" in config
    assert "proxy_http_version 1.1;" in config
    assert 'proxy_set_header Upgrade $http_upgrade;' in config
    assert 'proxy_set_header Connection "upgrade";' in config
    assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" in config
    assert "proxy_set_header X-Forwarded-Proto $scheme;" in config
    assert "proxy_set_header Host $host;" in config


def test_python_vhost_serves_the_static_files_itself():
    config = render_vhost(python_spec())
    assert "location ^~ /static/ {" in config
    assert "alias /srv/apps/pyapp/public/static/;" in config


def test_python_vhost_strips_the_mount_path():
    config = render_vhost(python_spec(mount_path="/api"))
    assert "proxy_pass http://unix:/run/apps/pyapp/app.sock/;" in config
    assert "proxy_set_header X-Forwarded-Prefix /api;" in config


# ---------------------------------------------------------------------------
# The catch-all server
# ---------------------------------------------------------------------------
def test_catchall_is_the_default_server():
    config = render_catchall(CatchAllSpec(document_root="/srv/apps/default/public"))
    assert "listen 80 default_server;" in config
    assert "server_name _;" in config


def test_catchall_with_a_certificate_is_the_secure_default_server():
    config = render_catchall(
        CatchAllSpec(
            document_root="/srv/apps/default/public",
            ssl_enabled=True,
            ssl_cert_path="/etc/letsencrypt/live/default/fullchain.pem",
            ssl_key_path="/etc/letsencrypt/live/default/privkey.pem",
        )
    )
    assert "listen 443 ssl default_server;" in config


def test_site_is_not_a_default_server():
    config = render_vhost(php_spec())
    assert "default_server" not in config


def test_a_catchall_site_never_claims_the_default_server():
    """The host has exactly one default server - the catch-all."""
    spec = php_spec()
    spec.is_catchall_fallback = True
    config = render_vhost(spec)
    assert "default_server" not in config
    assert "listen 80;" in config


def test_the_catchall_forwards_to_the_runtime_of_the_site():
    config = render_catchall(
        CatchAllSpec(
            document_root="/srv/apps/shop/public",
            static_root="/srv/apps/shop/public/static",
            runtime_type="php",
            php_socket="/run/php/php8.2-fpm-shop.sock",
        )
    )
    assert "listen 80 default_server;" in config
    assert "fastcgi_pass unix:/run/php/php8.2-fpm-shop.sock;" in config


def test_the_catchall_proxies_to_the_socket_of_a_python_site():
    config = render_catchall(
        CatchAllSpec(
            document_root="/srv/apps/pyapp/public",
            static_root="/srv/apps/pyapp/public/static",
            runtime_type="python",
            python_socket="/run/apps/pyapp/app.sock",
        )
    )
    assert "proxy_pass http://unix:/run/apps/pyapp/app.sock;" in config
    assert "proxy_http_version 1.1;" in config


def test_a_catchall_without_a_runtime_answers_with_not_found():
    config = render_catchall(CatchAllSpec(document_root="/srv/apps/default/public"))
    assert "try_files $uri $uri/ =404;" in config
    assert "fastcgi_pass" not in config


def test_every_server_block_carries_the_marker_of_its_site():
    """The marker tells the panel which configuration answered a request."""
    config = render_vhost(php_spec())
    assert 'add_header X-NexoPanel-Site "shop" always;' in config

    redirects = render_redirect_aliases(
        php_spec(aliases=[DomainAlias(domain="old.example.com", type="redirect_301")])
    )
    assert 'add_header X-NexoPanel-Site "shop" always;' in redirects

    catchall = render_catchall(CatchAllSpec(document_root="/srv/apps/default/public"))
    assert 'add_header X-NexoPanel-Site "catchall" always;' in catchall


# ---------------------------------------------------------------------------
# Injection attempts
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "directives",
    [
        "location /secret { deny all; }",
        "server_name evil.example.com;",
        "include /etc/passwd;",
        "client_max_body_size 10m; }",
        "add_header X-Test \"value\"; # comment",
    ],
)
def test_dangerous_custom_directives_are_rejected(directives: str):
    with pytest.raises(HostingError):
        render_vhost(php_spec(custom_directives=directives))


def test_document_root_outside_the_allowed_roots_is_rejected():
    with pytest.raises(HostingError):
        render_vhost(php_spec(document_root="/etc/passwd"))


def test_document_root_with_a_traversal_is_rejected():
    with pytest.raises(HostingError):
        render_vhost(php_spec(document_root="/srv/apps/shop/../../etc"))


def test_socket_outside_the_runtime_directory_is_rejected():
    with pytest.raises(HostingError):
        render_vhost(php_spec(socket_path="/run/php/evil.sock"))


def test_ssl_paths_outside_the_certificate_directory_are_rejected():
    with pytest.raises(HostingError):
        render_vhost(
            php_spec(
                ssl_enabled=True,
                ssl_cert_path="/etc/passwd",
                ssl_key_path="/etc/letsencrypt/live/shop/privkey.pem",
            )
        )


def test_a_domain_with_a_directive_is_rejected():
    with pytest.raises(HostingError):
        render_vhost(php_spec(primary_domain="evil.example.com; return 200"))

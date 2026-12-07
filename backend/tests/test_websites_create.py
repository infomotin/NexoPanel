"""Tests of the creation wizard of the site list.

The wizard creates a site from a template of the catalogue, from a public Git
repository, from a backup archive, in a batch or without any files at all.
These tests verify the rules of the wizard: the parsing of the domain list,
the pinning of the releases of the catalogue, the isolation of the document
root and the refusal of the requests the panel does not support.
"""
from __future__ import annotations

import tarfile
from pathlib import Path

import pytest
from httpx import AsyncClient

from app.services.hosting import site_catalog, site_source
from app.services.hosting.provisioner import SitePlan, build_spec
from app.services.hosting.templates import render_vhost


# ---------------------------------------------------------------------------
# The catalogue
# ---------------------------------------------------------------------------
def test_every_template_pins_a_release():
    templates = site_catalog.list_templates()
    assert {template.slug for template in templates} == {
        "drupal",
        "joomla",
        "laravel",
        "opencart",
        "prestashop",
    }
    for template in templates:
        assert template.versions, template.slug
        assert template.default_version == template.versions[0].version
        for version in template.versions:
            assert version.url.startswith("https://")
            assert len(version.sha256) == 64
            assert version.size_bytes > 0
            int(version.sha256, 16)


def test_an_unknown_template_is_refused():
    with pytest.raises(Exception) as error:
        site_catalog.get_template("does-not-exist")
    assert "does not exist" in str(error.value)


def test_an_unknown_version_is_refused():
    template = site_catalog.get_template("drupal")
    with pytest.raises(Exception) as error:
        template.version("1.2.3")
    assert "does not exist" in str(error.value)


async def test_the_catalogue_is_exposed(
    client: AsyncClient, admin_headers: dict[str, str]
):
    response = await client.get("/api/v1/websites/templates", headers=admin_headers)
    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 5
    assert {item["slug"] for item in payload} == {
        "drupal",
        "joomla",
        "laravel",
        "opencart",
        "prestashop",
    }
    laravel = next(item for item in payload if item["slug"] == "laravel")
    assert laravel["document_root"] == "public"
    assert laravel["default_version"]


# ---------------------------------------------------------------------------
# The domain list
# ---------------------------------------------------------------------------
def test_the_domain_list_is_parsed():
    entries = site_source.parse_domain_lines(
        "\n".join(
            [
                "example.com",
                "  www.example.com  ",
                "*.example.org",
                "shop.example.net:8080",
                "# a comment",
                "",
            ]
        )
    )
    assert [entry.domain for entry in entries] == [
        "example.com",
        "www.example.com",
        "*.example.org",
        "shop.example.net",
    ]
    assert entries[3].port == 8080
    assert entries[0].uses_standard_ports


def test_a_duplicate_domain_is_ignored():
    entries = site_source.parse_domain_lines("example.com\nexample.com")
    assert len(entries) == 1


def test_an_invalid_port_is_refused():
    with pytest.raises(site_source.SiteSourceError):
        site_source.parse_domain_lines("example.com:not-a-port")
    with pytest.raises(site_source.SiteSourceError):
        site_source.parse_domain_lines("example.com:99999")


def test_an_empty_domain_list_is_refused():
    with pytest.raises(site_source.SiteSourceError):
        site_source.parse_domain_lines("\n  \n")


# ---------------------------------------------------------------------------
# The layout of a release
# ---------------------------------------------------------------------------
def test_the_prefix_of_a_release_is_removed(tmp_path: Path):
    """The directory of the release does not become part of the site."""
    archive = tmp_path / "release.tar.gz"
    payload = tmp_path / "release-1.0"
    (payload / "core").mkdir(parents=True)
    (payload / "index.php").write_text("<?php\n", encoding="utf-8")
    (payload / "core" / "system").mkdir()
    (payload / "core" / "system" / "core.txt").write_text("x", encoding="utf-8")
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(payload, arcname="release-1.0")

    extracted = tmp_path / "extracted"
    site_source.extract_archive(archive, extracted)
    stripped = tmp_path / "stripped"
    site_source._strip_tree(extracted, stripped, 1)

    assert (stripped / "index.php").is_file()
    assert (stripped / "core" / "system" / "core.txt").is_file()
    assert not (stripped / "release-1.0").exists()


def test_a_backup_keeps_its_files_where_they_are(tmp_path: Path):
    """An uploaded archive is restored without a wrapper directory."""
    archive = tmp_path / "site.tar.gz"
    payload = tmp_path / "public"
    payload.mkdir()
    (payload / "index.php").write_text("<?php\n", encoding="utf-8")
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(payload, arcname="public")

    tree = site_source.prepare_backup_source(archive, tmp_path / "staging")
    assert (tree / "public" / "index.php").is_file()


def test_a_backup_of_the_panel_loses_its_wrapper(tmp_path: Path):
    """A backup of the panel wraps the site in a directory of its name."""
    archive = tmp_path / "site.tar.gz"
    payload = tmp_path / "my-site"
    payload.mkdir()
    (payload / "index.php").write_text("<?php\n", encoding="utf-8")
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(payload, arcname="my-site")

    tree = site_source.prepare_backup_source(
        archive, tmp_path / "staging", unwrap_name="my-site"
    )
    assert (tree / "index.php").is_file()
    assert not (tree / "my-site").exists()


def test_the_metadata_of_a_repository_is_never_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The history of a repository does not belong into the website."""
    def fake_clone(url, destination, ref=None):
        destination.mkdir(parents=True, exist_ok=True)
        (destination / ".git").mkdir()
        (destination / ".git" / "config").write_text("[remote]\n", encoding="utf-8")
        (destination / "index.php").write_text("<?php\n", encoding="utf-8")
        return destination

    monkeypatch.setattr(site_source, "clone_repository", fake_clone)
    tree = site_source.prepare_git_source(
        "https://github.com/example/project.git", "main", tmp_path / "staging"
    )
    assert (tree / "index.php").is_file()
    assert not (tree / ".git").exists()


# ---------------------------------------------------------------------------
# The dependencies of a release
# ---------------------------------------------------------------------------
def test_the_daemon_accepts_the_installation_of_the_packages():
    """The daemon has to let Composer install the packages of an application."""
    from daemon.nexopanel_daemon import _validate_app_user_command

    assert (
        _validate_app_user_command(
            [
                "/usr/local/bin/composer",
                "install",
                "--no-dev",
                "--no-interaction",
                "--no-scripts",
                "--no-plugins",
            ]
        )
        is None
    )


def test_the_daemon_refuses_a_dangerous_composer_command():
    """Composer must never run an arbitrary command of the panel."""
    from daemon.nexopanel_daemon import _validate_app_user_command

    # A command that is not the installation of the packages.
    assert _validate_app_user_command(
        ["/usr/local/bin/composer", "config", "--global", "secure-http", "false"]
    )
    # A script of a package would run arbitrary code.
    assert _validate_app_user_command(
        ["/usr/local/bin/composer", "run-script", "post-install-cmd"]
    )
    # The development packages of a release never belong into a website.
    assert _validate_app_user_command(
        ["/usr/local/bin/composer", "install", "--dev"]
    )
    # A path outside of the root of the application.
    assert _validate_app_user_command(
        ["/usr/local/bin/composer", "install", "/etc/nexopanel/secret.json"]
    )
    # The scripts of the packages stay disabled.
    assert _validate_app_user_command(
        ["/usr/local/bin/composer", "install", "--no-plugins"]
    ) is None


def test_the_daemon_refuses_a_foreign_binary():
    """Only the Python interpreter and Composer may run as an application."""
    from daemon.nexopanel_daemon import _validate_app_user_command

    assert _validate_app_user_command(["/bin/bash", "-c", "id"])
    assert _validate_app_user_command(["/usr/bin/curl", "https://example.com"])


def test_a_release_that_ships_its_source_declares_its_dependencies():
    """Only the release that needs Composer has to install its packages."""
    laravel = site_catalog.get_template("laravel")
    assert laravel.composer_install
    assert "APP_KEY" in laravel.env_defaults
    for slug in ("drupal", "joomla", "opencart", "prestashop"):
        template = site_catalog.get_template(slug)
        assert not template.composer_install, slug
        assert not template.env_defaults, slug


# ---------------------------------------------------------------------------
# The creation of a site
# ---------------------------------------------------------------------------
async def test_a_site_is_created_from_a_domain_list(
    client: AsyncClient, admin_headers: dict[str, str]
):
    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domains": ["first.example.com", "www.first.example.com"],
            "runtime_type": "php",
            "php_version": "8.4",
            "description": "The first site",
            "category": "shop",
        },
    )
    assert created.status_code == 201, created.text
    payload = created.json()
    assert payload["primary_domain"] == "first.example.com"
    assert payload["domain_aliases"] == [
        {"domain": "www.first.example.com", "type": "alias"}
    ]
    assert payload["runtime_version"] == "8.4"
    assert payload["description"] == "The first site"
    assert payload["category"] == "shop"
    assert payload["source_type"] == "manual"


async def test_a_site_is_created_on_an_extra_port(
    client: AsyncClient, admin_headers: dict[str, str]
):
    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "ported.example.com:8080", "runtime_type": "php"},
    )
    assert created.status_code == 201, created.text
    assert created.json()["bind_ports"] == [8080]


async def test_a_wildcard_may_only_be_the_primary_domain(
    client: AsyncClient, admin_headers: dict[str, str]
):
    """A wildcard never becomes an additional domain of a website."""
    response = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domains": ["other.wild.example.com", "*.wild.example.com"],
            "runtime_type": "php",
        },
    )
    assert response.status_code == 422
    assert "wildcard" in str(response.json()["detail"])


async def test_a_wildcard_may_be_the_primary_domain(
    client: AsyncClient, admin_headers: dict[str, str]
):
    """A website may cover a whole branch of the domain tree."""
    response = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domains": ["*.wild.example.com", "www.wild.example.com"],
            "runtime_type": "php",
        },
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["primary_domain"] == "*.wild.example.com"
    assert payload["domain_aliases"] == [
        {"domain": "www.wild.example.com", "type": "alias"}
    ]


async def test_an_ftp_account_is_refused(
    client: AsyncClient, admin_headers: dict[str, str]
):
    response = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "ftp.example.com",
            "runtime_type": "php",
            "ftp": {"create": True, "username": "ftp"},
        },
    )
    assert response.status_code == 422
    assert "FTP" in str(response.json()["detail"])


async def test_an_unknown_template_is_refused(
    client: AsyncClient, admin_headers: dict[str, str]
):
    response = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "template.example.com",
            "runtime_type": "php",
            "source": {"mode": "one_click", "template": "not-an-app"},
        },
    )
    assert response.status_code == 422
    assert "does not exist" in str(response.json()["detail"])


async def _seed_database_instance(test_app, key: str = "mariadb-3306") -> None:
    """Remember a database instance of the host in the panel."""
    from app.db.models import DatabaseInstance
    from app.db.session import get_db

    generator = test_app.dependency_overrides[get_db]()
    session = await generator.__anext__()
    try:
        session.add(
            DatabaseInstance(
                key=key,
                engine="mariadb",
                version="11.8.6",
                host="127.0.0.1",
                port=3306,
                status="active",
            )
        )
        await session.commit()
    finally:
        await generator.aclose()


async def test_a_site_is_created_with_its_database(
    client: AsyncClient, admin_headers: dict[str, str], test_app
):
    """The database of a new site belongs to it and is reported."""
    await _seed_database_instance(test_app)
    response = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "with-db.example.com",
            "runtime_type": "php",
            "database": {
                "create": True,
                "instance_key": "mariadb-3306",
                "charset": "utf8mb4",
                "db_name": "with_db",
                "db_user": "with_db",
            },
        },
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    database = payload["database"]
    assert database is not None
    assert database["db_name"] == "with_db"
    assert database["db_user"] == "with_db"
    assert database["instance_key"] == "mariadb-3306"
    # The password never leaves the host.
    assert "db_password" not in database


async def test_a_website_path_outside_of_the_root_is_refused(
    client: AsyncClient, admin_headers: dict[str, str]
):
    response = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "outside.example.com",
            "runtime_type": "php",
            "website_path": "/var/www/other",
        },
    )
    assert response.status_code == 422


async def test_a_batch_creates_one_site_per_domain(
    client: AsyncClient, admin_headers: dict[str, str]
):
    response = await client.post(
        "/api/v1/websites/batch",
        headers=admin_headers,
        json={
            "domains": ["batch-one.example.com", "batch-two.example.com"],
            "runtime_type": "php",
        },
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    assert len(payload["created"]) == 2
    assert payload["failed"] == []
    assert {item["primary_domain"] for item in payload["created"]} == {
        "batch-one.example.com",
        "batch-two.example.com",
    }


async def test_a_batch_reports_the_site_that_failed(
    client: AsyncClient, admin_headers: dict[str, str]
):
    await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={"domain": "taken.example.com", "runtime_type": "php"},
    )
    response = await client.post(
        "/api/v1/websites/batch",
        headers=admin_headers,
        json={
            "domains": ["free.example.com", "taken.example.com"],
            "runtime_type": "php",
        },
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    assert len(payload["created"]) == 1
    assert payload["failed"][0]["domain"] == "taken.example.com"


async def test_a_batch_refuses_a_template(
    client: AsyncClient, admin_headers: dict[str, str]
):
    response = await client.post(
        "/api/v1/websites/batch",
        headers=admin_headers,
        json={
            "domains": ["batch-template.example.com"],
            "source": {"mode": "one_click", "template": "drupal"},
        },
    )
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# The sources
# ---------------------------------------------------------------------------
async def test_a_template_is_installed(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    """The files of a template are prepared and published into the site."""
    template = site_catalog.get_template("laravel")
    version = template.version()

    async def fake_prepare(template, version, staging):
        source = staging / "source"
        source.mkdir(parents=True, exist_ok=True)
        (source / "artisan").write_text("#!/usr/bin/env php\n", encoding="utf-8")
        public = source / "public"
        public.mkdir(parents=True, exist_ok=True)
        (public / "index.php").write_text("<?php\n", encoding="utf-8")
        return source

    monkeypatch.setattr(site_source, "prepare_template", fake_prepare)

    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "laravel.example.com",
            "runtime_type": "php",
            "php_version": "8.4",
            "source": {
                "mode": "one_click",
                "template": "laravel",
                "template_version": version.version,
            },
        },
    )
    assert created.status_code == 201, created.text
    payload = created.json()
    assert payload["source_type"] == "one_click"
    assert payload["source_reference"] == f"laravel:{version.version}"
    # The document root of a Laravel site is its public directory.
    assert payload["document_root"].endswith("/laravel-example-com/public")
    # The framework of the application gets the variables it needs.
    assert "APP_KEY" in payload["env_var_names"]
    assert "APP_ENV" in payload["env_var_names"]


async def test_a_repository_is_cloned(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
):
    def fake_clone(repository_url, reference, staging):
        source = staging / "source"
        source.mkdir(parents=True, exist_ok=True)
        (source / "index.php").write_text("<?php\n", encoding="utf-8")
        return source

    monkeypatch.setattr(site_source, "prepare_git_source", fake_clone)

    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "git.example.com",
            "runtime_type": "php",
            "source": {
                "mode": "git",
                "repository_url": "https://github.com/example/project.git",
                "git_ref": "main",
            },
        },
    )
    assert created.status_code == 201, created.text
    payload = created.json()
    assert payload["source_type"] == "git"
    assert payload["source_reference"] == (
        "https://github.com/example/project.git@main"
    )


async def test_a_private_repository_is_refused(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
):
    def fake_clone(repository_url, reference, staging):
        raise site_source.SiteSourceError(
            "The repository could not be read. The panel only supports public "
            "repositories."
        )

    monkeypatch.setattr(site_source, "prepare_git_source", fake_clone)

    response = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "private.example.com",
            "runtime_type": "php",
            "source": {
                "mode": "git",
                "repository_url": "https://github.com/example/private.git",
            },
        },
    )
    assert response.status_code == 422
    assert "public" in str(response.json()["detail"])


async def test_a_backup_is_uploaded_and_restored(
    client: AsyncClient, admin_headers: dict[str, str], tmp_path: Path
):
    archive = tmp_path / "site.tar.gz"
    payload = tmp_path / "index.php"
    payload.write_text("<?php\n", encoding="utf-8")
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(payload, arcname="index.php")

    with archive.open("rb") as handle:
        response = await client.post(
            "/api/v1/websites/backups/upload",
            headers=admin_headers,
            files={"file": (archive.name, handle, "application/gzip")},
        )
    assert response.status_code == 201, response.text
    manifest_id = response.json()["manifest_id"]

    listed = await client.get("/api/v1/websites/backups/files", headers=admin_headers)
    assert listed.status_code == 200
    assert any(item["manifest_id"] == manifest_id for item in listed.json())

    created = await client.post(
        "/api/v1/websites",
        headers=admin_headers,
        json={
            "domain": "restored.example.com",
            "runtime_type": "php",
            "source": {"mode": "backup", "backup_manifest_id": manifest_id},
        },
    )
    assert created.status_code == 201, created.text
    payload = created.json()
    assert payload["source_type"] == "backup"


# ---------------------------------------------------------------------------
# The nginx configuration
# ---------------------------------------------------------------------------
def test_the_extra_port_is_written_into_the_configuration():
    plan = SitePlan(
        slug="ported-site",
        runtime_type="php",
        primary_domain="ported.example.com",
        app_user="panel-ported-site",
        app_group="panel-ported-site",
        document_root="/srv/apps/ported-site/public",
        php_version="8.4",
        extra_ports=[8080],
    )
    configuration = render_vhost(build_spec(plan))
    assert "listen 8080;" in configuration
    assert "listen 80;" in configuration
    # The extra port belongs to the plain HTTP server block only.
    assert configuration.count("listen 8080;") == 1


def test_the_standard_ports_are_never_written_twice():
    plan = SitePlan(
        slug="standard-site",
        runtime_type="php",
        primary_domain="standard.example.com",
        app_user="panel-standard-site",
        app_group="panel-standard-site",
        document_root="/srv/apps/standard-site/public",
        php_version="8.4",
        extra_ports=[80, 443, 8080],
    )
    configuration = render_vhost(build_spec(plan))
    assert configuration.count("listen 80;") == 1
    # The port 443 belongs to the secure server block and is never added as
    # an extra port.
    assert "listen 443;" not in configuration
    assert configuration.count("listen 8080;") == 1

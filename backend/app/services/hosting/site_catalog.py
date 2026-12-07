"""The catalogue of the one-click templates of the panel.

Every template is a released version of an application that the panel can
install on the host.  The catalogue pins three things for every version:

* the exact version string the operator sees,
* the exact download URL of the release archive, and
* the SHA-256 digest of that archive.

The digest is verified after the download, so an installation either installs
exactly the release the catalogue names or it fails - the panel never
installs "the latest version" from a moving target.

The catalogue also describes the layout of the archive: which directory has
to be stripped, whether the release ships a nested archive and where the
document root of the application lives inside the root of the site.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.services.hosting.spec import HostingError

#: The download limit of a template archive (256 MiB).
MAX_ARCHIVE_BYTES = 256 * 1024 * 1024

#: The limit of the files of an extracted template (60.000 files).
MAX_EXTRACTED_FILES = 60_000

#: The limit of the extracted size of a template (2 GiB).
MAX_EXTRACTED_BYTES = 2 * 1024 * 1024 * 1024


@dataclass(frozen=True)
class SourceLayout:
    """How the files of a release archive are arranged.

    ``strip_components`` is the number of leading path components that are
    removed from every entry of the archive (the ``drupal-11.4.14/`` prefix
    of the Drupal release, for example).  ``nested_archive`` names an archive
    inside the release that carries the application itself (PrestaShop ships
    its application as ``prestashop.zip``).  ``subtree`` selects a directory
    of the release that becomes the root of the application.
    """

    strip_components: int = 1
    subtree: str = ""
    nested_archive: str = ""


@dataclass(frozen=True)
class TemplateVersion:
    """One released version of a template."""

    version: str
    url: str
    sha256: str
    size_bytes: int = 0

    def payload(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "url": self.url,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
        }


@dataclass(frozen=True)
class Template:
    """One application the panel can install with a single click."""

    slug: str
    name: str
    category: str
    description: str
    runtime: str
    document_root: str
    requires_db: bool
    layout: SourceLayout
    versions: tuple[TemplateVersion, ...] = field(default_factory=tuple)
    #: The release ships its source code, so the dependencies of the
    #: application have to be installed with Composer before it can run.
    composer_install: bool = False
    #: The environment variables the framework of the application needs.  The
    #: placeholders ``{domain}``, ``{name}`` and ``{app_key}`` are replaced
    #: when the site is created.
    env_defaults: dict[str, str] = field(default_factory=dict)

    @property
    def default_version(self) -> str:
        """The version the panel offers first."""
        return self.versions[0].version if self.versions else ""

    def version(self, version: str = "") -> TemplateVersion:
        """The requested version of the template.

        An empty version selects the default version of the template.
        """
        wanted = (version or "").strip()
        if not wanted:
            wanted = self.default_version
        for candidate in self.versions:
            if candidate.version == wanted:
                return candidate
        available = ", ".join(item.version for item in self.versions)
        raise HostingError(
            f"The version '{wanted}' of {self.name} does not exist. "
            f"Available versions: {available}"
        )

    def payload(self) -> dict[str, Any]:
        """The representation of the template in the API."""
        return {
            "slug": self.slug,
            "name": self.name,
            "category": self.category,
            "description": self.description,
            "runtime": self.runtime,
            "document_root": self.document_root,
            "requires_db": self.requires_db,
            "composer_install": self.composer_install,
            "env_defaults": sorted(self.env_defaults),
            "default_version": self.default_version,
            "versions": [item.payload() for item in self.versions],
        }


def _drupal() -> Template:
    return Template(
        slug="drupal",
        name="Drupal",
        category="CMS",
        description=(
            "Drupal core with its own PHP-FPM pool. The installer of Drupal "
            "is reached through the browser and writes its database "
            "credentials into the settings file of the site."
        ),
        runtime="php",
        document_root="",
        requires_db=True,
        layout=SourceLayout(strip_components=1),
        versions=(
            TemplateVersion(
                version="11.4.14",
                url="https://ftp.drupal.org/files/projects/drupal-11.4.14.tar.gz",
                sha256="2cd724ca1e93acf05993398533ecd274f0b6b167824638874f3dc1c12732c773",
                size_bytes=23260652,
            ),
            TemplateVersion(
                version="11.3.23",
                url="https://ftp.drupal.org/files/projects/drupal-11.3.23.tar.gz",
                sha256="fd555e41396be165b6c8e1be9b0c64c08fcce5cb3f9504d8e748d0fddf49e52e",
                size_bytes=21162900,
            ),
        ),
    )


def _joomla() -> Template:
    return Template(
        slug="joomla",
        name="Joomla",
        category="CMS",
        description=(
            "Joomla with its own PHP-FPM pool. The web installer of Joomla "
            "creates the database tables and writes the configuration file."
        ),
        runtime="php",
        document_root="",
        requires_db=True,
        layout=SourceLayout(strip_components=1),
        versions=(
            TemplateVersion(
                version="6.2.2",
                url="https://codeload.github.com/joomla/joomla-cms/tar.gz/refs/tags/6.2.2",
                sha256="b59be0f4c00d872b0fd0e86e04f84c61f42a3e2fc10227855e06b89f05c85fb6",
                size_bytes=7627452,
            ),
            TemplateVersion(
                version="5.4.12",
                url="https://codeload.github.com/joomla/joomla-cms/tar.gz/refs/tags/5.4.12",
                sha256="d402a1141a90c31d82f57a4df7df82ffae803fbc432d36ccc5cf832de3e846a8",
                size_bytes=7558849,
            ),
        ),
    )


def _laravel() -> Template:
    return Template(
        slug="laravel",
        name="Laravel",
        category="PHP framework",
        description=(
            "The Laravel skeleton with the ``public`` directory as its "
            "document root. The dependencies of the release are installed "
            "with Composer, the environment file of the site carries the "
            "parameters of its own database."
        ),
        runtime="php",
        document_root="public",
        requires_db=True,
        layout=SourceLayout(strip_components=1),
        composer_install=True,
        env_defaults={
            "APP_NAME": "{domain}",
            "APP_ENV": "production",
            "APP_KEY": "{app_key}",
            "APP_DEBUG": "false",
            "APP_URL": "http://{domain}",
            "LOG_CHANNEL": "stack",
            "CACHE_STORE": "file",
            "SESSION_DRIVER": "file",
            "QUEUE_CONNECTION": "sync",
        },
        versions=(
            TemplateVersion(
                version="13.11.0",
                url="https://codeload.github.com/laravel/laravel/tar.gz/refs/tags/v13.11.0",
                sha256="afd5c6f2d147287b6ccc04b505cc673e12bb583ceb4d68c763c5c2646431639d",
                size_bytes=35486,
            ),
            TemplateVersion(
                version="12.12.2",
                url="https://codeload.github.com/laravel/laravel/tar.gz/refs/tags/v12.12.2",
                sha256="8977f1d10b7bbf53898a77b84e5e94ce0b823ccca072f5f9d0fd10b199f96cd9",
                size_bytes=35613,
            ),
        ),
    )


def _opencart() -> Template:
    return Template(
        slug="opencart",
        name="OpenCart",
        category="E-commerce",
        description=(
            "OpenCart with the ``upload`` directory as its document root. "
            "The catalogue images are published next to it, exactly as the "
            "upstream release expects them."
        ),
        runtime="php",
        document_root="upload",
        requires_db=True,
        layout=SourceLayout(strip_components=0),
        versions=(
            TemplateVersion(
                version="4.1.0.4",
                url=(
                    "https://github.com/opencart/opencart/releases/download/"
                    "4.1.0.4/opencart-4.1.0.4.zip"
                ),
                sha256="cdef537f5a0a7e1b4ddbe16f589dd2e80b10150a09bfbe93ce76ef2d5c3218c0",
                size_bytes=32816480,
            ),
            TemplateVersion(
                version="3.0.5.1",
                url=(
                    "https://github.com/opencart/opencart/releases/download/"
                    "3.0.5.1/opencart-3.0.5.1.zip"
                ),
                sha256="4cc13139b75bc2b590614d58d4ec84ed69463d94cb99e64a9e2621c6f84c9fa8",
                size_bytes=20652494,
            ),
        ),
    )


def _prestashop() -> Template:
    return Template(
        slug="prestashop",
        name="PrestaShop",
        category="E-commerce",
        description=(
            "PrestaShop. The release archive carries the application as a "
            "nested archive, which the panel unpacks automatically."
        ),
        runtime="php",
        document_root="",
        requires_db=True,
        layout=SourceLayout(strip_components=0, nested_archive="prestashop.zip"),
        versions=(
            TemplateVersion(
                version="8.2.9",
                url=(
                    "https://github.com/PrestaShop/PrestaShop/releases/download/"
                    "8.2.9/prestashop_8.2.9.zip"
                ),
                sha256="fdf5c1134404369d765a9f8c611af63da0d176c2d316a12f7725a84bd6bedf0d",
                size_bytes=82747777,
            ),
            TemplateVersion(
                version="8.1.2",
                url=(
                    "https://github.com/PrestaShop/PrestaShop/releases/download/"
                    "8.1.2/prestashop_8.1.2.zip"
                ),
                sha256="e58faf24f543a179a7eb63f88665bb13c80a35615df7ae0267c7ad3de696e2c2",
                size_bytes=82638246,
            ),
        ),
    )


#: Every template the panel can install with one click.
TEMPLATES: tuple[Template, ...] = (
    _drupal(),
    _joomla(),
    _laravel(),
    _opencart(),
    _prestashop(),
)


def list_templates() -> tuple[Template, ...]:
    """Every template of the catalogue."""
    return TEMPLATES


def get_template(slug: str) -> Template:
    """The template with the given slug."""
    wanted = (slug or "").strip().lower()
    for template in TEMPLATES:
        if template.slug == wanted:
            return template
    available = ", ".join(item.slug for item in TEMPLATES)
    raise HostingError(
        f"The template '{slug}' does not exist. Available templates: {available}"
    )


def catalogue_payload() -> list[dict[str, Any]]:
    """The catalogue in the representation of the API."""
    return [template.payload() for template in TEMPLATES]

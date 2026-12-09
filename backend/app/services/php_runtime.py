"""The PHP runtimes of the host: discovery, repositories and installation.

A distribution carries one PHP version in its archive, and the repository of
Ondřej Surý carries a build of every version the panel may offer.  That
repository publishes one suite per release of the distribution, so a host
whose own release has no suite yet can still install an older version - the
panel then enables the suite of the newest release that publishes it.

Two rules keep the host consistent while such a suite is enabled:

* every package of the suite is pinned below the packages of the host, so
  the release of the host always wins;
* ``php-common`` is pinned above them, because the package of the
  distribution breaks the shared files of every other PHP version, while the
  package of the repository supports all of them.

The repository is only enabled when a version is really missing, and the
panel removes it again as soon as the last version of the repository is
uninstalled.
"""
from __future__ import annotations

import asyncio
import gzip
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.core.config import settings
from app.core.os_gate import parse_os_release
from app.services import apt_index
from app.services.executor import NodeExecutor

#: The repository of Ondřej Surý for Ubuntu.
UBUNTU_REPOSITORY_URI = "https://ppa.launchpadcontent.net/ondrej/php/ubuntu"

#: The repository of Ondřej Surý for Debian.
DEBIAN_REPOSITORY_URI = "https://packages.sury.org/php"

#: The archive of Ubuntu.  The compatibility suite of a release needs it for
#: the runtime libraries that the release of the host no longer ships (the
#: PCRE library of PHP 7.0, for example).
UBUNTU_ARCHIVE_URI = "http://archive.ubuntu.com/ubuntu"

#: The keyring of the archive of Ubuntu.
UBUNTU_ARCHIVE_KEYRING = "/usr/share/keyrings/ubuntu-archive-keyring.gpg"

#: The fingerprint of the key that signs the Ubuntu repository.
UBUNTU_KEY_FINGERPRINT = "B8DC7E53946656EFBCE4C1DD71DAEAAB4AD4CAB6"

#: The fingerprint of the key that signs the Debian repository.
DEBIAN_KEY_FINGERPRINT = "15058500A0235D97F5D10063B188E2B695BD4743"

#: The public key that signs the Ubuntu repository.
UBUNTU_KEY = """-----BEGIN PGP PUBLIC KEY BLOCK-----

mQINBGYo0vEBEAC0Semxy5I2b8exRUxJfTKkHR4f5uyS0dTd9vYgMI5T3gsa7ypH
HtE+GiZC+T9m/F9h66+XJMxhuNsKRs7T2In5NSeso9H/ytlSTayUaBtCFfRp6y6b
6ozuRBfqYJGxhjAnIzvNF/Wpp2BvfQm3OrQ7uJJrt5IvzLDC4jPxl/Xs3sTT+Hbk
bkKKprZ3xmy2enuwBaNWR/CUtAz3hbkzL1kGbhX9m3QidFJagVVdDw3aNEwo8ush
djWfF+BajNvpDFYJKBGQbCeagB753Baa5yIN62x+THLnLiKTMDS1e7U0ZDiV9671
noTbtN5TeZeyfsEmeZ8X60x11JIP3yYHYZT70/DyTYX3WC9yQFyIgVOfRlGklMKI
k3TLMmtq8w5Hz1vovwzV7PzaQnmY+uNP2ZbAP4fJ3iFAj0L+u0i1nOFgTy0Lq058
O/FjRrQxuceDDCF+9ThspXMw3Puvz8giuBDCdEda84uC7XWMdqgz/maLfFQjAmyP
Ixi1EMxMlHYyZajpR1cdCfrAIQlnQjHSWmyeCFgXPPfRA71aCcJ7oSrDjogW6Ahd
HRkQRKf1FF9BFzycgSQotfR+7CKfPQh1kghufM9W/spARzA709nGZjXJzgEJLQd3
CDB6dIIxT/0YI36h3Qgfmiiw4twO24MMEqEEPIELz2WJKeWGkdQdcekpxQARAQAB
tB9MYXVuY2hwYWQgUFBBIGZvciBPbmTFmWVqIFN1csO9iQJOBBMBCgA4FiEEuNx+
U5RmVu+85MHdcdrqq0rUyrYFAmYo0vECGwMFCwkIBwIGFQoJCAsCBBYCAwECHgEC
F4AACgkQcdrqq0rUyrYOPQ/+IArA4s1J3op/w7cXek0ieFHWHFDrxPYS+78/LF/J
LoYZw0nIU5Ovr+LzehFMIQU6esgPXwbeCVgwLwat57augAkAYWT0UzH5dE6RKAGr
C2vsHWVfPhQn6UndfzwXc0mTLGQni25aQaZ6k60Dbm/vblejrTQrtAUWoMO3Z1cr
NDGJ3Z9DCxtr2o9gRYUI6HwLHJtobTIeI5xsr5x+GvXiIAVCPa3ZEuRL6jMQfqfS
C43mpuiS1kGgsnQLs2DbN7EFCfiJoNX1QzZu25zg+IS9PXbCJnheZWnH0rwUSb/N
hZPcSefGlNlhr824OfT30v79hQnw59XbsfV270O9jPbD4kttN+OiszbU66zsuiOh
BO46XCckQPqDkBMw56GPFuVrQgGb1thXvn67URJgPyJhwauBWKPNAJ9Ojuo+yVq/
hdR1VNWThXQbZgaGSWrbjt6FdYtQb9VX88uu5gFDmr180HogHNUDUcqNLLdnjfFs
4DyJlusQ5I/a7cQ7nlkNgxAmHszwO/mGLBuGljDUYkwZDW9nqP1Q5Q2jMtrhgXvR
2SOtufvecUbB7+eoRSaOnu7CNMATG6LocFEMzhKUde1uZTfWSqnYEcdqoFJMi46y
qaNxhiNLsQ5OBMbgSp2zCbQxRBdITMVvBR5YjCetUIGEs6T1yQ5wh5Xpoi34ShHn
v38=
=kFlZ
-----END PGP PUBLIC KEY BLOCK-----
"""

#: The public key that signs the Debian repository.
DEBIAN_KEY = """-----BEGIN PGP PUBLIC KEY BLOCK-----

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
dIWqjhhcyJCHsdyUkP0=
=uUxL
-----END PGP PUBLIC KEY BLOCK-----
"""

#: The Ubuntu releases that may serve as a compatibility suite, newest first.
LEGACY_UBUNTU_RELEASES: tuple[tuple[str, str], ...] = (
    ("noble", "24.04"),
    ("jammy", "22.04"),
    ("focal", "20.04"),
)

#: The extensions every PHP version of the panel carries.
EXTENSIONS: tuple[str, ...] = ("mysql", "curl", "mbstring", "xml", "zip", "gd")

#: The packages of a version that the panel always installs.
BASE_SUFFIXES: tuple[str, ...] = ("fpm", "cli", "common")

#: The path of the key of the repository.
KEY_PATH = "/etc/apt/trusted.gpg.d/nexopanel-php.asc"

#: The directory of the sources and of the pins of APT.
SOURCES_DIRECTORY = "/etc/apt/sources.list.d"
PREFERENCES_DIRECTORY = "/etc/apt/preferences.d"

#: How long the index of a repository is reused before it is read again.
INDEX_TTL_SECONDS = 6 * 3600

#: The timeout of a request to the index of a repository.
INDEX_TIMEOUT_SECONDS = 30

_VERSION_RE = re.compile(r"^\d{1,2}\.\d{1,2}$")
_PACKAGE_RE = re.compile(r"^Package: (\S+)$", re.MULTILINE)

#: The package names of a repository, with the moment they were read.
_index_cache: dict[tuple[str, str], tuple[float, frozenset[str]]] = {}

#: The locks that keep two requests from reading the same index twice.
_index_locks: dict[tuple[str, str], asyncio.Lock] = {}


class PhpRuntimeError(RuntimeError):
    """Raised when a PHP version cannot be installed on the host."""


@dataclass(frozen=True)
class Repository:
    """A repository that publishes the PHP packages."""

    family: str
    suite: str
    release: str

    @property
    def uri(self) -> str:
        """The address of the repository."""
        return UBUNTU_REPOSITORY_URI if self.family == "ubuntu" else DEBIAN_REPOSITORY_URI

    @property
    def archive_uri(self) -> str | None:
        """The address of the archive of the distribution, if there is one."""
        return UBUNTU_ARCHIVE_URI if self.family == "ubuntu" else None

    @property
    def key(self) -> str:
        """The public key that signs the repository."""
        return UBUNTU_KEY if self.family == "ubuntu" else DEBIAN_KEY

    @property
    def fingerprint(self) -> str:
        """The fingerprint of the key that signs the repository."""
        return UBUNTU_KEY_FINGERPRINT if self.family == "ubuntu" else DEBIAN_KEY_FINGERPRINT

    @property
    def source_path(self) -> str:
        """The path of the source of the repository."""
        return f"{SOURCES_DIRECTORY}/nexopanel-php-{self.suite}.sources"

    @property
    def preferences_path(self) -> str:
        """The path of the pins of the repository."""
        return f"{PREFERENCES_DIRECTORY}/nexopanel-php-{self.suite}.pref"

    @property
    def label(self) -> str:
        """The name of the repository, for a message."""
        if self.family == "ubuntu":
            return f"Ubuntu {self.release} (Ondřej Surý)"
        return f"Debian {self.release} (Ondřej Surý)"


@dataclass
class PhpRuntime:
    """The state of one PHP version on the host."""

    version: str
    installed: bool = False
    available: bool | None = None
    service_status: str = "inactive"
    package_version: str = ""
    repository: Repository | None = None
    from_repository: bool = False
    note: str = ""
    packages: list[str] = field(default_factory=list)

    @property
    def package(self) -> str:
        """The name of the package of the version."""
        return f"php{self.version}-fpm"

    @property
    def socket(self) -> str:
        """The socket of the default pool of the version."""
        return f"/run/php/php{self.version}-fpm.sock"

    def as_dict(self) -> dict[str, Any]:
        """The state of the version, as the API reports it."""
        if self.service_status == "active":
            status_text = "Running"
        elif self.installed:
            status_text = "Installed"
        else:
            status_text = "Not Installed"
        return {
            "version": self.version,
            "is_installed": self.installed,
            "is_available": self.available,
            "socket": self.socket,
            "service_status": self.service_status,
            "label": f"PHP {self.version} ({status_text})",
            "availability_note": self.note,
            "package": self.package,
            "package_version": self.package_version,
            "repository": self.repository.label if self.repository else "",
            "repository_suite": self.repository.suite if self.repository else "",
            "from_repository": self.from_repository,
            "packages": list(self.packages),
        }


def supported_versions() -> tuple[str, ...]:
    """The PHP versions the panel may provision."""
    return tuple(settings.HOSTING_PHP_VERSIONS)


def validate_version(version: str) -> str:
    """Validate a PHP version such as ``7.0``."""
    value = (version or "").strip()
    if not _VERSION_RE.match(value):
        raise PhpRuntimeError(f"'{version}' is not a valid PHP version")
    if value not in supported_versions():
        raise PhpRuntimeError(f"PHP {value} is not supported by this panel")
    return value


def host_release() -> Any:
    """The release of the host."""
    return parse_os_release()


def host_codename() -> str:
    """The codename of the release of the host."""
    return getattr(host_release(), "codename", "") or ""


def _version_tuple(value: str) -> tuple[int, ...]:
    """A version of a release, as a tuple of numbers."""
    try:
        return tuple(int(part) for part in value.split("."))
    except ValueError:
        return (0,)


def candidate_repositories() -> list[Repository]:
    """The repositories the panel may take a PHP version from.

    The suite of the release of the host comes first, the compatibility
    suites follow from the newest release to the oldest one.
    """
    release = host_release()
    codename = getattr(release, "codename", "") or ""
    if release.distro_id == "ubuntu" and codename:
        repositories = [Repository("ubuntu", codename, release.version_id)]
        for suite, version in LEGACY_UBUNTU_RELEASES:
            if _version_tuple(version) < _version_tuple(release.version_id):
                repositories.append(Repository("ubuntu", suite, version))
        return repositories
    if release.distro_id == "debian" and codename:
        return [Repository("debian", codename, release.version_id)]
    return []


def source_content(repository: Repository) -> str:
    """The source of a repository, in the deb822 format of APT."""
    text = (
        "Types: deb\n"
        f"URIs: {repository.uri}\n"
        f"Suites: {repository.suite}\n"
        "Components: main\n"
        f"Signed-By: {KEY_PATH}\n"
    )
    if repository.archive_uri:
        text += (
            "\n"
            "Types: deb\n"
            f"URIs: {repository.archive_uri}\n"
            f"Suites: {repository.suite}\n"
            "Components: main universe\n"
            f"Signed-By: {UBUNTU_ARCHIVE_KEYRING}\n"
        )
    return text


def preferences_content(repository: Repository) -> str:
    """The pins of a repository.

    The packages of the suite stay below the packages of the host, but the
    shared package of PHP moves above them: the package of the distribution
    breaks the shared files of every other PHP version, the package of the
    repository supports all of them.
    """
    return (
        "Package: *\n"
        f"Pin: release n={repository.suite}\n"
        "Pin-Priority: 100\n"
        "\n"
        "Package: php-common\n"
        f"Pin: release n={repository.suite}\n"
        "Pin-Priority: 600\n"
    )


def package_names(version: str) -> list[str]:
    """The packages of a PHP version."""
    return [f"php{version}-{suffix}" for suffix in BASE_SUFFIXES]


async def repository_packages(repository: Repository) -> frozenset[str]:
    """The names of the packages a repository publishes.

    The index of a repository is read once and reused for a few hours: it is
    a few hundred kilobytes, and the answer only changes when the
    maintainer publishes a new build.
    """
    cache_key = (repository.family, repository.suite)
    cached = _index_cache.get(cache_key)
    now = time.monotonic()
    if cached and now - cached[0] < INDEX_TTL_SECONDS:
        return cached[1]

    lock = _index_locks.setdefault(cache_key, asyncio.Lock())
    async with lock:
        cached = _index_cache.get(cache_key)
        now = time.monotonic()
        if cached and now - cached[0] < INDEX_TTL_SECONDS:
            return cached[1]

        url = f"{repository.uri}/dists/{repository.suite}/main/binary-amd64/Packages.gz"
        try:
            async with httpx.AsyncClient(
                timeout=INDEX_TIMEOUT_SECONDS, follow_redirects=True
            ) as client:
                response = await client.get(url)
                response.raise_for_status()
                payload = gzip.decompress(response.content)
        except (httpx.HTTPError, OSError, ValueError):
            return frozenset()
        packages = frozenset(
            _PACKAGE_RE.findall(payload.decode("utf-8", errors="replace"))
        )
        if packages:
            _index_cache[cache_key] = (now, packages)
        return packages


async def resolve_repository(version: str) -> Repository | None:
    """The repository that publishes a version, if there is one."""
    resolved = await resolve_repositories([version])
    return resolved.get(version)


def clear_index_cache() -> None:
    """Forget the index of the repositories."""
    _index_cache.clear()
    _index_locks.clear()


async def resolve_repositories(versions: list[str]) -> dict[str, Repository]:
    """The repositories that publish the given versions.

    The suite of the release of the host is read first, because it is the
    one the operator expects.  The compatibility suites are only read when a
    version is missing, and they are read together.
    """
    resolved: dict[str, Repository] = {}
    repositories = candidate_repositories()
    if not repositories or not versions:
        return resolved

    host = repositories[0]
    host_packages = await repository_packages(host)
    remaining: list[str] = []
    for version in versions:
        if f"php{version}-fpm" in host_packages:
            resolved[version] = host
        else:
            remaining.append(version)

    compatibility = repositories[1:]
    if remaining and compatibility:
        await asyncio.gather(
            *(repository_packages(repository) for repository in compatibility)
        )
        for version in remaining:
            for repository in compatibility:
                if f"php{version}-fpm" in await repository_packages(repository):
                    resolved[version] = repository
                    break
    return resolved


async def _installed_packages(executor: NodeExecutor) -> dict[str, str]:
    """The installed packages of the host and their versions."""
    result = await executor.run_command(
        ["/usr/bin/dpkg-query", "-W", "-f=${Package}\t${Version}\t${Status}\n"], timeout=60
    )
    packages: dict[str, str] = {}
    if not result.ok:
        return packages
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and parts[2].strip().endswith("installed"):
            packages[parts[0].strip()] = parts[1].strip()
    return packages


async def available_packages(executor: NodeExecutor, version: str) -> list[str]:
    """The packages of a version that the host can install."""
    packages = package_names(version)
    wanted = [f"php{version}-{extension}" for extension in EXTENSIONS]
    candidates = await apt_index.candidates(executor, wanted)
    for package in wanted:
        if apt_index.is_available(candidates, package):
            packages.append(package)
    return packages


async def ensure_repository(executor: NodeExecutor, repository: Repository) -> str:
    """Enable a repository and refresh the index of the host.

    The key, the source and the pins of the repository are written, and the
    index of APT is refreshed afterwards.  The output of APT is returned, so
    the operator sees why a suite was refused.
    """
    for path, content in (
        (KEY_PATH, repository.key),
        (repository.source_path, source_content(repository)),
        (repository.preferences_path, preferences_content(repository)),
    ):
        result = await executor.write_privileged_file(
            path, content, mode=0o644, owner="root", group="root"
        )
        if not result.ok:
            raise PhpRuntimeError(
                f"The repository of {repository.label} could not be written: "
                f"{result.stderr.strip() or result.stdout.strip()}"
            )
    update = await executor.run_command(["/usr/bin/apt-get", "update"], timeout=900)
    if not update.ok:
        raise PhpRuntimeError(
            "The index of the host could not be refreshed: "
            + (update.stderr.strip() or update.stdout.strip() or "apt-get update failed")
        )
    return update.stdout + update.stderr


async def remove_repository(executor: NodeExecutor, repository: Repository) -> None:
    """Remove the source and the pins of a repository."""
    for path in (repository.source_path, repository.preferences_path):
        await executor.remove_file(path)
    await executor.run_command(["/usr/bin/apt-get", "update"], timeout=900)


async def collect_runtimes(executor: NodeExecutor) -> list[PhpRuntime]:
    """The state of every PHP version the panel manages."""
    versions = supported_versions()
    installed = await _installed_packages(executor)
    fpm_packages = [f"php{version}-fpm" for version in versions]
    candidates = await apt_index.candidates(executor, fpm_packages)

    runtimes: list[PhpRuntime] = []
    unresolved: list[str] = []
    for version in versions:
        package = f"php{version}-fpm"
        is_installed = package in installed
        is_available = apt_index.is_available(candidates, package)
        runtime = PhpRuntime(
            version=version,
            installed=is_installed,
            available=is_available,
            package_version=installed.get(package, ""),
        )
        if is_installed:
            runtime.from_repository = "sury" in runtime.package_version
            runtime.service_status = await _service_status(executor, version)
            if runtime.from_repository:
                # The version came from the repository of the maintainer, so
                # the panel names the release that published it.
                unresolved.append(version)
        elif is_available is False:
            unresolved.append(version)
        runtimes.append(runtime)

    resolved = await resolve_repositories(unresolved)
    for version in unresolved:
        runtime = next(item for item in runtimes if item.version == version)
        repository = resolved.get(version)
        if repository is None:
            if runtime.installed:
                runtime.note = "PHP {0} was installed from the repository of Ondřej Surý".format(
                    version
                )
                continue
            runtime.available = False
            runtime.note = (
                f"PHP {version} is not published for {apt_index.host_description()} "
                "nor for the releases the panel may fall back to"
            )
            continue
        runtime.available = True
        runtime.repository = repository
        runtime.from_repository = repository.suite != host_codename()
        if runtime.installed:
            runtime.note = f"PHP {version} was installed from {repository.label}."
        else:
            runtime.note = (
                f"PHP {version} is published for {repository.label}. "
                "The panel enables that repository when the version is installed."
            )
    return runtimes


async def _service_status(executor: NodeExecutor, version: str) -> str:
    """The state of the service of a version."""
    result = await executor.run_command(
        ["/bin/systemctl", "is-active", f"php{version}-fpm"], timeout=30
    )
    status = result.stdout.strip()
    if status:
        return status
    return "active" if result.ok else "inactive"


async def install_version(
    executor: NodeExecutor,
    version: str,
    *,
    report: Any = None,
) -> PhpRuntime:
    """Install a PHP version on the host.

    The repository of the version is enabled when the host does not offer it
    yet, the packages are installed afterwards and the service of the version
    is started.
    """

    async def say(message: str) -> None:
        if report is not None:
            await report(message)

    version = validate_version(version)
    package = f"php{version}-fpm"
    installed = await _installed_packages(executor)
    if package in installed:
        raise PhpRuntimeError(f"PHP {version} is already installed on this host")

    candidates = await apt_index.candidates(executor, [package])
    if apt_index.is_available(candidates, package) is not True:
        repository = await resolve_repository(version)
        if repository is None:
            raise PhpRuntimeError(
                f"PHP {version} is not published for {apt_index.host_description()} "
                "nor for the releases the panel may fall back to"
            )
        await say(
            f"PHP {version} is published for {repository.label}. "
            "The panel enables that repository and refreshes the index of the host..."
        )
        await ensure_repository(executor, repository)
        candidates = await apt_index.candidates(executor, [package])
        if apt_index.is_available(candidates, package) is not True:
            raise PhpRuntimeError(
                f"PHP {version} is still not offered by the repositories of the host "
                f"after {repository.label} was enabled"
            )

    packages = await available_packages(executor, version)
    await say("Installing " + ", ".join(packages) + "...")
    command = ["/usr/bin/apt-get", "install", "-y", "-q", "--no-install-recommends", *packages]
    result = await executor.run_command(command, timeout=1800)
    if not result.ok:
        raise PhpRuntimeError(
            f"The packages of PHP {version} could not be installed: "
            + (result.stderr.strip() or result.stdout.strip() or "apt-get install failed")
        )

    service = f"php{version}-fpm"
    await executor.run_command(["/bin/systemctl", "enable", service], timeout=90)
    restart = await executor.run_command(["/bin/systemctl", "restart", service], timeout=120)
    if not restart.ok:
        raise PhpRuntimeError(
            f"The service {service} could not be started: "
            + (restart.stderr.strip() or restart.stdout.strip())
        )

    installed = await _installed_packages(executor)
    runtime = PhpRuntime(
        version=version,
        installed=package in installed,
        available=True,
        service_status=await _service_status(executor, version),
        package_version=installed.get(package, ""),
        from_repository="sury" in installed.get(package, ""),
        packages=packages,
    )
    await say(f"PHP {version} is installed and the service {service} is running.")
    return runtime


async def uninstall_version(
    executor: NodeExecutor,
    version: str,
    *,
    report: Any = None,
) -> PhpRuntime:
    """Remove a PHP version from the host.

    The repository of the version is removed again when it was the last
    version of that repository, so the host keeps only the packages it needs.
    """

    async def say(message: str) -> None:
        if report is not None:
            await report(message)

    version = validate_version(version)
    package = f"php{version}-fpm"
    installed = await _installed_packages(executor)
    if package not in installed:
        raise PhpRuntimeError(f"PHP {version} is not installed on this host")

    service = f"php{version}-fpm"
    await executor.run_command(["/bin/systemctl", "stop", service], timeout=90)
    await executor.run_command(["/bin/systemctl", "disable", service], timeout=90)

    packages = [name for name in installed if name.startswith(f"php{version}-")]
    await say("Removing " + ", ".join(sorted(packages)) + "...")
    command = ["/usr/bin/apt-get", "purge", "-y", "-q", *sorted(packages)]
    result = await executor.run_command(command, timeout=900)
    if not result.ok:
        raise PhpRuntimeError(
            f"The packages of PHP {version} could not be removed: "
            + (result.stderr.strip() or result.stdout.strip() or "apt-get purge failed")
        )

    remaining = await _installed_packages(executor)
    from_repository = [
        name for name, package_version in remaining.items()
        if name.endswith("-fpm") and "sury" in package_version
    ]
    if not from_repository:
        for repository in candidate_repositories():
            if repository.suite == host_codename():
                continue
            await say(
                f"No PHP version of {repository.label} is installed any more. "
                "The panel removes that repository and restores the packages of the host."
            )
            await remove_repository(executor, repository)
            await executor.run_command(
                ["/usr/bin/apt-get", "install", "-y", "-q", "--allow-downgrades", "php-common"],
                timeout=900,
            )
            break

    return PhpRuntime(
        version=version,
        installed=False,
        available=None,
        service_status="inactive",
        package_version="",
    )

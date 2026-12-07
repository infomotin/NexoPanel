"""The sources a site may be created from.

A site is created from a template of the catalogue, from a Git repository or
from a backup archive.  In every case the same three steps run:

1. the unprivileged worker prepares the files in a private staging directory,
2. the worker verifies the source (a pinned checksum, a public repository or
   a safe archive) and
3. the privileged daemon publishes the prepared tree into the root of the
   site.

The worker never writes into the root of a site itself: it has no permission
to do so, and the daemon only accepts a tree that the worker prepared in its
own staging directory.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import tarfile
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

import httpx

from app.core.config import settings
from app.services.deployment_source import (
    DeploymentSourceError,
    clone_repository,
    detect_archive_format,
    validate_git_ref,
    validate_git_repository_url,
)
from app.services.hosting import site_catalog
from app.services.hosting.domains import DomainError, normalize_hostname
from app.services.hosting.spec import HostingError

#: The download timeout of a template archive.
DOWNLOAD_TIMEOUT_SECONDS = 300

#: The number of redirects the download follows.
MAX_REDIRECTS = 4

#: The names of the file managers that may never appear in an archive.
BLOCKED_NAMES = {".", ".."}


class SiteSourceError(HostingError):
    """Raised when the source of a site cannot be prepared."""


@dataclass(frozen=True)
class DomainEntry:
    """One line of the domain list of the operator.

    The first line of the list is the primary domain of the site, every
    further line is an additional domain.  A line may carry the port the
    site is published on (``www.example.com:8080``); a port of ``0`` means
    the standard ports of the web server.
    """

    domain: str
    port: int = 0

    @property
    def is_wildcard(self) -> bool:
        return self.domain.startswith("*.")

    @property
    def uses_standard_ports(self) -> bool:
        return self.port in (0, 80, 443)


def parse_domain_lines(text: str) -> list[DomainEntry]:
    """Parse the domain list of the operator.

    Every line carries one domain.  Empty lines and lines that start with a
    hash are ignored, so a list may be commented.  A domain may carry the
    port it is published on.
    """
    entries: list[DomainEntry] = []
    seen: set[str] = set()
    for number, raw_line in enumerate((text or "").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        host = line
        port = 0
        if line.startswith("*."):
            host = line
        elif ":" in line:
            host, _, port_text = line.rpartition(":")
            host = host.strip()
            port_text = port_text.strip()
            if not port_text.isdigit():
                raise SiteSourceError(
                    f"The port of line {number} is not a number: {raw_line.strip()!r}"
                )
            port = int(port_text)
            if not 1 <= port <= 65535:
                raise SiteSourceError(
                    f"The port of line {number} is outside of the valid range: {port}"
                )
        if not host:
            raise SiteSourceError(f"Line {number} does not contain a domain.")
        try:
            domain = normalize_hostname(host)
        except DomainError as exc:
            raise SiteSourceError(f"Line {number}: {exc}") from exc
        if domain in seen:
            continue
        seen.add(domain)
        entries.append(DomainEntry(domain=domain, port=port))
    if not entries:
        raise SiteSourceError("At least one domain is required.")
    return entries


# ---------------------------------------------------------------------------
# The staging directory
# ---------------------------------------------------------------------------
def staging_root() -> Path:
    """The directory the worker prepares the sources of the sites in."""
    return Path(settings.HOSTING_SITE_STAGING_DIR)


def new_staging_directory(prefix: str = "site") -> Path:
    """Create a private staging directory for one source."""
    root = staging_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = root / f"{prefix}-{uuid.uuid4().hex}"
    directory.mkdir(mode=0o700)
    return directory


def discard_staging_directory(directory: Path) -> None:
    """Remove a staging directory and everything in it."""
    shutil.rmtree(directory, ignore_errors=True)


# ---------------------------------------------------------------------------
# The download of a template
# ---------------------------------------------------------------------------
def _resolve_addresses(host: str, port: int) -> list[str]:
    """The public addresses of a download host."""
    from app.services.packages import resolve_source_addresses

    try:
        return resolve_source_addresses(host, port)
    except Exception as exc:  # pragma: no cover - depends on the resolver
        raise SiteSourceError(f"The download host {host} could not be resolved") from exc


async def download_archive(url: str, destination: Path, *, max_bytes: int) -> int:
    """Download an archive and return its size.

    The redirect is followed manually and every hop is pinned to a validated
    public address, so a public URL cannot bounce the download into the
    network of the host.
    """
    current = url
    for _ in range(MAX_REDIRECTS):
        parsed = urlsplit(current)
        scheme = parsed.scheme.lower()
        if scheme != "https":
            raise SiteSourceError("The archive is only downloaded over HTTPS.")
        host = parsed.hostname or ""
        if not host:
            raise SiteSourceError("The download URL does not contain a host.")
        if parsed.username or parsed.password:
            raise SiteSourceError("The download URL may not contain credentials.")
        port = parsed.port or 443
        addresses = _resolve_addresses(host, port)
        if not addresses:
            raise SiteSourceError(f"The download host {host} could not be resolved.")
        address = addresses[0]
        netloc = f"[{address}]" if ":" in address else address
        if port != 443:
            netloc = f"{netloc}:{port}"
        pinned = parsed._replace(netloc=netloc).geturl()

        timeout = httpx.Timeout(
            connect=20.0, read=120.0, write=60.0, pool=20.0
        )
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            async with client.stream(
                "GET",
                pinned,
                headers={"Host": parsed.netloc},
                extensions={"sni_hostname": host},
            ) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        raise SiteSourceError(
                            "The download server returned an empty redirect."
                        )
                    current = str(httpx.URL(current).join(location))
                    if not current.lower().startswith("https://"):
                        raise SiteSourceError(
                            "The archive is only downloaded over HTTPS."
                        )
                    continue
                if response.status_code >= 400:
                    raise SiteSourceError(
                        f"The download server responded with HTTP {response.status_code}."
                    )
                total = 0
                with destination.open("wb") as handle:
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > max_bytes:
                            raise SiteSourceError(
                                "The archive exceeds the download limit of the panel."
                            )
                        handle.write(chunk)
                return total
    raise SiteSourceError("The download server redirected too many times.")


def sha256_of_file(path: Path) -> str:
    """The SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


async def fetch_json(url: str, *, max_bytes: int = 2 * 1024 * 1024) -> Any:
    """Read a JSON document from a public HTTPS endpoint.

    The host of the endpoint is resolved and validated like the host of a
    download, so the request can never reach the network of the panel host
    through a name that points into it.
    """
    import json

    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise SiteSourceError("The API is only reached over HTTPS.")
    host = parsed.hostname or ""
    if not host:
        raise SiteSourceError("The API URL does not contain a host.")
    port = parsed.port or 443
    addresses = _resolve_addresses(host, port)
    if not addresses:
        raise SiteSourceError(f"The host {host} could not be resolved.")
    address = addresses[0]
    netloc = f"[{address}]" if ":" in address else address
    if port != 443:
        netloc = f"{netloc}:{port}"
    pinned = parsed._replace(netloc=netloc).geturl()

    timeout = httpx.Timeout(connect=20.0, read=60.0, write=30.0, pool=20.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        async with client.stream(
            "GET",
            pinned,
            headers={
                "Host": parsed.netloc,
                "Accept": "application/vnd.github+json",
                "User-Agent": "NexoPanel",
            },
            extensions={"sni_hostname": host},
        ) as response:
            if response.status_code >= 400:
                raise SiteSourceError(
                    f"The API responded with HTTP {response.status_code}."
                )
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > max_bytes:
                    raise SiteSourceError("The answer of the API is too large.")
    try:
        return json.loads(bytes(data).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SiteSourceError("The API did not answer with a JSON document.") from exc


# ---------------------------------------------------------------------------
# The extraction of an archive
# ---------------------------------------------------------------------------
def _safe_member_name(name: str) -> str:
    """The relative name of an archive member, or an empty string."""
    raw = (name or "").strip()
    if not raw:
        return ""
    raw = raw.replace("\\", "/")
    if raw.startswith("/"):
        return ""
    parts: list[str] = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return ""
        if part in BLOCKED_NAMES:
            return ""
        parts.append(part)
    return "/".join(parts)


def _strip_components(name: str, count: int) -> str:
    """Remove the leading components of an archive member."""
    if count <= 0:
        return name
    parts = name.split("/")
    if len(parts) <= count:
        return ""
    return "/".join(parts[count:])


def _strip_tree(root: Path, destination: Path, count: int) -> None:
    """Copy a tree, removing the leading path components of every member.

    A release archive usually wraps its files in a directory that carries the
    name of the release (``drupal-11.4.14/``).  Removing that prefix makes the
    files of the application the content of the root of the site.
    """
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    if count <= 0:
        for entry in sorted(root.iterdir()):
            if entry.is_symlink():
                continue
            target = destination / entry.name
            if entry.is_dir():
                shutil.copytree(entry, target, symlinks=False, dirs_exist_ok=True)
            else:
                shutil.copy2(entry, target, follow_symlinks=False)
        return

    for current, _dirs, files in os.walk(root):
        current_path = Path(current)
        relative = current_path.relative_to(root)
        parts = relative.parts
        if len(parts) < count:
            # The member lies inside the prefix that is removed; its content
            # is copied when the visitor reaches the prefix itself.
            continue
        remainder = parts[count:]
        target_dir = destination.joinpath(*remainder)
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in files:
            member = current_path / name
            if member.is_symlink() or not member.is_file():
                continue
            shutil.copy2(member, target_dir / name, follow_symlinks=False)


def extract_archive(
    archive: Path,
    destination: Path,
    *,
    max_files: int = site_catalog.MAX_EXTRACTED_FILES,
    max_bytes: int = site_catalog.MAX_EXTRACTED_BYTES,
) -> dict[str, Any]:
    """Extract an archive into a directory, refusing every unsafe member.

    Only regular files and directories are written.  A member that points
    outside of the destination, a symbolic link and a device node are refused,
    and the number of files and the expanded size are bounded.
    """
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    archive_format = detect_archive_format(archive)
    files = 0
    total = 0

    def _target_for(name: str) -> Path | None:
        relative = _safe_member_name(name)
        if not relative:
            return None
        target = destination / relative
        try:
            target.resolve().relative_to(destination.resolve())
        except ValueError:
            return None
        return target

    if archive_format == "zip":
        with zipfile.ZipFile(archive) as bundle:
            for member in bundle.infolist():
                if member.is_dir():
                    target = _target_for(member.filename)
                    if target is not None:
                        target.mkdir(parents=True, exist_ok=True)
                    continue
                if not member.filename.lower().endswith("/"):
                    mode = (member.external_attr >> 16) & 0o170000
                    if mode == 0o120000:  # a symbolic link
                        continue
                target = _target_for(member.filename)
                if target is None:
                    continue
                files += 1
                if files > max_files:
                    raise SiteSourceError(
                        "The archive contains more files than the panel accepts."
                    )
                with bundle.open(member) as source:
                    data = source.read(1024 * 1024)
                    while data:
                        total += len(data)
                        if total > max_bytes:
                            raise SiteSourceError(
                                "The extracted archive is larger than the panel accepts."
                            )
                        with target.open("ab") as handle:
                            handle.write(data)
                        data = source.read(1024 * 1024)
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    target.chmod(0o644)
        return {"format": "zip", "files": files, "bytes": total}

    with tarfile.open(archive, "r:*") as bundle:
        for member in bundle:
            if member.issym() or member.islnk() or member.isdev():
                continue
            target = _target_for(member.name)
            if target is None:
                continue
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                continue
            files += 1
            if files > max_files:
                raise SiteSourceError(
                    "The archive contains more files than the panel accepts."
                )
            extracted = bundle.extractfile(member)
            if extracted is None:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("wb") as handle:
                while True:
                    chunk = extracted.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise SiteSourceError(
                            "The extracted archive is larger than the panel accepts."
                        )
                    handle.write(chunk)
            target.chmod(0o644)
    return {"format": "tar", "files": files, "bytes": total}


def _move_tree(source: Path, destination: Path) -> None:
    """Move the content of a directory into another directory."""
    destination.mkdir(parents=True, exist_ok=True)
    for entry in sorted(source.iterdir()):
        target = destination / entry.name
        if entry.is_symlink():
            continue
        if entry.is_dir():
            shutil.move(str(entry), str(target))
        else:
            shutil.move(str(entry), str(target))


def _select_subtree(root: Path, subtree: str) -> Path:
    """The directory of a release that carries the application."""
    if not subtree:
        return root
    target = root / subtree
    if not target.is_dir():
        raise SiteSourceError(
            f"The release does not contain the expected directory '{subtree}'."
        )
    return target


async def prepare_template(
    template: site_catalog.Template,
    version: site_catalog.TemplateVersion,
    staging: Path,
) -> Path:
    """Download, verify and unpack a template.

    The staging directory receives the prepared tree in its ``source``
    subdirectory; the archive and the extracted files live in its ``work``
    subdirectory and are removed with the staging directory.
    """
    staging.mkdir(mode=0o700, parents=True, exist_ok=True)
    work = staging / "work"
    work.mkdir(mode=0o700, exist_ok=True)
    archive = work / "release.archive"
    await download_archive(
        version.url, archive, max_bytes=site_catalog.MAX_ARCHIVE_BYTES
    )
    digest = sha256_of_file(archive)
    if digest != version.sha256:
        raise SiteSourceError(
            f"The checksum of the archive of {template.name} {version.version} does "
            "not match the catalogue. The release was not installed."
        )

    extracted = work / "extracted"
    extract_archive(archive, extracted)

    layout = template.layout
    root = extracted
    if layout.nested_archive:
        nested = root / layout.nested_archive
        if not nested.is_file():
            raise SiteSourceError(
                f"The release of {template.name} does not contain "
                f"'{layout.nested_archive}'."
            )
        nested_root = work / "nested"
        extract_archive(nested, nested_root)
        root = nested_root

    if layout.strip_components:
        stripped = work / "stripped"
        _strip_tree(root, stripped, layout.strip_components)
        root = stripped

    root = _select_subtree(root, layout.subtree)
    source = staging / "source"
    _move_tree(root, source)
    return source


def prepare_git_source(
    repository_url: str,
    reference: str,
    staging: Path,
) -> Path:
    """Clone a public repository and return the directory with its files."""
    staging.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        url = validate_git_repository_url(repository_url)
    except DeploymentSourceError as exc:
        raise SiteSourceError(str(exc)) from exc
    scheme = urlsplit(url).scheme.lower()
    if scheme != "https":
        raise SiteSourceError(
            "Only HTTPS repositories are supported; a private repository is not "
            "supported by the panel."
        )
    try:
        ref = validate_git_ref(reference) if reference else ""
    except DeploymentSourceError as exc:
        raise SiteSourceError(str(exc)) from exc
    destination = staging / "source"
    try:
        clone_repository(url, destination, ref or None)
    except DeploymentSourceError as exc:
        message = str(exc)
        if "Authentication failed" in message or "could not read Username" in message:
            raise SiteSourceError(
                "The repository could not be read. The panel only supports public "
                "repositories."
            ) from exc
        raise SiteSourceError(message) from exc
    # The metadata of the repository never belongs into the root of a
    # website: it exposes the history of the project and the configuration of
    # the clone to every visitor.
    metadata = destination / ".git"
    if metadata.exists():
        if metadata.is_dir() and not metadata.is_symlink():
            shutil.rmtree(metadata, ignore_errors=True)
        else:
            try:
                metadata.unlink()
            except OSError:
                pass
    return destination


def prepare_backup_source(
    archive: Path, staging: Path, *, unwrap_name: str = ""
) -> Path:
    """Unpack a backup archive and return the directory with its files.

    A backup that the panel itself has written wraps the files of the site in
    a directory that carries the name of the site.  That wrapper is removed
    when the archive carries exactly that directory; every other archive is
    taken as it is, so the files of an uploaded archive stay where they are.
    """
    staging.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not archive.is_file():
        raise SiteSourceError("The backup file does not exist on the host.")
    work = staging / "work"
    work.mkdir(mode=0o700, exist_ok=True)
    extracted = work / "backup"
    extract_archive(archive, extracted)
    entries = list(extracted.iterdir())
    root = extracted
    wanted = (unwrap_name or "").strip()
    if (
        wanted
        and len(entries) == 1
        and entries[0].is_dir()
        and not entries[0].is_symlink()
        and entries[0].name == wanted
    ):
        root = entries[0]
    source = staging / "source"
    _move_tree(root, source)
    return source


# ---------------------------------------------------------------------------
# The publication of a source
# ---------------------------------------------------------------------------
def sanitize_tree(root: Path) -> int:
    """Remove the symbolic links and the special files of a prepared tree.

    A link inside the root of an application would let the application write
    outside of its own root, and the privileged daemon refuses to publish a
    tree that contains one.  The links are therefore removed here, before
    the tree is handed over.
    """
    removed = 0
    for current, dirs, files in os.walk(root, followlinks=False):
        for name in list(dirs):
            path = Path(current) / name
            if path.is_symlink():
                path.unlink()
                dirs.remove(name)
                removed += 1
        for name in files:
            path = Path(current) / name
            if path.is_symlink() or not path.is_file():
                try:
                    path.unlink()
                except OSError:
                    continue
                removed += 1
    return removed


def iter_tree(root: Path) -> Iterable[Path]:
    """Every regular file of a tree."""
    for current, _dirs, files in os.walk(root):
        for name in files:
            path = Path(current) / name
            if path.is_symlink() or not path.is_file():
                continue
            yield path

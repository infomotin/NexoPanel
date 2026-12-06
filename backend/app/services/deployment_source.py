"""Safe deployment source acquisition for archives and Git repositories.

Archive extraction is implemented with Python's archive readers only; no shell,
``tar``, or ``unzip`` process is invoked.  Git acquisition runs an unprivileged
``git`` child with system/global configuration, prompts, hooks, and submodules
disabled.
"""
from __future__ import annotations

import bz2
import gzip
import hashlib
import ipaddress
import lzma
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import tarfile
import tempfile
import threading
import urllib.parse
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from app.core.config import settings

__all__ = [
    "DeploymentCredential",
    "DeploymentSourceError",
    "clone_repository",
    "credential_from_dict",
    "credential_scope_matches",
    "detect_archive_format",
    "hash_source_tree",
    "ingest_archive",
    "validate_credential_scope",
    "validate_git_ref",
    "validate_git_repository_url",
    "validate_known_hosts_scope",
]

_CHUNK_SIZE = 1024 * 1024
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SCP_URL_RE = re.compile(
    r"^(?:(?P<user>[A-Za-z0-9][A-Za-z0-9._-]{0,63})@)?"
    r"(?P<host>[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?)"
    r":(?P<path>[A-Za-z0-9._/@+-]+)$"
)
_SSH_KEY_RE = re.compile(r"-----BEGIN (?:OPENSSH |RSA |EC |DSA )?PRIVATE KEY-----")
_GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,254}$")


class DeploymentSourceError(Exception):
    """A source archive or repository could not be accepted safely."""


@dataclass(frozen=True, slots=True)
class DeploymentCredential:
    """Credential used for one Git acquisition.

    ``type`` is either ``"pat"`` for an HTTPS personal access token or
    ``"ssh_key"`` for an OpenSSH private key. ``secret`` is the token or PEM
    private-key content. ``scope`` is an exact repository URL or an exact
    ``host/owner/repository`` path. Wildcards, host-only grants, and
    path-only grants are not accepted. ``username`` is used for PAT
    authentication and defaults to ``git``. ``known_hosts`` optionally names
    an OpenSSH known-hosts file for SSH credentials.
    """

    type: Literal["pat", "ssh_key"]
    secret: str
    scope: str
    username: str | None = None
    known_hosts: str | None = None


def credential_from_dict(value: Mapping[str, Any]) -> DeploymentCredential:
    """Create a :class:`DeploymentCredential` from a safe dictionary API."""
    if not isinstance(value, Mapping):
        raise DeploymentSourceError("credential must be an object")
    allowed = {"type", "secret", "scope", "username", "known_hosts"}
    unknown = set(value) - allowed
    if unknown:
        raise DeploymentSourceError("credential contains unsupported fields")
    credential_type = value.get("type")
    secret = value.get("secret")
    scope = value.get("scope")
    if credential_type not in {"pat", "ssh_key"}:
        raise DeploymentSourceError("credential type must be pat or ssh_key")
    if not isinstance(secret, str) or not secret:
        raise DeploymentSourceError("credential secret is required")
    if not isinstance(scope, str) or not scope:
        raise DeploymentSourceError("credential scope is required")
    if "*" in scope:
        raise DeploymentSourceError("credential scope may not contain wildcards")
    username = value.get("username")
    known_hosts = value.get("known_hosts")
    if username is not None and not isinstance(username, str):
        raise DeploymentSourceError("credential username is invalid")
    if known_hosts is not None and not isinstance(known_hosts, str):
        raise DeploymentSourceError("credential known_hosts path is invalid")
    return DeploymentCredential(
        type=credential_type,
        secret=secret,
        scope=scope,
        username=username,
        known_hosts=known_hosts,
    )


def detect_archive_format(file_path: Path) -> str:
    """Identify a ZIP or TAR archive by file magic, never by its extension."""
    path = Path(file_path)
    try:
        with path.open("rb") as handle:
            prefix = handle.read(512)
    except OSError as exc:
        raise DeploymentSourceError("archive could not be opened") from exc
    if len(prefix) >= 4 and prefix[:4] in {b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"}:
        return "zip"
    if len(prefix) >= 265 and prefix[257:262] == b"ustar":
        return "tar"
    compressed_opener: Any = None
    if prefix.startswith(b"\x1f\x8b"):
        compressed_opener = gzip.open
    elif prefix.startswith(b"BZh"):
        compressed_opener = bz2.open
    elif prefix.startswith(b"\xfd7zXZ\x00"):
        compressed_opener = lzma.open
    if compressed_opener is not None:
        try:
            with compressed_opener(path, "rb") as compressed:
                tar_header = compressed.read(512)
        except (OSError, EOFError, lzma.LZMAError):
            raise DeploymentSourceError("archive is malformed") from None
        if len(tar_header) >= 265 and tar_header[257:262] == b"ustar":
            return "tar"
    raise DeploymentSourceError("archive is not a supported ZIP or TAR file")


def ingest_archive(file_path: Path, destination: Path) -> dict[str, Any]:
    """Safely extract a ZIP/TAR archive into an empty destination.

    The returned dictionary contains ``format``, ``destination``, ``files``,
    ``directories``, ``expanded_bytes``, and ``tree_sha256``.  All configured
    archive limits are enforced before and during extraction.
    """
    archive_path = Path(file_path)
    destination_path = _prepare_destination(destination)
    archive_format = detect_archive_format(archive_path)
    try:
        archive_bytes = archive_path.stat().st_size
    except OSError as exc:
        raise DeploymentSourceError("archive could not be inspected") from exc
    if archive_bytes <= 0:
        raise DeploymentSourceError("archive is empty")
    max_archive = _positive_limit(settings.DEPLOYMENT_ARCHIVE_MAX_BYTES, "archive byte limit")
    if archive_bytes > max_archive:
        raise DeploymentSourceError("archive exceeds the compressed byte limit")

    try:
        if archive_format == "zip":
            result = _extract_zip(archive_path, destination_path, archive_bytes)
        else:
            result = _extract_tar(archive_path, destination_path, archive_bytes)
    except DeploymentSourceError:
        _remove_extracted_files(destination_path)
        raise
    except (OSError, EOFError, ValueError, zipfile.BadZipFile, tarfile.TarError) as exc:
        _remove_extracted_files(destination_path)
        raise DeploymentSourceError("archive is malformed or could not be extracted") from exc

    result["destination"] = str(destination_path)
    result["tree_sha256"] = hash_source_tree(destination_path)
    return result


class _CloneSizeGuard:
    """Abort a Git clone as soon as it exceeds the configured limits.

    Checking the limits only after the clone finished lets a hostile
    repository fill the worker's disk.  The guard samples the destination
    directory while Git is running and terminates the process group when the
    file count or the expanded byte budget is exceeded.
    """

    def __init__(self, destination: Path, max_files: int, max_bytes: int) -> None:
        self._destination = destination
        self._max_files = max_files
        self._max_bytes = max_bytes
        self._process: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.triggered = False

    def start(self, process: subprocess.Popen[bytes]) -> None:
        self._process = process
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _run(self) -> None:
        while not self._stop.wait(0.5):
            process = self._process
            if process is None or process.poll() is not None:
                continue
            files, total = _directory_usage(self._destination)
            if files > self._max_files or total > self._max_bytes:
                self.triggered = True
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                return


def _directory_usage(root: Path) -> tuple[int, int]:
    """Return the file count and byte total below ``root`` without following links."""
    files = 0
    total = 0
    pending = [root]
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as iterator:
                children = list(iterator)
        except OSError:
            continue
        for child in children:
            try:
                if child.is_symlink():
                    continue
                if child.is_dir(follow_symlinks=False):
                    pending.append(Path(child.path))
                elif child.is_file(follow_symlinks=False):
                    files += 1
                    total += child.stat(follow_symlinks=False).st_size
            except OSError:
                continue
    return files, total


def clone_repository(
    repository_url: str,
    destination: Path,
    branch: str | None = None,
    credential: DeploymentCredential | Mapping[str, Any] | None = None,
    *,
    allowed_hosts: set[str] | None = None,
) -> dict[str, Any]:
    """Clone a public or explicitly allowed Git repository safely.

    HTTPS and scp-style SSH URLs are accepted.  Credentials are never placed
    in the URL or command arguments.  The clone is shallow, single-branch,
    hook-free, submodule-free, and subject to the configured timeout.

    ``allowed_hosts`` overrides the configured Git host allowlist.  It is
    used by the source-build module, which keeps its own allowlist.
    """
    normalized_url = validate_git_repository_url(repository_url, allowed_hosts)
    checked_branch = validate_git_ref(branch) if branch is not None else None
    destination_path = _prepare_destination(destination)
    parsed = _parse_repository_url(normalized_url)

    selected_credential: DeploymentCredential | None
    if credential is None:
        selected_credential = None
    elif isinstance(credential, DeploymentCredential):
        selected_credential = credential
    elif isinstance(credential, Mapping):
        selected_credential = credential_from_dict(credential)
    else:
        raise DeploymentSourceError("credential is invalid")
    if selected_credential is not None:
        if not credential_scope_matches(normalized_url, selected_credential.scope):
            raise DeploymentSourceError("credential scope does not match this repository")
        if parsed["kind"] == "https" and selected_credential.type != "pat":
            raise DeploymentSourceError("HTTPS repositories require a PAT credential")
        if parsed["kind"] == "ssh" and selected_credential.type != "ssh_key":
            raise DeploymentSourceError("SSH repositories require an SSH key credential")
    elif parsed["kind"] == "ssh":
        # Without an explicit SSH credential Git/OpenSSH would fall back to
        # the worker's private keys and the user's SSH configuration. The
        # deployment worker therefore refuses credential-less SSH clones.
        raise DeploymentSourceError("SSH repositories require an SSH key credential")

    resolved_address: str | None = None
    addresses = _resolve_host_addresses(
        parsed["host"], parsed["port"], allowed_hosts=allowed_hosts
    )
    if addresses:
        resolved_address = addresses[0]

    timeout = max(1, int(settings.DEPLOYMENT_GIT_TIMEOUT_SECONDS))
    max_files = _positive_limit(settings.DEPLOYMENT_GIT_MAX_FILES, "Git file limit")
    max_bytes = _positive_limit(settings.DEPLOYMENT_GIT_MAX_BYTES, "Git byte limit")
    env = _git_environment()
    temporary_dir = Path(tempfile.mkdtemp(prefix="nexopanel-git-"))
    helper_path: Path | None = None
    size_guard = _CloneSizeGuard(destination_path, max_files, max_bytes)
    try:
        if selected_credential is not None:
            if parsed["kind"] == "ssh":
                # Pin SSH to the already-validated address. HostKeyAlias
                # preserves known-hosts verification against the original name.
                if resolved_address:
                    env["NEXOPANEL_GIT_SSH_ADDRESS"] = resolved_address
                env["NEXOPANEL_GIT_SSH_HOST"] = parsed["host"]
            helper_path = _prepare_credential_helper(selected_credential, temporary_dir, parsed, env)
        network_config: list[str] = []
        if resolved_address is not None and parsed["kind"] == "https":
            network_config = [
                "-c",
                f"http.curloptResolve={parsed['host']}:{parsed['port']}:{resolved_address}",
            ]
        command = [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "credential.helper=",
            "-c",
            "protocol.allow=never",
            "-c",
            "protocol.https.allow=always",
            "-c",
            "protocol.ssh.allow=always",
            "-c",
            "protocol.file.allow=never",
            "-c",
            "protocol.ext.allow=never",
            "-c",
            "http.followRedirects=false",
            *network_config,
            "clone",
            "--depth=1",
            "--single-branch",
            "--no-tags",
            "--recurse-submodules=no",
        ]
        if checked_branch is not None:
            command.extend(["--branch", checked_branch])
        command.extend([normalized_url, str(destination_path)])

        try:
            # Keep Git's diagnostics in temporary files rather than unbounded
            # pipes.  A hostile repository can print an arbitrary amount of
            # data; the clone result never exposes that data verbatim.
            with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
                process = subprocess.Popen(
                    command,
                    cwd=temporary_dir,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=stdout_file,
                    stderr=stderr_file,
                    start_new_session=True,
                )
                size_guard.start(process)
                try:
                    process.wait(timeout=timeout)
                except subprocess.TimeoutExpired as exc:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
                    _remove_extracted_files(destination_path)
                    raise DeploymentSourceError("Git clone timed out") from exc
                finally:
                    size_guard.stop()
        except FileNotFoundError as exc:
            raise DeploymentSourceError("Git is not available") from exc
        if size_guard.triggered:
            _remove_extracted_files(destination_path)
            raise DeploymentSourceError(
                "Git repository exceeds the configured size limits"
            )
        if process.returncode != 0:
            # Git stderr can contain remote-controlled text; do not expose it.
            _remove_extracted_files(destination_path)
            raise DeploymentSourceError("Git clone failed")

        try:
            _ensure_safe_source_tree(destination_path)
        except DeploymentSourceError:
            _remove_extracted_files(destination_path)
            raise
        source_entries = _source_entries(destination_path)
        files = sum(1 for _, path in source_entries if path.is_file())
        directories = sum(1 for _, path in source_entries if path.is_dir())
        expanded_bytes = sum(
            path.stat().st_size for _, path in source_entries if path.is_file()
        )
        if files + directories > max_files:
            _remove_extracted_files(destination_path)
            raise DeploymentSourceError("Git repository exceeds the file count limit")
        if expanded_bytes > max_bytes:
            _remove_extracted_files(destination_path)
            raise DeploymentSourceError("Git repository exceeds the expanded byte limit")
        metadata = _git_metadata(destination_path)
        commit = metadata.get("commit", "")
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
            _remove_extracted_files(destination_path)
            raise DeploymentSourceError("Git revision could not be verified")
        selected_branch = metadata.get("branch", "") or (checked_branch or "")
        return {
            "format": "git",
            "destination": str(destination_path),
            "files": files,
            "directories": directories,
            "expanded_bytes": expanded_bytes,
            "tree_sha256": hash_source_tree(destination_path),
            "repository_url": normalized_url,
            "branch": selected_branch,
            "commit": commit,
        }
    finally:
        if helper_path is not None:
            try:
                helper_path.chmod(0o600)
            except OSError:
                pass
        shutil.rmtree(temporary_dir, ignore_errors=True)


def validate_git_repository_url(
    repository_url: str, allowed_hosts: set[str] | None = None
) -> str:
    """Validate and normalize an HTTPS or scp-style SSH Git URL."""
    if not isinstance(repository_url, str):
        raise DeploymentSourceError("repository URL must be a string")
    value = repository_url.strip()
    if not value:
        raise DeploymentSourceError("repository URL is required")
    if len(value) > 2048:
        raise DeploymentSourceError("repository URL is too long")
    if _CONTROL_RE.search(value) or " " in value:
        raise DeploymentSourceError("repository URL contains unsafe characters")
    if "://" in value:
        try:
            parsed = urllib.parse.urlsplit(value)
        except ValueError as exc:
            raise DeploymentSourceError("repository URL is invalid") from exc
        if parsed.scheme.lower() != "https":
            raise DeploymentSourceError("only HTTPS and SSH repository URLs are allowed")
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            raise DeploymentSourceError("repository URL userinfo is not allowed")
        if not parsed.hostname:
            raise DeploymentSourceError("repository URL has no host")
        if parsed.query or parsed.fragment:
            raise DeploymentSourceError("repository URL query and fragment are not allowed")
        try:
            port = parsed.port
        except ValueError as exc:
            raise DeploymentSourceError("repository URL port is invalid") from exc
        if port is None:
            port = 443
        if not 1 <= port <= 65535:
            raise DeploymentSourceError("repository URL port is invalid")
        _validate_git_host(parsed.hostname, allowed_hosts)
        path = _validate_repository_path(parsed.path)
        normalized_host = parsed.hostname.lower().rstrip(".")
        return f"https://{normalized_host}:{port}{path}"
    match = _SCP_URL_RE.fullmatch(value)
    if not match:
        raise DeploymentSourceError("repository URL must use HTTPS or scp-style SSH")
    host = match.group("host").lower().removesuffix(".")
    _validate_git_host(host, allowed_hosts)
    path = _validate_repository_path(match.group("path"), allow_relative=True).lstrip("/")
    user = match.group("user")
    prefix = f"{user}@" if user else ""
    return f"{prefix}{host}:{path}"


def validate_git_ref(ref: str) -> str:
    """Validate a branch/tag name without invoking Git."""
    if not isinstance(ref, str):
        raise DeploymentSourceError("Git ref must be a string")
    value = ref.strip()
    if not value or len(value) > 255:
        raise DeploymentSourceError("Git ref is invalid")
    if _CONTROL_RE.search(value) or not _GIT_REF_RE.fullmatch(value):
        raise DeploymentSourceError("Git ref contains unsafe characters")
    if value.startswith("-") or value.endswith((".", "/", ".lock")):
        raise DeploymentSourceError("Git ref is invalid")
    if ".." in value or "//" in value or "@{" in value or value.endswith(".lock"):
        raise DeploymentSourceError("Git ref is invalid")
    if any(part in {"", ".", ".."} for part in value.split("/")):
        raise DeploymentSourceError("Git ref is invalid")
    return value


def validate_credential_scope(scope: str) -> str:
    """Validate and normalize a repository-scoped credential grant.

    Accepted forms are an exact HTTPS URL, an scp-style SSH URL, or
    ``host/owner/repository``. Host-only and path-only scopes are rejected
    because they would authorize more than one repository.
    """
    if not isinstance(scope, str):
        raise DeploymentSourceError("credential scope must be a string")
    value = scope.strip()
    if not value:
        raise DeploymentSourceError("credential scope is required")
    if len(value) > 2048 or _CONTROL_RE.search(value) or "*" in value:
        raise DeploymentSourceError("credential scope is invalid")
    if "://" in value:
        try:
            normalized = validate_git_repository_url(value)
        except DeploymentSourceError as exc:
            raise DeploymentSourceError("credential scope must identify one repository") from exc
        parsed = _parse_repository_url(normalized)
        if parsed["path"].strip("/").count("/") < 1:
            raise DeploymentSourceError("credential scope must identify one repository")
        return normalized
    if ":" in value:
        match = _SCP_URL_RE.fullmatch(value)
        if not match:
            raise DeploymentSourceError("credential scope is invalid")
        host = match.group("host").lower().rstrip(".")
        path = _normalize_repository_path(match.group("path"), allow_relative=True)
        if path.strip("/").count("/") < 1:
            raise DeploymentSourceError("credential scope must identify one repository")
        return f"{host}:{path.lstrip('/')}"
    if "/" in value:
        host, _, path = value.partition("/")
        host = host.lower().rstrip(".")
        if not host or "@" in host or ":" in host:
            raise DeploymentSourceError("credential scope is invalid")
        normalized_path = _normalize_repository_path(path, allow_relative=True)
        if normalized_path.strip("/").count("/") < 1:
            raise DeploymentSourceError("credential scope must identify one repository")
        return f"{host}:{normalized_path.lstrip('/')}"
    raise DeploymentSourceError("credential scope must identify one repository")


def validate_known_hosts_scope(known_hosts: str, scope: str) -> str:
    """Require an exact, non-wildcard host key for the credential scope.

    The SSH transport connects to the validated repository address while using
    the original hostname as ``HostKeyAlias``. A wildcard or hashed host
    pattern cannot prove which repository host was pinned, so those forms are
    rejected. The file may contain additional exact hosts, but it must contain
    at least one entry for the credential's repository host.
    """
    if not isinstance(known_hosts, str):
        raise DeploymentSourceError("SSH known_hosts data is invalid")
    cleaned = known_hosts.strip()
    if not cleaned:
        raise DeploymentSourceError("A pinned known_hosts entry is required")
    if "\x00" in cleaned or _CONTROL_RE.search(cleaned):
        raise DeploymentSourceError("SSH known_hosts data is invalid")

    scope_host = _credential_scope_host(scope)
    matched = False
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("@") or line.startswith("|"):
            raise DeploymentSourceError(
                "SSH known_hosts entries must be exact repository-host pins"
            )
        fields = line.split()
        if len(fields) < 3:
            raise DeploymentSourceError("SSH known_hosts data is invalid")
        host_field = fields[0]
        if "*" in host_field or "?" in host_field or "[" in host_field:
            # Bracketed IPv6/port forms are handled below; wildcard and hashed
            # forms are never accepted.
            if "*" in host_field or "?" in host_field:
                raise DeploymentSourceError(
                    "SSH known_hosts entries must be exact repository-host pins"
                )
        for candidate in host_field.split(","):
            normalized = candidate.strip().lower().rstrip(".")
            if normalized in {scope_host, f"[{scope_host}]:22"}:
                matched = True
    if not matched:
        raise DeploymentSourceError(
            "SSH known_hosts must pin the exact repository host for this credential scope"
        )
    return cleaned


def _credential_scope_host(scope: str) -> str:
    value = str(scope).strip()
    if "://" in value:
        parsed = urllib.parse.urlsplit(value)
        host = str(parsed.hostname or "").lower().rstrip(".")
    else:
        match = _SCP_URL_RE.fullmatch(value)
        if match:
            host = match.group("host").lower().rstrip(".")
        else:
            host = value.split("/", 1)[0].rsplit("@", 1)[-1].lower().rstrip(".")
    if not host or "/" in host or "@" in host or ":" in host:
        raise DeploymentSourceError("Credential scope host is invalid")
    return host


def credential_scope_matches(repository_url: str, scope: str) -> bool:
    """Return whether an exact credential scope authorizes *repository_url*."""
    if not isinstance(scope, str) or not scope.strip():
        return False
    scope_value = scope.strip()
    if _CONTROL_RE.search(scope_value) or len(scope_value) > 2048:
        return False
    try:
        repository = _parse_repository_url(validate_git_repository_url(repository_url))
    except DeploymentSourceError:
        return False

    if "://" in scope_value:
        try:
            scoped = _parse_repository_url(validate_git_repository_url(scope_value))
        except DeploymentSourceError:
            return False
        return _same_repository(repository, scoped)
    if scope_value.startswith("/"):
        # A path without a host is ambiguous across Git providers and is not
        # repository-scoped enough for credential use.
        return False
    if ":" in scope_value:
        host, _, path = scope_value.partition(":")
        if "@" in host:
            host = host.rsplit("@", 1)[1]
        host = host.lower().rstrip(".")
        try:
            scoped_path = _normalize_repository_path(path, allow_relative=True)
        except DeploymentSourceError:
            return False
        expected_port = 443 if repository["kind"] == "https" else 22
        return (
            host == repository["host"]
            and repository["port"] == expected_port
            and scoped_path == repository["path"]
        )
    if "/" in scope_value:
        host, _, path = scope_value.partition("/")
        host = host.lower().rstrip(".")
        try:
            scoped_path = _normalize_repository_path(path, allow_relative=True)
        except DeploymentSourceError:
            return False
        expected_port = 443 if repository["kind"] == "https" else 22
        return (
            host == repository["host"]
            and repository["port"] == expected_port
            and scoped_path == repository["path"]
        )
    # Host-only scopes would authorize every repository on that host.
    return False


def hash_source_tree(root: Path) -> str:
    """Return a deterministic SHA-256 digest of a regular source tree."""
    root_path = Path(root)
    if not root_path.is_dir():
        raise DeploymentSourceError("source tree is not a directory")
    digest = hashlib.sha256()
    entries = _source_entries(root_path)
    for relative, path in sorted(entries, key=lambda item: item[0]):
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            raise DeploymentSourceError("source tree contains an unsupported link")
        if stat.S_ISDIR(mode):
            _hash_record(digest, b"D", relative, b"")
        elif stat.S_ISREG(mode):
            _hash_record(digest, b"F", relative, b"x" if mode & 0o111 else b"-")
            try:
                with path.open("rb") as handle:
                    while chunk := handle.read(_CHUNK_SIZE):
                        digest.update(len(chunk).to_bytes(8, "big"))
                        digest.update(chunk)
            except OSError as exc:
                raise DeploymentSourceError("source tree could not be read") from exc
        else:
            raise DeploymentSourceError("source tree contains a special file")
    return digest.hexdigest()


def _extract_zip(path: Path, destination: Path, archive_bytes: int) -> dict[str, Any]:
    max_files = _positive_limit(settings.DEPLOYMENT_ARCHIVE_MAX_FILES, "archive file limit")
    max_expanded_bytes = _positive_limit(
        settings.DEPLOYMENT_EXTRACTED_MAX_BYTES, "expanded byte limit"
    )
    max_file = _positive_limit(settings.DEPLOYMENT_ARCHIVE_MAX_FILE_BYTES, "per-file byte limit")
    max_ratio = _positive_limit(settings.DEPLOYMENT_ARCHIVE_MAX_RATIO, "compression ratio limit")
    total_expanded = 0
    regular_files = 0
    directories = 0
    destinations: set[str] = set()
    try:
        with zipfile.ZipFile(path, "r") as archive:
            infos = archive.infolist()
            if len(infos) > max_files:
                raise DeploymentSourceError("archive exceeds the file count limit")
            for info in infos:
                if info.flag_bits & 0x1:
                    raise DeploymentSourceError("encrypted archive entries are not allowed")
                if info.file_size < 0 or info.compress_size < 0:
                    raise DeploymentSourceError("archive contains an invalid entry")
                normalized, is_directory = _normalized_archive_path(info.filename)
                if normalized in destinations:
                    raise DeploymentSourceError("archive contains duplicate paths")
                destinations.add(normalized)
                unix_mode = (info.external_attr >> 16) & 0xFFFF
                file_type = stat.S_IFMT(unix_mode)
                if is_directory:
                    if file_type not in (0, stat.S_IFDIR):
                        raise DeploymentSourceError("archive contains a special file")
                    _check_mode_bits(unix_mode)
                else:
                    if file_type not in (0, stat.S_IFREG):
                        raise DeploymentSourceError("archive contains a link or special file")
                    _check_mode_bits(unix_mode)
                    if info.file_size > max_file:
                        raise DeploymentSourceError("archive entry exceeds the per-file byte limit")
                    regular_files += 1
                    total_expanded += info.file_size
                    if regular_files > max_files:
                        raise DeploymentSourceError("archive exceeds the file count limit")
                    if total_expanded > max_expanded_bytes:
                        raise DeploymentSourceError("archive exceeds the expanded byte limit")
                    if total_expanded > archive_bytes * max_ratio:
                        raise DeploymentSourceError("archive exceeds the compression ratio limit")
                    directories += 0
                    continue
                directories += 1
                if directories > max_files:
                    raise DeploymentSourceError("archive exceeds the file count limit")

            for info in infos:
                normalized, is_directory = _normalized_archive_path(info.filename)
                target = _safe_target(destination, normalized)
                if is_directory:
                    _make_directory(target)
                    continue
                executable = bool((info.external_attr >> 16) & 0o111)
                _make_directory(target.parent)
                _extract_zip_member(archive, info, target, max_file, max_expanded_bytes)
                os.chmod(target, 0o755 if executable else 0o644, follow_symlinks=False)
    except DeploymentSourceError:
        raise
    except (OSError, EOFError, RuntimeError, zipfile.BadZipFile, NotImplementedError) as exc:
        raise DeploymentSourceError("archive is malformed or could not be extracted") from exc
    return {
        "format": "zip",
        "files": regular_files,
        "directories": directories,
        "expanded_bytes": total_expanded,
    }


def _extract_zip_member(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    target: Path,
    max_file: int,
    max_expanded: int,
) -> None:
    written = 0
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(target, flags, 0o600)
        with os.fdopen(descriptor, "wb") as output, archive.open(info, "r") as source:
            while chunk := source.read(_CHUNK_SIZE):
                written += len(chunk)
                if written > max_file:
                    raise DeploymentSourceError("archive entry exceeds the per-file byte limit")
                if written > max_expanded:
                    raise DeploymentSourceError("archive exceeds the expanded byte limit")
                output.write(chunk)
    except DeploymentSourceError:
        try:
            target.unlink()
        except OSError:
            pass
        raise
    except (OSError, EOFError, RuntimeError, zipfile.BadZipFile) as exc:
        try:
            target.unlink()
        except OSError:
            pass
        raise DeploymentSourceError("archive is malformed or could not be extracted") from exc


def _extract_tar(path: Path, destination: Path, archive_bytes: int) -> dict[str, Any]:
    max_files = _positive_limit(settings.DEPLOYMENT_ARCHIVE_MAX_FILES, "archive file limit")
    max_expanded_bytes = _positive_limit(
        settings.DEPLOYMENT_EXTRACTED_MAX_BYTES, "expanded byte limit"
    )
    max_file = _positive_limit(settings.DEPLOYMENT_ARCHIVE_MAX_FILE_BYTES, "per-file byte limit")
    max_ratio = _positive_limit(settings.DEPLOYMENT_ARCHIVE_MAX_RATIO, "compression ratio limit")
    total_expanded = 0
    regular_files = 0
    directories = 0
    destinations: set[str] = set()
    try:
        with tarfile.open(path, mode="r:*") as archive:
            for member in archive:
                if member.isdir():
                    is_directory = True
                elif member.isfile():
                    is_directory = False
                else:
                    raise DeploymentSourceError("archive contains a link or special file")
                normalized, normalized_is_directory = _normalized_archive_path(member.name)
                if normalized_is_directory != is_directory:
                    raise DeploymentSourceError("archive contains an invalid path")
                if normalized in destinations:
                    raise DeploymentSourceError("archive contains duplicate paths")
                destinations.add(normalized)
                _check_mode_bits(member.mode)
                if is_directory:
                    directories += 1
                else:
                    if member.size < 0 or member.size > max_file:
                        raise DeploymentSourceError("archive entry exceeds the per-file byte limit")
                    regular_files += 1
                    total_expanded += member.size
                if regular_files + directories > max_files:
                    raise DeploymentSourceError("archive exceeds the file count limit")
                if total_expanded > max_expanded_bytes:
                    raise DeploymentSourceError("archive exceeds the expanded byte limit")
                if total_expanded > archive_bytes * max_ratio:
                    raise DeploymentSourceError("archive exceeds the compression ratio limit")

            for member in archive:
                normalized, is_directory = _normalized_archive_path(member.name)
                target = _safe_target(destination, normalized)
                if is_directory:
                    _make_directory(target)
                    continue
                executable = bool(member.mode & 0o111)
                _make_directory(target.parent)
                _extract_tar_member(archive, member, target, max_file, max_expanded_bytes)
                os.chmod(target, 0o755 if executable else 0o644, follow_symlinks=False)
    except DeploymentSourceError:
        raise
    except (OSError, EOFError, tarfile.TarError) as exc:
        raise DeploymentSourceError("archive is malformed or could not be extracted") from exc
    return {
        "format": "tar",
        "files": regular_files,
        "directories": directories,
        "expanded_bytes": total_expanded,
    }


def _extract_tar_member(
    archive: tarfile.TarFile,
    member: tarfile.TarInfo,
    target: Path,
    max_file: int,
    max_expanded: int,
) -> None:
    written = 0
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    source = archive.extractfile(member)
    if source is None:
        raise DeploymentSourceError("archive entry could not be read")
    try:
        descriptor = os.open(target, flags, 0o600)
        with os.fdopen(descriptor, "wb") as output, source:
            while chunk := source.read(_CHUNK_SIZE):
                written += len(chunk)
                if written > max_file:
                    raise DeploymentSourceError("archive entry exceeds the per-file byte limit")
                if written > max_expanded:
                    raise DeploymentSourceError("archive exceeds the expanded byte limit")
                output.write(chunk)
    except DeploymentSourceError:
        try:
            target.unlink()
        except OSError:
            pass
        raise
    except OSError as exc:
        try:
            target.unlink()
        except OSError:
            pass
        raise DeploymentSourceError("archive could not be extracted") from exc


def _normalized_archive_path(raw_name: str) -> tuple[str, bool]:
    if not isinstance(raw_name, str) or not raw_name:
        raise DeploymentSourceError("archive contains an invalid path")
    if "\x00" in raw_name or _CONTROL_RE.search(raw_name) or "\\" in raw_name:
        raise DeploymentSourceError("archive contains an unsafe path")
    is_directory = raw_name.endswith("/")
    path = PurePosixPath(raw_name)
    if path.is_absolute():
        raise DeploymentSourceError("archive contains an absolute path")
    parts = [part for part in path.parts if part not in {"/", "."}]
    if not parts or any(part == ".." for part in parts):
        raise DeploymentSourceError("archive contains a path traversal")
    if any(
        part.endswith(":")
        or part.startswith(":")
        or (len(part) >= 2 and part[0].isalpha() and part[1] == ":")
        for part in parts
    ):
        raise DeploymentSourceError("archive contains an unsafe path")
    normalized = "/".join(parts)
    return normalized, is_directory


def _safe_target(destination: Path, normalized: str) -> Path:
    relative = normalized.rstrip("/")
    target = destination.joinpath(*PurePosixPath(relative).parts)
    try:
        resolved = target.resolve(strict=False)
        resolved.relative_to(destination.resolve(strict=True))
    except (OSError, ValueError) as exc:
        raise DeploymentSourceError("archive path escapes the destination") from exc
    _reject_existing_symlink_components(destination, target)
    return target


def _make_directory(path: Path) -> None:
    try:
        path.mkdir(mode=0o755, parents=True, exist_ok=True)
        if path.is_symlink():
            raise DeploymentSourceError("archive destination contains a link")
        os.chmod(path, 0o755, follow_symlinks=False)
    except DeploymentSourceError:
        raise
    except OSError as exc:
        raise DeploymentSourceError("archive directory could not be created") from exc


def _check_mode_bits(mode: int) -> None:
    permissions = mode & 0o7777
    if permissions & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
        raise DeploymentSourceError("archive contains unsafe file permissions")
    if permissions & ~0o777:
        raise DeploymentSourceError("archive contains unsafe file permissions")


def _remove_extracted_files(destination: Path) -> None:
    try:
        for child in destination.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
    except OSError:
        pass


def _prepare_destination(destination: Path) -> Path:
    path = Path(destination)
    try:
        if path.exists() and path.is_symlink():
            raise DeploymentSourceError("destination must not be a symbolic link")
        if path.exists():
            if not path.is_dir():
                raise DeploymentSourceError("destination must be a directory")
            if any(path.iterdir()):
                raise DeploymentSourceError("destination must be empty")
        else:
            path.mkdir(parents=True, mode=0o700)
        resolved = path.resolve(strict=True)
        if not resolved.is_dir():
            raise DeploymentSourceError("destination must be a directory")
        return resolved
    except DeploymentSourceError:
        raise
    except OSError as exc:
        raise DeploymentSourceError("destination could not be prepared") from exc


def _positive_limit(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise DeploymentSourceError(f"{name} is invalid")
    return value


def _parse_repository_url(repository_url: str) -> dict[str, Any]:
    if "://" in repository_url:
        parsed = urllib.parse.urlsplit(repository_url)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port or 443
        path = _normalize_repository_path(parsed.path, allow_relative=False)
        return {"kind": "https", "host": host, "port": port, "path": path}
    match = _SCP_URL_RE.fullmatch(repository_url)
    if not match:
        raise DeploymentSourceError("repository URL is invalid")
    host = match.group("host").lower().rstrip(".")
    path = _normalize_repository_path(match.group("path"), allow_relative=True)
    return {"kind": "ssh", "host": host, "port": 22, "path": path}


def _validate_git_host(host: str, allowed_hosts: set[str] | None = None) -> None:
    normalized = host.lower().rstrip(".")
    if not normalized or len(normalized) > 253:
        raise DeploymentSourceError("repository host is invalid")
    if _CONTROL_RE.search(normalized) or "/" in normalized or "@" in normalized:
        raise DeploymentSourceError("repository host is invalid")
    if ":" in normalized:
        raise DeploymentSourceError("repository host is invalid")
    allowed = (
        allowed_hosts
        if allowed_hosts is not None
        else {str(item).lower().rstrip(".") for item in settings.DEPLOYMENT_GIT_ALLOWED_HOSTS}
    )
    if allowed and normalized not in allowed:
        raise DeploymentSourceError("repository host is not in the configured Git allowlist")
    try:
        ipaddress.ip_address(normalized)
    except ValueError:
        pass
    else:
        raise DeploymentSourceError("repository host resolves to a non-public address")
    # Explicitly trusted hosts may resolve to a private address, but they are
    # still resolved and pinned so a later DNS change cannot redirect the
    # acquisition to a different host.
    _resolve_host_addresses(
        normalized, None, allow_private=normalized in allowed, allowed_hosts=allowed
    )


def _resolve_host_addresses(
    host: str,
    port: int | None,
    *,
    allow_private: bool = False,
    allowed_hosts: set[str] | None = None,
) -> list[str]:
    normalized = host.lower().rstrip(".")
    allowed = (
        allowed_hosts
        if allowed_hosts is not None
        else {str(item).lower().rstrip(".") for item in settings.DEPLOYMENT_GIT_ALLOWED_HOSTS}
    )
    allow_private = allow_private or normalized in allowed
    try:
        address_info = socket.getaddrinfo(normalized, port or 443, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise DeploymentSourceError("repository host could not be resolved") from exc
    addresses: list[str] = []
    for info in address_info:
        address = info[4][0]
        try:
            parsed_address = ipaddress.ip_address(address)
        except ValueError:
            continue
        if not allow_private and not parsed_address.is_global:
            raise DeploymentSourceError("repository host resolves to a non-public address")
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise DeploymentSourceError("repository host could not be resolved")
    return addresses


def _validate_repository_path(path: str, allow_relative: bool = False) -> str:
    if not path:
        raise DeploymentSourceError("repository path is invalid")
    if allow_relative and path.startswith("/"):
        raise DeploymentSourceError("repository path is invalid")
    if "\\" in path or _CONTROL_RE.search(path):
        raise DeploymentSourceError("repository path is invalid")
    if any(part == ".." for part in path.split("/")):
        raise DeploymentSourceError("repository path is invalid")
    decoded = urllib.parse.unquote(path)
    if "\\" in decoded or _CONTROL_RE.search(decoded) or ".." in decoded.split("/"):
        raise DeploymentSourceError("repository path is invalid")
    return _normalize_repository_path(path, allow_relative=allow_relative)


def _normalize_repository_path(path: str, allow_relative: bool) -> str:
    del allow_relative
    normalized = path.strip("/")
    if not normalized:
        raise DeploymentSourceError("repository path is invalid")
    normalized = normalized.removesuffix(".git")
    return f"/{normalized}"


def _same_repository(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return (
        left["kind"] == right["kind"]
        and left["host"] == right["host"]
        and left["port"] == right["port"]
        and left["path"] == right["path"]
    )


def _git_metadata(root: Path) -> dict[str, str]:
    """Read immutable revision metadata without invoking a network operation."""
    env = _git_environment()
    result: dict[str, str] = {}
    for key, args in (
        ("commit", ["rev-parse", "HEAD"]),
        ("branch", ["branch", "--show-current"]),
    ):
        try:
            completed = subprocess.run(
                ["git", "-C", str(root), *args],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if completed.returncode == 0:
            value = completed.stdout.strip()
            if value:
                result[key] = value
    return result


def _git_environment() -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ALLOW_PROTOCOL": "https:ssh",
            "GIT_LFS_SKIP_SMUDGE": "1",
            "GIT_SSH_VARIANT": "ssh",
        }
    )
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "SSH_AUTH_SOCK",
        "GIT_PROXY_COMMAND",
        "GIT_CURL_VERBOSE",
        "GIT_TRACE",
        "GIT_TRACE_PACKET",
        "GIT_TRACE_CURL",
    ):
        env.pop(name, None)
    # Environment proxies resolve the requested hostname themselves and can
    # bypass the validated-address pin used for direct Git/curl connections.
    # Acquisition therefore uses the host network path only; administrators can
    # explicitly trust a private Git host through the host allowlist.
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "no_proxy",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        env.pop(name, None)
    for name in list(env):
        if name.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
            env.pop(name, None)
    return env


def _prepare_credential_helper(
    credential: DeploymentCredential,
    temporary_dir: Path,
    parsed: dict[str, Any],
    env: dict[str, str],
) -> Path:
    if credential.type == "pat":
        if parsed["kind"] != "https":
            raise DeploymentSourceError("PAT credentials require an HTTPS repository")
        if not credential.secret or "\x00" in credential.secret or len(credential.secret) > 65_536:
            raise DeploymentSourceError("PAT credential is invalid")
        username = credential.username or "git"
        if len(username) > 255 or _CONTROL_RE.search(username):
            raise DeploymentSourceError("PAT credential username is invalid")
        secret_path = temporary_dir / "credential.secret"
        secret_path.write_text(credential.secret, encoding="utf-8")
        secret_path.chmod(0o600)
        helper_path = temporary_dir / "git-askpass.py"
        helper_path.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "prompt = ' '.join(sys.argv[1:]).lower()\n"
            "if 'username' in prompt:\n"
            "    sys.stdout.write(os.environ.get('NEXOPANEL_GIT_USERNAME', 'git'))\n"
            "else:\n"
            "    with open(os.environ['NEXOPANEL_GIT_SECRET_FILE'], encoding='utf-8') as handle:\n"
            "        sys.stdout.write(handle.read())\n",
            encoding="utf-8",
        )
        helper_path.chmod(0o700)
        env["NEXOPANEL_GIT_USERNAME"] = username
        env["NEXOPANEL_GIT_SECRET_FILE"] = str(secret_path)
        env["GIT_ASKPASS"] = str(helper_path)
        return helper_path

    if (
        not credential.secret
        or len(credential.secret) > 1_048_576
        or not _SSH_KEY_RE.search(credential.secret)
        or "PRIVATE KEY" not in credential.secret
    ):
        raise DeploymentSourceError("SSH credential does not contain a private key")
    if not credential.known_hosts:
        # Without an explicit known_hosts pin OpenSSH would fall back to the
        # worker's own known_hosts file, which is not bound to this
        # repository scope.
        raise DeploymentSourceError("SSH credential requires a pinned known_hosts file")
    key_path = temporary_dir / "id_deploy"
    key_path.write_text(credential.secret, encoding="utf-8")
    key_path.chmod(0o600)
    helper_path = temporary_dir / "git-ssh.py"
    helper_path.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "ssh = '/usr/bin/ssh'\n"
        "args = [ssh, '-F', '/dev/null', '-o', 'BatchMode=yes', "
        "'-o', 'IdentitiesOnly=yes', '-o', 'StrictHostKeyChecking=yes']\n"
        "known = os.environ.get('NEXOPANEL_GIT_KNOWN_HOSTS')\n"
        "if known:\n"
        "    args.extend(['-o', 'UserKnownHostsFile=' + known])\n"
        "args.extend(['-i', os.environ['NEXOPANEL_GIT_KEY_FILE']])\n"
        "command_args = list(sys.argv[1:])\n"
        "address = os.environ.get('NEXOPANEL_GIT_SSH_ADDRESS')\n"
        "original_host = os.environ.get('NEXOPANEL_GIT_SSH_HOST')\n"
        "if address and command_args:\n"
        "    target = command_args[0]\n"
        "    user = ''\n"
        "    if '@' in target:\n"
        "        user, target = target.rsplit('@', 1)\n"
        "    if ':' in target:\n"
        "        _, path = target.split(':', 1)\n"
        "        host_part = '[' + address + ']' if ':' in address else address\n"
        "        target = host_part + ':' + path\n"
        "    else:\n"
        "        target = '[' + address + ']' if ':' in address else address\n"
        "    command_args[0] = (user + '@' if user else '') + target\n"
        "    if original_host:\n"
        "        args.extend(['-o', 'HostKeyAlias=' + original_host])\n"
        "args.extend(command_args)\n"
        "os.execv(ssh, args)\n",
        encoding="utf-8",
    )
    helper_path.chmod(0o700)
    env["NEXOPANEL_GIT_KEY_FILE"] = str(key_path)
    env["GIT_SSH"] = str(helper_path)
    if credential.known_hosts:
        known_hosts = Path(credential.known_hosts)
        if not known_hosts.is_file() or known_hosts.is_symlink():
            raise DeploymentSourceError("SSH known_hosts file is unavailable")
        try:
            if stat.S_IMODE(known_hosts.stat().st_mode) & 0o077:
                raise DeploymentSourceError("SSH known_hosts file is too permissive")
        except OSError as exc:
            raise DeploymentSourceError("SSH known_hosts file is unavailable") from exc
        env["NEXOPANEL_GIT_KNOWN_HOSTS"] = str(known_hosts.resolve())
    return helper_path


def _reject_existing_symlink_components(destination: Path, target: Path) -> None:
    try:
        relative = target.relative_to(destination)
    except ValueError as exc:
        raise DeploymentSourceError("archive path escapes the destination") from exc
    current = destination
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise DeploymentSourceError("archive destination contains a symbolic link")


def _ensure_safe_source_tree(root: Path) -> None:
    for _, path in _source_entries(root):
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            raise DeploymentSourceError("repository contains a symbolic link")
        if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            raise DeploymentSourceError("repository contains a special file")


def _tree_size(root: Path) -> int:
    total = 0
    for _, path in _source_entries(root):
        if path.is_file() and not path.is_symlink():
            total += path.stat().st_size
    return total


def _source_entries(root: Path) -> list[tuple[str, Path]]:
    """List every source entry without following directory symlinks.

    ``Path.rglob`` follows directory symlinks on Python 3.11/3.12, so a
    hostile repository containing a self-referencing link could make the
    traversal loop forever. The explicit walk never descends into a symlink.
    """
    entries: list[tuple[str, Path]] = []
    pending = [Path(root)]
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as iterator:
                children = list(iterator)
        except OSError as exc:
            raise DeploymentSourceError("source tree could not be read") from exc
        for child in children:
            path = Path(child.path)
            try:
                relative_path = path.relative_to(root)
            except ValueError:
                continue
            if relative_path.parts and relative_path.parts[0] == ".git":
                continue
            entries.append((relative_path.as_posix(), path))
            try:
                is_directory = child.is_dir(follow_symlinks=False)
            except OSError:
                is_directory = False
            if is_directory:
                pending.append(path)
    return entries


def _hash_record(digest: Any, kind: bytes, relative: str, metadata: bytes) -> None:
    path_bytes = relative.encode("utf-8", errors="surrogateescape")
    digest.update(kind)
    digest.update(len(path_bytes).to_bytes(8, "big"))
    digest.update(path_bytes)
    digest.update(len(metadata).to_bytes(8, "big"))
    digest.update(metadata)

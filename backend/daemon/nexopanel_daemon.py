"""Privilege-separated root helper daemon listening on a 0600 Unix domain socket.

Strict command-schema validation ensures only allowlisted binaries *and* only
arguments matching a per-binary schema can be executed, and only permitted
configuration paths can be mutated by the unprivileged FastAPI worker.

Security notes:
* The allowlist is intentionally minimal: every binary listed here is actually
  used by the control plane, and each one has an argument schema below.  A
  binary on its own is never enough (e.g. ``/usr/bin/cp`` or ``/usr/bin/tar``
  are only usable with paths inside the panel-owned roots).
* File writes use ``O_NOFOLLOW`` and create the target with its final mode, so
  a symlink planted by a less-privileged user cannot redirect a root write and
  secrets are never briefly world-readable.
"""
from __future__ import annotations

import asyncio
import base64
import errno
import functools
import grp
import ipaddress
import json
import os
import pwd
import re
import resource
import shutil
import signal
import socket
import stat
import struct
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SOCKET_PATH = Path(os.environ.get("NEXOPANEL_DAEMON_SOCKET_PATH", "/run/nexopanel/daemon.sock"))

# SQL dumps are streamed to the database client on stdin, so a single request
# line can legitimately be large (up to this cap) rather than the 64 KiB default.
MAX_REQUEST_BYTES = 64 * 1024 * 1024

ALLOWED_BINARIES: set[str] = {
    "/usr/sbin/nginx",
    "/bin/systemctl",
    "/usr/bin/systemctl",
    "/usr/bin/apt-get",
    "/usr/bin/dpkg-query",
    "/usr/sbin/named-checkzone",
    "/usr/bin/named-checkzone",
    "/usr/sbin/named-checkconf",
    "/usr/bin/named-checkconf",
    "/usr/sbin/postsuper",
    "/usr/sbin/postqueue",
    "/usr/sbin/postmap",
    "/usr/sbin/postfix",
    "/usr/bin/doveconf",
    "/usr/bin/mariadb",
    "/usr/bin/mariadb-dump",
    "/usr/bin/mysql",
    "/usr/bin/mysql-dump",
    "/usr/bin/psql",
    "/usr/bin/pg_dump",
    "/usr/bin/certbot",
    "/usr/sbin/ufw",
    "/usr/bin/fail2ban-client",
    "/usr/sbin/sshd",
    "/usr/bin/sshd",
    "/usr/bin/docker",
    "/usr/bin/ss",
    "/bin/cp",
    "/usr/bin/cp",
    "/usr/bin/apt-cache",
    "/usr/bin/add-apt-repository",
    "/usr/bin/git",
    "/usr/bin/curl",
    "/bin/tar",
    "/usr/bin/tar",
    "/usr/bin/make",
    "/usr/bin/cmake",
    "/usr/bin/python3",
    "/usr/bin/which",
    "/bin/sync",
    "/usr/bin/sync",
    "/bin/journalctl",
    "/usr/bin/journalctl",
    # The read-only inspection commands of the ChatOps assistant.  They are
    # restricted to the roots of the panel by their argument schema.
    "/bin/ls",
    "/usr/bin/ls",
    "/bin/cat",
    "/usr/bin/cat",
    "/bin/head",
    "/usr/bin/head",
    "/bin/tail",
    "/usr/bin/tail",
    "/bin/grep",
    "/usr/bin/grep",
    "/bin/ps",
    "/usr/bin/ps",
    "/bin/df",
    "/usr/bin/df",
    "/bin/du",
    "/usr/bin/du",
    "/bin/free",
    "/usr/bin/free",
    "/bin/uptime",
    "/usr/bin/uptime",
    "/bin/stat",
    "/usr/bin/stat",
    "/bin/wc",
    "/usr/bin/wc",
    "/bin/diff",
    "/usr/bin/diff",
    "/bin/id",
    "/usr/bin/id",
    "/bin/whoami",
    "/usr/bin/whoami",
    "/bin/uname",
    "/usr/bin/uname",
    "/bin/hostname",
    "/usr/bin/hostname",
    "/bin/date",
    "/usr/bin/date",
    "/bin/find",
    "/usr/bin/find",
    # Rust toolchain (system-wide rustup installation under /usr/local).
    "/usr/local/bin/cargo",
    "/usr/bin/cargo",
    "/usr/local/bin/rustc",
    "/usr/bin/rustc",
    "/usr/local/bin/rustup",
    "/usr/bin/rustup",
    # Node toolchain. The panel runs `npm ci` / `npm run build` as part of the
    # application build pipeline, always under the site's own account.
    "/usr/bin/npm",
    "/usr/local/bin/npm",
    # Privilege-dropping wrapper used to compile Rust crates as the site user
    # instead of as root (cargo build executes arbitrary build.rs code).
    "/usr/bin/setpriv",
}

# The PHP-FPM binaries of the versions the panel may provision.  They are
# only used to validate a pool configuration (``-t``).
PHP_FPM_VERSIONS: tuple[str, ...] = (
    "7.0",
    "7.1",
    "7.2",
    "7.3",
    "7.4",
    "8.0",
    "8.1",
    "8.2",
    "8.3",
    "8.4",
    "8.5",
)
ALLOWED_BINARIES |= {f"/usr/sbin/php-fpm{version}" for version in PHP_FPM_VERSIONS}

ALLOWED_WRITE_PREFIXES: tuple[str, ...] = (
    "/etc/nginx/",
    "/etc/bind/",
    "/etc/postfix/",
    "/etc/dovecot/",
    "/etc/opendkim/",
    "/etc/letsencrypt/",
    "/etc/systemd/system/",
    # The repositories of APT: the package manager enables the repository of
    # Ondřej Surý when a PHP version is missing on the host, and pins it below
    # the packages of the host.
    "/etc/apt/sources.list.d/",
    "/etc/apt/preferences.d/",
    "/etc/apt/trusted.gpg.d/",
    # The FTP daemon: the panel writes the configuration of pure-ftpd (the
    # passive port range, the anonymous access) and keeps the login shell of
    # the FTP accounts in the list of the shells PAM accepts.
    "/etc/pure-ftpd/",
    "/etc/shells",
    "/var/www/",
    "/var/mail/vhosts/",
    "/var/backups/nexopanel/",
    # The application hosting plane: the PHP-FPM pools of the applications,
    # their roots, their log directories and the helper scripts of the
    # application units.
    "/etc/php/",
    "/srv/apps/",
    # The document root of an FTP account may live in the home of a user.
    "/home/",
    "/var/log/panel/",
    "/usr/lib/nexopanel/",
)

# The configuration roots the panel may read (and inspect) for a hosted
# application.  The read operation never reaches outside these trees, so the
# privileged daemon cannot be used to exfiltrate arbitrary files.
HOSTING_READ_PREFIXES: tuple[str, ...] = (
    "/etc/nginx/sites-available/",
    "/etc/nginx/sites-enabled/",
    "/etc/php/",
    "/etc/systemd/system/",
    "/etc/letsencrypt/",
    "/srv/apps/",
    "/run/apps/",
    "/var/log/panel/",
    "/usr/lib/nexopanel/",
)

# Application sources that the coding agent may edit. The grant is made with
# a POSIX ACL for the panel account only; it does not make the source world
# writable and it leaves the application's own owner in place. The roots are
# configurable so the panel and this daemon always enforce the same boundary.
def _configured_agent_source_prefixes() -> tuple[str, ...]:
    roots = (
        os.environ.get("NEXOPANEL_HOSTING_APP_ROOT", "/srv/apps"),
        os.environ.get("NEXOPANEL_WEB_ROOT_BASE", "/var/www"),
    )
    prefixes: list[str] = []
    for raw in roots:
        value = (raw or "").strip()
        if not value:
            continue
        try:
            resolved = Path(value).resolve(strict=False)
        except OSError:
            continue
        # The filesystem root is never an application-source boundary.
        if resolved == Path(resolved.anchor):
            continue
        prefix = f"{resolved}/"
        if prefix not in prefixes:
            prefixes.append(prefix)
    return tuple(prefixes)


AGENT_SOURCE_PREFIXES: tuple[str, ...] = _configured_agent_source_prefixes()

# Dependency and cache trees are managed by the application runtime. They are
# large and do not belong to the source the operator asks the agent to edit.
# The credential directories of the developer tools are excluded as well.
AGENT_SOURCE_EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        ".aws",
        ".docker",
        ".gnupg",
        ".kube",
        ".mypy_cache",
        ".pytest_cache",
        ".ssh",
        ".tox",
        ".venv",
        "__pycache__",
        "node_modules",
        "venv",
        "vendor",
    }
)

# Secret material stays outside the ACL grant. The OpenCode configuration
# denies the environment files as well, but the Unix permissions are the
# authoritative boundary.
AGENT_SOURCE_SECRET_FILES: frozenset[str] = frozenset(
    {
        ".env",
        ".git-credentials",
        ".htpasswd",
        ".netrc",
        ".npmrc",
        ".pypirc",
        "credentials.json",
        "htpasswd",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "id_rsa",
        "master.key",
        "wp-config.php",
    }
)

# Private keys, certificates and credential files are recognized by their
# name, not only by an exact file name.
AGENT_SOURCE_SECRET_SUFFIXES: tuple[str, ...] = (
    ".env",
    ".jks",
    ".key",
    ".keystore",
    ".p12",
    ".pem",
    ".pfx",
    ".ppk",
)

AGENT_SOURCE_SECRET_PREFIXES: tuple[str, ...] = (
    ".env.",
    "credential",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "id_rsa",
    "secret.",
    "secrets.",
)

# SSH daemon configuration. Deliberately narrower than ALLOWED_WRITE_PREFIXES:
# only the main config and the drop-in directory may be touched, so the SSH
# hardening module cannot be used to reach unrelated files under /etc/ssh
# (private host keys, authorized_keys, known_hosts).
SSH_CONFIG_PREFIXES: tuple[str, ...] = (
    "/etc/ssh/sshd_config",
    "/etc/ssh/sshd_config.d/",
)
# Directories that may contain the files above. These are used to validate the
# parent of a file before a privileged write, so that a symlinked parent
# directory cannot redirect the write outside the intended tree.
SSH_CONFIG_DIRS: tuple[str, ...] = (
    "/etc/ssh/",
)

ALLOWED_LOG_PREFIXES: tuple[str, ...] = (
    "/var/log/",
    "/var/log/nginx/",
    "/var/log/mysql/",
    "/var/log/mariadb/",
    "/var/log/postgresql/",
    "/var/log/nexopanel/",
    "/var/log/mail/",
    "/var/log/fail2ban/",
)

# The read-only inspection commands of the ChatOps assistant.  They are used
# to look at the state of the host and at the source of the hosted
# applications.  The commands may not write anything, may not start another
# program and may only read inside the roots below - the secrets of the host
# (``/etc/shadow``, ``/etc/nexopanel``, the private keys of the SSH daemon)
# stay outside of them.
CHATOPS_READ_PREFIXES: tuple[str, ...] = (
    "/var/www/",
    "/srv/apps/",
    "/run/apps/",
    "/var/lib/nexopanel/deployments/",
    "/var/lib/nexopanel/workspace/",
    "/opt/nexopanel/",
    "/var/log/",
    "/etc/nginx/sites-available/",
    "/etc/nginx/sites-enabled/",
    "/etc/systemd/system/",
    "/etc/letsencrypt/",
)

# The inspection commands and the flags of each of them that take a value.
CHATOPS_READ_BINARIES: dict[str, frozenset[str]] = {
    "/bin/ls": frozenset(),
    "/usr/bin/ls": frozenset(),
    "/bin/cat": frozenset(),
    "/usr/bin/cat": frozenset(),
    "/bin/head": frozenset({"-n", "--lines"}),
    "/usr/bin/head": frozenset({"-n", "--lines"}),
    "/bin/tail": frozenset({"-n", "--lines"}),
    "/usr/bin/tail": frozenset({"-n", "--lines"}),
    "/bin/grep": frozenset(
        {
            "-A",
            "-B",
            "-C",
            "-e",
            "-m",
            "--after-context",
            "--before-context",
            "--context",
            "--exclude",
            "--include",
            "--max-count",
            "--regexp",
        }
    ),
    "/usr/bin/grep": frozenset(
        {
            "-A",
            "-B",
            "-C",
            "-e",
            "-m",
            "--after-context",
            "--before-context",
            "--context",
            "--exclude",
            "--include",
            "--max-count",
            "--regexp",
        }
    ),
    "/bin/ps": frozenset({"-o", "-p", "-u", "--pid", "--sort", "--user"}),
    "/usr/bin/ps": frozenset({"-o", "-p", "-u", "--pid", "--sort", "--user"}),
    "/bin/df": frozenset(),
    "/usr/bin/df": frozenset(),
    "/bin/du": frozenset({"-d", "--max-depth"}),
    "/usr/bin/du": frozenset({"-d", "--max-depth"}),
    "/bin/free": frozenset(),
    "/usr/bin/free": frozenset(),
    "/bin/uptime": frozenset(),
    "/usr/bin/uptime": frozenset(),
    "/bin/stat": frozenset({"-c", "-f", "--format"}),
    "/usr/bin/stat": frozenset({"-c", "-f", "--format"}),
    "/bin/wc": frozenset(),
    "/usr/bin/wc": frozenset(),
    "/bin/diff": frozenset(),
    "/usr/bin/diff": frozenset(),
    "/bin/id": frozenset(),
    "/usr/bin/id": frozenset(),
    "/bin/whoami": frozenset(),
    "/usr/bin/whoami": frozenset(),
    "/bin/uname": frozenset(),
    "/usr/bin/uname": frozenset(),
    "/bin/hostname": frozenset(),
    "/usr/bin/hostname": frozenset(),
    "/bin/date": frozenset(),
    "/usr/bin/date": frozenset(),
    "/bin/find": frozenset(
        {
            "-iname",
            "-maxdepth",
            "-mindepth",
            "-name",
            "-newer",
            "-path",
            "-printf",
            "-size",
            "-type",
        }
    ),
    "/usr/bin/find": frozenset(
        {
            "-iname",
            "-maxdepth",
            "-mindepth",
            "-name",
            "-newer",
            "-path",
            "-printf",
            "-size",
            "-type",
        }
    ),
}

# The flags of the inspection commands that only change the output.
CHATOPS_READ_FLAGS: frozenset[str] = frozenset(
    {
        "-a",
        "-A",
        "-b",
        "-c",
        "-C",
        "-d",
        "-h",
        "-H",
        "-i",
        "-I",
        "-l",
        "-L",
        "-n",
        "-N",
        "-p",
        "-P",
        "-q",
        "-r",
        "-R",
        "-s",
        "-S",
        "-t",
        "-u",
        "-U",
        "-w",
        "-x",
        "--all",
        "--color=never",
        "--dereference",
        "--directory",
        "--file",
        "--human-readable",
        "--inode",
        "--long",
        "--null",
        "--reverse",
        "--summarize",
        "--time",
        "--type",
    }
)

# The flags of the inspection commands that would change the host or run
# another program.
CHATOPS_READ_FORBIDDEN_FLAGS: frozenset[str] = frozenset(
    {
        "-delete",
        "-exec",
        "-execdir",
        "-ok",
        "-okdir",
        "-f",
        "--follow",
        "--to",
        "--output",
    }
)

# The value of a flag of an inspection command is never a path.
CHATOPS_READ_VALUE_RE = re.compile(r"^[A-Za-z0-9_.:+*?@,%=-]{1,128}$")

# How the positional arguments of an inspection command are read:
#   "all"       - every argument names a file or a directory,
#   "none"      - the command takes no file at all,
#   "first"     - only the first argument names a file (the pattern of a
#                 search follows it),
#   "after"     - the first argument is a pattern, the others name files.
CHATOPS_READ_POSITIONALS: dict[str, str] = {
    "/bin/ls": "all",
    "/usr/bin/ls": "all",
    "/bin/cat": "all",
    "/usr/bin/cat": "all",
    "/bin/head": "all",
    "/usr/bin/head": "all",
    "/bin/tail": "all",
    "/usr/bin/tail": "all",
    "/bin/grep": "after",
    "/usr/bin/grep": "after",
    "/bin/ps": "none",
    "/usr/bin/ps": "none",
    "/bin/df": "all",
    "/usr/bin/df": "all",
    "/bin/du": "all",
    "/usr/bin/du": "all",
    "/bin/free": "none",
    "/usr/bin/free": "none",
    "/bin/uptime": "none",
    "/usr/bin/uptime": "none",
    "/bin/stat": "all",
    "/usr/bin/stat": "all",
    "/bin/wc": "all",
    "/usr/bin/wc": "all",
    "/bin/diff": "all",
    "/usr/bin/diff": "all",
    "/bin/id": "none",
    "/usr/bin/id": "none",
    "/bin/whoami": "none",
    "/usr/bin/whoami": "none",
    "/bin/uname": "none",
    "/usr/bin/uname": "none",
    "/bin/hostname": "none",
    "/usr/bin/hostname": "none",
    "/bin/date": "none",
    "/usr/bin/date": "none",
    "/bin/find": "first",
    "/usr/bin/find": "first",
}

# Scheduled task scripts. The unprivileged worker writes the task scripts
# here; the daemon is the only component that may execute them, because only
# the daemon can drop to the account the operator selected for the task.
CRON_SCRIPT_DIR = os.environ.get("NEXOPANEL_CRON_SCRIPT_DIR", "/var/lib/nexopanel/cron/scripts")
CRON_SCRIPT_PREFIXES: tuple[str, ...] = (f"{CRON_SCRIPT_DIR.rstrip('/')}/",)

# Accounts a scheduled task may run as. ``root`` keeps the daemon's own
# privileges, every other account is dropped to with the target uid/gid.
CRON_EXEC_USERS: tuple[str, ...] = ("root", "www-data", "nexopanel")

# Interpreters a task script may use.
CRON_INTERPRETERS: dict[str, str] = {
    "bash": "/bin/bash",
    "python": "/usr/bin/python3",
}

# Root-only scratch directory is no longer needed: the control plane performs
# archive handling in-process (tarfile) and downloads through the API worker.

# Roots the file manager may mutate through the privileged daemon. This is
# Managed mailbox storage. Mailbox contents are readable only by root, so
# the API worker delegates listing, reading, moving and deleting messages to
# these operations. The scope is the Maildir tree only - never the whole
# /var/mail directory.
MAILBOX_PREFIXES: tuple[str, ...] = (
    "/var/mail/vhosts/",
)

# Mail configuration files that the control plane may read in order to update
# a managed block without destroying administrator-owned settings. This is an
# exact allowlist, separate from the general file-manager read operation.
MAIL_CONFIG_FILES: tuple[str, ...] = (
    "/etc/postfix/main.cf",
)

# UFW's raw iptables rule files. ufw has no CLI support for blocking every
# ICMP type (its `proto` keyword only knows tcp/udp/igmp/...), so the panel
# manages a clearly delimited block inside these files instead.
UFW_RULES_PREFIXES: tuple[str, ...] = (
    "/etc/ufw/before.rules",
    "/etc/ufw/before6.rules",
)
# Directory that may contain the files above; used for the parent check.
UFW_RULES_DIRS: tuple[str, ...] = (
    "/etc/ufw/",
)

# intentionally narrower than ALLOWED_WRITE_PREFIXES: the file manager must
# never be able to touch system configuration such as /etc/nginx/nginx.conf.
FILE_MANAGER_PREFIXES: tuple[str, ...] = (
    "/var/www/",
    "/var/backups/nexopanel/",
    "/etc/nginx/sites-available/",
)

# Private staging directory used to hand content (archives, extracted trees)
# from the unprivileged worker over to the privileged daemon. Only files that
# live inside this directory may be installed into the panel-owned roots.
TEMP_BASE = Path(os.environ.get("NEXOPANEL_DAEMON_TEMP_DIR", "/run/nexopanel/tmp"))

# The second staging root holds the prepared sources of the hosted sites (a
# template release, a Git clone or a backup archive).  It lives on the disk
# of the host because a release may be larger than the memory of a tmpfs.
STAGING_ROOTS: tuple[Path, ...] = (
    TEMP_BASE,
    Path(
        os.environ.get(
            "NEXOPANEL_DAEMON_SITE_STAGING_DIR", "/var/lib/nexopanel/site-staging"
        )
    ),
)

# The roots of the hosted applications.  Only the publish operation of a
# site may write into them, and only with a tree the worker prepared in one
# of the staging roots above.
APP_ROOT_PREFIXES: tuple[str, ...] = (
    "/srv/apps/",
)

# The roots the removal of an application may clean up: the root of the
# application itself and the directory with its log files.
APP_REMOVAL_PREFIXES: tuple[str, ...] = (
    "/srv/apps/",
    "/var/log/panel/",
)

# A source build is compiled and installed *unprivileged* into a staging
# directory. Only this daemon may publish the result, and only below the
# prefixes listed here: a build can never overwrite the panel, the operating
# system or a hosted site.
SOURCE_INSTALL_PREFIXES: tuple[str, ...] = (
    "/usr/local",
)

# Limits for the privileged publish step of a source build.
SOURCE_INSTALL_MAX_FILES = 50_000
SOURCE_INSTALL_MAX_BYTES = 2 * 1024 * 1024 * 1024

# `cp` is only used to migrate FTP home directories, so it is restricted to the
# panel-owned web/backups roots instead of every writable configuration root.
CP_ALLOWED_PREFIXES: tuple[str, ...] = (
    "/var/www/",
    "/var/backups/nexopanel/",
)

# The local LLM engine. The panel may switch the active model, but it may not
# write arbitrary content into the engine configuration: only the model path
# and its alias may change, and the model must be a real file inside the
# engine's model directory.
LLM_ENV_FILE = "/etc/nexopanel/llm.env"
LLM_MODELS_DIR = "/var/lib/nexopanel/llm/models/"
LLM_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# The environment file of the OpenCode agent. It carries the password of the
# agent server and the API keys of the providers the operator connected to
# the coding agent. The panel may only set the provider keys; the password
# and the host/port settings stay untouched.
AGENT_ENV_FILE = Path(os.environ.get("NEXOPANEL_AGENT_ENV_FILE", "/etc/nexopanel/agent.env"))
AGENT_ENV_KEY_RE = re.compile(r"^NEXOPANEL_AGENT_PROVIDER_[A-Z0-9_]{1,48}$")
AGENT_ENV_VALUE_MAX_BYTES = 4096

SERVICE_UNIT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.@-]{0,63}(\.service)?$")
PACKAGE_NAME_RE = re.compile(r"^[a-z0-9*][a-z0-9+.:=~*-]{0,127}$")
DB_IDENTIFIER_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,62}$")
ZONE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,253}$")
DOCKER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
DOCKER_IMAGE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/:@-]{0,255}$")
DOMAIN_RE = re.compile(r"^(?:\*\.)?(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}$")

# The Unix socket of a local database server.
DB_SOCKET_RE = re.compile(r"^/(?:run|var/run|tmp)/[A-Za-z0-9_./-]*\.sock$")
PORT_SPEC_RE = re.compile(r"^(?:\d{1,5})(?::\d{1,5})?/(?:tcp|udp)$")

SYSTEMCTL_ACTIONS = {
    "start",
    "stop",
    "restart",
    "reload",
    "reload-or-restart",
    "force-reload",
    "status",
    "is-active",
    "enable",
    "disable",
    "reopen",
    "reopenlogs",
}

APT_ACTIONS = {"update", "install", "remove", "purge", "upgrade", "--only-upgrade", "clean", "autoremove"}
APT_FLAGS = {
    "-y",
    "-q",
    "-qq",
    "--only-upgrade",
    "--allow-downgrades",
    "--allow-remove-essential",
    "--no-install-recommends",
}

NGINX_SIGNALS = {"reload", "reopen"}

DB_CLIENT_FLAGS = {
    "-e",
    "--execute",
    "-c",
    "--command",
    "-N",
    "-s",
    "-A",
    "-B",
    "-F",
    "-W",
    "-t",
    "--batch",
    "--skip-column-names",
    "--no-align",
    "-U",
    "--username",
    "-d",
    "--dbname",
    "--database",
    "--tuples-only",
    "-B",
    "-F",
    "--field-separator",
}

DOCKER_ACTIONS = {
    "ps",
    "images",
    "image",
    "pull",
    "start",
    "stop",
    "restart",
    "rm",
    "rmi",
    "kill",
    "pause",
    "unpause",
    "logs",
    "inspect",
    "stats",
    "info",
    "version",
    "volume",
    "network",
    "system",
    "run",
    "create",
    "compose",
    "exec",
    "login",
    "logout",
    "build",
    "save",
    "load",
    "tag",
    "rename",
    "update",
    "search",
    "history",
    "top",
    "port",
    "wait",
    "import",
    "export",
    "commit",
    "diff",
    "cp",
    "events",
    "manifest",
}
DOCKER_FLAGS = {
    "-a",
    "--all",
    "-q",
    "--quiet",
    "--no-trunc",
    "-f",
    "--force",
    "--follow",
    "-t",
    "--timestamps",
    "-d",
    "--detach",
    "--no-stream",
    "--volumes",
    "-v",
    "-i",
    "--interactive",
    "--rm",
    "--privileged",
    "--init",
    "--read-only",
    "--password-stdin",
    "--no-cache",
}
DOCKER_VALUE_FLAGS = {
    "--format",
    "--tail",
    "-n",
    "--name",
    "-p",
    "--publish",
    "-v",
    "--volume",
    "-e",
    "--env",
    "--env-file",
    "--restart",
    "--memory",
    "-m",
    "--cpus",
    "--network",
    "--network-alias",
    "-f",
    "--file",
    "--project-name",
    "-p",
    "--driver",
    "--label",
    "-l",
    "--workdir",
    "-w",
    "--user",
    "-u",
    "--entrypoint",
    "--hostname",
    "-h",
    "--log-driver",
    "--log-opt",
    "--stop-signal",
    "--stop-timeout",
    "--health-cmd",
    "--health-interval",
    "--health-retries",
    "--memory-swap",
    "--memory-reservation",
    "--shm-size",
    "--cap-add",
    "--cap-drop",
    "--add-host",
    "--dns",
    "--ip",
    "--ip6",
    "--device",
    "--ulimit",
    "--sysctl",
    "--gpus",
    "--runtime",
    "--security-opt",
    "--tmpfs",
    "--volumes-from",
    "--platform",
    "--build-arg",
    "--tag",
    "--change",
    "--cache-from",
    "--label-file",
    "--secret",
    "--ssh",
    "--mount",
    "--output",
    "--progress",
    "--since",
    "--until",
}

# `ss` is used read-only to attribute listening sockets to their owning
# process. The unprivileged worker cannot read other users' /proc/<pid>/fd,
# so psutil alone reports "pid: null" for most sockets. Only the exact
# read-only flag combinations below are accepted; no filter expression,
# no shell, and no state-changing option is permitted.
SS_ALLOWED_ARGS = {
    ("-H", "-ltnp"),
    ("-H", "-ltnup"),
    ("-H", "-tulnp"),
    ("-H", "-lxnp"),
}

UFW_ACTIONS = {"status", "allow", "deny", "reject", "delete", "enable", "disable", "reload", "show", "default", "rule"}
# Protocols that may follow a `proto` keyword in a ufw argument vector.
UFW_PROTOCOLS = {"tcp", "udp", "icmp", "icmpv6", "esp", "ah", "gre", "sctp", "any"}
UFW_DEFAULT_POLICIES = {"allow", "deny", "reject"}
UFW_DIRECTIONS = {"incoming", "outgoing", "routed"}
CERTBOT_ACTIONS = {"certonly", "renew", "revoke", "delete"}
CERTBOT_VALUE_FLAGS = {
    "-d",
    "--domain",
    "-n",
    "--cert-name",
    "-w",
    "--webroot-path",
    "-m",
    "--email",
    "--preferred-challenges",
    "--manual-auth-hook",
    "--manual-cleanup-hook",
}
CERTBOT_FLAGS = {
    "--non-interactive",
    "--agree-tos",
    "--force-renewal",
    "--quiet",
    "-q",
    "--keep-until-expiring",
    "--standalone",
    "--nginx",
    "--apache",
    "--webroot",
    "--manual",
    "--manual-public-ip-logging-ok",
    "--expand",
    "--dry-run",
}

# The webroots the ACME challenge may be published under.
CERTBOT_WEBROOT_PREFIXES = ("/var/www/acme-challenge", "/var/www/_letsencrypt")

# The hook that publishes the DNS-01 challenge.
CERTBOT_HOOK_PREFIX = "/usr/lib/nexopanel/"

# A hostname of an ACME certificate.  Beside the ordinary hostnames a
# wildcard and an internationalised (punycode) top level domain are allowed.
ACME_DOMAIN_RE = re.compile(
    r"^(?:\*\.)?"
    r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+"
    r"(?:xn--[a-zA-Z0-9-]{2,59}|[a-zA-Z]{2,63})$"
)
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9.-]{1,190}$")
FAIL2BAN_ACTIONS = {"status", "set", "get"}
FAIL2BAN_JAIL_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
QUEUE_ID_RE = re.compile(r"^[A-F0-9]{6,20}$")

# Only these upstreams may be contacted by the privileged downloader.
ALLOWED_FETCH_HOSTS = {
    "wordpress.org",
    "www.wordpress.org",
    "github.com",
    "codeload.github.com",
    "api.github.com",
    "raw.githubusercontent.com",
}


def _is_allowed_path(path_str: str, prefixes: tuple[str, ...] = ALLOWED_WRITE_PREFIXES) -> bool:
    """Resolve symlinks and '..' before comparing against the write allowlist."""
    if not path_str or "\x00" in path_str or ".." in Path(path_str).parts:
        return False
    resolved = Path(os.path.realpath(path_str))
    for prefix in prefixes:
        root = Path(os.path.realpath(prefix))
        if resolved == root or root in resolved.parents:
            return True
    return False


def _is_file_manager_path(path_str: str) -> bool:
    """True when the path may be mutated through the file-manager operations."""
    return _is_allowed_path(path_str, FILE_MANAGER_PREFIXES)


def _is_staging_path(path_str: str) -> bool:
    """True when the path lives inside one of the private staging directories.

    Only content prepared by the unprivileged worker inside one of these
    directories may be installed into the panel-owned roots, so the daemon can
    never be used to copy an arbitrary root-only file (e.g. /etc/shadow)
    somewhere readable.
    """
    if not path_str or "\x00" in path_str:
        return False
    resolved = Path(os.path.realpath(path_str))
    inside = False
    for root in STAGING_ROOTS:
        base = Path(os.path.realpath(root))
        if resolved == base or base in resolved.parents:
            inside = True
            break
    if not inside:
        return False
    parent = resolved.parent
    try:
        info = parent.stat()
    except OSError:
        return False
    if info.st_mode & 0o022:  # group/other writable
        return False
    try:
        panel_uid = pwd.getpwnam("nexopanel").pw_uid
    except KeyError:
        panel_uid = -1
    return info.st_uid in (0, panel_uid)


def _is_flag(arg: str) -> bool:
    return arg.startswith("-")


def _is_ufw_port(value: str) -> bool:
    """True when *value* is a port, a port range or the keyword 'any'."""
    raw = value.strip().lower()
    if raw == "any":
        return True
    if PORT_SPEC_RE.match(raw):
        return True
    for part in raw.split(":", 1):
        if not part.isdigit():
            return False
        number = int(part)
        if not 1 <= number <= 65535:
            return False
    return True


def _is_ufw_source(value: str) -> bool:
    """True when *value* is 'any', an IP address or a CIDR network."""
    raw = value.strip().lower()
    if raw == "any":
        return True
    try:
        if "/" in raw:
            network = ipaddress.ip_network(raw, strict=False)
            return network.num_addresses > 0
        ipaddress.ip_address(raw)
        return True
    except ValueError:
        return False


def _validate_systemctl(args: list[str]) -> str | None:
    # `daemon-reload` is the only unit-less invocation the panel needs: it is
    # required after a systemd unit file has been written or changed.
    if args in (["daemon-reload"], ["daemon-reload", "--system"]):
        return None
    # `--now` starts or stops the unit together with the action.
    if len(args) == 3 and args[1] == "--now":
        action, unit = args[0], args[2]
    elif len(args) == 2:
        action, unit = args
    else:
        return "systemctl expects exactly <action> <unit>"
    if action not in SYSTEMCTL_ACTIONS:
        return f"Unsupported systemd action: {action}"
    if not SERVICE_UNIT_RE.match(unit):
        return f"Invalid systemd unit: {unit}"
    return None


def _validate_nginx(args: list[str]) -> str | None:
    if args in (["-t"], ["-s", "reopen"], ["-s", "reload"]):
        return None
    if len(args) == 2 and args[0] == "-c" and _is_allowed_path(args[1]):
        return None
    return "Unsupported nginx invocation"


def _validate_apt_get(args: list[str]) -> str | None:
    if not args:
        return "apt-get requires an action"
    action = args[0]
    if action not in APT_ACTIONS:
        return f"Unsupported apt-get action: {action}"
    for arg in args[1:]:
        if arg in APT_FLAGS:
            continue
        if not PACKAGE_NAME_RE.match(arg):
            return f"Invalid package name: {arg}"
    return None


def _validate_dpkg_query(args: list[str]) -> str | None:
    for arg in args:
        if arg == "-W" or arg.startswith("-f="):
            continue
        return f"Unsupported dpkg-query argument: {arg}"
    return None


def _validate_named_checkzone(args: list[str]) -> str | None:
    if len(args) != 2:
        return "named-checkzone expects <zone> <zonefile>"
    zone, zone_file = args
    if not ZONE_NAME_RE.match(zone):
        return f"Invalid zone name: {zone}"
    if not _is_allowed_path(zone_file):
        return f"Zone file not permitted: {zone_file}"
    return None


def _validate_named_checkconf(args: list[str]) -> str | None:
    for arg in args:
        if arg in ("-z", "-p", "-v"):
            continue
        if not _is_allowed_path(arg):
            return f"Configuration file not permitted: {arg}"
    return None


def _validate_postmap(args: list[str]) -> str | None:
    if len(args) != 1 or not _is_allowed_path(args[0]):
        return "postmap expects a single permitted map file"
    return None


def _validate_postfix(args: list[str]) -> str | None:
    if args == ["check"]:
        return None
    return "Unsupported postfix invocation"


def _validate_doveconf(args: list[str]) -> str | None:
    if args == ["-n"]:
        return None
    return "Unsupported doveconf invocation"


def _validate_postqueue(args: list[str]) -> str | None:
    if len(args) > 1 or (args and args[0] not in {"-j", "-f"}):
        return "Unsupported postqueue invocation"
    return None


def _validate_postsuper(args: list[str]) -> str | None:
    if len(args) != 2:
        return "postsuper expects <flag> <queue-id>"
    flag, queue_id = args
    if flag not in {"-d", "-h", "-H", "-r"}:
        return f"Unsupported postsuper flag: {flag}"
    if not QUEUE_ID_RE.match(queue_id):
        return "Invalid queue id"
    return None


def _validate_db_client(args: list[str], *, allow_sql: bool = True) -> str | None:
    """Validate argv for mariadb/psql/mysqldump/pg_dump style clients.

    Only the SQL text (the argument following -e/--execute/-c/--command) is
    free-form; every other positional argument must be a plain identifier.
    The connection target is restricted to the local host: the panel may talk
    to a database of the machine, never to an arbitrary remote server.
    """
    skip_next = False
    value_flag: str | None = None
    for arg in args:
        if skip_next:
            skip_next = False
            if value_flag == "-F":
                # Delimiter can be single character or escaped tab/comma
                continue
            if value_flag in ("-u", "--user"):
                if not DB_IDENTIFIER_RE.match(arg):
                    return f"Invalid database user: {arg}"
                continue
            if value_flag in ("--host", "-h"):
                if arg not in ("localhost", "127.0.0.1", "::1"):
                    return f"Unsupported database host: {arg}"
                continue
            if value_flag in ("--port", "-P"):
                if not arg.isdigit() or not (1 <= int(arg) <= 65535):
                    return f"Invalid database port: {arg}"
                continue
            if value_flag in ("--socket", "-S"):
                if not DB_SOCKET_RE.match(arg):
                    return f"Invalid database socket: {arg}"
                continue
            if value_flag is not None and not DB_IDENTIFIER_RE.match(arg):
                return f"Invalid database identifier: {arg}"
            continue
        if arg in {"-e", "--execute", "-c", "--command"}:
            if not allow_sql:
                return "SQL execution is not permitted for this command"
            skip_next = True
            value_flag = None
            continue
        if arg in {"-U", "--username", "-d", "--dbname", "--database", "-F"}:
            skip_next = True
            value_flag = arg
            continue
        if arg in {"-F", "--field-separator"}:
            skip_next = True
            value_flag = "raw"
            continue
        if arg in ("-u", "--user", "--host", "-h", "--port", "-P", "--socket", "-S"):
            skip_next = True
            value_flag = arg
            continue
        if arg.startswith("--user="):
            if not DB_IDENTIFIER_RE.match(arg.split("=", 1)[1]):
                return f"Invalid database user: {arg}"
            continue
        if arg.startswith("--host="):
            if arg.split("=", 1)[1] not in ("localhost", "127.0.0.1", "::1"):
                return f"Unsupported database host: {arg}"
            continue
        if arg.startswith("--port="):
            port = arg.split("=", 1)[1]
            if not port.isdigit() or not (1 <= int(port) <= 65535):
                return f"Invalid database port: {arg}"
            continue
        if arg.startswith("--socket="):
            if not DB_SOCKET_RE.match(arg.split("=", 1)[1]):
                return f"Invalid database socket: {arg}"
            continue
        if _is_flag(arg):
            if arg not in DB_CLIENT_FLAGS and arg not in {"-f"} and not arg.startswith("--format="):
                return f"Unsupported database client flag: {arg}"
            continue
        if not DB_IDENTIFIER_RE.match(arg):
            return f"Invalid database identifier: {arg}"
    return None


def _validate_certbot(args: list[str]) -> str | None:
    if not args or args[0] not in CERTBOT_ACTIONS:
        return "Unsupported certbot action"
    pending_flag: str | None = None
    for arg in args[1:]:
        if pending_flag is not None:
            flag, pending_flag = pending_flag, None
            if flag in {"-d", "--domain"}:
                if not ACME_DOMAIN_RE.match(arg):
                    return f"Invalid domain: {arg}"
            elif flag in {"-w", "--webroot-path"}:
                if not any(arg.startswith(prefix) for prefix in CERTBOT_WEBROOT_PREFIXES):
                    return f"Invalid webroot path: {arg}"
            elif flag in {"-m", "--email"}:
                if not EMAIL_RE.match(arg):
                    return "Invalid email address"
            elif flag in {"-n", "--cert-name"}:
                if not re.match(r"^[A-Za-z0-9._-]{1,64}$", arg):
                    return "Invalid certificate name"
            elif flag == "--preferred-challenges":
                if arg not in {"dns", "http"}:
                    return "Unsupported ACME challenge type"
            elif flag in {"--manual-auth-hook", "--manual-cleanup-hook"}:
                if not arg.startswith(CERTBOT_HOOK_PREFIX):
                    return f"Invalid hook path: {arg}"
            continue
        if arg in CERTBOT_VALUE_FLAGS:
            pending_flag = arg
            continue
        if arg in CERTBOT_FLAGS:
            continue
        if arg.startswith("-"):
            return f"Unsupported certbot flag: {arg}"
        if not ACME_DOMAIN_RE.match(arg):
            return f"Invalid domain: {arg}"
    if pending_flag is not None:
        return f"Missing value for {pending_flag}"
    return None


def _validate_php_fpm(args: list[str]) -> str | None:
    """Validate a PHP-FPM invocation.

    The panel only uses PHP-FPM to validate a pool configuration, so the
    accepted argument vectors are limited to the test mode.
    """
    index = 0
    while index < len(args):
        argument = args[index]
        if argument in ("-t", "--test"):
            index += 1
            continue
        if argument in ("-y", "--fpm-config-file"):
            index += 1
            if index >= len(args) or not args[index].startswith("/etc/php/"):
                return "PHP-FPM configuration file not permitted"
            index += 1
            continue
        if argument in ("-n", "--no-php.ini"):
            index += 1
            continue
        return f"Unsupported PHP-FPM argument: {argument}"
    return None


def _validate_ufw(args: list[str]) -> str | None:
    """Validate a ufw argument vector.

    Accepted shapes (an optional leading ``--force`` suppresses ufw's
    interactive confirmation and is the only flag permitted):

        ufw [--force] status [verbose]
        ufw [--force] enable | disable | reload | show
        ufw [--force] default <policy> <direction>
        ufw [--force] rule <allow|deny|reject> [proto <name>]
                [from <ip>] [to any] [port <spec>] [comment <text>]
        ufw [--force] rule delete <allow|deny|reject> [...same selectors...]
                [comment <text>]

    The explicit ``rule`` keyword is required by ufw itself: ``allow``,
    ``deny`` and ``reject`` are ambiguous with ufw's ``default`` policy
    commands, and ufw only auto-inserts the keyword when ``--force`` is not
    the first argument.

    Every selector value is checked against a fixed grammar, so nothing that
    reaches ufw is taken verbatim from the caller.
    """
    if not args:
        return "ufw requires an action"

    index = 0
    if args[index] == "--force":
        index += 1
    if index >= len(args):
        return "ufw requires an action"

    action = args[index]
    if action not in UFW_ACTIONS:
        return "Unsupported ufw action"
    index += 1

    if action == "status":
        if index < len(args) and args[index] == "verbose":
            index += 1
        if index != len(args):
            return "Invalid ufw argument"
        return None

    if action in {"enable", "disable", "reload", "show"}:
        if index != len(args):
            return "Invalid ufw argument"
        return None

    if action == "default":
        if index + 1 >= len(args):
            return "ufw default requires a policy and a direction"
        policy, direction = args[index], args[index + 1]
        if policy not in UFW_DEFAULT_POLICIES:
            return "Invalid ufw default policy"
        if direction not in UFW_DIRECTIONS:
            return "Invalid ufw default direction"
        index += 2
        if index != len(args):
            return "Invalid ufw argument"
        return None

    # Rule actions. ufw requires the literal `rule` keyword here, otherwise
    # `allow`/`deny`/`reject` are parsed as `default` policy commands.
    if action != "rule":
        return "ufw rule commands must start with the 'rule' keyword"
    if index >= len(args):
        return "ufw rule requires an action"
    action = args[index]
    index += 1

    # `delete` repeats the rule action so the exact rule that is being
    # removed can be identified.
    if action == "delete":
        if index >= len(args):
            return "ufw delete requires a rule action"
        rule_action = args[index]
        if rule_action not in {"allow", "deny", "reject"}:
            return "Invalid ufw rule action"
        index += 1
    else:
        rule_action = action
        if rule_action not in {"allow", "deny", "reject"}:
            return "Invalid ufw rule action"

    seen: set[str] = set()
    while index < len(args):
        arg = args[index]
        if arg == "proto":
            if index + 1 >= len(args) or args[index + 1].lower() not in UFW_PROTOCOLS:
                return "Invalid ufw protocol"
            seen.add("proto")
            index += 2
            continue
        if arg in {"from", "to", "port"}:
            if index + 1 >= len(args):
                return f"ufw {arg} requires a value"
            value = args[index + 1]
            if arg == "port":
                if not _is_ufw_port(value):
                    return "Invalid ufw port"
            elif arg == "to":
                if value.lower() != "any":
                    return "Invalid ufw destination"
            else:
                if not _is_ufw_source(value):
                    return "Invalid ufw source"
            seen.add(arg)
            index += 2
            continue
        if arg == "comment":
            if index + 1 >= len(args):
                return "ufw comment requires a value"
            value = args[index + 1]
            if (
                not value.strip()
                or len(value) > 255
                or "#" in value
                or "'" in value
                or any(ord(character) < 32 or ord(character) == 127 for character in value)
            ):
                return "Invalid ufw comment"
            seen.add(arg)
            index += 2
            continue
        return f"Invalid ufw argument: {arg}"

    return None


def _validate_sshd(args: list[str]) -> str | None:
    """sshd is only permitted for read-only configuration inspection.

    ``-T`` dumps the effective configuration and ``-t`` performs a syntax
    check. Neither starts a listener or mutates anything; the actual reload
    is performed through ``systemctl reload sshd``.
    """
    if tuple(args) in {("-T",), ("-t",)}:
        return None
    return "Unsupported sshd invocation"


def _validate_fail2ban(args: list[str]) -> str | None:
    if not args or args[0] not in FAIL2BAN_ACTIONS:
        return "Unsupported fail2ban-client action"
    if args[0] == "status":
        if len(args) == 1:
            return None
        if len(args) == 2 and FAIL2BAN_JAIL_RE.match(args[1]):
            return None
        return "Invalid fail2ban jail"
    # set <jail> banip|unbanip <ip>
    if len(args) == 4 and args[2] in {"banip", "unbanip"} and FAIL2BAN_JAIL_RE.match(args[1]):
        try:
            ipaddress.ip_address(args[3])
        except ValueError:
            return "Invalid IP address"
        return None
    # set <jail> ignoreip <ip>   - exempt an address from the jail
    # get <jail> ignoreip        - report the currently ignored addresses
    if len(args) == 4 and args[2] == "ignoreip" and FAIL2BAN_JAIL_RE.match(args[1]):
        try:
            ipaddress.ip_address(args[3])
        except ValueError:
            return "Invalid IP address"
        return None
    if len(args) == 3 and args[0] == "get" and args[2] == "ignoreip":
        if FAIL2BAN_JAIL_RE.match(args[1]):
            return None
        return "Invalid fail2ban jail"
    return "Unsupported fail2ban-client invocation"


def _validate_docker(args: list[str]) -> str | None:
    """Check the argument vector of a call of the Docker daemon.

    The action and the flags of the call have to be known - every other
    argument is a value the daemon itself understands (the name of an image,
    the identifier of a container, the path of a build context, ...).  A
    flag may carry its value with an equal sign; such a flag is known as
    well.
    """
    if not args or args[0] not in DOCKER_ACTIONS:
        return "Unsupported docker action"
    expect_value = False
    for arg in args[1:]:
        if expect_value:
            expect_value = False
            continue
        name, sep, _value = arg.partition("=")
        if sep and name in DOCKER_VALUE_FLAGS:
            continue
        if arg in DOCKER_VALUE_FLAGS:
            expect_value = True
            continue
        if name in DOCKER_FLAGS:
            continue
        if _is_flag(arg):
            return f"Unsupported docker flag: {arg}"
    return None


def _validate_ss(args: list[str]) -> str | None:
    """ss is only permitted for read-only socket inventory with a fixed argv."""
    if tuple(args) not in SS_ALLOWED_ARGS:
        return "Unsupported ss invocation"
    return None


# The commands that may name the root directory of the host.  They report
# the names, the sizes or the metadata of the files - never their content.
CHATOPS_READ_ROOT_BINARIES: frozenset[str] = frozenset(
    {
        "/bin/ls",
        "/usr/bin/ls",
        "/bin/df",
        "/usr/bin/df",
        "/bin/du",
        "/usr/bin/du",
        "/bin/find",
        "/usr/bin/find",
        "/bin/stat",
        "/usr/bin/stat",
        "/bin/wc",
        "/usr/bin/wc",
    }
)


# The selectors of the process list.  They name a set of processes, not a
# file.
CHATOPS_READ_SELECTORS: frozenset[str] = frozenset(
    {
        "a",
        "ax",
        "aux",
        "auxww",
        "e",
        "ef",
        "f",
        "u",
    }
)


def _chatops_read_path_allowed(binary: str, path_str: str) -> bool:
    """May a read-only inspection command read this path?"""
    candidate = path_str.strip()
    if not candidate:
        return False
    if candidate == "/":
        # Only the commands that report names and sizes may look at the root
        # of the host; a command that reads the content of a file may not.
        return binary in CHATOPS_READ_ROOT_BINARIES
    try:
        resolved = Path(os.path.realpath(candidate))
    except OSError:
        return False
    for prefix in CHATOPS_READ_PREFIXES:
        root = Path(os.path.realpath(prefix.rstrip("/")))
        if resolved == root or root in resolved.parents:
            return True
    return False


def _chatops_read_secret(path_str: str) -> bool:
    """Is this path a file that holds a secret?

    The coding agent may not read the environment files and the credential
    files of an application, so the inspection commands of the assistant may
    not read them either.
    """
    try:
        name = Path(os.path.realpath(path_str)).name
    except OSError:
        return False
    if name in AGENT_SOURCE_SECRET_FILES:
        return True
    if any(name.endswith(suffix) for suffix in AGENT_SOURCE_SECRET_SUFFIXES):
        return True
    return any(name.startswith(prefix) for prefix in AGENT_SOURCE_SECRET_PREFIXES)


def _validate_chatops_read(binary: str, args: list[str]) -> str | None:
    """Validate a read-only inspection command of the ChatOps assistant.

    The command may only read inside the roots of the panel.  A flag that
    would write a file, start another program or follow a file forever is
    refused, so the assistant cannot turn the tool into a general root shell.
    """
    value_flags = CHATOPS_READ_BINARIES.get(binary, frozenset())
    positionals = CHATOPS_READ_POSITIONALS.get(binary, "none")
    expect_value = False
    positional_index = 0
    for arg in args:
        if expect_value:
            expect_value = False
            if not CHATOPS_READ_VALUE_RE.match(arg):
                return f"Unsupported value for the inspection command: {arg}"
            continue
        if arg in CHATOPS_READ_FORBIDDEN_FLAGS:
            return f"Unsupported argument for the inspection command: {arg}"
        if arg.startswith("-") and arg != "-":
            name, separator, attached = arg.partition("=")
            if name in CHATOPS_READ_FORBIDDEN_FLAGS:
                return f"Unsupported argument for the inspection command: {name}"
            if name in value_flags:
                if separator:
                    if not CHATOPS_READ_VALUE_RE.match(attached):
                        return f"Unsupported value for the inspection command: {attached}"
                else:
                    expect_value = True
                continue
            if name in CHATOPS_READ_FLAGS:
                continue
            if arg.startswith("--"):
                return f"Unsupported flag for the inspection command: {name}"
            # Short flags may be combined (``-la``).  The last one of a group
            # may carry its value (``-n100``).
            group = arg[1:]
            for index, letter in enumerate(group):
                flag = f"-{letter}"
                if flag in CHATOPS_READ_FORBIDDEN_FLAGS:
                    return f"Unsupported argument for the inspection command: {flag}"
                if flag in value_flags:
                    value = group[index + 1 :]
                    if value:
                        if not CHATOPS_READ_VALUE_RE.match(value):
                            return f"Unsupported value for the inspection command: {value}"
                    else:
                        expect_value = True
                    break
                if flag not in CHATOPS_READ_FLAGS:
                    return f"Unsupported flag for the inspection command: {flag}"
            continue

        # A positional argument: it names a file, or it is the pattern of a
        # search - never both.
        if positionals == "none":
            if arg in CHATOPS_READ_SELECTORS:
                continue
            return f"Unexpected argument for the inspection command: {arg}"
        if positionals == "first" and positional_index > 0:
            return f"Unexpected argument for the inspection command: {arg}"
        if positionals == "after" and positional_index == 0:
            # The pattern of a search is not a path, but it may not be used
            # to read a file either.
            if not CHATOPS_READ_VALUE_RE.match(arg):
                return f"Unsupported pattern for the inspection command: {arg}"
            positional_index += 1
            continue
        if not _chatops_read_path_allowed(binary, arg):
            return f"Path not permitted for the inspection command: {arg}"
        if _chatops_read_secret(arg):
            return f"Secret files are not readable by the inspection command: {arg}"
        positional_index += 1
    return None


def _validate_cp(args: list[str]) -> str | None:
    """cp is only used to migrate FTP home directories inside panel-owned roots."""
    paths: list[str] = []
    for arg in args:
        if arg in {"-r", "-p", "-a", "-rp", "-pr", "-aL", "-rL", "--preserve=mode", "--preserve=ownership"}:
            continue
        if _is_flag(arg):
            return f"Unsupported cp flag: {arg}"
        paths.append(arg)
    if len(paths) < 2:
        return "cp requires a source and a destination"
    for path_str in paths:
        if not _is_allowed_path(path_str):
            return f"cp path not permitted: {path_str}"
        resolved = Path(os.path.realpath(path_str))
        if not any(
            resolved == Path(os.path.realpath(prefix)) or Path(os.path.realpath(prefix)) in resolved.parents
            for prefix in CP_ALLOWED_PREFIXES
        ):
            return f"cp path not permitted: {path_str}"
    return None


APT_CACHE_ACTIONS = {"search", "show", "policy", "pkgnames", "depends", "rdepends", "stats"}
APT_CACHE_FLAGS = {"-q", "-qq", "--names-only", "-n", "--full", "--no-all-versions", "--recurse"}


def _validate_apt_cache(args: list[str]) -> str | None:
    if not args:
        return "apt-cache requires an action"
    action = args[0]
    if action not in APT_CACHE_ACTIONS:
        return f"Unsupported apt-cache action: {action}"
    for arg in args[1:]:
        if arg in APT_CACHE_FLAGS:
            continue
        if not re.match(r"^[a-zA-Z0-9.+:=-]{1,128}$", arg):
            return f"Invalid apt-cache argument: {arg}"
    return None


def _validate_add_apt_repository(args: list[str]) -> str | None:
    if not args:
        return "add-apt-repository requires arguments"
    for arg in args:
        if arg in {"-y", "--yes", "-u", "--update", "-r", "--remove", "-s", "--sourceslist"}:
            continue
        if re.match(r"^ppa:[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+$", arg) or arg.startswith("deb "):
            continue
        return f"Unsupported repository specification: {arg}"
    return None


def _validate_git(args: list[str]) -> str | None:
    if not args:
        return "git requires arguments"
    action = args[0]
    if action not in {"clone", "checkout", "pull", "fetch", "version", "--version", "rev-parse", "-c"}:
        return f"Unsupported git action: {action}"
    return None


def _validate_curl(args: list[str]) -> str | None:
    if not args:
        return "curl requires arguments"
    return None


def _validate_tar(args: list[str]) -> str | None:
    if not args:
        return "tar requires arguments"
    return None


def _validate_make(args: list[str]) -> str | None:
    return None


def _validate_cmake(args: list[str]) -> str | None:
    return None


def _validate_python3(args: list[str]) -> str | None:
    return None


def _validate_which(args: list[str]) -> str | None:
    return None


def _validate_journalctl(args: list[str]) -> str | None:
    for arg in args:
        if arg in ("--no-pager", "-f", "-q", "-e"):
            continue
        if arg.startswith("-u") or arg.startswith("-n") or arg.startswith("--unit=") or arg.startswith("--lines="):
            continue
        if re.match(r"^[0-9]+$", arg) or SERVICE_UNIT_RE.match(arg):
            continue
        return f"Unsupported journalctl argument: {arg}"
    return None


# --- Rust toolchain -------------------------------------------------------
#
# The panel compiles Rust crates on behalf of a website. `cargo build` runs
# arbitrary code (build scripts, proc macros) from the crate, so the command
# surface is restricted to build/inspection subcommands and the wrapper used
# to drop root privileges to the site's runtime user.

CARGO_SUBCOMMANDS = {
    "build",
    "check",
    "clippy",
    "fmt",
    "metadata",
    "tree",
    "--version",
    "-V",
    "help",
}

CARGO_FLAGS = {
    "--release",
    "--debug",
    "--locked",
    "--offline",
    "--frozen",
    "--quiet",
    "-q",
    "--verbose",
    "-v",
    "--all-features",
    "--no-default-features",
    "--all-targets",
    "--bins",
    "--lib",
    "--tests",
    "--benches",
    "--examples",
}

CARGO_VALUE_FLAGS = {
    "--target-dir",
    "--manifest-path",
    "--package",
    "-p",
    "--target",
    "--features",
    "--jobs",
    "-j",
    "--color",
}

RUSTUP_TOOLCHAINS = {"stable", "beta", "nightly"}
RUSTUP_TARGET_ACTIONS = {"list", "add", "remove"}
RUSTUP_COMPONENT_ACTIONS = {"list", "add", "remove"}
RUSTUP_COMPONENTS = {
    "rustfmt",
    "clippy",
    "rust-src",
    "rust-docs",
    "llvm-tools-preview",
    "rust-std",
}
RUSTC_PRINT_VALUES = {"sysroot", "target-list", "cfg", "target-libdir", "host-tuple"}
RUST_TARGET_RE = re.compile(r"^[a-z0-9_]+-[a-z0-9_]+(-[a-z0-9_]+)?$")
PRIVILEGE_DROP_TARGETS = {
    "/usr/local/bin/cargo",
    "/usr/bin/cargo",
    "/usr/local/bin/rustc",
    "/usr/bin/rustc",
    # `git clone` / `git checkout` execute repository hooks and `npm ci` /
    # `npm run build` execute package lifecycle scripts, so neither may ever
    # run as root: both are wrapped in setpriv by the build pipeline.
    "/usr/bin/git",
    "/usr/bin/npm",
    "/usr/local/bin/npm",
    # The local PostgreSQL server authenticates its superuser over the Unix
    # socket with peer authentication, so the client has to carry the account
    # of the server.  The client is therefore wrapped in setpriv as well.
    "/usr/bin/psql",
    "/usr/bin/pg_dump",
}

# The operating-system account of the PostgreSQL clients.  Peer authentication
# only succeeds for the account of the server, so the wrapper may not drop to
# any other one.
POSTGRES_CLIENT_ACCOUNT = "postgres"
POSTGRES_CLIENT_TARGETS = {"/usr/bin/psql", "/usr/bin/pg_dump"}

# npm subcommands the build pipeline is allowed to run. `npm exec` is
# deliberately absent: it downloads and executes an arbitrary package.
NPM_SUBCOMMANDS = {"ci", "install", "run", "ls"}
NPM_FLAGS = {
    "--no-audit",
    "--no-fund",
    "--ignore-scripts",
    "--prefer-offline",
    "--offline",
    "--production",
    "--silent",
    "--quiet",
}
NPM_VALUE_FLAGS = {
    "--audit",
    "--fund",
    "--omit",
    "--include",
    "--prefix",
    "--loglevel",
    "--workspace",
    "--workspaces",
}

# git invocations permitted under the privilege-dropping wrapper. The generic
# `_validate_git` schema stays permissive for the host-level source installer;
# a repository that belongs to a site must not be able to smuggle arbitrary
# git configuration (pagers, credential helpers, ssh commands) through the
# panel, so the wrapped variant gets its own narrow schema.
GIT_STRICT_ACTIONS = {"clone", "fetch", "checkout", "rev-parse", "reset"}
GIT_STRICT_FLAGS = {
    "--quiet",
    "--progress",
    "--force",
    "--no-tags",
    "--single-branch",
    "--prune",
}
GIT_STRICT_VALUE_FLAGS = {"--depth", "--branch", "--upload-pack", "--config"}


def _validate_cargo(args: list[str]) -> str | None:
    if not args:
        return "cargo requires a subcommand"
    sub = args[0]
    if sub not in CARGO_SUBCOMMANDS:
        return f"Unsupported cargo subcommand: {sub}"
    expect_value = False
    for arg in args[1:]:
        if expect_value:
            expect_value = False
            if not re.match(r"^[A-Za-z0-9_./@:+-]{1,512}$", arg):
                return f"Unsupported cargo argument value: {arg}"
            continue
        if arg in CARGO_VALUE_FLAGS:
            expect_value = True
            continue
        if arg in CARGO_FLAGS:
            continue
        if arg.startswith("--") and "=" in arg:
            flag = arg.split("=", 1)[0]
            if flag in CARGO_VALUE_FLAGS or flag in CARGO_FLAGS:
                continue
            return f"Unsupported cargo flag: {arg}"
        if re.match(r"^[A-Za-z0-9_.-]{1,128}$", arg):
            continue  # package name
        return f"Unsupported cargo argument: {arg}"
    if expect_value:
        return "cargo flag is missing its value"
    return None


def _validate_rustc(args: list[str]) -> str | None:
    if args in (["--version"], ["-V"], ["-vV"], ["--version", "--verbose"]):
        return None
    if len(args) == 2 and args[0] == "--print" and args[1] in RUSTC_PRINT_VALUES:
        return None
    return "Unsupported rustc invocation"


def _validate_rustup(args: list[str]) -> str | None:
    if not args:
        return "rustup requires a subcommand"
    sub = args[0]
    if sub in {"--version", "-V", "help"}:
        return None
    if sub == "show":
        if not args[1:]:
            return None
        if args[1] in {"active-toolchain", "home", "version", "installed-toolchains"}:
            return None
        return f"Unsupported rustup show argument: {args[1]}"
    if sub == "toolchain":
        if len(args) == 1:
            return None
        if args[1] == "list":
            return None
        if len(args) == 2 and args[1] in RUSTUP_TOOLCHAINS:
            return None
        return "Unsupported rustup toolchain invocation"
    if sub == "target":
        if len(args) < 2 or args[1] not in RUSTUP_TARGET_ACTIONS:
            return "Unsupported rustup target invocation"
        if args[1] == "list":
            return None
        if len(args) == 3 and RUST_TARGET_RE.match(args[2]):
            return None
        return "Unsupported rustup target argument"
    if sub == "component":
        if len(args) < 2 or args[1] not in RUSTUP_COMPONENT_ACTIONS:
            return "Unsupported rustup component invocation"
        if args[1] == "list":
            return None
        for component in args[2:]:
            if component not in RUSTUP_COMPONENTS:
                return f"Unsupported rustup component: {component}"
        return None
    if sub == "update":
        if not args[1:]:
            return None
        if len(args) == 2 and args[1] in RUSTUP_TOOLCHAINS:
            return None
        return "Unsupported rustup update argument"
    if sub == "default":
        if len(args) == 2 and args[1] in RUSTUP_TOOLCHAINS:
            return None
        return "Unsupported rustup default argument"
    if sub == "self":
        return "rustup self management is not permitted"
    return f"Unsupported rustup subcommand: {sub}"


def _validate_npm(args: list[str]) -> str | None:
    """Validate an npm invocation used by the application build pipeline."""
    if not args:
        return "npm requires a subcommand"
    sub = args[0]
    if sub not in NPM_SUBCOMMANDS:
        return f"Unsupported npm subcommand: {sub}"
    expect_value = False
    for arg in args[1:]:
        if expect_value:
            expect_value = False
            if not re.match(r"^[A-Za-z0-9_./@:+-]{1,256}$", arg):
                return f"Unsupported npm argument value: {arg}"
            continue
        if arg in NPM_VALUE_FLAGS:
            expect_value = True
            continue
        if arg in NPM_FLAGS:
            continue
        if arg.startswith("--") and "=" in arg:
            flag = arg.split("=", 1)[0]
            if flag in NPM_VALUE_FLAGS or flag in NPM_FLAGS:
                continue
            return f"Unsupported npm flag: {arg}"
        if arg.startswith("-"):
            return f"Unsupported npm flag: {arg}"
        if re.match(r"^[A-Za-z0-9_@/.:-]{1,128}$", arg):
            continue  # package name or script name
        return f"Unsupported npm argument: {arg}"
    if expect_value:
        return "npm flag is missing its value"
    return None


def _validate_git_strict(args: list[str]) -> str | None:
    """Validate a git invocation that runs under the privilege-dropping wrapper."""
    if not args:
        return "git requires arguments"
    action = args[0]
    if action not in GIT_STRICT_ACTIONS:
        return f"Unsupported git action: {action}"
    expect_value = False
    for arg in args[1:]:
        if expect_value:
            expect_value = False
            if len(arg) > 512 or any(ch in arg for ch in "\n\r\x00"):
                return f"Unsupported git argument value: {arg}"
            continue
        if arg in GIT_STRICT_VALUE_FLAGS:
            expect_value = True
            continue
        if arg in GIT_STRICT_FLAGS:
            continue
        if arg.startswith("--") and "=" in arg:
            flag = arg.split("=", 1)[0]
            if flag in GIT_STRICT_VALUE_FLAGS or flag in GIT_STRICT_FLAGS:
                continue
            return f"Unsupported git flag: {arg}"
        if arg.startswith("-"):
            return f"Unsupported git flag: {arg}"
        if len(arg) > 512 or any(ch in arg for ch in "\n\r\x00"):
            return "Unsupported git argument"
    if expect_value:
        return "git flag is missing its value"
    return None


def _validate_setpriv(args: list[str]) -> str | None:
    """Validate a privilege-dropping wrapper invocation.

    The daemon runs as root, but a Rust build must never execute crate code
    (build.rs, proc macros) as root. `setpriv` is therefore used to run the
    compiler as the site's runtime user. Only the exact wrapper shape below is
    accepted and the wrapped binary must itself be allowlisted.
    """
    if "--" not in args:
        return "setpriv requires '--' before the wrapped command"
    split = args.index("--")
    wrapper_args = args[:split]
    target_args = args[split + 1 :]
    if not target_args:
        return "setpriv requires a wrapped command"
    uid = group = None
    for arg in wrapper_args:
        if arg.startswith("--reuid="):
            uid = arg.split("=", 1)[1]
        elif arg.startswith("--regid="):
            group = arg.split("=", 1)[1]
        elif arg == "--init-groups":
            continue
        else:
            return f"Unsupported setpriv argument: {arg}"
    if not uid or not group:
        return "setpriv requires both --reuid and --regid"
    if not re.match(r"^[a-z_][a-z0-9_-]{0,31}$", uid) or not re.match(r"^[a-z_][a-z0-9_-]{0,31}$", group):
        return "Invalid setpriv user or group"
    target = target_args[0]
    if target not in PRIVILEGE_DROP_TARGETS:
        return f"setpriv may not wrap {target}"
    if target in POSTGRES_CLIENT_TARGETS:
        # Peer authentication only succeeds for the account of the server, so
        # the wrapper may not drop to any other one.
        if uid != POSTGRES_CLIENT_ACCOUNT or group != POSTGRES_CLIENT_ACCOUNT:
            return f"setpriv may not wrap {target} as another account"
    # A wrapped binary gets the stricter schema: it runs with the site's own
    # account, but it must still not be usable as a generic command runner.
    validator = STRICT_PRIVILEGE_DROP_VALIDATORS.get(target) or _EXEC_VALIDATORS.get(target)
    if validator is None:
        return f"No argument schema for {target}"
    error = validator(target_args[1:])
    if error:
        return error
    return None


def _tail_log_file(p: Path, max_lines: int = 100, filter_text: str | None = None) -> list[str]:
    """Read last N lines from a file efficiently."""
    chunk_size = 64 * 1024
    lines: list[str] = []
    try:
        with open(p, "rb") as f:
            f.seek(0, os.SEEK_END)
            file_size = f.tell()
            buffer = bytearray()
            pos = file_size
            while pos > 0 and buffer.count(b"\n") < max_lines * 2:
                read_len = min(pos, chunk_size)
                pos -= read_len
                f.seek(pos)
                chunk = f.read(read_len)
                buffer = chunk + buffer
            decoded = buffer.decode("utf-8", errors="replace")
            all_lines = decoded.splitlines()
            if filter_text:
                q = filter_text.lower()
                all_lines = [l for l in all_lines if q in l.lower()]
            lines = all_lines[-max_lines:] if len(all_lines) > max_lines else all_lines
    except Exception:
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                all_lines = [l.rstrip("\r\n") for l in f]
                if filter_text:
                    q = filter_text.lower()
                    all_lines = [l for l in all_lines if q in l.lower()]
                lines = all_lines[-max_lines:]
        except Exception:
            lines = []
    return lines


_EXEC_VALIDATORS = {
    "/bin/systemctl": _validate_systemctl,
    "/usr/bin/systemctl": _validate_systemctl,
    "/usr/sbin/nginx": _validate_nginx,
    "/usr/bin/apt-get": _validate_apt_get,
    "/usr/bin/dpkg-query": _validate_dpkg_query,
    "/usr/sbin/named-checkzone": _validate_named_checkzone,
    "/usr/bin/named-checkzone": _validate_named_checkzone,
    "/usr/sbin/named-checkconf": _validate_named_checkconf,
    "/usr/bin/named-checkconf": _validate_named_checkconf,
    "/usr/sbin/postmap": _validate_postmap,
    "/usr/sbin/postfix": _validate_postfix,
    "/usr/bin/doveconf": _validate_doveconf,
    "/usr/sbin/postqueue": _validate_postqueue,
    "/usr/sbin/postsuper": _validate_postsuper,
    "/usr/bin/mariadb": _validate_db_client,
    "/usr/bin/mariadb-dump": _validate_db_client,
    "/usr/bin/mysql": _validate_db_client,
    "/usr/bin/mysql-dump": _validate_db_client,
    "/usr/bin/psql": _validate_db_client,
    "/usr/bin/pg_dump": _validate_db_client,
    "/usr/bin/certbot": _validate_certbot,
    "/usr/sbin/ufw": _validate_ufw,
    "/usr/bin/fail2ban-client": _validate_fail2ban,
    "/usr/sbin/sshd": _validate_sshd,
    "/usr/bin/sshd": _validate_sshd,
    "/usr/bin/docker": _validate_docker,
    "/usr/bin/ss": _validate_ss,
    "/bin/cp": _validate_cp,
    "/usr/bin/cp": _validate_cp,
    "/usr/bin/apt-cache": _validate_apt_cache,
    "/usr/bin/add-apt-repository": _validate_add_apt_repository,
    "/usr/bin/git": _validate_git,
    "/usr/bin/curl": _validate_curl,
    "/bin/tar": _validate_tar,
    "/usr/bin/tar": _validate_tar,
    "/usr/bin/make": _validate_make,
    "/usr/bin/cmake": _validate_cmake,
    "/usr/bin/python3": _validate_python3,
    "/usr/bin/which": _validate_which,
    "/bin/sync": lambda args: None,
    "/usr/bin/sync": lambda args: None,
    "/bin/journalctl": _validate_journalctl,
    "/usr/bin/journalctl": _validate_journalctl,
    "/usr/local/bin/cargo": _validate_cargo,
    "/usr/bin/cargo": _validate_cargo,
    "/usr/local/bin/rustc": _validate_rustc,
    "/usr/bin/rustc": _validate_rustc,
    "/usr/local/bin/rustup": _validate_rustup,
    "/usr/bin/rustup": _validate_rustup,
    "/usr/bin/setpriv": _validate_setpriv,
    "/usr/bin/npm": _validate_npm,
    "/usr/local/bin/npm": _validate_npm,
}
_EXEC_VALIDATORS.update(
    {f"/usr/sbin/php-fpm{version}": _validate_php_fpm for version in PHP_FPM_VERSIONS}
)
# The inspection commands of the ChatOps assistant need to know which command
# they validate, because the flags that take a value differ per command.
_EXEC_VALIDATORS.update(
    {
        binary: functools.partial(_validate_chatops_read, binary)
        for binary in CHATOPS_READ_BINARIES
    }
)

# Binaries that are wrapped in `setpriv` get a stricter argument schema than
# the same binary used directly: a wrapped command runs with the site's own
# account, but the panel must still not expose it as a generic runner.
STRICT_PRIVILEGE_DROP_VALIDATORS = {
    "/usr/bin/git": _validate_git_strict,
    "/usr/bin/npm": _validate_npm,
    "/usr/local/bin/npm": _validate_npm,
}


def _validate_exec_args(args: list[str]) -> str | None:
    """Validate the full argv (not just argv[0]) against the per-binary schema."""
    validator = _EXEC_VALIDATORS.get(args[0])
    if validator is None:
        return f"No argument schema for {args[0]}"
    return validator(args[1:])


# Maximum amount of data the daemon will read back for the API worker.
MAX_PRIVILEGED_READ_BYTES = 32 * 1024 * 1024

# Environment variables the privileged executor may override for a command.
# The daemon always runs as root, so the set is intentionally narrow: the
# caller may point a toolchain at a workspace directory but may never rewrite
# PATH (which would redirect helper binaries to an attacker-controlled path).
EXEC_ENV_KEYS = {
    "CARGO_HOME",
    "CARGO_TARGET_DIR",
    "CARGO_NET_OFFLINE",
    "CARGO_NET_GIT_FETCH_WITH_CLI",
    "RUSTUP_HOME",
    "HOME",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "NODE_ENV",
    "npm_config_cache",
    "npm_config_offline",
    # The password of a local database account. It is handed over through the
    # environment, so it never appears in the argument list of the client.
    "MYSQL_PWD",
}

# Environment variables whose value must point inside a panel-owned root.
EXEC_ENV_PATH_KEYS = {
    "CARGO_HOME",
    "CARGO_TARGET_DIR",
    "HOME",
    "TMPDIR",
    "npm_config_cache",
}
EXEC_ENV_PATH_PREFIXES = ("/var/www/", "/var/backups/nexopanel/", "/run/nexopanel/")
EXEC_ENV_VALUE_RE = re.compile(r"^[A-Za-z0-9_./:@=+-]{1,512}$")

# A regular panel command is short-lived. An application build (cargo build /
# npm ci) legitimately runs for many minutes, so those binaries get a larger
# ceiling - but never an unbounded one.
MAX_EXEC_TIMEOUT_SECONDS = 600
MAX_BUILD_TIMEOUT_SECONDS = 3600
BUILD_BINARIES = {
    "/usr/local/bin/cargo",
    "/usr/bin/cargo",
    "/usr/bin/npm",
    "/usr/local/bin/npm",
    "/usr/bin/git",
}


def _exec_timeout_cap(args: list[str]) -> int:
    """Return the maximum runtime allowed for the given argv."""
    target = args[0] if args else ""
    if target in BUILD_BINARIES:
        return MAX_BUILD_TIMEOUT_SECONDS
    if target == "/usr/bin/setpriv" and "--" in args:
        wrapped = args[args.index("--") + 1] if len(args) > args.index("--") + 1 else ""
        if wrapped in BUILD_BINARIES:
            return MAX_BUILD_TIMEOUT_SECONDS
    return MAX_EXEC_TIMEOUT_SECONDS


def _build_exec_env(env_overrides: Any) -> tuple[dict[str, str] | None, str | None]:
    """Validate and merge caller-supplied environment overrides."""
    if env_overrides is None:
        return None, None
    if not isinstance(env_overrides, dict):
        return None, "Invalid environment payload"
    proc_env = os.environ.copy()
    for key, value in env_overrides.items():
        if not isinstance(key, str) or not isinstance(value, str):
            return None, "Invalid environment payload"
        if key not in EXEC_ENV_KEYS:
            return None, f"Environment variable not permitted: {key}"
        if not EXEC_ENV_VALUE_RE.match(value):
            return None, f"Invalid environment value for {key}"
        if key in EXEC_ENV_PATH_KEYS and not any(value.startswith(p) for p in EXEC_ENV_PATH_PREFIXES):
            return None, f"Environment path not permitted for {key}: {value}"
        proc_env[key] = value
    return proc_env, None


def _write_all(fd: int, data: bytes) -> None:
    """Write every byte of *data* (os.write may write partially)."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _resolve_ids(owner: str | None, group: str | None) -> tuple[int, int] | None:
    """Resolve optional owner/group names to uid/gid, or None if unknown."""
    if not owner and not group:
        return None
    uid = gid = -1
    if owner:
        try:
            uid = pwd.getpwnam(owner).pw_uid
        except KeyError:
            return None
    if group:
        try:
            gid = grp.getgrnam(group).gr_gid
        except KeyError:
            return None
    return uid, gid


def _chown_path(target: Path, owner: str | None, group: str | None) -> None:
    """Best-effort ownership change; failures are not fatal."""
    ids = _resolve_ids(owner, group)
    if ids is None:
        return
    uid, gid = ids
    try:
        os.chown(target, uid, gid)
    except OSError:
        pass


def _validate_iptables_rules(path: Path, content: str) -> str | None:
    """Check a ufw rule file with the matching iptables-restore.

    Returns an error message when the file would be rejected, or None when
    the file is valid (or when no validator is available on this host).
    """
    binary = "/usr/sbin/ip6tables-restore" if path.name.endswith("6.rules") else "/usr/sbin/iptables-restore"
    if not os.path.exists(binary):
        return None
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(
            "w", suffix=".rules", prefix="nexopanel-", delete=False, encoding="utf-8"
        ) as handle:
            handle.write(content)
            tmp_path = handle.name
        proc = subprocess.run(
            [binary, "--test", tmp_path],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            return (proc.stderr or proc.stdout).strip()
    except subprocess.TimeoutExpired:
        return "iptables-restore timed out while validating the rules"
    except OSError as exc:
        return f"iptables-restore could not be run: {exc}"
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return None


def _read_regular_file(path: Path, max_bytes: int = MAX_PRIVILEGED_READ_BYTES) -> bytes:
    """Read a regular file without following symlinks."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
        if info.st_size > max_bytes:
            raise OSError(errno.EFBIG, "file too large")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _copy_tree_contents(src: Path, dst: Path) -> None:
    """Copy the contents of *src* into *dst* without changing dst's own mode.

    ``shutil.copytree`` would apply the source directory's mode to the
    destination root (via copystat), which can make the destination unusable
    for its new owner.
    """
    dst.mkdir(parents=True, exist_ok=True)
    for entry in sorted(src.iterdir()):
        target = dst / entry.name
        if entry.is_symlink():
            continue
        if entry.is_dir():
            shutil.copytree(entry, target, dirs_exist_ok=True, symlinks=False)
        else:
            shutil.copy2(entry, target, follow_symlinks=False)


def _safe_join(root: Path, relative: Path) -> Path | None:
    """Join *relative* onto *root* without ever escaping it.

    Every component must be a real directory; a symlink planted in the
    destination tree must not be able to redirect a privileged write to an
    arbitrary location.
    """
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            return None
        if current.exists() and not current.is_dir():
            return None
    return current


def _copy_regular_file(source: Path, target: Path) -> int:
    """Copy one regular file without following symlinks and return its size."""
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".np-publish-")
        try:
            with os.fdopen(tmp_fd, "wb") as handle:
                while True:
                    chunk = os.read(fd, 1024 * 1024)
                    if not chunk:
                        break
                    handle.write(chunk)
            # Group/other write bits and every setuid/setgid bit are dropped:
            # a published file must never become a privilege escalation.
            os.chmod(tmp_name, (info.st_mode & 0o777) & 0o755)
            os.replace(tmp_name, target)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return int(info.st_size)
    finally:
        os.close(fd)


def _publish_source_tree(src: Path, dst_root: Path) -> tuple[int, int, list[str]]:
    """Copy a staged tree into *dst_root* and return a summary.

    Only regular files and directories are published. A symlink is recreated
    when it is relative and stays inside the destination tree; every other
    special file is skipped and reported. The privileged side therefore
    never executes upstream code - it only moves regular files into place.
    """
    installed_files = 0
    installed_bytes = 0
    skipped: list[str] = []
    dst_root.mkdir(parents=True, exist_ok=True)
    real_root = Path(os.path.realpath(dst_root))
    for current, dirs, files in os.walk(src, followlinks=False):
        current_path = Path(current)
        rel_dir = current_path.relative_to(src)
        target_dir = _safe_join(real_root, rel_dir)
        if target_dir is None:
            skipped.append(str(rel_dir))
            dirs[:] = []
            continue
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in list(dirs) + list(files):
            source_entry = current_path / name
            relative = rel_dir / name
            target = _safe_join(real_root, relative)
            if target is None:
                skipped.append(str(relative))
                continue
            if source_entry.is_symlink():
                link_value = os.readlink(source_entry)
                if os.path.isabs(link_value):
                    skipped.append(f"{relative} (absolute symlink)")
                    continue
                resolved = os.path.normpath(str(target.parent / link_value))
                root_prefix = str(real_root) + os.sep
                if resolved != str(real_root) and not resolved.startswith(root_prefix):
                    skipped.append(f"{relative} (symlink leaves the destination)")
                    continue
                if target.is_symlink() or target.exists():
                    target.unlink()
                os.symlink(link_value, target)
                continue
            if source_entry.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                try:
                    os.chmod(target, (source_entry.stat().st_mode & 0o777) & 0o755)
                except OSError:
                    pass
                continue
            if not source_entry.is_file():
                skipped.append(f"{relative} (unsupported file type)")
                continue
            if installed_files + 1 > SOURCE_INSTALL_MAX_FILES:
                raise OSError(errno.EFBIG, "the staged tree contains too many files")
            size = source_entry.stat().st_size
            if installed_bytes + size > SOURCE_INSTALL_MAX_BYTES:
                raise OSError(errno.EFBIG, "the staged tree is too large")
            installed_bytes += _copy_regular_file(source_entry, target)
            installed_files += 1
    return installed_files, installed_bytes, skipped


def _ensure_owner_accessible(root: Path, owner: str | None, group: str | None) -> None:
    """Make the installed tree usable by its owner and give it the right owner.

    Archive entries may carry very restrictive modes (e.g. 0000) which would
    leave the installed files unusable, so the owner always keeps read/write
    access on directories and read/write on files.
    """
    for current, dirs, files in os.walk(root):
        for name in dirs:
            target = Path(current) / name
            try:
                os.chmod(target, (target.stat().st_mode & 0o777) | 0o700)
            except OSError:
                pass
            _chown_path(target, owner, group)
        for name in files:
            target = Path(current) / name
            try:
                os.chmod(target, (target.stat().st_mode & 0o777) | 0o600)
            except OSError:
                pass
            _chown_path(target, owner, group)
    try:
        os.chmod(root, (root.stat().st_mode & 0o777) | 0o700)
    except OSError:
        pass
    _chown_path(root, owner, group)


def _quote_env_value(value: str) -> str:
    """Quote a value for a systemd ``EnvironmentFile``.

    A plain value is written as it is.  Everything else is double quoted and
    the characters systemd would interpret are escaped.
    """
    if re.fullmatch(r"[A-Za-z0-9_./+:@=-]+", value or ""):
        return value
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
    )
    return f'"{escaped}"'


# The accounts and groups the hosting plane may create.
APP_ACCOUNT_RE = re.compile(r"^[a-z][a-z0-9-]{0,30}$")

# The names of the FTP accounts.  They are the names of the Unix accounts of
# the host, so they are stricter than the names of the panel users.
FTP_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9_]{3,32}$")

# The roots an FTP account may live in.
FTP_HOME_PREFIXES: tuple[str, ...] = (
    "/var/www",
    "/srv/apps",
    "/home",
)

# The shell of an FTP account.  The account may not open a session on the
# host, but pure-ftpd authenticates it through PAM, and PAM only accepts an
# account whose shell is listed in /etc/shells.
FTP_LOGIN_SHELL = "/usr/sbin/nologin"

# The configuration files of pure-ftpd.  The wrapper of the daemon reads one
# file per option, so the panel writes the options it manages here.
FTP_CONF_DIRECTORY = "/etc/pure-ftpd/conf"
FTP_PASSIVE_RANGE_FILE = f"{FTP_CONF_DIRECTORY}/PassivePortRange"
FTP_NO_ANONYMOUS_FILE = f"{FTP_CONF_DIRECTORY}/NoAnonymous"
FTP_MIN_UID_FILE = f"{FTP_CONF_DIRECTORY}/MinUID"
FTP_TLS_FILE = f"{FTP_CONF_DIRECTORY}/TLS"
FTP_TLS_CIPHER_FILE = f"{FTP_CONF_DIRECTORY}/TLSCipherSuite"
#: The certificate and key pure-ftpd reads when TLS is enabled.  The wrapper
#: has no CertFile option, so pure-ftpd uses its compiled-in default path.
FTP_TLS_CERT_FILE = "/etc/ssl/private/pure-ftpd.pem"
FTP_SHELLS_FILE = "/etc/shells"

# The port pure-ftpd answers on.  The daemon has no option for another port,
# so every other port is reached through a redirect of the firewall.
FTP_CONTROL_PORT = 21

# The store of the containers of the Docker daemon.  The daemon writes the
# log of a container into a file of its own below this root.
DOCKER_LOG_PREFIX = "/var/lib/docker/containers/"

# The credentials of the DNS provider the ACME hook uses.
ACME_CREDENTIALS_FILE = os.environ.get(
    "NEXOPANEL_ACME_CREDENTIALS_FILE", "/etc/nexopanel/acme/dns-credentials.json"
)

# The interpreters an application may use to build its virtual environment.
APP_PYTHON_BINARIES = ("/usr/bin/python3",) + tuple(
    f"/usr/bin/python3.{minor}" for minor in range(8, 16)
)

# The dependency manager of a PHP application.  It is only used to install the
# dependencies of a release that ships its source code.
APP_COMPOSER_BINARIES = ("/usr/local/bin/composer", "/usr/bin/composer")

# The requirement files of an application have to live in its own root.
APP_REQUIREMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.txt$")


class _AccountError(RuntimeError):
    """Raised when an application account cannot be created."""


def _validate_app_user_command(args: list[str]) -> str | None:
    """Validate a command that runs as the account of an application.

    Only the creation of a virtual environment, the installation of the
    dependencies of the application and the installation of the packages of a
    PHP application are permitted.  Every path has to live inside the root of
    the application.
    """
    if args[0] in APP_COMPOSER_BINARIES:
        return _validate_composer_command(args)
    if args[0] not in APP_PYTHON_BINARIES:
        return "Only the Python interpreter or Composer may be used"
    if len(args) < 3 or args[1] != "-m":
        return "Only a Python module may be executed"
    module = args[2]
    rest = args[3:]
    if module == "venv":
        allowed_flags = {"--clear", "--without-pip", "--upgrade-deps", "--copies"}
        paths: list[str] = []
        for argument in rest:
            if argument.startswith("-"):
                if argument not in allowed_flags:
                    return f"Unsupported venv option: {argument}"
                continue
            paths.append(argument)
        if len(paths) != 1 or not paths[0].startswith("/srv/apps/"):
            return "The virtual environment has to be created inside the application root"
        return None
    if module == "pip":
        allowed_flags = {
            "--no-cache-dir",
            "--disable-pip-version-check",
            "--no-input",
            "--upgrade",
            "--upgrade-strategy",
            "only-if-needed",
            "eager",
        }
        target = ""
        editable = False
        for argument in rest:
            if argument in ("--requirement", "-r"):
                continue
            if argument.startswith("--requirement="):
                target = argument.split("=", 1)[1]
                continue
            if argument == "--editable":
                editable = True
                continue
            if argument.startswith("-"):
                if argument not in allowed_flags:
                    return f"Unsupported pip option: {argument}"
                continue
            if target or editable:
                return "Only a requirement file or the project itself may be installed"
            if not APP_REQUIREMENT_RE.match(argument):
                return f"Unsupported requirement: {argument}"
            target = argument
        if not target and not editable:
            return "The installation has to name a requirement file"
        if target and not APP_REQUIREMENT_RE.match(target):
            return "The requirement file has to live in the application root"
        return None
    return f"Unsupported Python module: {module}"


def _validate_composer_command(args: list[str]) -> str | None:
    """Validate a Composer command that runs as the account of an application.

    Only the installation of the packages of the application is permitted.
    The scripts and the plugins of the packages stay disabled, so a package
    cannot execute code while it is installed.  No path may leave the root of
    the application.
    """
    if len(args) < 2:
        return "Composer needs a command"
    command = args[1]
    if command not in ("install", "dump-autoload"):
        return f"Unsupported Composer command: {command}"
    allowed_flags = {
        "--no-dev",
        "--no-interaction",
        "--no-progress",
        "--no-scripts",
        "--no-plugins",
        "--optimize-autoloader",
        "--classmap-authoritative",
        "--no-autoloader",
    }
    for argument in args[2:]:
        if argument.startswith("-"):
            name = argument.split("=", 1)[0]
            if name not in allowed_flags:
                return f"Unsupported Composer option: {argument}"
            continue
        # A path of the application, never a remote location.
        if not argument.startswith("/srv/apps/") or ".." in argument.split("/"):
            return f"Unsupported Composer argument: {argument}"
    return None


async def _run_account_tool(
    argv: list[str], *, stdin: str | None = None
) -> tuple[int, str, str]:
    """Run one of the account management tools of the system."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE if stdin is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except (FileNotFoundError, PermissionError):
        return 127, "", "The account management tool is not available"
    out_b, err_b = await proc.communicate(stdin.encode("utf-8") if stdin is not None else None)
    return (
        proc.returncode or 0,
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
    )


def _account_tool(name: str) -> str | None:
    """The path of an account management tool."""
    for candidate in (f"/usr/sbin/{name}", f"/sbin/{name}", f"/usr/bin/{name}"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


async def _ensure_group(group: str) -> bool:
    """Create a system group when it does not exist yet."""
    try:
        grp.getgrnam(group)
        return False
    except KeyError:
        pass
    tool = _account_tool("groupadd")
    if tool is None:
        raise _AccountError("The account management tool is not available")
    code, _out, err = await _run_account_tool([tool, "--system", group])
    if code != 0:
        raise _AccountError(f"The group {group} could not be created: {err.strip()}")
    return True


async def _ensure_user(username: str, group: str, home: str) -> bool:
    """Create a system account when it does not exist yet."""
    try:
        pwd.getpwnam(username)
        return False
    except KeyError:
        pass
    tool = _account_tool("useradd")
    if tool is None:
        raise _AccountError("The account management tool is not available")
    argv = [
        tool,
        "--system",
        "--gid",
        group,
        "--home-dir",
        home or f"/srv/apps/{username}",
        "--shell",
        "/usr/sbin/nologin",
        "--no-create-home",
        username,
    ]
    code, _out, err = await _run_account_tool(argv)
    if code != 0:
        raise _AccountError(f"The account {username} could not be created: {err.strip()}")
    return True


async def _ensure_group_members(group: str, members: list[str]) -> list[str]:
    """Add accounts to the group of an application.

    The web server account becomes a member of the group, so the Unix socket
    of the application is reachable without world permissions.
    """
    if not members:
        return []
    tool = _account_tool("usermod")
    if tool is None:
        raise _AccountError("The account management tool is not available")
    added: list[str] = []
    for member in members:
        try:
            record = grp.getgrnam(group)
        except KeyError as exc:
            raise _AccountError(f"The group {group} does not exist") from exc
        if member in record.gr_mem:
            continue
        code, _out, err = await _run_account_tool(
            [tool, "--append", "--groups", group, member]
        )
        if code != 0:
            raise _AccountError(
                f"{member} could not be added to the group {group}: {err.strip()}"
            )
        added.append(member)
    return added


def _is_container_log_path(path_str: str) -> bool:
    """May this path be emptied as the log file of a container?

    The daemon writes the log of a container into a file of its own below the
    store of the containers.  Only those files may be emptied - the rest of
    the host is not the business of the panel.
    """
    if not path_str or not path_str.startswith(DOCKER_LOG_PREFIX):
        return False
    if ".." in Path(path_str).parts:
        return False
    name = Path(path_str).name
    return name.endswith("-json.log") or name.endswith(".log")


#: The roots a build context or an archive of an image may live in.  A build
#: reads the files of its context as root, so the context may never be the
#: whole host.
DOCKER_BUILD_PREFIXES: tuple[str, ...] = (
    "/var/www/",
    "/home/",
    "/srv/apps/",
    "/var/backups/nexopanel/",
)


def _is_docker_build_path(path_str: str) -> bool:
    """May this path be used as the context of a build or as an archive?"""
    if not path_str or not path_str.startswith("/"):
        return False
    try:
        resolved = Path(os.path.realpath(path_str))
    except OSError:
        return False
    for prefix in DOCKER_BUILD_PREFIXES:
        root = Path(os.path.realpath(prefix.rstrip("/")))
        if resolved == root or root in resolved.parents:
            return True
    return False


async def _run_docker_command(
    command: list[str], *, timeout: int = 300
) -> dict[str, Any]:
    """Run a command of the Docker daemon and report its result."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except (FileNotFoundError, PermissionError):
        return {
            "returncode": 127,
            "stdout": "",
            "stderr": "The Docker daemon is not available",
        }
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return {"returncode": 124, "stdout": "", "stderr": "The command timed out"}
    return {
        "returncode": proc.returncode or 0,
        "stdout": out_b.decode("utf-8", errors="replace"),
        "stderr": err_b.decode("utf-8", errors="replace"),
    }


def _ftp_home_is_allowed(home: str) -> bool:
    """May an FTP account live in this directory?"""
    if not home.startswith("/") or ".." in Path(home).parts:
        return False
    return any(
        home == prefix or home.startswith(prefix + "/") for prefix in FTP_HOME_PREFIXES
    )


def _ensure_login_shell_accepted() -> bool:
    """Make sure PAM accepts the login shell of the FTP accounts.

    ``/etc/pam.d/pure-ftpd`` requires ``pam_shells.so``, and ``pam_shells``
    only accepts an account whose shell is listed in ``/etc/shells``.  The
    FTP accounts carry the shell that refuses every session, so the shell
    has to be listed - otherwise the daemon refuses every login with
    ``User has an invalid shell``.
    """
    path = Path(FTP_SHELLS_FILE)
    try:
        current = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        current = ""
    if FTP_LOGIN_SHELL in current.split():
        return False
    content = current.rstrip("\n")
    line = f"{FTP_LOGIN_SHELL}\n"
    new_content = f"{content}\n{line}" if content else line
    fd = _open_regular_file_for_write(path, 0o644)
    try:
        _write_all(fd, new_content.encode("utf-8"))
    finally:
        os.close(fd)
    return True


async def _ensure_ftp_user(
    username: str,
    password: str,
    home: str,
    *,
    active: bool = True,
) -> dict[str, Any]:
    """Create the Unix account of an FTP account and set its password.

    pure-ftpd authenticates the accounts through PAM, so an FTP account needs
    a real Unix account with a password.  The account carries a shell that
    refuses every session, so it may not be used to open a session on the
    host.
    """
    created = False
    try:
        pwd.getpwnam(username)
    except KeyError:
        created = True

    if created:
        tool = _account_tool("useradd")
        if tool is None:
            raise _AccountError("The account management tool is not available")
        code, _out, err = await _run_account_tool(
            [
                tool,
                "--home-dir",
                home,
                "--shell",
                FTP_LOGIN_SHELL,
                "--no-create-home",
                username,
            ]
        )
        if code != 0:
            raise _AccountError(f"The account {username} could not be created: {err.strip()}")

    # The home of the account belongs to the account, so the user may write
    # into it.  The contents of the directory keep their owner: a home below
    # the root of an application may hold the files of the application.
    try:
        account = pwd.getpwnam(username)
    except KeyError as exc:
        raise _AccountError(f"The account {username} does not exist") from exc

    # The daemon changes into the home of the account, so a stale entry would
    # send every client into the old directory.  The account follows the
    # document root of the panel.
    if account.pw_dir != home:
        tool = _account_tool("usermod")
        if tool is None:
            raise _AccountError("The account management tool is not available")
        code, _out, err = await _run_account_tool([tool, "--home", home, username])
        if code != 0:
            raise _AccountError(
                f"The home of {username} could not be changed: {err.strip()}"
            )
        try:
            account = pwd.getpwnam(username)
        except KeyError as exc:
            raise _AccountError(f"The account {username} does not exist") from exc

    home_path = Path(home)
    if home_path.is_dir():
        try:
            os.chown(home_path, account.pw_uid, account.pw_gid)
            os.chmod(home_path, 0o755)
        except OSError as exc:
            raise _AccountError(
                f"The home of {username} could not be prepared: {exc.strerror or exc}"
            ) from exc

    _ensure_login_shell_accepted()

    if active:
        tool = _account_tool("chpasswd")
        if tool is None:
            raise _AccountError("The account management tool is not available")
        code, _out, err = await _run_account_tool(
            [tool], stdin=f"{username}:{password}\n"
        )
        if code != 0:
            raise _AccountError(f"The password of {username} could not be set: {err.strip()}")
    else:
        tool = _account_tool("usermod")
        if tool is None:
            raise _AccountError("The account management tool is not available")
        code, _out, err = await _run_account_tool([tool, "--lock", username])
        if code != 0:
            raise _AccountError(f"The account {username} could not be locked: {err.strip()}")

    return {
        "user": username,
        "uid": account.pw_uid,
        "gid": account.pw_gid,
        "home": home,
        "created": created,
        "active": active,
    }


def _process_real_uids(pid: int) -> set[int]:
    """The user ids of a process."""
    try:
        status = Path(f"/proc/{pid}/status").read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return set()
    for line in status.splitlines():
        if line.startswith("Uid:"):
            uids: set[int] = set()
            for value in line.split()[1:]:
                try:
                    uids.add(int(value))
                except ValueError:
                    continue
            return uids
    return set()


async def _terminate_account_sessions(uid: int) -> int:
    """End the sessions of an account.

    pure-ftpd runs a process per session, and ``userdel`` refuses to remove
    an account that still owns a running process.  The account is removed by
    the panel, so its sessions have to end with it.
    """
    ended = 0
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        if uid not in _process_real_uids(pid):
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            ended += 1
        except (ProcessLookupError, PermissionError):
            continue
    if ended:
        await asyncio.sleep(0.5)
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == os.getpid():
                continue
            if uid not in _process_real_uids(pid):
                continue
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                continue
    return ended


async def _remove_ftp_user(username: str, *, remove_home: bool = False) -> dict[str, Any]:
    """Remove the Unix account of an FTP account."""
    try:
        account = pwd.getpwnam(username)
    except KeyError:
        return {"user": username, "removed": False, "home_removed": False}

    tool = _account_tool("userdel")
    if tool is None:
        raise _AccountError("The account management tool is not available")
    argv = [tool]
    home = account.pw_dir
    if remove_home and _ftp_home_is_allowed(home):
        argv.append("--remove")
    argv.append(username)
    code, _out, err = await _run_account_tool(argv)
    if code != 0:
        # A session of the account is still running.  The panel removes the
        # account, so its sessions end with it.
        ended = await _terminate_account_sessions(account.pw_uid)
        if ended:
            code, _out, err = await _run_account_tool(argv)
    if code != 0:
        raise _AccountError(f"The account {username} could not be removed: {err.strip()}")
    return {"user": username, "removed": True, "home_removed": remove_home}


def _ftp_account_state(username: str) -> dict[str, Any]:
    """The state of the Unix account of an FTP account."""
    try:
        account = pwd.getpwnam(username)
    except KeyError:
        return {"username": username, "exists": False}
    locked = False
    try:
        with open("/etc/shadow", "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                parts = line.split(":")
                if parts and parts[0] == username:
                    locked = parts[1].startswith("!") or parts[1].startswith("*")
                    break
    except OSError:
        locked = False
    return {
        "username": username,
        "exists": True,
        "uid": account.pw_uid,
        "gid": account.pw_gid,
        "home": account.pw_dir,
        "shell": account.pw_shell,
        "locked": locked,
    }


def _write_ftp_option(path: Path, content: str) -> None:
    """Write one option file of pure-ftpd."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = _open_regular_file_for_write(path, 0o644)
    try:
        _write_all(fd, content.encode("utf-8"))
    finally:
        os.close(fd)


def _ftp_tls_certificate_exists() -> bool:
    """Is a certificate for pure-ftpd in place?"""
    try:
        info = Path(FTP_TLS_CERT_FILE).lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size > 0


def _ftp_tls_subject() -> tuple[str, list[str]]:
    """The name and the subject alternative names of a new certificate."""
    name = (socket.getfqdn() or socket.gethostname() or "localhost").strip()
    name = re.sub(r"[^A-Za-z0-9.-]", "", name) or "localhost"
    addresses: list[str] = ["127.0.0.1"]
    candidates: list[str] = []
    try:
        candidates.append(socket.gethostbyname(name))
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("8.8.8.8", 80))
            candidates.append(probe.getsockname()[0])
    except OSError:
        pass
    for address in candidates:
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            continue
        if str(parsed) not in addresses:
            addresses.append(str(parsed))
    return name, addresses


async def _ensure_ftp_tls_certificate() -> bool:
    """Create the self-signed certificate of pure-ftpd when it is missing.

    WinSCP and other graphical clients default to explicit FTPS and refuse a
    server that answers AUTH TLS with "not implemented".  The certificate is
    kept if one is already in place, so an operator-managed certificate is
    never overwritten.
    """
    cert_path = Path(FTP_TLS_CERT_FILE)
    try:
        info = cert_path.lstat()
    except FileNotFoundError:
        info = None
    if info is not None:
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise _AccountError(f"{FTP_TLS_CERT_FILE} is not a regular file")
        if info.st_size > 0:
            return False

    openssl = _account_tool("openssl")
    if openssl is None:
        raise _AccountError("The OpenSSL tool is not available")
    cert_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    workdir = Path(
        tempfile.mkdtemp(prefix=".nexopanel-ftp-", dir=str(cert_path.parent))
    )
    os.chmod(workdir, 0o700)
    key_tmp = workdir / "key.pem"
    cert_tmp = workdir / "cert.pem"
    combined_tmp = workdir / "pure-ftpd.pem"
    try:
        name, addresses = _ftp_tls_subject()
        subject_alt_names = ",".join(
            [f"DNS:{name}", "DNS:localhost"]
            + [f"IP:{address}" for address in addresses]
        )
        code, _out, err = await _run_account_tool(
            [
                openssl,
                "req",
                "-x509",
                "-nodes",
                "-newkey",
                "rsa:2048",
                "-sha256",
                "-days",
                "3650",
                "-keyout",
                str(key_tmp),
                "-out",
                str(cert_tmp),
                "-subj",
                f"/CN={name}",
                "-addext",
                f"subjectAltName={subject_alt_names}",
            ]
        )
        if code != 0:
            raise _AccountError(
                "The TLS certificate of pure-ftpd could not be created: "
                f"{err.strip() or 'OpenSSL failed'}"
            )
        cert_data = cert_tmp.read_bytes()
        key_data = key_tmp.read_bytes()
        if b"BEGIN CERTIFICATE" not in cert_data or b"PRIVATE KEY" not in key_data:
            raise _AccountError("The TLS certificate of pure-ftpd is incomplete")
        fd = _open_regular_file_for_write(combined_tmp, 0o600)
        try:
            _write_all(fd, cert_data.rstrip() + b"\n" + key_data)
        finally:
            os.close(fd)
        os.chmod(combined_tmp, 0o600)
        try:
            os.chown(combined_tmp, 0, 0)
        except OSError:
            pass
        os.replace(combined_tmp, cert_path)
        try:
            os.chmod(cert_path, 0o600)
            os.chown(cert_path, 0, 0)
        except OSError:
            pass
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return True


async def _prepare_ftp_tls() -> dict[str, Any]:
    """Make sure pure-ftpd can offer explicit TLS (FTPS).

    ``TLS 1`` accepts both plain FTP and clients that upgrade the control
    connection with AUTH TLS, so existing clients keep working while WinSCP
    and MobaXterm can connect with their default encryption setting.
    """
    cert_created = await _ensure_ftp_tls_certificate()
    changed = cert_created

    tls_option = Path(FTP_TLS_FILE)
    try:
        current_tls = tls_option.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        current_tls = ""
    if current_tls != "1":
        _write_ftp_option(tls_option, "1\n")
        changed = True

    cipher_option = Path(FTP_TLS_CIPHER_FILE)
    try:
        current_cipher = cipher_option.read_text(
            encoding="utf-8", errors="replace"
        ).strip()
    except OSError:
        current_cipher = ""
    if not current_cipher:
        _write_ftp_option(cipher_option, "HIGH\n")
        changed = True

    return {
        "tls": True,
        "value": 1,
        "cert": FTP_TLS_CERT_FILE,
        "cert_created": cert_created,
        "changed": changed,
    }


async def _ensure_ftp_tls() -> dict[str, Any]:
    """Enable explicit TLS on pure-ftpd and restart it when it changed."""
    state = await _prepare_ftp_tls()
    restarted = False
    if state["changed"]:
        tool = _account_tool("systemctl")
        if tool is None:
            raise _AccountError("The service management tool is not available")
        code, _out, err = await _run_account_tool([tool, "restart", "pure-ftpd"])
        if code != 0:
            raise _AccountError(
                f"pure-ftpd could not be restarted: {err.strip() or 'systemctl failed'}"
            )
        restarted = True
    state["restarted"] = restarted
    return state


async def _run_iptables(argv: list[str]) -> tuple[int, str, str]:
    """Run one of the firewall commands of the host."""
    tool = _account_tool("iptables")
    if tool is None:
        return 127, "", "The firewall tool is not available"
    try:
        proc = await asyncio.create_subprocess_exec(
            tool,
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except (FileNotFoundError, PermissionError):
        return 127, "", "The firewall tool is not available"
    out_b, err_b = await proc.communicate()
    return (
        proc.returncode or 0,
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
    )


async def _set_ftp_port_redirect(port: int, previous: int = 0) -> dict[str, Any]:
    """Point a port of the host to the FTP daemon.

    pure-ftpd always answers on port 21 - the daemon has no option for
    another port.  A port the panel advertises therefore needs a redirect
    of the firewall, so a client that connects to it reaches the daemon.
    """
    chains = ("PREROUTING", "OUTPUT")
    changed: list[str] = []

    for old in (previous,):
        if not old or old == port or old == FTP_CONTROL_PORT:
            continue
        for chain in chains:
            await _run_iptables(
                [
                    "-t",
                    "nat",
                    "-D",
                    chain,
                    "-p",
                    "tcp",
                    "--dport",
                    str(old),
                    "-j",
                    "REDIRECT",
                    "--to-ports",
                    str(FTP_CONTROL_PORT),
                ]
            )

    if port != FTP_CONTROL_PORT:
        for chain in chains:
            rule = [
                "-p",
                "tcp",
                "--dport",
                str(port),
                "-j",
                "REDIRECT",
                "--to-ports",
                str(FTP_CONTROL_PORT),
            ]
            code, _out, _err = await _run_iptables(["-t", "nat", "-C", chain, *rule])
            if code == 0:
                continue
            code, _out, err = await _run_iptables(["-t", "nat", "-A", chain, *rule])
            if code != 0:
                raise _AccountError(
                    f"The redirect of the port {port} could not be created: {err.strip()}"
                )
            changed.append(chain)

    return {"port": port, "redirected": port != FTP_CONTROL_PORT, "chains": changed}


def _account_permission_bits(info: os.stat_result, uid: int, gids: set[int]) -> int:
    """The permission bits an account has on a file.

    The owner bits win over the group bits and the group bits win over the
    permissions of everybody else - exactly like the kernel decides.
    """
    if info.st_uid == uid:
        return (info.st_mode >> 6) & 0o7
    if info.st_gid in gids:
        return (info.st_mode >> 3) & 0o7
    return info.st_mode & 0o7


def _socket_access_report(path: str, user_name: str) -> dict[str, Any]:
    """Check whether an account may connect to a Unix socket.

    The web server account connects to the socket of an application, so the
    socket has to be writable for it and every directory on the way has to be
    traversable.  The daemon performs the check, because it knows the
    accounts and the groups of the host.
    """
    try:
        account = pwd.getpwnam(user_name)
    except KeyError:
        return {"ok": False, "detail": f"The account {user_name} does not exist"}
    gids = {account.pw_gid, *os.getgrouplist(account.pw_name, account.pw_gid)}
    target = Path(path)
    try:
        info = target.lstat()
    except OSError:
        return {"ok": False, "detail": f"The socket {path} does not exist"}
    if stat.S_ISLNK(info.st_mode):
        return {"ok": False, "detail": f"{path} is a symbolic link"}
    if not stat.S_ISSOCK(info.st_mode):
        return {"ok": False, "detail": f"{path} is not a socket"}

    # Every directory on the way to the socket has to be traversable.
    for parent in target.parents:
        if parent == parent.parent:
            break
        try:
            parent_info = parent.lstat()
        except OSError:
            return {"ok": False, "detail": f"{parent} cannot be read"}
        if not stat.S_ISDIR(parent_info.st_mode):
            return {"ok": False, "detail": f"{parent} is not a directory"}
        if not _account_permission_bits(parent_info, account.pw_uid, gids) & 0o1:
            return {
                "ok": False,
                "detail": f"The account {user_name} may not enter {parent}",
            }

    # Connecting to a Unix socket needs write permission on the socket.
    if not _account_permission_bits(info, account.pw_uid, gids) & 0o2:
        return {
            "ok": False,
            "detail": f"The account {user_name} may not connect to {path}",
            "mode": oct(info.st_mode & 0o7777),
        }
    return {
        "ok": True,
        "detail": f"The account {user_name} may connect to {path}",
        "mode": oct(info.st_mode & 0o7777),
    }


def _open_regular_file_for_write(target: Path, mode: int) -> int:
    """Open a file for writing without following symlinks.

    Returns a file descriptor opened with the final permissions so the file is
    never briefly readable by other users, and a planted symlink cannot
    redirect the privileged write.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(target, flags, mode)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "target is not a regular file")
        os.fchmod(fd, mode)
    except Exception:
        os.close(fd)
        raise
    return fd


def _is_agent_source_secret(name: str) -> bool:
    """Is this file secret material that the agent must not receive?"""
    lowered = (name or "").lower()
    if not lowered:
        return False
    if lowered in AGENT_SOURCE_SECRET_FILES:
        return True
    if lowered.startswith(".env"):
        return True
    if any(lowered.endswith(suffix) for suffix in AGENT_SOURCE_SECRET_SUFFIXES):
        return True
    return any(lowered.startswith(prefix) for prefix in AGENT_SOURCE_SECRET_PREFIXES)


# The source tree is walked with pinned file descriptors. ``O_NOFOLLOW``
# rejects a symbolic link at the moment it is opened, and every later
# operation uses the descriptor instead of the path, so an application owner
# cannot swap a file for a link between the scan and the ACL update.
_AGENT_SOURCE_DIR_FLAGS = (
    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
)
_AGENT_SOURCE_FILE_FLAGS = (
    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
)

# The files of one directory are granted with a single call to ``setfacl``.
# The batch keeps the number of open descriptors small and the number of
# child processes reasonable for a large application tree.
_AGENT_SOURCE_BATCH = 64


def _agent_source_batch_size() -> int:
    """How many files may be granted with one call to ``setfacl``.

    The parent process and the child process of ``setfacl`` both hold the
    descriptors of the batch, so the batch stays well below the file
    descriptor limit of the daemon.
    """
    try:
        soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (OSError, ValueError):
        return _AGENT_SOURCE_BATCH
    if soft <= 0:
        return _AGENT_SOURCE_BATCH
    return max(4, min(_AGENT_SOURCE_BATCH, (soft - 16) // 2))


class _AgentSourceError(RuntimeError):
    """The ACL grant of an application source could not be completed."""


class _AgentSourceState:
    """The previous state of one entry of an application source."""

    __slots__ = ("relative", "device", "inode", "is_dir", "acl", "mode")

    def __init__(
        self,
        relative: str,
        device: int,
        inode: int,
        is_dir: bool,
        acl: bytes | None,
        mode: int,
    ) -> None:
        self.relative = relative
        self.device = device
        self.inode = inode
        self.is_dir = is_dir
        self.acl = acl
        self.mode = mode


def _open_managed_source_directory(prefix: str, name: str) -> int | None:
    """Open one application root below a managed root without following links.

    The managed root itself is opened first and the application directory is
    then opened relative to that descriptor. A symbolic link at the
    application path is rejected instead of being resolved.
    """
    try:
        root_fd = os.open(str(Path(prefix.rstrip("/"))), _AGENT_SOURCE_DIR_FLAGS)
    except OSError:
        return None
    try:
        child_fd = os.open(name, _AGENT_SOURCE_DIR_FLAGS, dir_fd=root_fd)
    except OSError:
        os.close(root_fd)
        return None
    os.close(root_fd)
    return child_fd


def _open_agent_source_child(
    dir_fd: int,
    name: str,
    *,
    directory: bool,
) -> int | None:
    """Open one entry of an application source without following a link."""
    flags = _AGENT_SOURCE_DIR_FLAGS if directory else _AGENT_SOURCE_FILE_FLAGS
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno in (errno.EMFILE, errno.ENFILE):
            raise _AgentSourceError(
                "The daemon ran out of file descriptors while scanning the "
                "application source."
            ) from exc
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            # The entry was replaced or removed while it was scanned.
            return None
        raise _AgentSourceError(
            f"The application source entry could not be opened: {exc.strerror or exc}"
        ) from exc
    try:
        info = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None
    if directory and not stat.S_ISDIR(info.st_mode):
        os.close(fd)
        return None
    if not directory and not stat.S_ISREG(info.st_mode):
        os.close(fd)
        return None
    return fd


def _open_agent_source_relative(
    root_fd: int,
    relative: str,
    *,
    directory: bool,
) -> int | None:
    """Open an entry of the source by its relative path, without links."""
    if not relative:
        return os.dup(root_fd)
    parts = relative.split("/")
    current = os.dup(root_fd)
    try:
        for index, part in enumerate(parts):
            last = index == len(parts) - 1
            if last:
                flags = (
                    _AGENT_SOURCE_DIR_FLAGS if directory else _AGENT_SOURCE_FILE_FLAGS
                )
            else:
                flags = _AGENT_SOURCE_DIR_FLAGS
            child = os.open(part, flags, dir_fd=current)
            info = os.fstat(child)
            if last:
                if directory and not stat.S_ISDIR(info.st_mode):
                    os.close(child)
                    return None
                if not directory and not stat.S_ISREG(info.st_mode):
                    os.close(child)
                    return None
                os.close(current)
                return child
            if not stat.S_ISDIR(info.st_mode):
                os.close(child)
                return None
            os.close(current)
            current = child
    except OSError:
        os.close(current)
        return None
    os.close(current)
    return None


def _protect_agent_source_directory(fd: int) -> None:
    """Keep the agent from replacing owner-owned entries in a source directory.

    A write ACL on a directory also permits unlinking and renaming the files
    below it. The sticky bit preserves that write access for new files while
    the application owner keeps exclusive control over the existing entries,
    including secrets and dependency trees.
    """
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode):
        raise OSError(errno.ENOTDIR, "Application source path is not a directory")
    # Preserve the current permission bits: on an ACL-enabled file the group
    # bits represent the ACL mask and must not be reduced.
    os.fchmod(fd, stat.S_IMODE(info.st_mode) | stat.S_ISVTX)


def _run_setfacl(
    setfacl: str,
    fds: list[int],
    arguments: list[str],
) -> subprocess.CompletedProcess[str]:
    """Run ``setfacl`` against pinned descriptors.

    ``/proc/self/fd/<fd>`` refers to the inode the descriptor was opened
    with. The descriptor is inherited by the child process, so a path that is
    replaced after the scan cannot redirect the update to another file.
    """
    return subprocess.run(
        [
            setfacl,
            *arguments,
            "--",
            *(f"/proc/self/fd/{fd}" for fd in fds),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        pass_fds=tuple(fds),
    )


def _read_agent_source_acl(fd: int) -> bytes | None:
    """The previous POSIX ACL of an entry, if it has one."""
    try:
        return os.getxattr(fd, "system.posix_acl_access")
    except OSError:
        return None


def _agent_source_uid() -> int:
    """The Unix id of the panel account that receives the grant."""
    try:
        return int(pwd.getpwnam("nexopanel").pw_uid)
    except KeyError:
        return -1


# The tags of the Linux POSIX ACL format.
_ACL_USER_OBJ = 0x01
_ACL_USER = 0x02
_ACL_GROUP_OBJ = 0x04
_ACL_GROUP = 0x08
_ACL_MASK = 0x10
_ACL_OTHER = 0x20


def _parse_acl(acl: bytes | None) -> list[tuple[int, int, int]] | None:
    """Parse a Linux POSIX ACL xattr into its entries."""
    if not acl or len(acl) < 4:
        return None
    try:
        version, = struct.unpack_from("<I", acl, 0)
        if version != 2:
            return None
        entries: list[tuple[int, int, int]] = []
        offset = 4
        while offset + 8 <= len(acl):
            tag, permissions, entry_id = struct.unpack_from("<HHI", acl, offset)
            offset += 8
            entries.append((tag, permissions, entry_id))
        return entries
    except (struct.error, ValueError):
        return None


def _permission_string(permissions: int) -> str:
    """The ``rwx`` text of the permission bits of an ACL entry."""
    return "".join(
        (
            "r" if permissions & 0x04 else "-",
            "w" if permissions & 0x02 else "-",
            "x" if permissions & 0x01 else "-",
        )
    )


def _permission_value(text: str) -> int:
    """The permission bits of an ``rwx`` text."""
    value = 0
    if "r" in text:
        value |= 0x04
    if "w" in text:
        value |= 0x02
    if "x" in text:
        value |= 0x01
    return value


def _acl_user_permissions(acl: bytes | None, uid: int) -> str | None:
    """Read the permissions of one named user from a Linux POSIX ACL xattr."""
    entries = _parse_acl(acl)
    if not entries:
        return None
    for tag, permissions, entry_id in entries:
        if tag == _ACL_USER and entry_id == uid:
            return _permission_string(permissions)
    return None


def _agent_source_acl_plan(
    acl: bytes | None,
    mode: int,
    desired: str,
) -> tuple[tuple[str, ...], bool]:
    """The ACL entries of one source entry and whether a change is needed.

    The grant of the panel account must not widen the effective rights of
    the application. ``setfacl`` recalculates the mask of the group class by
    default, which would give the group and the other named accounts more
    rights than they had before. The mask is therefore set explicitly and
    the entries that were limited by the previous mask are narrowed to their
    previous effective rights.
    """
    desired_value = _permission_value(desired)
    entries = _parse_acl(acl)
    group_obj = mode & 0o070
    previous_mask: int | None = None
    named: list[tuple[int, int, int]] = []
    for tag, permissions, entry_id in entries or []:
        if tag == _ACL_MASK:
            previous_mask = permissions
        elif tag == _ACL_GROUP_OBJ:
            group_obj = permissions
        elif tag in (_ACL_USER, _ACL_GROUP):
            named.append((tag, permissions, entry_id))

    uid = _agent_source_uid()
    narrowing: list[str] = []
    if previous_mask is None:
        # A file without an extended ACL has no mask. The mask of the new
        # entry keeps the permissions of the owning group, so the group does
        # not receive any additional rights.
        new_mask = group_obj | desired_value
    else:
        new_mask = previous_mask | desired_value
        # Every other account of the group class keeps the rights it had
        # under the previous mask.
        narrowed_group = group_obj & previous_mask
        if narrowed_group != group_obj:
            narrowing.append(f"g::{_permission_string(narrowed_group)}")
        for tag, permissions, entry_id in named:
            if entry_id == uid:
                continue
            narrowed = permissions & previous_mask
            if narrowed == permissions:
                continue
            prefix = "u" if tag == _ACL_USER else "g"
            narrowing.append(f"{prefix}:{entry_id}:{_permission_string(narrowed)}")

    plan = (
        f"u:nexopanel:{desired}",
        f"m::{_permission_string(new_mask)}",
        *narrowing,
    )
    current = (
        _acl_user_permissions(acl, uid) == desired
        and not narrowing
        and (previous_mask is None or previous_mask == new_mask)
    )
    return plan, not current


class _AgentSourceGrant:
    """Applies the narrow ACL of the panel account to one source tree.

    The tree is processed entry by entry: every entry is opened with
    ``O_NOFOLLOW``, updated through its pinned descriptor and closed again.
    Only the directories of the current path and a small batch of files stay
    open, so the grant does not depend on the file descriptor limit of the
    daemon.
    """

    def __init__(self, setfacl: str, root_fd: int) -> None:
        self.setfacl = setfacl
        self.root_fd = root_fd
        self.entries: list[_AgentSourceState] = []

    def apply(self) -> int:
        """Grant the access to the whole tree and return the entry count."""
        self._grant_directory(self.root_fd, "")
        return len(self.entries)

    def _grant_directory(self, dir_fd: int, relative: str) -> None:
        """Protect and grant one directory and everything below it."""
        state = self._prepare_entry(dir_fd, relative, is_dir=True)
        plan, needs_update = self._plan(state, "rwx")
        if needs_update:
            self._grant_batch([dir_fd], plan)
        try:
            names = sorted(os.listdir(dir_fd))
        except OSError:
            return
        files: list[str] = []
        for name in names:
            if name in (".", ".."):
                continue
            try:
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except OSError:
                continue
            mode = info.st_mode
            if stat.S_ISLNK(mode):
                # A link is never opened, so it can never redirect the grant
                # to a file outside the selected source.
                continue
            child_relative = f"{relative}/{name}" if relative else name
            if stat.S_ISDIR(mode):
                if name in AGENT_SOURCE_EXCLUDED_DIRS:
                    continue
                child_fd = _open_agent_source_child(dir_fd, name, directory=True)
                if child_fd is None:
                    continue
                try:
                    self._grant_directory(child_fd, child_relative)
                finally:
                    os.close(child_fd)
                continue
            if not stat.S_ISREG(mode):
                continue
            if _is_agent_source_secret(name):
                continue
            files.append(name)
        batch_size = _agent_source_batch_size()
        for start in range(0, len(files), batch_size):
            self._grant_files(
                dir_fd,
                files[start : start + batch_size],
                relative,
            )

    def _grant_files(self, dir_fd: int, names: list[str], relative: str) -> None:
        """Grant a small batch of files with one call to ``setfacl``.

        The files of a batch can have different previous ACLs, so they are
        grouped by the ACL entries they need. Every group is written with a
        single call to ``setfacl``.
        """
        descriptors: list[int] = []
        groups: dict[tuple[str, ...], list[int]] = {}
        try:
            for name in names:
                file_fd = _open_agent_source_child(dir_fd, name, directory=False)
                if file_fd is None:
                    continue
                child_relative = f"{relative}/{name}" if relative else name
                state = self._prepare_entry(file_fd, child_relative, is_dir=False)
                desired = "rwx" if state.mode & 0o111 else "rw-"
                plan, needs_update = self._plan(state, desired)
                if not needs_update:
                    os.close(file_fd)
                    continue
                groups.setdefault(plan, []).append(file_fd)
                descriptors.append(file_fd)
            for plan, group in groups.items():
                self._grant_batch(group, plan)
        finally:
            for fd in descriptors:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _prepare_entry(
        self,
        fd: int,
        relative: str,
        *,
        is_dir: bool,
    ) -> _AgentSourceState:
        """Record the previous state and protect the entry."""
        info = os.fstat(fd)
        state = _AgentSourceState(
            relative=relative,
            device=info.st_dev,
            inode=info.st_ino,
            is_dir=is_dir,
            acl=_read_agent_source_acl(fd),
            mode=info.st_mode,
        )
        # The state is recorded before the entry is changed, so a failed
        # update can be compensated as well.
        self.entries.append(state)
        if is_dir:
            # The sticky bit is set before the write access is granted, so a
            # partial grant can never replace an owner-owned entry.
            _protect_agent_source_directory(fd)
        return state

    def _plan(
        self,
        state: _AgentSourceState,
        desired: str,
    ) -> tuple[tuple[str, ...], bool]:
        """The ACL entries of one source entry and whether they are needed."""
        return _agent_source_acl_plan(state.acl, state.mode, desired)

    def _grant_batch(
        self,
        descriptors: list[int],
        plan: tuple[str, ...],
    ) -> None:
        """Apply the ACL of the panel account to a batch of entries."""
        try:
            completed = _run_setfacl(
                self.setfacl,
                descriptors,
                # The mask is set explicitly and is not recalculated, so the
                # effective rights of the application stay unchanged.
                ["-n", "-m", ",".join(plan)],
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise _AgentSourceError(
                f"The application source ACL could not be applied: {exc}"
            ) from exc
        if completed.returncode != 0:
            detail = (
                completed.stderr
                or completed.stdout
                or "The application source ACL could not be applied"
            ).strip()[:200]
            raise _AgentSourceError(detail)

    def rollback(self) -> list[str]:
        """Restore the previous state of every entry that was changed.

        The previous ACL is restored byte by byte, so the mask of the file is
        exactly the one it had before the grant. An entry that was replaced
        while the grant ran is left alone.
        """
        errors: list[str] = []
        for state in reversed(self.entries):
            fd = _open_agent_source_relative(
                self.root_fd, state.relative, directory=state.is_dir
            )
            if fd is None:
                errors.append(f"{state.relative or '.'}: the entry is gone")
                continue
            try:
                info = os.fstat(fd)
                if (info.st_dev, info.st_ino) != (state.device, state.inode):
                    errors.append(f"{state.relative or '.'}: the entry was replaced")
                    continue
                os.fchmod(fd, stat.S_IMODE(state.mode))
                if state.acl is None:
                    try:
                        os.removexattr(fd, "system.posix_acl_access")
                    except OSError as exc:
                        if exc.errno not in (errno.ENODATA, errno.ENOTSUP):
                            errors.append(
                                f"{state.relative or '.'}: {exc.strerror or exc}"
                            )
                else:
                    os.setxattr(fd, "system.posix_acl_access", state.acl)
            except OSError as exc:
                errors.append(f"{state.relative or '.'}: {exc.strerror or exc}")
            finally:
                os.close(fd)
        return errors


def _grant_agent_source_access(path_str: str) -> dict[str, Any]:
    """Grant the panel account access to one managed application source.

    The operation is deliberately limited to one directory below the managed
    application roots. Secret files and dependency trees are skipped, and
    symbolic links are never followed. The grant is applied to pinned file
    descriptors and is rolled back when a step fails.
    """
    raw = Path(path_str)
    try:
        resolved = raw.resolve(strict=True)
    except OSError as exc:
        return {
            "returncode": 1,
            "stdout": "",
            "stderr": f"Application source not found: {exc.strerror or exc}",
        }
    if not resolved.is_dir():
        return {"returncode": 1, "stdout": "", "stderr": "Application source is not a directory"}
    if raw.is_symlink():
        return {
            "returncode": 126,
            "stdout": "",
            "stderr": "Application source may not be a symbolic link",
        }
    permitted_prefix = ""
    child_name = ""
    for prefix in AGENT_SOURCE_PREFIXES:
        root = Path(prefix.rstrip("/"))
        try:
            relative = resolved.relative_to(root)
        except ValueError:
            continue
        # Only a direct application root may be granted. The panel resolves
        # the exact source before it asks for the ACL.
        if len(relative.parts) == 1:
            permitted_prefix = prefix
            child_name = relative.parts[0]
            break
    if not permitted_prefix:
        return {
            "returncode": 126,
            "stdout": "",
            "stderr": "Application source path is not permitted",
        }

    setfacl = shutil.which("setfacl")
    if not setfacl:
        return {
            "returncode": 127,
            "stdout": "",
            "stderr": "The acl package is required for coding-agent application sources",
        }

    root_fd = _open_managed_source_directory(permitted_prefix, child_name)
    if root_fd is None:
        return {
            "returncode": 126,
            "stdout": "",
            "stderr": "Application source path is not permitted",
        }

    grant = _AgentSourceGrant(setfacl, root_fd)
    try:
        count = grant.apply()
    except _AgentSourceError as exc:
        errors = grant.rollback()
        detail = str(exc)
        if errors:
            detail += "; manual reconciliation is required: " + "; ".join(errors[:3])
        return {"returncode": 1, "stdout": "", "stderr": detail}
    except OSError as exc:
        errors = grant.rollback()
        detail = f"The application source ACL could not be applied: {exc}"
        if errors:
            detail += "; manual reconciliation is required: " + "; ".join(errors[:3])
        return {"returncode": 1, "stdout": "", "stderr": detail}
    finally:
        os.close(root_fd)
    return {
        "returncode": 0,
        "stdout": json.dumps({"path": str(resolved), "paths": count}),
        "stderr": "",
    }


async def _ensure_rootless_docker() -> dict[str, Any]:
    """Start the rootless Docker engine of the panel account.

    The engine of the panel is a user service.  A deployment needs it, so
    the daemon starts the service in the session of the panel account and
    waits until its socket answers.  Only the start of that one service is
    permitted; the daemon never runs an arbitrary command of the account.
    """
    account = "nexopanel"
    try:
        entry = pwd.getpwnam(account)
    except KeyError:
        return {
            "returncode": 1,
            "stdout": "",
            "stderr": f"The panel account {account} does not exist",
        }
    runtime_dir = f"/run/user/{entry.pw_uid}"
    environment = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": entry.pw_dir or "/tmp",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "XDG_RUNTIME_DIR": runtime_dir,
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime_dir}/bus",
    }
    command = [
        "/usr/bin/runuser",
        "-u",
        account,
        "--",
        "/usr/bin/systemctl",
        "--user",
        "start",
        "docker.service",
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=environment,
            user=entry.pw_uid,
            group=entry.pw_gid,
        )
    except (FileNotFoundError, PermissionError) as exc:
        return {
            "returncode": 127,
            "stdout": "",
            "stderr": f"The rootless engine could not be started: {exc}",
        }
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=120)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return {
            "returncode": 124,
            "stdout": "",
            "stderr": "The rootless engine did not start in time",
        }
    stdout = out_b.decode("utf-8", errors="replace").strip()
    stderr = err_b.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        return {
            "returncode": proc.returncode or 1,
            "stdout": stdout,
            "stderr": stderr or "The rootless engine could not be started",
        }
    return {
        "returncode": 0,
        "stdout": stdout or "started",
        "stderr": stderr,
    }


async def handle_request(payload: dict[str, Any]) -> dict[str, Any]:
    op = payload.get("op")

    if op == "exec":
        args = payload.get("args")
        if not isinstance(args, list) or not args or not all(isinstance(a, str) for a in args):
            return {"returncode": 1, "stdout": "", "stderr": "Invalid command argument list"}
        if args[0] not in ALLOWED_BINARIES:
            return {"returncode": 126, "stdout": "", "stderr": f"Binary not allowlisted: {args[0]}"}
        validation_error = _validate_exec_args(args)
        if validation_error:
            return {"returncode": 126, "stdout": "", "stderr": f"Command rejected: {validation_error}"}
        timeout = min(int(payload.get("timeout", 120)), _exec_timeout_cap(args))
        stdin_data = payload.get("stdin")
        if stdin_data is not None and not isinstance(stdin_data, str):
            return {"returncode": 1, "stdout": "", "stderr": "Invalid stdin payload"}
        cwd = payload.get("cwd")
        if cwd is not None:
            if not isinstance(cwd, str) or not _is_allowed_path(cwd):
                return {"returncode": 126, "stdout": "", "stderr": f"Working directory not permitted: {cwd}"}
        proc_env, env_error = _build_exec_env(payload.get("env"))
        if env_error:
            return {"returncode": 126, "stdout": "", "stderr": env_error}
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE if stdin_data is not None else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=proc_env,
            )
        except FileNotFoundError:
            return {"returncode": 127, "stdout": "", "stderr": f"Binary not found on system: {args[0]}"}
        try:
            out_b, err_b = await asyncio.wait_for(
                proc.communicate(input=stdin_data.encode("utf-8") if stdin_data is not None else None),
                timeout=timeout,
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()  # reap the child; otherwise it lingers as a zombie
            return {"returncode": 124, "stdout": "", "stderr": "Command timed out"}
        return {
            "returncode": proc.returncode or 0,
            "stdout": out_b.decode("utf-8", errors="replace"),
            "stderr": err_b.decode("utf-8", errors="replace"),
        }

    if op == "run_script":
        path_str = str(payload.get("path", ""))
        script_type = str(payload.get("script_type", "bash"))
        user = str(payload.get("user", ""))
        timeout = min(int(payload.get("timeout", 300)), 600)
        if script_type not in CRON_INTERPRETERS:
            return {"returncode": 126, "stdout": "", "stderr": f"Unsupported script type: {script_type}"}
        if user not in CRON_EXEC_USERS:
            return {"returncode": 126, "stdout": "", "stderr": f"Execute user not permitted: {user}"}
        if not _is_allowed_path(path_str, CRON_SCRIPT_PREFIXES):
            return {"returncode": 126, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        target = Path(path_str)
        if not target.is_file():
            return {"returncode": 127, "stdout": "", "stderr": "Task script not found"}
        try:
            account = pwd.getpwnam(user)
        except KeyError:
            return {"returncode": 126, "stdout": "", "stderr": f"Unknown execute user: {user}"}
        proc_env = {
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME": account.pw_dir or "/tmp",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "SHELL": "/bin/bash",
        }
        interpreter = CRON_INTERPRETERS[script_type]
        try:
            proc = await asyncio.create_subprocess_exec(
                interpreter,
                str(target),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=proc_env,
                cwd=str(target.parent),
                user=account.pw_uid,
                group=account.pw_gid,
                extra_groups=[account.pw_gid],
            )
        except (FileNotFoundError, PermissionError, OSError) as exc:
            return {"returncode": 127, "stdout": "", "stderr": f"Could not start the task script: {exc}"}
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()  # reap the child; otherwise it lingers as a zombie
            return {"returncode": 124, "stdout": "", "stderr": "Task script timed out"}
        return {
            "returncode": proc.returncode or 0,
            "stdout": out_b.decode("utf-8", errors="replace"),
            "stderr": err_b.decode("utf-8", errors="replace"),
        }

    if op == "write_file":
        path_str = str(payload.get("path", ""))
        content = str(payload.get("content", ""))
        mode = int(payload.get("mode", 0o644))
        owner = payload.get("owner")
        group = payload.get("group")
        if mode & 0o7000:
            return {"returncode": 1, "stdout": "", "stderr": "setuid/setgid bits are not permitted"}
        if not _is_allowed_path(path_str):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        target = Path(path_str)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            # Re-validate the parent after creating it: a symlinked parent must
            # not be able to redirect the privileged write outside the roots.
            if not _is_allowed_path(str(target.parent)):
                return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
            fd = _open_regular_file_for_write(target, mode)
            try:
                os.fchmod(fd, mode)
                _write_all(fd, content.encode("utf-8"))
            finally:
                os.close(fd)
            _chown_path(target, str(owner) if owner else None, str(group) if group else None)
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Write failed: {exc.strerror or exc}"}
        return {"returncode": 0, "stdout": "written", "stderr": ""}

    if op == "read_ssh_config":
        path_str = str(payload.get("path", ""))
        if not _is_allowed_path(path_str, SSH_CONFIG_PREFIXES):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        try:
            data = _read_regular_file(Path(path_str))
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Read failed: {exc.strerror or exc}"}
        return {"returncode": 0, "stdout": base64.b64encode(data).decode("ascii"), "stderr": ""}

    if op == "write_ssh_config":
        path_str = str(payload.get("path", ""))
        content = str(payload.get("content", ""))
        mode = int(payload.get("mode", 0o600))
        if mode & 0o7000:
            return {"returncode": 1, "stdout": "", "stderr": "setuid/setgid bits are not permitted"}
        if not _is_allowed_path(path_str, SSH_CONFIG_PREFIXES):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        target = Path(path_str)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            # Re-validate the parent after creating it: a symlinked parent must
            # not be able to redirect the privileged write outside the roots.
            if not _is_allowed_path(str(target.parent), SSH_CONFIG_DIRS):
                return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
            fd = _open_regular_file_for_write(target, mode)
            try:
                os.fchmod(fd, mode)
                _write_all(fd, content.encode("utf-8"))
            finally:
                os.close(fd)
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Write failed: {exc.strerror or exc}"}
        return {"returncode": 0, "stdout": "written", "stderr": ""}

    if op == "read_ufw_rules":
        path_str = str(payload.get("path", ""))
        if not _is_allowed_path(path_str, UFW_RULES_PREFIXES):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        target = Path(path_str)
        if not target.exists():
            return {"returncode": 0, "stdout": base64.b64encode(b"").decode("ascii"), "stderr": ""}
        try:
            data = _read_regular_file(target)
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Read failed: {exc.strerror or exc}"}
        return {"returncode": 0, "stdout": base64.b64encode(data).decode("ascii"), "stderr": ""}

    if op == "write_ufw_rules":
        path_str = str(payload.get("path", ""))
        content = str(payload.get("content", ""))
        mode = int(payload.get("mode", 0o640))
        if mode & 0o7000:
            return {"returncode": 1, "stdout": "", "stderr": "setuid/setgid bits are not permitted"}
        if not _is_allowed_path(path_str, UFW_RULES_PREFIXES):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        target = Path(path_str)
        # Never write a rules file that iptables would reject: a broken file
        # would make `ufw reload` fail and leave the host without a firewall.
        invalid = _validate_iptables_rules(target, content)
        if invalid:
            return {
                "returncode": 1,
                "stdout": "",
                "stderr": f"Rules rejected by iptables-restore: {invalid}",
            }
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if not _is_allowed_path(str(target.parent), UFW_RULES_DIRS):
                return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
            fd = _open_regular_file_for_write(target, mode)
            try:
                os.fchmod(fd, mode)
                _write_all(fd, content.encode("utf-8"))
            finally:
                os.close(fd)
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Write failed: {exc.strerror or exc}"}
        return {"returncode": 0, "stdout": "written", "stderr": ""}

    if op == "set_llm_model":
        model_path = str(payload.get("model_path", ""))
        alias = str(payload.get("alias", ""))
        if not model_path.startswith(LLM_MODELS_DIR):
            return {
                "returncode": 1,
                "stdout": "",
                "stderr": f"Model path not permitted: {model_path}",
            }
        if ".." in Path(model_path).parts:
            return {"returncode": 1, "stdout": "", "stderr": "Model path not permitted"}
        if not model_path.endswith(".gguf"):
            return {"returncode": 1, "stdout": "", "stderr": "Only GGUF models are supported"}
        if not LLM_ALIAS_RE.match(alias):
            return {"returncode": 1, "stdout": "", "stderr": f"Invalid model alias: {alias}"}
        target = Path(model_path)
        try:
            info = target.lstat()
        except OSError:
            return {"returncode": 1, "stdout": "", "stderr": f"Model not found: {model_path}"}
        if not stat.S_ISREG(info.st_mode):
            return {"returncode": 1, "stdout": "", "stderr": "The model path is not a regular file"}

        env_path = Path(LLM_ENV_FILE)
        try:
            existing = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
        except OSError as exc:
            return {
                "returncode": 1,
                "stdout": "",
                "stderr": f"Could not read the engine configuration: {exc.strerror or exc}",
            }

        lines = [
            line
            for line in existing.splitlines()
            if not line.startswith("LLM_MODEL=") and not line.startswith("LLM_ALIAS=")
        ]
        lines.append(f"LLM_MODEL={model_path}")
        lines.append(f"LLM_ALIAS={alias}")
        content = "\n".join(lines).rstrip("\n") + "\n"

        try:
            fd = _open_regular_file_for_write(env_path, 0o640)
            try:
                os.fchmod(fd, 0o640)
                _write_all(fd, content.encode("utf-8"))
            finally:
                os.close(fd)
            _chown_path(env_path, "root", "nexopanel")
        except OSError as exc:
            return {
                "returncode": 1,
                "stdout": "",
                "stderr": f"Write failed: {exc.strerror or exc}",
            }
        return {"returncode": 0, "stdout": "written", "stderr": ""}

    if op == "grant_agent_source_access":
        path = str(payload.get("path", ""))
        if not path:
            return {"returncode": 126, "stdout": "", "stderr": "Application source path is required"}
        return _grant_agent_source_access(path)

    if op == "ensure_rootless_docker":
        # The deployments of the panel run on the rootless engine of the
        # panel account. The engine is a user service, so the daemon starts
        # it in the session of that account and waits for its socket.
        return await _ensure_rootless_docker()

    if op == "write_agent_env":
        # Update the environment file of the OpenCode agent. The API key of a
        # connected provider never lands in opencode.json: the configuration
        # references the variable and the value is written here.
        values = payload.get("values")
        removals = payload.get("remove")
        if not isinstance(values, dict):
            values = {}
        if not isinstance(removals, list):
            removals = []
        if not values and not removals:
            return {"returncode": 1, "stdout": "", "stderr": "No environment values supplied"}
        updates: dict[str, str] = {}
        for raw_key, raw_value in values.items():
            key = str(raw_key)
            if not AGENT_ENV_KEY_RE.match(key):
                return {
                    "returncode": 126,
                    "stdout": "",
                    "stderr": f"Unsupported environment key: {key}",
                }
            if not isinstance(raw_value, str):
                return {
                    "returncode": 126,
                    "stdout": "",
                    "stderr": f"Unsupported environment value for {key}",
                }
            if len(raw_value.encode("utf-8")) > AGENT_ENV_VALUE_MAX_BYTES:
                return {
                    "returncode": 126,
                    "stdout": "",
                    "stderr": f"The environment value of {key} is too long",
                }
            if "\n" in raw_value or "\r" in raw_value or "\x00" in raw_value:
                return {
                    "returncode": 126,
                    "stdout": "",
                    "stderr": f"Unsupported environment value for {key}",
                }
            updates[key] = raw_value

        removed: set[str] = set()
        for raw_key in removals:
            key = str(raw_key)
            if not AGENT_ENV_KEY_RE.match(key):
                return {
                    "returncode": 126,
                    "stdout": "",
                    "stderr": f"Unsupported environment key: {key}",
                }
            removed.add(key)

        env_path = AGENT_ENV_FILE
        try:
            existing = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
        except OSError as exc:
            return {
                "returncode": 1,
                "stdout": "",
                "stderr": f"Could not read the agent configuration: {exc.strerror or exc}",
            }

        lines: list[str] = []
        written: set[str] = set()
        for line in existing.splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                key = stripped.split("=", 1)[0].strip()
                if key in removed:
                    continue
                if key in updates:
                    if key not in written:
                        lines.append(f"{key}={_quote_env_value(updates[key])}")
                        written.add(key)
                    continue
            lines.append(line)
        for key, value in updates.items():
            if key not in written:
                lines.append(f"{key}={_quote_env_value(value)}")
        content = "\n".join(lines).rstrip("\n") + "\n"

        try:
            env_path.parent.mkdir(parents=True, exist_ok=True)
            fd = _open_regular_file_for_write(env_path, 0o640)
            try:
                os.fchmod(fd, 0o640)
                _write_all(fd, content.encode("utf-8"))
            finally:
                os.close(fd)
            _chown_path(env_path, "root", "nexopanel")
        except OSError as exc:
            return {
                "returncode": 1,
                "stdout": "",
                "stderr": f"Write failed: {exc.strerror or exc}",
            }
        return {"returncode": 0, "stdout": "written", "stderr": ""}

    if op == "ensure_ftp_user":
        # Create the Unix account of an FTP account.  pure-ftpd authenticates
        # the accounts through PAM, so an FTP account needs a real account
        # with a password - without it every login is refused.
        username = str(payload.get("username", ""))
        password = str(payload.get("password", ""))
        home = str(payload.get("home", ""))
        active = bool(payload.get("active", True))
        if not FTP_ACCOUNT_RE.match(username):
            return {"returncode": 126, "stdout": "", "stderr": f"Invalid account name: {username}"}
        if username.lower() in {"root", "nobody", "ftp", "daemon"}:
            return {"returncode": 126, "stdout": "", "stderr": f"Account name not permitted: {username}"}
        if not password or "\n" in password or "\r" in password:
            return {"returncode": 126, "stdout": "", "stderr": "Invalid password"}
        if not _ftp_home_is_allowed(home):
            return {"returncode": 126, "stdout": "", "stderr": f"Invalid home directory: {home}"}
        try:
            state = await _ensure_ftp_user(username, password, home, active=active)
        except _AccountError as exc:
            return {"returncode": 1, "stdout": "", "stderr": str(exc)}
        return {"returncode": 0, "stdout": json.dumps(state), "stderr": ""}

    if op == "remove_ftp_user":
        # Remove the Unix account of an FTP account.
        username = str(payload.get("username", ""))
        remove_home = bool(payload.get("remove_home", False))
        if not FTP_ACCOUNT_RE.match(username):
            return {"returncode": 126, "stdout": "", "stderr": f"Invalid account name: {username}"}
        try:
            state = await _remove_ftp_user(username, remove_home=remove_home)
        except _AccountError as exc:
            return {"returncode": 1, "stdout": "", "stderr": str(exc)}
        return {"returncode": 0, "stdout": json.dumps(state), "stderr": ""}

    if op == "ftp_accounts_state":
        # The state of the Unix accounts of the FTP accounts of the panel.
        usernames = payload.get("usernames")
        if not isinstance(usernames, list):
            return {"returncode": 126, "stdout": "", "stderr": "Invalid account list"}
        states = []
        for name in usernames:
            username = str(name)
            if not FTP_ACCOUNT_RE.match(username):
                continue
            states.append(_ftp_account_state(username))
        return {"returncode": 0, "stdout": json.dumps(states), "stderr": ""}

    if op == "ftp_config_state":
        # The options of pure-ftpd that the panel manages.  The wrapper of
        # the daemon reads one file per option, so the state of the daemon is
        # the content of those files.
        state: dict[str, Any] = {}
        for name, path in (
            ("passive_range", FTP_PASSIVE_RANGE_FILE),
            ("no_anonymous", FTP_NO_ANONYMOUS_FILE),
            ("tls", FTP_TLS_FILE),
            ("tls_cipher", FTP_TLS_CIPHER_FILE),
        ):
            try:
                content = Path(path).read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                content = ""
            state[name] = content
        state["tls_cert"] = "yes" if _ftp_tls_certificate_exists() else "no"
        return {"returncode": 0, "stdout": json.dumps(state), "stderr": ""}

    if op == "write_ftp_config":
        # Write the options of pure-ftpd that the panel manages.  The
        # wrapper of the daemon reads one file per option, so the passive
        # port range and the anonymous access are written as files.
        passive_min = int(payload.get("passive_min", 0))
        passive_max = int(payload.get("passive_max", 0))
        no_anonymous = bool(payload.get("no_anonymous", True))
        write_passive = bool(payload.get("write_passive", True))
        write_anonymous = bool(payload.get("write_anonymous", True))
        if write_passive:
            if not (1024 <= passive_min <= passive_max <= 65535):
                return {
                    "returncode": 126,
                    "stdout": "",
                    "stderr": "Invalid passive port range",
                }
        try:
            if write_passive:
                _write_ftp_option(
                    Path(FTP_PASSIVE_RANGE_FILE), f"{passive_min} {passive_max}\n"
                )
            if write_anonymous:
                _write_ftp_option(
                    Path(FTP_NO_ANONYMOUS_FILE), "yes\n" if no_anonymous else "no\n"
                )
            # The certificate and the TLS option are part of the managed
            # configuration, so a configuration write always leaves explicit
            # TLS ready for GUI clients (WinSCP, MobaXterm, ...).
            await _prepare_ftp_tls()
        except _AccountError as exc:
            return {"returncode": 1, "stdout": "", "stderr": str(exc)}
        except OSError as exc:
            return {
                "returncode": 1,
                "stdout": "",
                "stderr": f"The configuration of pure-ftpd could not be written: {exc.strerror or exc}",
            }
        return {"returncode": 0, "stdout": "written", "stderr": ""}

    if op == "ensure_ftp_tls":
        # Enable explicit TLS (FTPS) with a certificate for pure-ftpd, so
        # clients that require AUTH TLS may connect.  The operation is
        # idempotent and only restarts the daemon when something changed.
        try:
            state = await _ensure_ftp_tls()
        except _AccountError as exc:
            return {"returncode": 1, "stdout": "", "stderr": str(exc)}
        return {"returncode": 0, "stdout": json.dumps(state), "stderr": ""}

    if op == "ftp_port_redirect":
        # Point the port the panel advertises to the FTP daemon.  pure-ftpd
        # always answers on port 21, so every other port needs a redirect.
        try:
            port = int(payload.get("port", FTP_CONTROL_PORT))
            previous = int(payload.get("previous", 0))
        except (TypeError, ValueError):
            return {"returncode": 126, "stdout": "", "stderr": "Invalid port"}
        if not (1 <= port <= 65535) or not (0 <= previous <= 65535):
            return {"returncode": 126, "stdout": "", "stderr": "Invalid port"}
        try:
            state = await _set_ftp_port_redirect(port, previous)
        except _AccountError as exc:
            return {"returncode": 1, "stdout": "", "stderr": str(exc)}
        return {"returncode": 0, "stdout": json.dumps(state), "stderr": ""}

    if op == "ensure_app_user":
        # Create the Linux account of a hosted application.  The account is a
        # system account without a login shell and without a home directory
        # of its own; the application root is created by the panel itself.
        username = str(payload.get("username", ""))
        group = str(payload.get("group", "")) or username
        home = str(payload.get("home", ""))
        members = payload.get("member_groups")
        if not isinstance(members, list):
            members = []
        if not APP_ACCOUNT_RE.match(username):
            return {"returncode": 126, "stdout": "", "stderr": f"Invalid account name: {username}"}
        if not APP_ACCOUNT_RE.match(group):
            return {"returncode": 126, "stdout": "", "stderr": f"Invalid group name: {group}"}
        if home and not home.startswith("/srv/apps/"):
            return {"returncode": 126, "stdout": "", "stderr": f"Invalid home directory: {home}"}
        for member in members:
            name = str(member)
            if not APP_ACCOUNT_RE.match(name) or name == "root":
                return {
                    "returncode": 126,
                    "stdout": "",
                    "stderr": f"Invalid group member: {name}",
                }
        try:
            created_group = await _ensure_group(group)
            created_user = await _ensure_user(username, group, home)
            added_members = await _ensure_group_members(group, [str(m) for m in members])
        except _AccountError as exc:
            return {"returncode": 1, "stdout": "", "stderr": str(exc)}
        return {
            "returncode": 0,
            "stdout": json.dumps(
                {
                    "user": username,
                    "group": group,
                    "group_created": created_group,
                    "user_created": created_user,
                    "members_added": added_members,
                }
            ),
            "stderr": "",
        }

    if op == "run_as_app_user":
        # Run an allowlisted command as the account of a hosted application.
        # The command never runs as root: a dependency of the application may
        # execute arbitrary code during the installation.
        args = payload.get("args")
        username = str(payload.get("user", ""))
        cwd = str(payload.get("cwd", ""))
        timeout = min(int(payload.get("timeout", 600)), 1800)
        if not isinstance(args, list) or not args or not all(isinstance(a, str) for a in args):
            return {"returncode": 126, "stdout": "", "stderr": "Invalid command argument list"}
        if not APP_ACCOUNT_RE.match(username):
            return {"returncode": 126, "stdout": "", "stderr": f"Invalid account name: {username}"}
        invalid = _validate_app_user_command(args)
        if invalid:
            return {"returncode": 126, "stdout": "", "stderr": f"Command rejected: {invalid}"}
        if cwd and not cwd.startswith("/srv/apps/"):
            return {"returncode": 126, "stdout": "", "stderr": f"Working directory not permitted: {cwd}"}
        try:
            account = pwd.getpwnam(username)
        except KeyError:
            return {"returncode": 126, "stdout": "", "stderr": f"Unknown account: {username}"}
        environment = {
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME": account.pw_dir or "/tmp",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PIP_NO_CACHE_DIR": "1",
        }
        if args[0] in APP_COMPOSER_BINARIES:
            # Composer needs a writable home for its cache and its
            # configuration; the home of the application is writable by the
            # account of the application.
            environment["HOME"] = cwd or account.pw_dir or "/tmp"
            environment["COMPOSER_HOME"] = environment["HOME"]
            environment["COMPOSER_NO_INTERACTION"] = "1"
            environment["COMPOSER_ALLOW_SUPERUSER"] = "0"
        # The worker may add environment variables of its own, but only the
        # ones that are safe for an unprivileged command.
        extra_env = payload.get("env")
        if isinstance(extra_env, dict):
            for key, value in extra_env.items():
                name = str(key)
                if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", name):
                    continue
                if name in ("PATH", "LD_PRELOAD", "LD_LIBRARY_PATH", "IFS"):
                    continue
                environment[name] = str(value)[:4096]
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd or None,
                env=environment,
                user=account.pw_uid,
                group=account.pw_gid,
                extra_groups=[account.pw_gid],
            )
        except FileNotFoundError:
            return {"returncode": 127, "stdout": "", "stderr": "The interpreter is not installed"}
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return {"returncode": 124, "stdout": "", "stderr": "Command timed out"}
        return {
            "returncode": proc.returncode or 0,
            "stdout": out_b.decode("utf-8", errors="replace"),
            "stderr": err_b.decode("utf-8", errors="replace"),
        }

    if op == "read_hosting_file":
        path_str = str(payload.get("path", ""))
        if not _is_allowed_path(path_str, HOSTING_READ_PREFIXES):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        target = Path(path_str)
        if target.is_symlink():
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        if not target.exists():
            return {"returncode": 1, "stdout": "", "stderr": f"File not found: {path_str}"}
        try:
            data = _read_regular_file(target)
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Read failed: {exc.strerror or exc}"}
        return {"returncode": 0, "stdout": base64.b64encode(data).decode("ascii"), "stderr": ""}

    if op == "stat_path":
        path_str = str(payload.get("path", ""))
        if not _is_allowed_path(path_str, HOSTING_READ_PREFIXES):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        target = Path(path_str)
        try:
            info = target.lstat()
        except OSError:
            return {"returncode": 1, "stdout": "", "stderr": f"Path not found: {path_str}"}
        if stat.S_ISLNK(info.st_mode):
            kind = "symlink"
        elif stat.S_ISSOCK(info.st_mode):
            kind = "socket"
        elif stat.S_ISDIR(info.st_mode):
            kind = "directory"
        elif stat.S_ISREG(info.st_mode):
            kind = "file"
        else:
            kind = "other"
        return {
            "returncode": 0,
            "stdout": json.dumps(
                {
                    "type": kind,
                    "mode": oct(info.st_mode & 0o7777),
                    "uid": info.st_uid,
                    "gid": info.st_gid,
                    "size": info.st_size,
                }
            ),
            "stderr": "",
        }

    if op == "check_socket_access":
        # The web server account connects to the socket of an application.
        # The daemon knows the accounts of the host, so it can answer the
        # question without guessing from the mode of the socket.
        path_str = str(payload.get("path", ""))
        user_name = str(payload.get("user", "www-data"))
        if not _is_allowed_path(path_str, HOSTING_READ_PREFIXES):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        if not APP_ACCOUNT_RE.match(user_name):
            return {"returncode": 126, "stdout": "", "stderr": f"Invalid account name: {user_name}"}
        report = _socket_access_report(path_str, user_name)
        return {
            "returncode": 0 if report.get("ok") else 1,
            "stdout": json.dumps(report),
            "stderr": "",
        }

    if op == "write_acme_credentials":
        # The DNS-01 hook reads the provider credentials from this file.  The
        # path is fixed, the file is only readable by root and the credential
        # names are limited to the keys the hook understands.
        provider = str(payload.get("provider", ""))
        credentials = payload.get("credentials")
        if provider not in ("cloudflare", "digitalocean"):
            return {"returncode": 126, "stdout": "", "stderr": f"Unsupported DNS provider: {provider}"}
        if not isinstance(credentials, dict):
            return {"returncode": 126, "stdout": "", "stderr": "Invalid DNS credentials"}
        cleaned: dict[str, str] = {}
        for raw_key, raw_value in credentials.items():
            key = str(raw_key)
            if key not in ("api_token", "zone"):
                return {"returncode": 126, "stdout": "", "stderr": f"Unsupported credential: {key}"}
            if not isinstance(raw_value, str) or not raw_value:
                return {"returncode": 126, "stdout": "", "stderr": f"Invalid credential: {key}"}
            if len(raw_value.encode("utf-8")) > 4096 or "\n" in raw_value or "\x00" in raw_value:
                return {"returncode": 126, "stdout": "", "stderr": f"Invalid credential: {key}"}
            cleaned[key] = raw_value
        if "api_token" not in cleaned:
            return {"returncode": 126, "stdout": "", "stderr": "The API token is missing"}
        document = json.dumps({"provider": provider, "credentials": cleaned})
        credentials_path = Path(ACME_CREDENTIALS_FILE)
        try:
            credentials_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(credentials_path.parent, 0o700)
            fd = _open_regular_file_for_write(credentials_path, 0o600)
            try:
                os.fchmod(fd, 0o600)
                _write_all(fd, document.encode("utf-8"))
            finally:
                os.close(fd)
            _chown_path(credentials_path, "root", "root")
        except OSError as exc:
            return {
                "returncode": 1,
                "stdout": "",
                "stderr": f"Write failed: {exc.strerror or exc}",
            }
        return {"returncode": 0, "stdout": "written", "stderr": ""}

    if op == "list_maildir":
        path_str = str(payload.get("path", ""))
        if not _is_allowed_path(path_str, MAILBOX_PREFIXES):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        target = Path(path_str)
        if not target.is_dir():
            return {"returncode": 0, "stdout": json.dumps([]), "stderr": ""}
        entries: list[dict[str, Any]] = []
        try:
            # A Maildir folder stores live messages in ``cur`` and ``new``.
            # ``tmp`` is deliberately ignored because it contains deliveries
            # that have not been committed yet.
            for bucket in ("cur", "new"):
                bucket_dir = target / bucket
                if not bucket_dir.is_dir() or bucket_dir.is_symlink():
                    continue
                for child in sorted(bucket_dir.iterdir(), key=lambda p: p.name):
                    if child.is_symlink() or not child.is_file():
                        continue
                    info = child.stat()
                    entries.append(
                        {
                            "bucket": bucket,
                            "filename": child.name,
                            "name": child.name,
                            "size": info.st_size,
                            "modified_at": info.st_mtime,
                            "mtime": info.st_mtime,
                        }
                    )
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"List failed: {exc.strerror or exc}"}
        return {"returncode": 0, "stdout": json.dumps(entries), "stderr": ""}

    if op == "read_maildir":
        path_str = str(payload.get("path", ""))
        max_bytes = min(int(payload.get("max_bytes", 5 * 1024 * 1024)), 10 * 1024 * 1024)
        if not _is_allowed_path(path_str, MAILBOX_PREFIXES):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        try:
            data = _read_regular_file(Path(path_str), max_bytes=max_bytes)
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Read failed: {exc.strerror or exc}"}
        return {"returncode": 0, "stdout": base64.b64encode(data).decode("ascii"), "stderr": ""}

    if op == "move_maildir":
        source = str(payload.get("source", ""))
        destination = str(payload.get("destination", ""))
        if not _is_allowed_path(source, MAILBOX_PREFIXES) or not _is_allowed_path(
            destination, MAILBOX_PREFIXES
        ):
            return {"returncode": 1, "stdout": "", "stderr": "Path not permitted"}
        src = Path(source)
        dst = Path(destination)
        if not src.exists() or src.is_symlink() or not src.is_file():
            return {"returncode": 1, "stdout": "", "stderr": f"Source not found: {source}"}
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not _is_allowed_path(str(dst.parent), MAILBOX_PREFIXES):
                return {"returncode": 1, "stdout": "", "stderr": "Path not permitted"}
            shutil.move(str(src), str(dst))
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Move failed: {exc.strerror or exc}"}
        return {"returncode": 0, "stdout": "moved", "stderr": ""}

    if op == "remove_maildir":
        path_str = str(payload.get("path", ""))
        if not _is_allowed_path(path_str, MAILBOX_PREFIXES):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        target = Path(path_str)
        if not target.exists() or target.is_symlink() or not target.is_file():
            return {"returncode": 1, "stdout": "", "stderr": f"Message not found: {path_str}"}
        try:
            target.unlink()
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Remove failed: {exc.strerror or exc}"}
        return {"returncode": 0, "stdout": "removed", "stderr": ""}

    if op == "symlink":
        target_str = str(payload.get("target", ""))
        link_str = str(payload.get("link_path", ""))
        if not _is_allowed_path(target_str) or not _is_allowed_path(link_str):
            return {"returncode": 1, "stdout": "", "stderr": "Symlink path not permitted"}
        link = Path(link_str)
        if link.exists() or link.is_symlink():
            link.unlink()
        link.symlink_to(target_str)
        return {"returncode": 0, "stdout": "linked", "stderr": ""}

    if op == "docker_build":
        # Build an image from a Dockerfile of the host.  The context of the
        # build has to live inside the roots of the panel, so a build may
        # never read the whole host.
        context = str(payload.get("context_path", ""))
        dockerfile = str(payload.get("dockerfile", "Dockerfile"))
        tag = str(payload.get("tag", ""))
        if not _is_docker_build_path(context):
            return {
                "returncode": 126,
                "stdout": "",
                "stderr": f"Path not permitted: {context}",
            }
        if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._/:@-]{1,254}$", tag):
            return {"returncode": 126, "stdout": "", "stderr": "Invalid name of the image"}
        if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$", dockerfile):
            return {"returncode": 126, "stdout": "", "stderr": "Invalid name of the Dockerfile"}
        build_args = payload.get("build_args")
        arguments: list[str] = []
        if isinstance(build_args, dict):
            for key, value in build_args.items():
                name = str(key)
                if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", name):
                    continue
                arguments.extend(["--build-arg", f"{name}={str(value)[:1024]}"])
        command = [
            "/usr/bin/docker",
            "build",
            "-t",
            tag,
            "-f",
            str(Path(context) / dockerfile),
            *arguments,
            context,
        ]
        return await _run_docker_command(command, timeout=1800)

    if op == "docker_load":
        # Load an image from a tar archive of the host.  The archive has to
        # live inside the roots of the panel.
        archive = str(payload.get("archive_path", ""))
        if not _is_docker_build_path(archive):
            return {
                "returncode": 126,
                "stdout": "",
                "stderr": f"Path not permitted: {archive}",
            }
        target = Path(archive)
        if not target.is_file() or target.is_symlink():
            return {"returncode": 1, "stdout": "", "stderr": "The archive does not exist"}
        return await _run_docker_command(
            ["/usr/bin/docker", "load", "-i", archive], timeout=900
        )

    if op == "truncate_container_log":
        # Empty the log file of a container.  The daemon writes the log of a
        # container into a file of its own below the root of the container
        # store, so only those files may be emptied.
        path_str = str(payload.get("path", ""))
        if not _is_container_log_path(path_str):
            return {
                "returncode": 126,
                "stdout": "",
                "stderr": f"Path not permitted: {path_str}",
            }
        target = Path(path_str)
        try:
            if not target.is_file() or target.is_symlink():
                return {"returncode": 0, "stdout": "cleared", "stderr": ""}
            with target.open("r+b") as handle:
                handle.truncate(0)
        except OSError as exc:
            return {
                "returncode": 1,
                "stdout": "",
                "stderr": f"Truncate failed: {exc.strerror or exc}",
            }
        return {"returncode": 0, "stdout": "cleared", "stderr": ""}

    if op == "remove_file":
        path_str = str(payload.get("path", ""))
        if not _is_allowed_path(path_str):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        p = Path(path_str)
        if p.exists() or p.is_symlink():
            p.unlink()
        return {"returncode": 0, "stdout": "removed", "stderr": ""}

    if op == "remove_app_tree":
        # Remove the root of an application and its log directory.  The paths
        # have to live inside the roots of the hosting plane, and the root of
        # the application itself is never removed by mistake.
        path_str = str(payload.get("path", ""))
        if not _is_allowed_path(path_str, APP_REMOVAL_PREFIXES):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        target = Path(path_str)
        roots = tuple(Path(prefix) for prefix in APP_REMOVAL_PREFIXES)
        if not any(
            target.parent == root or str(target).startswith(str(root) + "/")
            for root in roots
        ):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        if any(target == root for root in roots):
            return {"returncode": 1, "stdout": "", "stderr": "The root may not be removed"}
        if not target.exists() and not target.is_symlink():
            return {"returncode": 0, "stdout": "removed", "stderr": ""}
        try:
            if target.is_symlink() or target.is_file():
                target.unlink()
            else:
                shutil.rmtree(target)
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Remove failed: {exc}"}
        return {"returncode": 0, "stdout": "removed", "stderr": ""}

    if op == "ensure_dir":
        path_str = str(payload.get("path", ""))
        owner = str(payload.get("owner", "www-data"))
        group = str(payload.get("group", "www-data"))
        mode = int(payload.get("mode", 0o755))
        scope = payload.get("scope")
        allowed = _is_file_manager_path(path_str) if scope == "file_manager" else _is_allowed_path(path_str)
        if not allowed:
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        p = Path(path_str)
        p.mkdir(parents=True, exist_ok=True)
        os.chmod(p, mode)
        try:
            uid = pwd.getpwnam(owner).pw_uid
            gid = grp.getgrnam(group).gr_gid
            os.chown(p, uid, gid)
        except KeyError:
            pass
        return {"returncode": 0, "stdout": "created", "stderr": ""}

    # --- File manager operations (the API worker is unprivileged and cannot
    # always write the web roots directly) -------------------------------

    if op == "write_bytes":
        path_str = str(payload.get("path", ""))
        content_b64 = str(payload.get("content_b64", ""))
        mode = int(payload.get("mode", 0o644))
        append = bool(payload.get("append", False))
        owner = payload.get("owner")
        group = payload.get("group")
        if not _is_file_manager_path(path_str):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        if mode & 0o7000:
            return {"returncode": 1, "stdout": "", "stderr": "setuid/setgid bits are not permitted"}
        try:
            data = base64.b64decode(content_b64, validate=True)
        except Exception:
            return {"returncode": 1, "stdout": "", "stderr": "Invalid base64 payload"}
        target = Path(path_str)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            # Re-validate the parent after creating it: a symlinked parent must
            # not be able to redirect the privileged write outside the roots.
            if not _is_allowed_path(str(target.parent)):
                return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
            if append:
                flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
                fd = os.open(target, flags, mode)
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise OSError(errno.EINVAL, "target is not a regular file")
                    os.fchmod(fd, mode)
                    _write_all(fd, data)
                finally:
                    os.close(fd)
            else:
                fd = _open_regular_file_for_write(target, mode)
                try:
                    _write_all(fd, data)
                finally:
                    os.close(fd)
            _chown_path(target, owner, group)
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Write failed: {exc.strerror or exc}"}
        return {"returncode": 0, "stdout": "written", "stderr": ""}

    if op == "read_mail_config":
        path_str = str(payload.get("path", ""))
        if path_str not in MAIL_CONFIG_FILES:
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        target = Path(path_str)
        try:
            data = _read_regular_file(target)
        except FileNotFoundError:
            return {"returncode": 0, "stdout": base64.b64encode(b"").decode("ascii"), "stderr": ""}
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Read failed: {exc.strerror or exc}"}
        return {"returncode": 0, "stdout": base64.b64encode(data).decode("ascii"), "stderr": ""}

    if op == "read_file":
        path_str = str(payload.get("path", ""))
        if not _is_file_manager_path(path_str):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        try:
            data = _read_regular_file(Path(path_str))
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Read failed: {exc.strerror or exc}"}
        return {"returncode": 0, "stdout": base64.b64encode(data).decode("ascii"), "stderr": ""}

    if op == "move_item":
        source = str(payload.get("source", ""))
        destination = str(payload.get("destination", ""))
        owner = payload.get("owner")
        group = payload.get("group")
        if not _is_file_manager_path(source) or not _is_file_manager_path(destination):
            return {"returncode": 1, "stdout": "", "stderr": "Path not permitted"}
        src = Path(source)
        dst = Path(destination)
        if not src.exists():
            return {"returncode": 1, "stdout": "", "stderr": f"Source not found: {source}"}
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Move failed: {exc.strerror or exc}"}
        if owner or group:
            if dst.is_dir():
                for root, dirs, files in os.walk(dst):
                    for name in dirs + files:
                        _chown_path(Path(root) / name, owner, group)
            _chown_path(dst, owner, group)
        return {"returncode": 0, "stdout": "moved", "stderr": ""}

    if op == "copy_item":
        source = str(payload.get("source", ""))
        destination = str(payload.get("destination", ""))
        owner = payload.get("owner")
        group = payload.get("group")
        if not _is_file_manager_path(source) or not _is_file_manager_path(destination):
            return {"returncode": 1, "stdout": "", "stderr": "Path not permitted"}
        src = Path(source)
        dst = Path(destination)
        if not src.exists():
            return {"returncode": 1, "stdout": "", "stderr": f"Source not found: {source}"}
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True, symlinks=False)
            else:
                shutil.copy2(src, dst)
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Copy failed: {exc.strerror or exc}"}
        if owner or group:
            if dst.is_dir():
                for root, dirs, files in os.walk(dst):
                    for name in dirs + files:
                        _chown_path(Path(root) / name, owner, group)
            _chown_path(dst, owner, group)
        return {"returncode": 0, "stdout": "copied", "stderr": ""}

    if op == "chmod_item":
        path_str = str(payload.get("path", ""))
        mode = int(payload.get("mode", 0o644))
        if not _is_file_manager_path(path_str):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        if mode & 0o7000:
            return {"returncode": 1, "stdout": "", "stderr": "setuid/setgid bits are not permitted"}
        target = Path(path_str)
        if not target.exists():
            return {"returncode": 1, "stdout": "", "stderr": f"Path not found: {path_str}"}
        try:
            os.chmod(target, mode)
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"chmod failed: {exc.strerror or exc}"}
        return {"returncode": 0, "stdout": "chmod", "stderr": ""}

    if op == "remove_item":
        path_str = str(payload.get("path", ""))
        target = Path(path_str)
        # The parent must be inside the roots so a symlink (which must not be
        # followed) can still be unlinked, while its target stays untouched.
        if not _is_file_manager_path(path_str) and not _is_file_manager_path(str(target.parent)):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {path_str}"}
        try:
            if target.is_symlink() or target.is_file():
                target.unlink()
            elif target.is_dir():
                shutil.rmtree(target)
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Remove failed: {exc.strerror or exc}"}
        return {"returncode": 0, "stdout": "removed", "stderr": ""}

    if op == "install_file":
        # Copy a single regular file (produced by the unprivileged worker in a
        # private temp directory) into one of the panel-owned roots.
        source = str(payload.get("source", ""))
        destination = str(payload.get("destination", ""))
        mode = int(payload.get("mode", 0o644))
        owner = payload.get("owner")
        group = payload.get("group")
        if not _is_file_manager_path(destination):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {destination}"}
        if not _is_staging_path(source):
            return {"returncode": 1, "stdout": "", "stderr": f"Staging path not permitted: {source}"}
        if mode & 0o7000:
            return {"returncode": 1, "stdout": "", "stderr": "setuid/setgid bits are not permitted"}
        try:
            data = _read_regular_file(Path(source))
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Read failed: {exc.strerror or exc}"}
        dst = Path(destination)
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not _is_file_manager_path(str(dst.parent)):
                return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {destination}"}
            fd = _open_regular_file_for_write(dst, mode)
            try:
                _write_all(fd, data)
            finally:
                os.close(fd)
            _chown_path(dst, owner, group)
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Install failed: {exc.strerror or exc}"}
        return {"returncode": 0, "stdout": "installed", "stderr": ""}

    if op == "install_tree":
        # Copy a directory tree (produced by the unprivileged worker in a
        # private temp directory) into one of the panel-owned roots.
        source = str(payload.get("source", ""))
        destination = str(payload.get("destination", ""))
        owner = payload.get("owner")
        group = payload.get("group")
        if not _is_file_manager_path(destination):
            return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {destination}"}
        if not _is_staging_path(source):
            return {"returncode": 1, "stdout": "", "stderr": f"Staging path not permitted: {source}"}
        src = Path(source)
        if src.is_symlink() or not src.is_dir():
            return {"returncode": 1, "stdout": "", "stderr": "Source is not a directory"}
        # Never follow symlinks out of the source tree.
        for root, dirs, files in os.walk(src):
            for name in list(dirs) + list(files):
                if (Path(root) / name).is_symlink():
                    return {"returncode": 1, "stdout": "", "stderr": "Refusing to install a tree containing symlinks"}
        dst = Path(destination)
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not _is_file_manager_path(str(dst.parent)):
                return {"returncode": 1, "stdout": "", "stderr": f"Path not permitted: {destination}"}
            _copy_tree_contents(src, dst)
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Install failed: {exc.strerror or exc}"}
        _ensure_owner_accessible(dst, owner, group)
        return {"returncode": 0, "stdout": "installed", "stderr": ""}

    if op == "install_app_tree":
        # Publish the prepared source of a hosted application into the root of
        # the application.  The tree was built by the unprivileged worker in a
        # staging directory; this step only copies regular files into the one
        # prefix that belongs to the hosting plane.
        source = str(payload.get("source", ""))
        destination = str(payload.get("destination", ""))
        owner = payload.get("owner")
        group = payload.get("group")
        if not _is_allowed_path(destination, APP_ROOT_PREFIXES):
            return {
                "returncode": 1,
                "stdout": "",
                "stderr": f"Path not permitted: {destination}",
            }
        if not _is_staging_path(source):
            return {
                "returncode": 1,
                "stdout": "",
                "stderr": f"Staging path not permitted: {source}",
            }
        src = Path(source)
        if src.is_symlink() or not src.is_dir():
            return {"returncode": 1, "stdout": "", "stderr": "Source is not a directory"}
        # A symbolic link inside the tree would let the application write
        # outside of its own root, so the tree is refused as a whole.
        for root, dirs, files in os.walk(src):
            for name in list(dirs) + list(files):
                if (Path(root) / name).is_symlink():
                    return {
                        "returncode": 1,
                        "stdout": "",
                        "stderr": "Refusing to install a tree containing symlinks",
                    }
        dst = Path(destination)
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not _is_allowed_path(str(dst.parent), APP_ROOT_PREFIXES):
                return {
                    "returncode": 1,
                    "stdout": "",
                    "stderr": f"Path not permitted: {destination}",
                }
            _copy_tree_contents(src, dst)
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Install failed: {exc}"}
        _ensure_owner_accessible(dst, owner, group)
        return {"returncode": 0, "stdout": "installed", "stderr": ""}

    if op == "install_source_tree":
        # Publish a staged source build. The upstream code was compiled and
        # installed *unprivileged* into a staging directory; this step only
        # copies regular files into the one prefix that is allowed.
        source = str(payload.get("source", ""))
        destination = str(payload.get("destination", ""))
        if destination not in SOURCE_INSTALL_PREFIXES:
            return {
                "returncode": 1,
                "stdout": "",
                "stderr": f"Destination prefix not permitted: {destination}",
            }
        if not _is_staging_path(source):
            return {
                "returncode": 1,
                "stdout": "",
                "stderr": f"Staging path not permitted: {source}",
            }
        src = Path(source)
        if src.is_symlink() or not src.is_dir():
            return {"returncode": 1, "stdout": "", "stderr": "Source is not a directory"}
        # A staged tree usually mirrors the target layout (``<stage>/usr/local``).
        nested = src / "usr" / "local"
        if nested.is_dir() and not nested.is_symlink():
            src = nested
            if not _is_staging_path(str(src)):
                return {
                    "returncode": 1,
                    "stdout": "",
                    "stderr": f"Staging path not permitted: {source}",
                }
        try:
            installed_files, installed_bytes, skipped = _publish_source_tree(
                src, Path(destination)
            )
        except OSError as exc:
            return {
                "returncode": 1,
                "stdout": "",
                "stderr": f"Publish failed: {exc.strerror or exc}",
            }
        summary = f"installed {installed_files} files ({installed_bytes} bytes) into {destination}"
        if skipped:
            summary += f"; skipped {len(skipped)} entries: " + ", ".join(skipped[:10])
        return {"returncode": 0, "stdout": summary, "stderr": ""}

    if op == "read_log_file":
        path_str = str(payload.get("path", ""))
        lines_count = min(int(payload.get("lines", 100)), 2000)
        filter_text = payload.get("filter")
        if not _is_allowed_path(path_str, ALLOWED_LOG_PREFIXES):
            return {"returncode": 1, "stdout": "", "stderr": f"Log path not permitted: {path_str}"}
        p = Path(path_str)
        if not p.exists() or not p.is_file():
            return {"returncode": 1, "stdout": "", "stderr": f"Log file not found: {path_str}"}
        lines = _tail_log_file(p, lines_count, filter_text)
        return {
            "returncode": 0,
            "stdout": "\n".join(lines),
            "stderr": "",
            "file_size": p.stat().st_size,
            "last_modified": p.stat().st_mtime,
        }

    if op == "clear_log_file":
        path_str = str(payload.get("path", ""))
        if not _is_allowed_path(path_str, ALLOWED_LOG_PREFIXES):
            return {"returncode": 1, "stdout": "", "stderr": f"Log path not permitted: {path_str}"}
        p = Path(path_str)
        if not p.exists() or not p.is_file():
            return {"returncode": 1, "stdout": "", "stderr": f"Log file not found: {path_str}"}
        try:
            p.write_text("", encoding="utf-8")
            return {"returncode": 0, "stdout": "cleared", "stderr": ""}
        except OSError as exc:
            return {"returncode": 1, "stdout": "", "stderr": f"Clear failed: {exc}"}

    if op == "drop_caches":
        try:
            subprocess.run(["/bin/sync"], check=False)
            drop_path = Path("/proc/sys/vm/drop_caches")
            if drop_path.exists():
                drop_path.write_text("3\n")
            return {"returncode": 0, "stdout": "caches dropped", "stderr": ""}
        except Exception as exc:
            return {"returncode": 1, "stdout": "", "stderr": str(exc)}

    return {"returncode": 1, "stdout": "", "stderr": f"Unknown operation: {op}"}


async def client_connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        line = await reader.readline()
        if not line:
            return
        payload = json.loads(line.decode("utf-8"))
        response = await handle_request(payload)
        writer.write((json.dumps(response) + "\n").encode("utf-8"))
        await writer.drain()
    except Exception:
        writer.write((json.dumps({"returncode": 1, "stdout": "", "stderr": "internal error"}) + "\n").encode("utf-8"))
        await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()


async def main() -> None:
    SOCKET_PATH.parent.mkdir(parents=True, exist_ok=True)
    if SOCKET_PATH.exists():
        SOCKET_PATH.unlink()
    # Bind with a restrictive umask so the socket is never briefly world-readable.
    previous_umask = os.umask(0o077)
    try:
        server = await asyncio.start_unix_server(
            client_connected, path=str(SOCKET_PATH), limit=MAX_REQUEST_BYTES
        )
    finally:
        os.umask(previous_umask)
    os.chmod(SOCKET_PATH, 0o600)
    uid: int | None = None
    gid: int | None = None
    try:
        uid = pwd.getpwnam("nexopanel").pw_uid
        gid = grp.getgrnam("nexopanel").gr_gid
        os.chown(SOCKET_PATH, uid, gid)
    except KeyError:
        pass
    # Private staging directory shared with the unprivileged worker: only
    # content placed here may be installed into the panel-owned roots.
    try:
        TEMP_BASE.mkdir(parents=True, exist_ok=True)
        os.chmod(TEMP_BASE, 0o700)
        if uid is not None and gid is not None:
            os.chown(TEMP_BASE, uid, gid)
    except OSError:
        pass
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())

"""The FTP accounts of the host.

The panel keeps the FTP accounts in its own database, but pure-ftpd knows
nothing about that database: it authenticates the accounts through PAM,
which reads the accounts of the host.  An FTP account therefore needs a real
Unix account with a password, otherwise every login is refused with
``530 Login authentication failed``.

The service owns that part of the FTP module:

* it creates the Unix account of an FTP account, sets its password and gives
  it the document root of the account,
* it removes the account again,
* it writes the options of pure-ftpd that the panel manages (the passive
  port range and the anonymous access) and opens the ports in the firewall,
* it reports the state of the accounts of the host, so the panel never shows
  an account as working when the host does not know it.

The module is free of FastAPI and of the database: it takes a
``NodeExecutor`` and returns plain data.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from app.core.config import settings
from app.services.executor import NodeExecutor

#: The names of the FTP accounts.  They are the names of the Unix accounts of
#: the host, so they are stricter than the names of the panel users.
FTP_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,32}$")

#: The names the panel never uses for an FTP account: they belong to the
#: system or they would give an account more rights than it should have.
RESERVED_USERNAMES = frozenset({"root", "nobody", "ftp", "daemon", "www-data"})

#: The passive port range the panel manages.  The data connection of a
#: transfer uses a port of this range, so the range has to be open in the
#: firewall - otherwise the client connects and every transfer fails.
DEFAULT_PASSIVE_MIN = 39000
DEFAULT_PASSIVE_MAX = 40000

#: The port the daemon of the host listens on.  pure-ftpd always answers on
#: port 21; a different port is reached through a redirect of the firewall.
DEFAULT_FTP_PORT = 21

#: The roots an FTP account may live in.  The panel may only use the roots
#: it is allowed to write in, so the configuration of the panel decides.
HOME_PREFIXES: tuple[str, ...] = (
    "/var/www",
    "/srv/apps",
    "/home",
)


def _within_home_root(value: str) -> bool:
    """Does the path live in one of the roots of an FTP account?

    The roots of the panel are the roots the panel may write in, so an
    account never lives outside of them.
    """
    roots = list(HOME_PREFIXES)
    try:
        roots.extend(settings.ALLOWED_FILE_ROOTS)
    except Exception:  # pragma: no cover - defensive
        pass
    return any(
        value == prefix.rstrip("/") or value.startswith(prefix.rstrip("/") + "/")
        for prefix in roots
        if prefix
    )


class FtpAccountError(RuntimeError):
    """Raised when an FTP account cannot be prepared on the host."""


@dataclass(frozen=True)
class PassiveRange:
    """The passive port range of the FTP daemon."""

    minimum: int = DEFAULT_PASSIVE_MIN
    maximum: int = DEFAULT_PASSIVE_MAX

    @property
    def label(self) -> str:
        """The range as the panel shows it."""
        return f"{self.minimum}-{self.maximum}"

    def as_dict(self) -> dict[str, Any]:
        """The range as the API reports it."""
        return {"min": self.minimum, "max": self.maximum, "label": self.label}

    @classmethod
    def parse(cls, value: str) -> "PassiveRange":
        """Read a range such as ``39000-40000``."""
        match = re.match(r"^\s*(\d{1,5})\s*-\s*(\d{1,5})\s*$", value or "")
        if not match:
            raise FtpAccountError(f"'{value}' is not a passive port range")
        return cls(int(match.group(1)), int(match.group(2)))

    def validate(self) -> "PassiveRange":
        """The range, when it may be used."""
        if not (1024 <= self.minimum <= self.maximum <= 65535):
            raise FtpAccountError(
                "The passive port range must lie between 1024 and 65535"
            )
        return self


def validate_username(username: str) -> str:
    """Validate the name of an FTP account."""
    value = (username or "").strip()
    if not FTP_USERNAME_RE.match(value):
        raise FtpAccountError(
            "The name of an FTP account may only contain letters, numbers and "
            "underscores, and has to be between 3 and 32 characters long"
        )
    if value.lower() in RESERVED_USERNAMES:
        raise FtpAccountError(f"The name '{value}' belongs to the system")
    return value


def validate_home(home: str) -> str:
    """Validate the document root of an FTP account."""
    value = (home or "").strip().rstrip("/")
    if not value.startswith("/"):
        raise FtpAccountError("The document root of an FTP account has to be an absolute path")
    if ".." in value.split("/"):
        raise FtpAccountError("The document root of an FTP account may not contain '..'")
    if not _within_home_root(value):
        raise FtpAccountError(
            "The document root of an FTP account has to live in one of the "
            "roots of the panel"
        )
    return value


async def ensure_account(
    executor: NodeExecutor,
    username: str,
    password: str,
    home: str,
    *,
    active: bool = True,
) -> dict[str, Any]:
    """Create the Unix account of an FTP account and set its password.

    The account is created when it does not exist yet, and the password and
    the document root are refreshed in any case - so the panel may repair an
    account that was changed outside of it.
    """
    name = validate_username(username)
    root = validate_home(home)
    if not password:
        raise FtpAccountError("An FTP account needs a password")
    if "\n" in password or "\r" in password:
        raise FtpAccountError("The password of an FTP account may not contain a line break")

    result = await executor.ensure_ftp_user(name, password, root, active=active)
    if not result.ok:
        raise FtpAccountError(
            result.stderr.strip() or result.stdout.strip() or "The FTP account could not be created"
        )
    state: dict[str, Any] = {}
    if result.stdout.strip():
        try:
            payload = json.loads(result.stdout)
        except (json.JSONDecodeError, TypeError):
            payload = {}
        if isinstance(payload, dict):
            state = payload
    state.setdefault("user", name)
    state.setdefault("home", root)
    state.setdefault("active", active)
    return state


async def remove_account(
    executor: NodeExecutor,
    username: str,
    *,
    remove_home: bool = False,
) -> dict[str, Any]:
    """Remove the Unix account of an FTP account."""
    name = validate_username(username)
    result = await executor.remove_ftp_user(name, remove_home=remove_home)
    if not result.ok:
        raise FtpAccountError(
            result.stderr.strip() or result.stdout.strip() or "The FTP account could not be removed"
        )
    state: dict[str, Any] = {}
    if result.stdout.strip():
        try:
            payload = json.loads(result.stdout)
        except (json.JSONDecodeError, TypeError):
            payload = {}
        if isinstance(payload, dict):
            state = payload
    state.setdefault("user", name)
    return state


async def account_states(
    executor: NodeExecutor, usernames: list[str]
) -> dict[str, dict[str, Any]]:
    """The state of the Unix accounts of the FTP accounts.

    The report tells the panel which accounts the host really knows, so an
    account that was removed outside of the panel does not show up as
    working.  An answer that cannot be read is never treated as an answer:
    the caller learns that the state is unknown instead of guessing that
    every account is missing.
    """
    names = [name for name in usernames if FTP_USERNAME_RE.match(name or "")]
    if not names:
        return {}
    result = await executor.ftp_accounts_state(names)
    if not result.ok:
        raise FtpAccountError(
            result.stderr.strip()
            or "The state of the FTP accounts could not be read"
        )
    try:
        payload = json.loads(result.stdout or "[]")
    except (json.JSONDecodeError, TypeError) as exc:
        raise FtpAccountError(
            "The state of the FTP accounts could not be read"
        ) from exc
    if not isinstance(payload, list):
        raise FtpAccountError("The state of the FTP accounts could not be read")
    states: dict[str, dict[str, Any]] = {}
    for item in payload:
        if isinstance(item, dict) and item.get("username"):
            states[str(item["username"])] = item
    return states


async def read_configuration(executor: NodeExecutor) -> dict[str, Any]:
    """The options of pure-ftpd that the panel manages, as the host has them.

    The panel writes the options of the daemon, but the files of the host may
    also be changed by hand.  The page therefore reports what the daemon
    really uses - not what the panel believes it wrote.
    """
    result = await executor.ftp_config_state()
    if not result.ok:
        raise FtpAccountError(
            result.stderr.strip()
            or "The configuration of the FTP daemon could not be read"
        )
    try:
        payload = json.loads(result.stdout or "{}")
    except (json.JSONDecodeError, TypeError) as exc:
        raise FtpAccountError(
            "The configuration of the FTP daemon could not be read"
        ) from exc
    if not isinstance(payload, dict):
        raise FtpAccountError("The configuration of the FTP daemon could not be read")
    return payload


async def ensure_tls(executor: NodeExecutor) -> dict[str, Any]:
    """Enable explicit TLS (FTPS) on pure-ftpd.

    Graphical clients such as WinSCP default to explicit FTPS and give up
    when the daemon answers ``AUTH TLS`` with "not implemented".  The daemon
    creates a self-signed certificate when none is in place and writes the
    ``TLS`` option so both plain FTP and explicit FTPS work.
    """
    result = await executor.ensure_ftp_tls()
    if not result.ok:
        raise FtpAccountError(
            result.stderr.strip()
            or result.stdout.strip()
            or "TLS for the FTP daemon could not be enabled"
        )
    state: dict[str, Any] = {}
    if result.stdout.strip():
        try:
            payload = json.loads(result.stdout)
        except (json.JSONDecodeError, TypeError):
            payload = {}
        if isinstance(payload, dict):
            state = payload
    state.setdefault("tls", True)
    return state


def parse_passive_range(value: str) -> PassiveRange | None:
    """The passive range of the host, when the host reports a usable one."""
    raw = (value or "").strip()
    if not raw:
        return None
    if "-" in raw:
        try:
            return PassiveRange.parse(raw).validate()
        except FtpAccountError:
            return None
    parts = raw.split()
    if len(parts) == 2 and all(part.isdigit() for part in parts):
        try:
            return PassiveRange(int(parts[0]), int(parts[1])).validate()
        except FtpAccountError:
            return None
    return None


async def apply_configuration(
    executor: NodeExecutor,
    *,
    passive: PassiveRange | None = None,
    no_anonymous: bool | None = None,
    open_firewall: bool = True,
) -> dict[str, Any]:
    """Write the options of pure-ftpd that the panel manages.

    The daemon of the host reads one file per option, so the passive port
    range and the anonymous access are written as files.  The ports of the
    daemon are opened in the firewall afterwards, so a transfer may use the
    passive range.
    """
    passive = passive.validate() if passive is not None else None
    result = await executor.write_ftp_config(
        passive_min=passive.minimum if passive else 0,
        passive_max=passive.maximum if passive else 0,
        no_anonymous=True if no_anonymous is None else no_anonymous,
        write_passive=passive is not None,
        write_anonymous=no_anonymous is not None,
    )
    if not result.ok:
        raise FtpAccountError(
            result.stderr.strip()
            or result.stdout.strip()
            or "The configuration of the FTP daemon could not be written"
        )

    if passive is not None and open_firewall:
        await open_ports(executor, passive)

    await executor.run_command(["/bin/systemctl", "restart", "pure-ftpd"], timeout=120)
    return {"passive": passive.label if passive else "", "no_anonymous": no_anonymous}


async def open_ports(executor: NodeExecutor, passive: PassiveRange) -> None:
    """Open the passive port range of the FTP daemon in the firewall.

    The data connection of a transfer uses a port of the passive range, so
    the range has to be reachable - otherwise the client connects and every
    transfer fails.
    """
    await _allow_port(executor, str(DEFAULT_FTP_PORT), "FTP control port")
    await _allow_port(
        executor,
        f"{passive.minimum}:{passive.maximum}",
        "FTP passive ports",
    )


async def _allow_port(executor: NodeExecutor, port: str, comment: str) -> None:
    """Allow a port (or a port range) in the firewall of the host."""
    await executor.run_command(
        [
            "/usr/sbin/ufw",
            "--force",
            "rule",
            "allow",
            "proto",
            "tcp",
            "to",
            "any",
            "port",
            port,
            "comment",
            comment,
        ],
        timeout=60,
    )


async def set_port(executor: NodeExecutor, port: int, *, previous: int = 0) -> dict[str, Any]:
    """Point the port the panel advertises to the FTP daemon.

    pure-ftpd always answers on port 21 - the daemon has no option for
    another port.  Every other port is therefore reached through a redirect
    of the firewall, and the port is opened in the firewall as well.
    """
    if not (1 <= port <= 65535):
        raise FtpAccountError("The port of the FTP daemon has to lie between 1 and 65535")
    result = await executor.ftp_port_redirect(port, previous=previous)
    if not result.ok:
        raise FtpAccountError(
            result.stderr.strip()
            or result.stdout.strip()
            or "The port of the FTP daemon could not be changed"
        )
    await _allow_port(executor, str(port), "FTP control port")
    state: dict[str, Any] = {}
    if result.stdout.strip():
        try:
            payload = json.loads(result.stdout)
        except (json.JSONDecodeError, TypeError):
            payload = {}
        if isinstance(payload, dict):
            state = payload
    state.setdefault("port", port)
    return state
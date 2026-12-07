"""Database instances and the per-application database.

The panel supports several MySQL/MariaDB instances on the same host: every
instance has its own port and its own Unix socket, and the operator chooses
the instance an application is bound to.  The databases of the applications
are isolated from each other: every application gets its own database and
its own account, and the account only receives the privileges of that one
database.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from app.core.validators import escape_sql_string_literal, validate_db_identifier
from app.services.executor import NodeExecutor
from app.services.hosting.spec import HostingError

MARIADB_CLIENT = "/usr/bin/mariadb"
MYSQL_CLIENT = "/usr/bin/mysql"

# The processes that belong to a MySQL/MariaDB server.
SERVER_PROCESSES = ("mariadbd", "mysqld")

# The account hosts an application may use to connect to a local server.
ACCOUNT_HOSTS = ("localhost", "127.0.0.1")

# The session prefix that pins the escaping semantics of MariaDB/MySQL.
SESSION_PREFIX = "SET SESSION sql_mode = CONCAT(@@SESSION.sql_mode, ',NO_BACKSLASH_ESCAPES');"

#: The privileges an application account receives on its own database.
#:
#: The list is deliberately small: an application may read and write its own
#: data and may run migrations, but it never receives ``SUPER``, ``FILE``,
#: ``PROCESS`` or ``GRANT OPTION``, so a compromised site cannot read the
#: files of the host or touch the databases of another site.
APPLICATION_PRIVILEGES: tuple[str, ...] = (
    "SELECT",
    "INSERT",
    "UPDATE",
    "DELETE",
    "CREATE",
    "ALTER",
    "INDEX",
    "REFERENCES",
    "EXECUTE",
)

DB_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,62}$")


@dataclass
class DatabaseInstance:
    """One MySQL/MariaDB server the panel may provision databases on."""

    key: str
    engine: str  # mariadb | mysql
    version: str = ""
    host: str = "127.0.0.1"
    port: int | None = None
    socket_path: str | None = None
    pid: str = ""
    managed: bool = True

    def payload(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "engine": self.engine,
            "version": self.version,
            "host": self.host,
            "port": self.port,
            "socket_path": self.socket_path,
            "managed": self.managed,
        }

    def client_arguments(self) -> list[str]:
        """The connection arguments of the client for this instance."""
        arguments: list[str] = []
        if self.socket_path:
            arguments.append(f"--socket={self.socket_path}")
        else:
            arguments.append(f"--host={self.host}")
            if self.port:
                arguments.append(f"--port={self.port}")
        return arguments


@dataclass
class DatabaseBinding:
    """The database that belongs to an application."""

    instance_key: str
    db_name: str
    db_user: str
    db_password: str = field(default="", repr=False)

    def environment(
        self,
        instance: "DatabaseInstance | None" = None,
    ) -> dict[str, str]:
        """The environment variables of the application.

        The password is part of the environment, so the file that carries it
        is written with mode ``0640`` and never leaves the host.
        """
        return {
            "DB_HOST": instance.host if instance else "127.0.0.1",
            "DB_PORT": str(instance.port or 3306) if instance else "3306",
            "DB_SOCKET": (instance.socket_path or "") if instance else "",
            "DB_DATABASE": self.db_name,
            "DB_USERNAME": self.db_user,
            "DB_PASSWORD": self.db_password,
        }


def validate_db_name(value: str) -> str:
    """Validate the name of an application database."""
    name = (value or "").strip()
    if not DB_NAME_RE.match(name):
        raise HostingError(f"'{value}' is not a valid database name")
    return name


def validate_db_user(value: str) -> str:
    """Validate the name of an application database account."""
    name = (value or "").strip()
    if not DB_NAME_RE.match(name):
        raise HostingError(f"'{value}' is not a valid database user name")
    return name


#: The character set and the collation of a new database.  ``utf8mb4`` is
#: the default, because it stores every character of every language.
DB_CHARSETS: dict[str, tuple[str, str]] = {
    "utf8mb4": ("utf8mb4", "utf8mb4_unicode_ci"),
    "utf8": ("utf8", "utf8_unicode_ci"),
}


def validate_db_charset(value: str) -> tuple[str, str]:
    """Validate the character set of a new database."""
    name = (value or "utf8mb4").strip().lower()
    if name not in DB_CHARSETS:
        raise HostingError(f"'{value}' is not a supported character set")
    return DB_CHARSETS[name]


def _parse_process(line: str) -> tuple[str, str]:
    """Extract the process name and the pid of an ``ss`` line."""
    name = ""
    pid = ""
    match = re.search(r'\("([A-Za-z0-9_.-]+)",pid=(\d+)', line)
    if match:
        name = match.group(1)
        pid = match.group(2)
    return name, pid


def parse_listening_instances(ss_output: str) -> dict[str, dict[str, Any]]:
    """Parse the output of ``ss -H -ltnp`` into server candidates."""
    servers: dict[str, dict[str, Any]] = {}
    for line in ss_output.splitlines():
        name, pid = _parse_process(line)
        if name not in SERVER_PROCESSES:
            continue
        fields = line.split()
        if len(fields) < 4:
            continue
        local = fields[3]
        if ":" not in local:
            continue
        host, _, port_text = local.rpartition(":")
        if not port_text.isdigit():
            continue
        key = pid or f"{host}:{port_text}"
        entry = servers.setdefault(key, {"pid": pid, "process": name, "endpoints": []})
        entry["endpoints"].append({"host": host, "port": int(port_text)})
    return servers


def parse_socket_instances(ss_output: str) -> dict[str, dict[str, Any]]:
    """Parse the output of ``ss -H -lxnp`` into socket candidates."""
    servers: dict[str, dict[str, Any]] = {}
    for line in ss_output.splitlines():
        name, pid = _parse_process(line)
        if name not in SERVER_PROCESSES:
            continue
        match = re.search(r"(/[A-Za-z0-9_./-]+\.sock)", line)
        if not match:
            continue
        key = pid or match.group(1)
        entry = servers.setdefault(key, {"pid": pid, "process": name, "sockets": []})
        entry["sockets"].append(match.group(1))
    return servers


async def _query_version(executor: NodeExecutor, instance: DatabaseInstance) -> str:
    """Ask a server for its version."""
    client = MARIADB_CLIENT
    result = await executor.run_command(
        [client, "-N", "-s", *instance.client_arguments(), "-e", "SELECT VERSION()"],
        timeout=30,
    )
    if not result.ok:
        return ""
    return result.stdout.strip().splitlines()[0].strip() if result.stdout.strip() else ""


async def discover_instances(executor: NodeExecutor) -> list[DatabaseInstance]:
    """Discover the MySQL/MariaDB servers that run on the host."""
    instances: list[DatabaseInstance] = []
    tcp = await executor.run_command(["/usr/bin/ss", "-H", "-ltnp"], timeout=30)
    unix = await executor.run_command(["/usr/bin/ss", "-H", "-lxnp"], timeout=30)

    tcp_servers = parse_listening_instances(tcp.stdout if tcp.ok else "")
    unix_servers = parse_socket_instances(unix.stdout if unix.ok else "")

    for pid, entry in tcp_servers.items():
        endpoints = entry["endpoints"]
        host = endpoints[0]["host"].strip("[]") or "127.0.0.1"
        port = endpoints[0]["port"]
        sockets = unix_servers.get(pid, {}).get("sockets", [])
        instance = DatabaseInstance(
            key=f"{entry['process']}-{port}",
            engine="mariadb" if entry["process"] == "mariadbd" else "mysql",
            host=host,
            port=port,
            socket_path=sockets[0] if sockets else None,
            pid=pid,
        )
        instance.version = await _query_version(executor, instance)
        if instance.version:
            if "mariadb" in instance.version.lower():
                instance.engine = "mariadb"
                instance.key = f"mariadb-{port}"
            else:
                instance.engine = "mysql"
                instance.key = f"mysql-{port}"
        instances.append(instance)

    for pid, entry in unix_servers.items():
        if pid in tcp_servers:
            continue
        socket_path = entry["sockets"][0]
        instance = DatabaseInstance(
            key=f"{entry['process']}-socket",
            engine="mariadb" if entry["process"] == "mariadbd" else "mysql",
            host="127.0.0.1",
            port=None,
            socket_path=socket_path,
            pid=pid,
        )
        instance.version = await _query_version(executor, instance)
        instances.append(instance)

    return instances


def _sql(statement: str) -> str:
    """Build a SQL statement with the escaping semantics pinned."""
    return f"{SESSION_PREFIX} {statement};"


async def provision_database(
    executor: NodeExecutor,
    instance: DatabaseInstance,
    *,
    db_name: str,
    db_user: str,
    db_password: str,
    charset: str = "utf8mb4",
) -> tuple[bool, str]:
    """Create the database and the least-privilege account of an application."""
    database = validate_db_name(db_name)
    user = validate_db_user(db_user)
    if not db_password or len(db_password) > 128:
        raise HostingError("The database password is invalid")
    if any(char in db_password for char in ("\x00", "\r", "\n")):
        raise HostingError("The database password is invalid")
    collation = validate_db_charset(charset)

    password = escape_sql_string_literal(db_password)
    statements = [
        _sql(
            f"CREATE DATABASE IF NOT EXISTS `{database}` CHARACTER SET {collation[0]} COLLATE {collation[1]}"
        )
    ]
    grants = ", ".join(APPLICATION_PRIVILEGES)
    for host in ACCOUNT_HOSTS:
        statements.append(
            _sql(f"CREATE USER IF NOT EXISTS '{user}'@'{host}' IDENTIFIED BY '{password}'")
        )
        statements.append(_sql(f"ALTER USER '{user}'@'{host}' IDENTIFIED BY '{password}'"))
        statements.append(
            _sql(
                f"GRANT {grants} ON `{database}`.* TO '{user}'@'{host}'"
            )
        )
    statements.append(_sql("FLUSH PRIVILEGES"))

    script = "\n".join(statements)
    result = await executor.run_command(
        [MARIADB_CLIENT, *instance.client_arguments()],
        timeout=120,
        stdin=script,
    )
    if not result.ok:
        return False, result.stderr or result.stdout or "The database could not be created"
    return True, ""


async def drop_database(
    executor: NodeExecutor,
    instance: DatabaseInstance,
    *,
    db_name: str,
    db_user: str,
) -> tuple[bool, str]:
    """Drop the database and the account of an application."""
    database = validate_db_name(db_name)
    user = validate_db_user(db_user)
    statements = [
        _sql(f"DROP DATABASE IF EXISTS `{database}`"),
    ]
    for host in ACCOUNT_HOSTS:
        statements.append(_sql(f"DROP USER IF EXISTS '{user}'@'{host}'"))
    script = "\n".join(statements)
    result = await executor.run_command(
        [MARIADB_CLIENT, *instance.client_arguments()],
        timeout=120,
        stdin=script,
    )
    if not result.ok:
        return False, result.stderr or result.stdout or "The database could not be removed"
    return True, ""


async def test_connection(
    executor: NodeExecutor,
    instance: DatabaseInstance,
    *,
    db_name: str,
    db_user: str,
    db_password: str,
) -> tuple[bool, str]:
    """Verify that the application can reach its database.

    The password is handed over through ``MYSQL_PWD`` so it never appears in
    the argument list of the client and therefore never in the process list.
    """
    database = validate_db_name(db_name)
    user = validate_db_user(db_user)
    result = await executor.run_command(
        [
            MARIADB_CLIENT,
            "-N",
            "-s",
            *instance.client_arguments(),
            f"--user={user}",
            "--database",
            database,
            "-e",
            "SELECT 1",
        ],
        timeout=30,
        env={"MYSQL_PWD": db_password},
    )
    if not result.ok:
        return False, result.stderr or "The database connection failed"
    return True, ""

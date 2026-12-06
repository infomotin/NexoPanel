"""Tests for the multi-version database provisioning."""
from __future__ import annotations

import pytest

from app.services.executor import ExecutionResult
from app.services.hosting.databases import (
    APPLICATION_PRIVILEGES,
    DatabaseBinding,
    DatabaseInstance,
    discover_instances,
    drop_database,
    parse_listening_instances,
    parse_socket_instances,
    provision_database,
    test_connection as check_database_connection,
    validate_db_name,
    validate_db_user,
)
from app.services.hosting.spec import HostingError


class RecordingExecutor:
    """Records the commands and the SQL of the database client."""

    use_mock = True

    def __init__(self, ss_output: str = "") -> None:
        self.commands: list[list[str]] = []
        self.sql: list[str] = []
        self.ss_output = ss_output

    async def run_command(
        self,
        args: list[str],
        timeout: int = 120,
        stdin: str | None = None,
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecutionResult:
        self.commands.append(list(args))
        if stdin:
            self.sql.append(stdin)
        if args and args[0] == "/usr/bin/ss":
            return ExecutionResult(returncode=0, stdout=self.ss_output, stderr="")
        return ExecutionResult(returncode=0, stdout="", stderr="")


@pytest.mark.parametrize("name", ["shop", "shop_2", "_shop"])
def test_valid_database_names(name: str):
    assert validate_db_name(name) == name


@pytest.mark.parametrize(
    "name",
    ["", "shop; DROP DATABASE mysql", "shop`", "shop-db", "shop db", "shop'"],
)
def test_invalid_database_names_are_rejected(name: str):
    with pytest.raises(HostingError):
        validate_db_name(name)


def test_invalid_database_users_are_rejected():
    with pytest.raises(HostingError):
        validate_db_user("root'; --")


def test_the_privileges_are_least_privilege():
    assert "SUPER" not in APPLICATION_PRIVILEGES
    assert "FILE" not in APPLICATION_PRIVILEGES
    assert "PROCESS" not in APPLICATION_PRIVILEGES
    assert "GRANT OPTION" not in APPLICATION_PRIVILEGES
    assert "SELECT" in APPLICATION_PRIVILEGES
    assert "INSERT" in APPLICATION_PRIVILEGES


async def test_the_database_is_created_with_least_privilege_grants():
    executor = RecordingExecutor()
    instance = DatabaseInstance(key="mariadb-3306", engine="mariadb", port=3306)

    ok, error = await provision_database(
        executor,
        instance,
        db_name="shop",
        db_user="shop",
        db_password="s3cret",
    )

    assert ok, error
    script = executor.sql[0]
    assert "CREATE DATABASE IF NOT EXISTS `shop`" in script
    assert "CREATE USER IF NOT EXISTS 'shop'@'localhost'" in script
    assert "GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, INDEX, REFERENCES, EXECUTE" in script
    assert "GRANT ALL PRIVILEGES" not in script
    assert "GRANT OPTION" not in script


async def test_a_quote_in_the_password_cannot_end_the_literal():
    executor = RecordingExecutor()
    instance = DatabaseInstance(key="mariadb-3306", engine="mariadb", port=3306)

    await provision_database(
        executor,
        instance,
        db_name="shop",
        db_user="shop",
        db_password="pa''ss; DROP DATABASE mysql; --",
    )

    script = executor.sql[0]
    assert "IDENTIFIED BY 'pa''''ss; DROP DATABASE mysql; --'" in script


async def test_the_database_is_dropped():
    executor = RecordingExecutor()
    instance = DatabaseInstance(key="mariadb-3306", engine="mariadb", port=3306)

    ok, error = await drop_database(executor, instance, db_name="shop", db_user="shop")

    assert ok, error
    assert "DROP DATABASE IF EXISTS `shop`" in executor.sql[0]
    assert "DROP USER IF EXISTS 'shop'@'localhost'" in executor.sql[0]


async def test_the_connection_is_tested():
    executor = RecordingExecutor()
    instance = DatabaseInstance(key="mariadb-3306", engine="mariadb", port=3306)

    ok, detail = await check_database_connection(
        executor,
        instance,
        db_name="shop",
        db_user="shop",
        db_password="s3cret",
    )

    assert ok, detail


def test_the_listening_instances_are_parsed():
    output = (
        'LISTEN 0      128        127.0.0.1:3306      0.0.0.0:*    '
        'users:(("mariadbd",pid=1234,fd=32))'
    )
    servers = parse_listening_instances(output)
    assert "1234" in servers
    assert servers["1234"]["endpoints"][0]["port"] == 3306


def test_the_socket_instances_are_parsed():
    output = (
        'LISTEN 0      128        0.0.0.0:0          0.0.0.0:*    '
        'users:(("mysqld",pid=4321,fd=30)) /run/mysqld/mysqld.sock'
    )
    servers = parse_socket_instances(output)
    assert "4321" in servers
    assert servers["4321"]["sockets"] == ["/run/mysqld/mysqld.sock"]


async def test_the_instances_are_discovered():
    executor = RecordingExecutor(
        ss_output=(
            'LISTEN 0      128        127.0.0.1:3306      0.0.0.0:*    '
            'users:(("mariadbd",pid=1234,fd=32))'
        )
    )
    instances = await discover_instances(executor)
    assert instances
    assert instances[0].port == 3306
    assert instances[0].engine == "mariadb"


def test_the_environment_of_a_binding():
    binding = DatabaseBinding(
        instance_key="mariadb-3306",
        db_name="shop",
        db_user="shop",
        db_password="s3cret",
    )
    environment = binding.environment(
        DatabaseInstance(key="mariadb-3306", engine="mariadb", port=3307)
    )
    assert environment["DB_HOST"] == "127.0.0.1"
    assert environment["DB_PORT"] == "3307"
    assert environment["DB_DATABASE"] == "shop"
    assert environment["DB_USERNAME"] == "shop"
    assert environment["DB_PASSWORD"] == "s3cret"


def test_the_daemon_accepts_the_connection_of_the_panel():
    """The daemon accepts the arguments of the database client."""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "daemon" / "nexopanel_daemon.py"
    spec = importlib.util.spec_from_file_location("nexopanel_daemon_database_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    # The health check of a site connects with the account of the database.
    assert (
        module._validate_db_client(
            [
                "-N",
                "-s",
                "--socket=/run/mysqld/mysqld.sock",
                "--user=shop",
                "--database",
                "shop",
                "-e",
                "SELECT 1",
            ]
        )
        is None
    )
    # A remote host is refused.
    assert (
        module._validate_db_client(["--host=db.example.com", "-e", "SELECT 1"])
        is not None
    )
    # A database name that is not an identifier is refused.
    assert (
        module._validate_db_client(
            ["--database", "shop; DROP DATABASE other", "-e", "SELECT 1"]
        )
        is not None
    )


"""Tests for the reachability check of the Unix socket of an application.

The web server account connects to the socket of a Python application.  The
socket belongs to the account of the application and the web server account is
a member of its group, so the socket is reachable without world permissions.
The mode of the socket alone does not tell whether the web server may really
connect to it - the host answers that question.
"""
from __future__ import annotations

import os
import pwd
import socket
import sys
from pathlib import Path

import pytest

from app.services.executor import ExecutionResult, LocalNodeExecutor
from app.services.hosting import python_app, verification

# ---------------------------------------------------------------------------
# A fake executor that answers like the host
# ---------------------------------------------------------------------------
class SocketExecutor(LocalNodeExecutor):
    """An executor with a socket and a verdict of the host."""

    def __init__(self, *, socket_info: dict | None, report: dict | None) -> None:
        super().__init__(use_mock=True)
        self.socket_info = socket_info
        self.report = report
        self.asked: list[tuple[str, str]] = []

    async def stat_path(self, path: str) -> dict | None:
        return self.socket_info

    async def check_socket_access(
        self,
        path: str,
        *,
        user: str = "www-data",
    ) -> dict | None:
        self.asked.append((path, user))
        return self.report


# ---------------------------------------------------------------------------
# The health check
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_reachable_socket_is_reported_as_healthy():
    executor = SocketExecutor(
        socket_info={"type": "socket", "mode": "0o770"},
        report={"ok": True, "detail": "The account www-data may connect", "mode": "0o770"},
    )
    result = await verification.check_socket(executor, "shop")
    assert result.ok is True
    assert "www-data" in result.detail
    # The check asks the host for the account of the web server.
    assert executor.asked == [(python_app.socket_path("shop"), "www-data")]


@pytest.mark.asyncio
async def test_a_socket_the_web_server_may_not_use_is_reported_as_broken():
    executor = SocketExecutor(
        socket_info={"type": "socket", "mode": "0o600"},
        report={
            "ok": False,
            "detail": "The account www-data may not connect to the socket",
        },
    )
    result = await verification.check_socket(executor, "shop")
    assert result.ok is False
    assert "may not connect" in result.detail


@pytest.mark.asyncio
async def test_a_missing_socket_is_a_warning():
    executor = SocketExecutor(socket_info=None, report=None)
    result = await verification.check_socket(executor, "shop")
    assert result.ok is False
    assert result.severity == "warning"
    assert "does not exist" in result.detail


@pytest.mark.asyncio
async def test_the_mode_of_the_socket_is_the_fallback_when_the_host_cannot_answer():
    executor = SocketExecutor(socket_info={"type": "socket", "mode": "0o660"}, report=None)
    result = await verification.check_socket(executor, "shop")
    assert result.ok is True
    assert "0o660" in result.detail

    executor = SocketExecutor(socket_info={"type": "socket", "mode": "0o600"}, report=None)
    result = await verification.check_socket(executor, "shop")
    assert result.ok is False


@pytest.mark.asyncio
async def test_a_file_is_not_a_socket():
    executor = SocketExecutor(socket_info={"type": "file", "mode": "0o660"}, report=None)
    result = await verification.check_socket(executor, "shop")
    assert result.ok is False
    assert "is not a socket" in result.detail


# ---------------------------------------------------------------------------
# The privileged daemon
# ---------------------------------------------------------------------------
def _load_daemon_module():
    """Import the privileged daemon as a module."""
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "daemon" / "nexopanel_daemon.py"
    spec = importlib.util.spec_from_file_location("nexopanel_daemon_socket_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _create_socket(directory: Path, mode: int) -> Path:
    """Create a Unix socket in a directory."""
    path = directory / "app.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        server.bind(str(path))
    finally:
        server.close()
    os.chmod(path, mode)
    return path


def _unprivileged_account() -> str | None:
    """The name of an account that is not the owner of the test files.

    The check of the daemon answers the question for a concrete account, so
    the test needs an account that does not bypass the permissions - the root
    account would pass every check.
    """
    for name in ("www-data", "nobody"):
        try:
            record = pwd.getpwnam(name)
        except KeyError:
            continue
        if record.pw_uid != os.getuid():
            return name
    return None


def _runtime_directory() -> Path:
    """A directory in /tmp that every account may enter."""
    import tempfile

    directory = Path(tempfile.mkdtemp(prefix="nexopanel-socket-", dir="/tmp"))
    os.chmod(directory, 0o755)
    return directory


def test_the_permission_bits_of_an_account_follow_the_owner_and_the_group():
    daemon = _load_daemon_module()
    # st_mode, st_ino, st_dev, st_nlink, st_uid, st_gid, ...
    info = os.stat_result((0o640, 0, 0, 0, 1000, 2000, 0, 0, 0, 0))
    assert daemon._account_permission_bits(info, 1000, set()) == 0o6
    assert daemon._account_permission_bits(info, 1001, {2000}) == 0o4
    assert daemon._account_permission_bits(info, 1001, set()) == 0o0


def test_the_daemon_grants_a_socket_the_account_may_use():
    daemon = _load_daemon_module()
    account = _unprivileged_account()
    if account is None:
        pytest.skip("The test needs an unprivileged account")
    directory = _runtime_directory()
    path = _create_socket(directory, 0o660)
    os.chown(path, os.getuid(), os.getuid())

    report = daemon._socket_access_report(str(path), account)
    assert report["ok"] is False
    assert "may not connect" in report["detail"]

    # The socket of the account itself is always usable.
    own = pwd.getpwuid(os.getuid()).pw_name
    report = daemon._socket_access_report(str(path), own)
    assert report["ok"] is True

    # The directory has to be traversable.
    os.chmod(directory, 0o700)
    report = daemon._socket_access_report(str(path), account)
    assert report["ok"] is False
    assert "may not enter" in report["detail"]


def test_the_daemon_refuses_a_socket_the_account_may_not_use():
    daemon = _load_daemon_module()
    account = _unprivileged_account()
    if account is None:
        pytest.skip("The test needs an unprivileged account")
    directory = _runtime_directory()
    path = _create_socket(directory, 0o600)

    report = daemon._socket_access_report(str(path), account)
    assert report["ok"] is False
    assert "may not connect" in report["detail"]


def test_the_daemon_refuses_a_missing_socket_and_an_unknown_account(tmp_path):
    daemon = _load_daemon_module()
    report = daemon._socket_access_report(str(tmp_path / "missing.sock"), "www-data")
    assert report["ok"] is False
    assert "does not exist" in report["detail"]

    report = daemon._socket_access_report(str(tmp_path / "missing.sock"), "no-such-account")
    assert report["ok"] is False
    assert "does not exist" in report["detail"]


@pytest.mark.asyncio
async def test_the_daemon_only_answers_for_the_runtime_directories(tmp_path):
    daemon = _load_daemon_module()
    response = await daemon.handle_request(
        {"op": "check_socket_access", "path": "/etc/passwd", "user": "www-data"}
    )
    assert response["returncode"] == 1
    assert "not permitted" in response["stderr"]

    response = await daemon.handle_request(
        {"op": "check_socket_access", "path": "/run/apps/shop/app.sock", "user": "../root"}
    )
    assert response["returncode"] == 126
    assert "Invalid account name" in response["stderr"]

"""Tests for the FTP accounts of the host.

The panel keeps the FTP accounts in its own database, but pure-ftpd knows
nothing about that database: it authenticates the accounts through PAM,
which reads the accounts of the host.  An FTP account therefore needs a real
Unix account with a password, otherwise every login is refused with
``530 Login authentication failed``.

The tests cover the service that owns that part of the FTP module and the
API that drives it.
"""
from __future__ import annotations

import json

import pytest
from httpx import AsyncClient

from app.api.v1 import ftp as ftp_module
from app.services import ftp_accounts
from app.services.executor import ExecutionResult


class _FakeExecutor:
    """An executor that answers like a host with one FTP account."""

    #: The executor pretends to be the real one.
    use_mock = False

    def __init__(self, *, accounts: dict[str, dict] | None = None) -> None:
        #: The Unix accounts of the host.
        self.accounts: dict[str, dict] = accounts or {}
        self.commands: list[list[str]] = []
        self.written: list[tuple[str, str]] = []
        self.removed: list[str] = []
        self.tls_calls = 0
        #: The options of pure-ftpd on the host.
        self.config: dict[str, str] = {
            "passive_range": "39000 40000",
            "no_anonymous": "yes",
            "tls": "",
            "tls_cert": "no",
        }

    async def run_command(self, args: list[str], timeout: int = 120, **kwargs):
        self.commands.append(list(args))
        if args[:2] == ["/bin/systemctl", "is-active"]:
            return ExecutionResult(returncode=0, stdout="active\n", stderr="")
        return ExecutionResult(returncode=0, stdout="", stderr="")

    async def ensure_directory(
        self, path: str, owner: str = "www-data", group: str = "www-data", mode: int = 0o755
    ) -> ExecutionResult:
        return ExecutionResult(returncode=0, stdout="created", stderr="")

    async def ensure_ftp_user(
        self,
        username: str,
        password: str,
        home: str,
        *,
        active: bool = True,
    ) -> ExecutionResult:
        created = username not in self.accounts
        self.accounts[username] = {
            "username": username,
            "exists": True,
            "uid": 1001,
            "gid": 1001,
            "home": home,
            "shell": "/usr/sbin/nologin",
            "locked": not active,
            "password": password,
        }
        return ExecutionResult(
            returncode=0,
            stdout=json.dumps({"user": username, "home": home, "created": created}),
            stderr="",
        )

    async def remove_ftp_user(
        self, username: str, *, remove_home: bool = False
    ) -> ExecutionResult:
        removed = self.accounts.pop(username, None) is not None
        return ExecutionResult(
            returncode=0,
            stdout=json.dumps({"user": username, "removed": removed}),
            stderr="",
        )

    async def ftp_accounts_state(self, usernames: list[str]) -> ExecutionResult:
        states = [
            {key: value for key, value in self.accounts[name].items() if key != "password"}
            for name in usernames
            if name in self.accounts
        ]
        return ExecutionResult(returncode=0, stdout=json.dumps(states), stderr="")

    async def write_ftp_config(
        self,
        *,
        passive_min: int = 0,
        passive_max: int = 0,
        no_anonymous: bool = True,
        write_passive: bool = True,
        write_anonymous: bool = True,
    ) -> ExecutionResult:
        if write_passive:
            self.written.append(("PassivePortRange", f"{passive_min} {passive_max}"))
            self.config["passive_range"] = f"{passive_min} {passive_max}"
        if write_anonymous:
            self.written.append(("NoAnonymous", "yes" if no_anonymous else "no"))
            self.config["no_anonymous"] = "yes" if no_anonymous else "no"
        return ExecutionResult(returncode=0, stdout="written", stderr="")

    async def ftp_config_state(self) -> ExecutionResult:
        return ExecutionResult(
            returncode=0,
            stdout=json.dumps(self.config),
            stderr="",
        )

    async def ensure_ftp_tls(self) -> ExecutionResult:
        self.tls_calls += 1
        self.config["tls"] = "1"
        self.config["tls_cert"] = "yes"
        return ExecutionResult(
            returncode=0,
            stdout=json.dumps(
                {
                    "tls": True,
                    "changed": True,
                    "cert_created": True,
                    "restarted": True,
                }
            ),
            stderr="",
        )

    async def ftp_port_redirect(self, port: int, *, previous: int = 0) -> ExecutionResult:
        return ExecutionResult(
            returncode=0,
            stdout=json.dumps({"port": port, "redirected": port != 21}),
            stderr="",
        )


def test_the_names_of_the_accounts_are_validated():
    assert ftp_accounts.validate_username("Motin") == "Motin"
    assert ftp_accounts.validate_username("ftp_user_1") == "ftp_user_1"
    for name in ("", "ab", "a" * 33, "bad user", "root", "www-data", "a;b"):
        with pytest.raises(ftp_accounts.FtpAccountError):
            ftp_accounts.validate_username(name)


def test_the_document_root_is_validated():
    assert ftp_accounts.validate_home("/var/www/site") == "/var/www/site"
    for home in ("", "relative/path", "/var/www/../etc", "/etc/passwd"):
        with pytest.raises(ftp_accounts.FtpAccountError):
            ftp_accounts.validate_home(home)


def test_the_passive_range_is_parsed_and_validated():
    passive = ftp_accounts.PassiveRange.parse("39000-40000")
    assert passive.minimum == 39000
    assert passive.maximum == 40000
    assert passive.label == "39000-40000"
    assert passive.validate() is passive
    with pytest.raises(ftp_accounts.FtpAccountError):
        ftp_accounts.PassiveRange.parse("39000")
    with pytest.raises(ftp_accounts.FtpAccountError):
        ftp_accounts.PassiveRange(500, 100).validate()
    with pytest.raises(ftp_accounts.FtpAccountError):
        ftp_accounts.PassiveRange(70000, 70001).validate()


async def test_the_account_of_the_host_is_created_with_its_password():
    executor = _FakeExecutor()
    state = await ftp_accounts.ensure_account(
        executor, "Motin", "FtpPassword123!", "/var/www/Motin", active=True
    )
    assert state["user"] == "Motin"
    assert state["created"] is True
    assert executor.accounts["Motin"]["password"] == "FtpPassword123!"
    assert executor.accounts["Motin"]["locked"] is False


async def test_a_deactivated_account_is_locked_on_the_host():
    executor = _FakeExecutor()
    await ftp_accounts.ensure_account(
        executor, "Motin", "FtpPassword123!", "/var/www/Motin", active=False
    )
    assert executor.accounts["Motin"]["locked"] is True


async def test_an_account_without_a_password_is_refused():
    executor = _FakeExecutor()
    with pytest.raises(ftp_accounts.FtpAccountError):
        await ftp_accounts.ensure_account(executor, "Motin", "", "/var/www/Motin")
    assert executor.accounts == {}


async def test_a_password_with_a_line_break_is_refused():
    executor = _FakeExecutor()
    with pytest.raises(ftp_accounts.FtpAccountError):
        await ftp_accounts.ensure_account(
            executor, "Motin", "pass\nword", "/var/www/Motin"
        )


async def test_the_account_is_removed_from_the_host():
    executor = _FakeExecutor(accounts={"Motin": {"username": "Motin", "exists": True}})
    state = await ftp_accounts.remove_account(executor, "Motin", remove_home=True)
    assert state["removed"] is True
    assert executor.accounts == {}


async def test_the_state_of_the_accounts_is_read_from_the_host():
    executor = _FakeExecutor(
        accounts={
            "Motin": {
                "username": "Motin",
                "exists": True,
                "uid": 1001,
                "home": "/var/www/Motin",
                "locked": False,
            }
        }
    )
    states = await ftp_accounts.account_states(executor, ["Motin", "Ghost"])
    assert states["Motin"]["uid"] == 1001
    assert "Ghost" not in states


async def test_an_unreadable_state_is_not_taken_for_a_missing_account():
    class _BrokenExecutor(_FakeExecutor):
        async def ftp_accounts_state(self, usernames: list[str]) -> ExecutionResult:
            return ExecutionResult(
                returncode=1, stdout="", stderr="The daemon is not reachable"
            )

    with pytest.raises(ftp_accounts.FtpAccountError):
        await ftp_accounts.account_states(_BrokenExecutor(), ["Motin"])


async def test_the_api_reports_an_unknown_state_when_the_host_does_not_answer(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    class _BrokenExecutor(_FakeExecutor):
        async def ftp_accounts_state(self, usernames: list[str]) -> ExecutionResult:
            return ExecutionResult(
                returncode=1, stdout="", stderr="The daemon is not reachable"
            )

    monkeypatch.setattr(ftp_module, "get_node_executor", lambda: _BrokenExecutor())

    listing = await client.get("/api/v1/ftp", headers=admin_headers)
    assert listing.status_code == 200
    for item in listing.json():
        # The panel does not claim that an account is missing when it simply
        # does not know.
        assert item["host_state"] == "unknown"


async def test_tls_is_enabled_for_the_daemon():
    executor = _FakeExecutor()
    state = await ftp_accounts.ensure_tls(executor)
    assert state["tls"] is True
    assert executor.tls_calls == 1
    assert executor.config["tls"] == "1"
    assert executor.config["tls_cert"] == "yes"


async def test_tls_failure_is_reported():
    class _BrokenExecutor(_FakeExecutor):
        async def ensure_ftp_tls(self) -> ExecutionResult:
            return ExecutionResult(
                returncode=1, stdout="", stderr="OpenSSL is not available"
            )

    with pytest.raises(ftp_accounts.FtpAccountError):
        await ftp_accounts.ensure_tls(_BrokenExecutor())


async def test_the_api_enables_tls_for_gui_clients(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(ftp_module, "get_node_executor", lambda: executor)

    before = await client.get("/api/v1/ftp/overview", headers=admin_headers)
    assert before.json()["tls"] is False

    enabled = await client.post("/api/v1/ftp/tls", headers=admin_headers)
    assert enabled.status_code == 200
    assert enabled.json()["tls"] is True
    assert executor.tls_calls == 1

    after = await client.get("/api/v1/ftp/overview", headers=admin_headers)
    assert after.json()["tls"] is True


async def test_the_configuration_is_written_and_the_ports_are_opened():
    executor = _FakeExecutor()
    await ftp_accounts.apply_configuration(
        executor,
        passive=ftp_accounts.PassiveRange(39000, 40000),
        no_anonymous=True,
        open_firewall=True,
    )
    assert ("PassivePortRange", "39000 40000") in executor.written
    assert ("NoAnonymous", "yes") in executor.written

    # The passive range is opened in the firewall, otherwise every transfer
    # fails even though the login works.
    rules = [
        command
        for command in executor.commands
        if command[:2] == ["/usr/sbin/ufw", "--force"]
    ]
    assert any("39000:40000" in " ".join(command) for command in rules)
    assert any("port" in command and "21" in command for command in rules)

    # The daemon is restarted, so it reads the new configuration.
    assert any(command[:2] == ["/bin/systemctl", "restart"] for command in executor.commands)


async def test_the_port_is_redirected_to_the_daemon():
    executor = _FakeExecutor()
    state = await ftp_accounts.set_port(executor, 2121, previous=21)
    assert state["port"] == 2121
    rules = [
        command
        for command in executor.commands
        if command[:2] == ["/usr/sbin/ufw", "--force"]
    ]
    assert any("2121" in " ".join(command) for command in rules)


async def test_the_api_reports_the_state_of_the_host(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor(
        accounts={
            "Motin": {
                "username": "Motin",
                "exists": True,
                "uid": 1001,
                "home": "/var/www/Motin",
                "locked": False,
            }
        }
    )
    monkeypatch.setattr(ftp_module, "get_node_executor", lambda: executor)

    overview = await client.get("/api/v1/ftp/overview", headers=admin_headers)
    assert overview.status_code == 200
    body = overview.json()
    assert body["passive_range"] == "39000-40000"
    assert body["service_running"] is True


async def test_the_api_reports_the_configuration_of_the_daemon(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    class _OtherRangeExecutor(_FakeExecutor):
        async def ftp_config_state(self) -> ExecutionResult:
            return ExecutionResult(
                returncode=0,
                stdout=json.dumps(
                    {
                        "passive_range": "41000 42000",
                        "no_anonymous": "no",
                        "tls": "1",
                        "tls_cert": "yes",
                    }
                ),
                stderr="",
            )

    monkeypatch.setattr(
        ftp_module, "get_node_executor", lambda: _OtherRangeExecutor()
    )

    overview = await client.get("/api/v1/ftp/overview", headers=admin_headers)
    assert overview.status_code == 200
    body = overview.json()
    # The page reports what the daemon of the host really uses, not what the
    # panel believes it wrote.
    assert body["passive_range"] == "41000-42000"
    assert body["security"]["no_anonymous"] is False
    assert body["tls"] is True


async def test_the_api_creates_the_account_of_the_host(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(ftp_module, "get_node_executor", lambda: executor)

    roots = (await client.get("/api/v1/files/roots", headers=admin_headers)).json()["roots"]
    response = await client.post(
        "/api/v1/ftp",
        headers=admin_headers,
        json={
            "username": "ftp_host_user",
            "password": "FtpPassword123!",
            "home_directory": roots[0],
        },
    )
    assert response.status_code == 201
    # The account exists on the host, so a client may log in with it.
    assert "ftp_host_user" in executor.accounts
    # Explicit TLS is enabled as well, so GUI clients such as WinSCP connect.
    assert executor.tls_calls >= 1


async def test_the_api_repairs_an_account_that_is_missing_on_the_host(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(ftp_module, "get_node_executor", lambda: executor)

    roots = (await client.get("/api/v1/files/roots", headers=admin_headers)).json()["roots"]
    created = await client.post(
        "/api/v1/ftp",
        headers=admin_headers,
        json={
            "username": "ftp_repair_user",
            "password": "FtpPassword123!",
            "home_directory": roots[0],
        },
    )
    assert created.status_code == 201
    account_id = created.json()["id"]

    # The account disappears from the host - for example because it was
    # removed outside of the panel.
    executor.accounts.clear()
    listing = await client.get("/api/v1/ftp", headers=admin_headers)
    item = next(entry for entry in listing.json() if entry["id"] == account_id)
    assert item["host_exists"] is False
    assert item["host_state"] == "missing"

    repaired = await client.post(f"/api/v1/ftp/{account_id}/sync", headers=admin_headers)
    assert repaired.status_code == 200
    assert "ftp_repair_user" in executor.accounts

    listing = await client.get("/api/v1/ftp", headers=admin_headers)
    item = next(entry for entry in listing.json() if entry["id"] == account_id)
    assert item["host_state"] == "ready"


async def test_the_api_rotates_the_password_on_the_host(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(ftp_module, "get_node_executor", lambda: executor)

    roots = (await client.get("/api/v1/files/roots", headers=admin_headers)).json()["roots"]
    created = await client.post(
        "/api/v1/ftp",
        headers=admin_headers,
        json={
            "username": "ftp_rotate_user",
            "password": "FtpPassword123!",
            "home_directory": roots[0],
        },
    )
    account_id = created.json()["id"]

    rotated = await client.put(
        f"/api/v1/ftp/{account_id}/password",
        headers=admin_headers,
        json={"password": "NewStrongPass99!"},
    )
    assert rotated.status_code == 200
    assert executor.accounts["ftp_rotate_user"]["password"] == "NewStrongPass99!"


async def test_the_api_locks_the_account_of_the_host(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(ftp_module, "get_node_executor", lambda: executor)

    roots = (await client.get("/api/v1/files/roots", headers=admin_headers)).json()["roots"]
    created = await client.post(
        "/api/v1/ftp",
        headers=admin_headers,
        json={
            "username": "ftp_lock_user",
            "password": "FtpPassword123!",
            "home_directory": roots[0],
        },
    )
    account_id = created.json()["id"]

    toggled = await client.post(f"/api/v1/ftp/{account_id}/toggle", headers=admin_headers)
    assert toggled.json()["is_active"] is False
    assert executor.accounts["ftp_lock_user"]["locked"] is True

    await client.post(f"/api/v1/ftp/{account_id}/toggle", headers=admin_headers)
    assert executor.accounts["ftp_lock_user"]["locked"] is False


async def test_the_api_removes_the_account_of_the_host(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(ftp_module, "get_node_executor", lambda: executor)

    roots = (await client.get("/api/v1/files/roots", headers=admin_headers)).json()["roots"]
    created = await client.post(
        "/api/v1/ftp",
        headers=admin_headers,
        json={
            "username": "ftp_delete_user",
            "password": "FtpPassword123!",
            "home_directory": roots[0],
        },
    )
    account_id = created.json()["id"]

    deleted = await client.delete(f"/api/v1/ftp/{account_id}", headers=admin_headers)
    assert deleted.status_code == 200
    assert "ftp_delete_user" not in executor.accounts


async def test_the_api_refuses_a_name_of_the_system(
    client: AsyncClient,
    admin_headers: dict[str, str],
):
    roots = (await client.get("/api/v1/files/roots", headers=admin_headers)).json()["roots"]
    response = await client.post(
        "/api/v1/ftp",
        headers=admin_headers,
        json={
            "username": "root",
            "password": "FtpPassword123!",
            "home_directory": roots[0],
        },
    )
    assert response.status_code == 422


async def test_the_account_of_the_host_follows_the_document_root(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(ftp_module, "get_node_executor", lambda: executor)

    roots = (await client.get("/api/v1/files/roots", headers=admin_headers)).json()["roots"]
    created = await client.post(
        "/api/v1/ftp",
        headers=admin_headers,
        json={
            "username": "ftp_move_user",
            "password": "FtpPassword123!",
            "home_directory": roots[0],
        },
    )
    account_id = created.json()["id"]

    new_home = f"{roots[0]}/moved"
    moved = await client.put(
        f"/api/v1/ftp/{account_id}/home",
        headers=admin_headers,
        json={"home_directory": new_home, "migrate": False},
    )
    assert moved.status_code == 200
    # The daemon changes into the home of the account, so the account of the
    # host has to follow the document root of the panel.
    assert executor.accounts["ftp_move_user"]["home"] == new_home


async def test_the_api_writes_the_passive_range(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(ftp_module, "get_node_executor", lambda: executor)

    response = await client.put(
        "/api/v1/ftp/passive-range",
        headers=admin_headers,
        json={"minimum": 40000, "maximum": 41000},
    )
    assert response.status_code == 200
    assert response.json()["passive_range"] == "40000-41000"
    assert ("PassivePortRange", "40000 41000") in executor.written

    overview = await client.get("/api/v1/ftp/overview", headers=admin_headers)
    assert overview.json()["passive_range"] == "40000-41000"


async def test_the_api_refuses_an_impossible_passive_range(
    client: AsyncClient,
    admin_headers: dict[str, str],
):
    response = await client.put(
        "/api/v1/ftp/passive-range",
        headers=admin_headers,
        json={"minimum": 41000, "maximum": 40000},
    )
    assert response.status_code == 422


async def test_the_api_writes_the_anonymous_access(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(ftp_module, "get_node_executor", lambda: executor)

    response = await client.put(
        "/api/v1/ftp/security",
        headers=admin_headers,
        json={"no_anonymous": False, "forbid_root": True},
    )
    assert response.status_code == 200
    assert ("NoAnonymous", "no") in executor.written

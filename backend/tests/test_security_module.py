"""Tests for the Security Operations module.

Covers the pure helpers (SSH config parsing, journal event extraction,
drop-in rendering), the API surface (overview, SSH settings, trusted
addresses, login history) and the privilege-separation rules enforced by
the root daemon.
"""
from __future__ import annotations

import pytest
from httpx import AsyncClient

from app.api.v1.security import (
    build_ssh_dropin,
    parse_ssh_login_events,
    parse_sshd_effective,
)


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------
def test_parse_sshd_effective_reads_first_value_per_key():
    stdout = "\n".join(
        [
            "# comment line",
            "port 22",
            "passwordauthentication yes",
            "pubkeyauthentication yes",
            "permitrootlogin prohibit-password",
            "maxauthtries 6",
            "",
        ]
    )
    effective = parse_sshd_effective(stdout)
    assert effective["port"] == "22"
    assert effective["passwordauthentication"] == "yes"
    assert effective["permitrootlogin"] == "prohibit-password"
    assert effective["maxauthtries"] == "6"


def test_parse_ssh_login_events_classifies_outcomes():
    transcript = "\n".join(
        [
            "Dec 04 17:32:51 host sshd[1139386]: Failed password for root from 176.53.159.198 port 4626 ssh2",
            "Dec 04 17:33:11 host sshd[1139394]: Accepted publickey for alice from 10.0.0.5 port 52000 ssh2",
            "Dec 04 17:37:38 host sshd[1139499]: Invalid user support from 193.24.211.213 port 10869 ssh2",
        ]
    )
    events = parse_ssh_login_events(transcript)
    assert len(events) == 3

    failure, success, invalid = events
    assert failure["status"] == "failure"
    assert failure["user"] == "root"
    assert failure["ip"] == "176.53.159.198"
    assert failure["port"] == 4626

    assert success["status"] == "success"
    assert success["method"] == "publickey"
    assert success["user"] == "alice"

    assert invalid["status"] == "failure"
    assert invalid["user"] == "support"


def test_parse_ssh_login_events_folds_repeated_messages():
    transcript = (
        "Dec 04 17:33:05 host sshd[1139391]: message repeated 4 times: "
        "[ Failed password for root from 176.53.159.198 port 64328 ssh2]"
    )
    events = parse_ssh_login_events(transcript)
    assert len(events) == 1
    assert events[0]["count"] == 4
    assert events[0]["ip"] == "176.53.159.198"
    assert events[0]["status"] == "failure"


def test_parse_ssh_login_events_ignores_unrelated_lines():
    transcript = (
        "Dec 04 17:32:51 host sshd-session[308221]: padding error: need 436 block 8 mod 4 [preauth]\n"
        "Dec 04 17:32:52 host systemd[1]: Started Session 42 of user root.\n"
    )
    assert parse_ssh_login_events(transcript) == []


def test_build_ssh_dropin_only_includes_requested_keys():
    content = build_ssh_dropin(
        {
            "port": 2222,
            "password_authentication": False,
            "permit_root_login": "prohibit-password",
        }
    )
    assert "Port 2222" in content
    assert "PasswordAuthentication no" in content
    assert "PermitRootLogin prohibit-password" in content
    # Pubkey authentication was not requested, so it must not be written.
    assert "PubkeyAuthentication" not in content
    assert "MaxAuthTries" not in content
    assert content.startswith("# Managed by NexoPanel")


def test_managed_key_names_match_the_request_model():
    """The managed keys must use the API spelling, otherwise the merge step
    silently drops every setting except the port."""
    from app.api.v1.security import SSH_KEYWORD_BY_SETTING, SSH_MANAGED_KEYS

    assert set(SSH_MANAGED_KEYS) == set(SSH_KEYWORD_BY_SETTING)
    # Every managed key has to be understood by the drop-in renderer.
    rendered = build_ssh_dropin({key: None for key in SSH_MANAGED_KEYS})
    assert rendered.count("Authentication") == 0  # None values are skipped

    full = {
        "port": 22,
        "password_authentication": True,
        "pubkey_authentication": True,
        "permit_root_login": "prohibit-password",
        "max_auth_tries": 6,
    }
    content = build_ssh_dropin(full)
    for keyword in ("Port 22", "PasswordAuthentication yes", "PubkeyAuthentication yes",
                    "PermitRootLogin prohibit-password", "MaxAuthTries 6"):
        assert keyword in content, f"missing {keyword}"


async def test_ssh_update_writes_every_managed_key(client: AsyncClient, admin_headers, monkeypatch):
    """A partial update must still produce a complete managed drop-in.

    Regression test: the merge step compared the managed-key list against the
    wrong spelling, so a request to disable password authentication returned
    200 while writing only `Port 22` to the drop-in.
    """
    from app.api.v1 import security as security_module

    written: dict[str, str] = {}

    class _FakeExecutor:
        use_mock = True

        async def read_ssh_config(self, path: str):
            class _R:
                ok = True
                stdout = ""
                stderr = ""

            return _R()

        async def write_ssh_config(self, path: str, content: str, mode: int = 0o600):
            written["path"] = path
            written["content"] = content

            class _R:
                ok = True
                stdout = "written"
                stderr = ""

            return _R()

        async def run_command(self, args, timeout: int = 120, **kwargs):
            class _R:
                ok = True
                stdout = ""
                stderr = ""

            return _R()

    monkeypatch.setattr(security_module, "get_node_executor", lambda: _FakeExecutor())

    resp = await client.put(
        "/api/v1/security/ssh/settings",
        json={"password_authentication": False, "acknowledge_lockout_risk": True},
        headers=admin_headers,
    )
    assert resp.status_code == 200
    content = written.get("content", "")
    assert "PasswordAuthentication no" in content, content
    # The untouched managed keys must still be present.
    assert "Port 22" in content, content
    assert "PubkeyAuthentication yes" in content, content
    assert "PermitRootLogin yes" in content, content
    assert "MaxAuthTries 6" in content, content


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------
async def test_security_overview_reports_posture(client: AsyncClient, admin_headers):
    resp = await client.get("/api/v1/security/overview", headers=admin_headers)
    assert resp.status_code == 200
    data = resp.json()

    assert "protections" in data
    assert "risks" in data
    assert isinstance(data["risk_count"], int)
    assert "ssh" in data
    assert "port" in data["ssh"]
    assert "firewall" in data
    assert "fail2ban" in data
    assert "events" in data


async def test_security_overview_requires_authentication(client: AsyncClient):
    resp = await client.get("/api/v1/security/overview")
    assert resp.status_code == 401


async def test_ssh_settings_are_readable(client: AsyncClient, admin_headers):
    resp = await client.get("/api/v1/security/ssh/settings", headers=admin_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert "port" in data
    assert "password_authentication" in data
    assert "permit_root_login" in data
    assert "managed_dropin" in data
    assert data["managed_dropin"].startswith("/etc/ssh/sshd_config.d/")


async def test_ssh_settings_update_requires_a_change(client: AsyncClient, admin_headers):
    resp = await client.put("/api/v1/security/ssh/settings", json={}, headers=admin_headers)
    assert resp.status_code == 400


async def test_ssh_settings_update_guards_against_lockout(client: AsyncClient, admin_headers):
    """Disabling authentication must require an explicit acknowledgement."""
    resp = await client.put(
        "/api/v1/security/ssh/settings",
        json={"password_authentication": False},
        headers=admin_headers,
    )
    assert resp.status_code == 400
    assert "lock out" in resp.json()["detail"].lower()


async def test_ssh_settings_update_rejects_invalid_root_login(client: AsyncClient, admin_headers):
    resp = await client.put(
        "/api/v1/security/ssh/settings",
        json={"permit_root_login": "maybe"},
        headers=admin_headers,
    )
    assert resp.status_code == 422


async def test_ssh_login_logs_expose_statistics(client: AsyncClient, admin_headers):
    resp = await client.get("/api/v1/security/ssh/logs?lines=100", headers=admin_headers)
    assert resp.status_code == 200
    data = resp.json()
    for key in ("events", "totals", "today", "yesterday", "last_7_days", "top_offenders"):
        assert key in data


async def test_trusted_ip_lifecycle(client: AsyncClient, admin_headers):
    created = await client.post(
        "/api/v1/security/trusted-ips",
        json={"ip": "203.55.176.101", "label": "Office", "comment": "management address"},
        headers=admin_headers,
    )
    assert created.status_code == 201
    record = created.json()
    assert record["ip"] == "203.55.176.101"
    assert record["label"] == "Office"

    listed = await client.get("/api/v1/security/trusted-ips", headers=admin_headers)
    assert listed.status_code == 200
    assert any(item["ip"] == "203.55.176.101" for item in listed.json())

    # A duplicate must be rejected rather than silently creating a second row.
    duplicate = await client.post(
        "/api/v1/security/trusted-ips",
        json={"ip": "203.55.176.101"},
        headers=admin_headers,
    )
    assert duplicate.status_code == 409

    removed = await client.delete(f"/api/v1/security/trusted-ips/{record['id']}", headers=admin_headers)
    assert removed.status_code == 200
    assert removed.json()["deleted"] is True


async def test_trusted_ip_rejects_invalid_address(client: AsyncClient, admin_headers):
    resp = await client.post(
        "/api/v1/security/trusted-ips",
        json={"ip": "not-an-ip"},
        headers=admin_headers,
    )
    assert resp.status_code == 400


async def test_trusted_ip_rejects_unspecified_address(client: AsyncClient, admin_headers):
    resp = await client.post(
        "/api/v1/security/trusted-ips",
        json={"ip": "0.0.0.0"},
        headers=admin_headers,
    )
    assert resp.status_code == 400


async def test_apply_trusted_ips_reports_result(client: AsyncClient, admin_headers):
    resp = await client.post("/api/v1/security/trusted-ips/apply", headers=admin_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert "jails" in data
    assert "applied" in data
    assert "message" in data


async def test_panel_login_history_is_listed(client: AsyncClient, admin_headers):
    resp = await client.get("/api/v1/security/logins?limit=20", headers=admin_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, list)
    for entry in data:
        assert "timestamp" in entry
        assert "status" in entry


# --------------------------------------------------------------------------
# Daemon privilege separation
# --------------------------------------------------------------------------
def test_daemon_allows_only_read_only_sshd_invocations():
    from daemon.nexopanel_daemon import _validate_sshd

    assert _validate_sshd(["-T"]) is None
    assert _validate_sshd(["-t"]) is None
    # Anything that could start a listener or write a config is rejected.
    assert _validate_sshd([]) is not None
    assert _validate_sshd(["-D"]) is not None
    assert _validate_sshd(["-f"]) is not None
    assert _validate_sshd(["-T", "-f", "/etc/ssh/sshd_config"]) is not None


def test_daemon_rejects_ssh_config_paths_outside_the_allowlist():
    from daemon.nexopanel_daemon import _is_allowed_path, SSH_CONFIG_PREFIXES

    assert _is_allowed_path("/etc/ssh/sshd_config", SSH_CONFIG_PREFIXES)
    assert _is_allowed_path("/etc/ssh/sshd_config.d/00-nexopanel-hardening.conf", SSH_CONFIG_PREFIXES)
    # Private host material and authorized_keys must stay out of reach.
    assert not _is_allowed_path("/etc/ssh/ssh_host_rsa_key", SSH_CONFIG_PREFIXES)
    assert not _is_allowed_path("/etc/ssh/authorized_keys", SSH_CONFIG_PREFIXES)
    assert not _is_allowed_path("/etc/shadow", SSH_CONFIG_PREFIXES)


def test_daemon_fail2ban_validator_handles_ignoreip():
    from daemon.nexopanel_daemon import _validate_fail2ban

    assert _validate_fail2ban(["set", "sshd", "ignoreip", "203.55.176.101"]) is None
    assert _validate_fail2ban(["get", "sshd", "ignoreip"]) is None
    assert _validate_fail2ban(["set", "sshd", "ignoreip", "not-an-ip"]) is not None
    # The panel's attack-source controls explicitly ban addresses at runtime.
    assert _validate_fail2ban(["set", "sshd", "banip", "203.55.176.101"]) is None
    assert _validate_fail2ban(["set", "sshd", "banip", "not-an-ip"]) is not None


def test_daemon_maildir_operations_are_scoped_to_the_mailbox_root():
    from daemon.nexopanel_daemon import _is_allowed_path, MAILBOX_PREFIXES

    assert _is_allowed_path("/var/mail/vhosts/example.com/alice/Maildir/cur", MAILBOX_PREFIXES)
    assert not _is_allowed_path("/var/mail/spool", MAILBOX_PREFIXES)
    assert not _is_allowed_path("/etc/shadow", MAILBOX_PREFIXES)


def test_daemon_ufw_rules_operations_are_scoped_to_the_raw_rule_files():
    from daemon.nexopanel_daemon import _is_allowed_path, UFW_RULES_DIRS, UFW_RULES_PREFIXES

    assert _is_allowed_path("/etc/ufw/before.rules", UFW_RULES_PREFIXES)
    assert _is_allowed_path("/etc/ufw/before6.rules", UFW_RULES_PREFIXES)
    # Only the two rule files are reachable - never the whole ufw directory.
    assert not _is_allowed_path("/etc/ufw/ufw.conf", UFW_RULES_PREFIXES)
    assert not _is_allowed_path("/etc/ufw/user.rules", UFW_RULES_PREFIXES)
    assert not _is_allowed_path("/etc/ufw/", UFW_RULES_PREFIXES)
    assert not _is_allowed_path("/etc/shadow", UFW_RULES_PREFIXES)

    # The parent directory check must accept the directory that contains the
    # files, otherwise every privileged write is rejected.
    assert _is_allowed_path("/etc/ufw", UFW_RULES_DIRS)
    assert not _is_allowed_path("/etc", UFW_RULES_DIRS)


def test_daemon_ssh_config_parent_directory_is_accepted():
    """The parent check for a scoped file must use a directory allowlist."""
    from daemon.nexopanel_daemon import _is_allowed_path, SSH_CONFIG_DIRS

    assert _is_allowed_path("/etc/ssh", SSH_CONFIG_DIRS)
    assert _is_allowed_path("/etc/ssh/sshd_config.d", SSH_CONFIG_DIRS)
    assert not _is_allowed_path("/etc", SSH_CONFIG_DIRS)
    assert not _is_allowed_path("/var/lib", SSH_CONFIG_DIRS)


def test_icmp_block_is_managed_inside_ufw_rule_files():
    """ufw's CLI cannot block every ICMP type, so the panel owns a delimited
    block inside before.rules instead."""
    from app.api.v1.firewall import (
        _has_icmp_block,
        _icmp_block_content,
        _strip_icmp_block,
    )

    original = "*filter\n:ufw-before-input - [0:0]\n-A ufw-before-input -j ACCEPT\nCOMMIT *\n"

    blocked = _icmp_block_content(original)
    assert _has_icmp_block(blocked)
    assert "-p icmp -j DROP" in blocked
    # The original content must be preserved verbatim.
    assert "-A ufw-before-input -j ACCEPT" in blocked
    assert "COMMIT *" in blocked

    # Applying it twice must not duplicate the block.
    twice = _icmp_block_content(blocked)
    assert twice.count("BEGIN NexoPanel ICMP block") == 1

    # Removing the block restores the original file.
    restored = _strip_icmp_block(blocked)
    assert not _has_icmp_block(restored)
    assert restored.strip() == original.strip()


def test_icmp_block_is_inserted_before_the_commit_line():
    """iptables ends a table at COMMIT - rules placed after it are rejected
    by iptables-restore and would break `ufw reload`."""
    from app.api.v1.firewall import _icmp_block_content

    original = (
        "*filter\n"
        ":ufw-before-input - [0:0]\n"
        ":ufw-before-output - [0:0]\n"
        "-A ufw-before-input -j ACCEPT\n"
        "COMMIT\n"
    )
    blocked = _icmp_block_content(original)

    lines = [line.strip() for line in blocked.splitlines()]
    commit_index = lines.index("COMMIT")
    begin_index = lines.index("# BEGIN NexoPanel ICMP block")
    end_index = lines.index("# END NexoPanel ICMP block")
    assert begin_index < commit_index, blocked
    assert end_index < commit_index, blocked
    # The last rule of the block is still part of the same table.
    assert blocked.rstrip().endswith("COMMIT")


def test_daemon_rejects_ufw_rule_files_that_iptables_would_reject():
    """The daemon must never write a rules file that breaks the firewall."""
    from daemon.nexopanel_daemon import _validate_iptables_rules
    from pathlib import Path

    broken = "*filter\n:ufw-before-input - [0:0]\nCOMMIT\n-A ufw-before-input -p icmp -j DROP\n"
    error = _validate_iptables_rules(Path("/etc/ufw/before.rules"), broken)
    assert error, "a rules file with rules after COMMIT must be rejected"

    valid = (
        "*filter\n"
        ":ufw-before-input - [0:0]\n"
        ":ufw-before-output - [0:0]\n"
        "-A ufw-before-input -p icmp -j DROP\n"
        "COMMIT\n"
    )
    assert _validate_iptables_rules(Path("/etc/ufw/before.rules"), valid) is None


def test_icmp_block_never_uses_the_unsupported_ufw_proto_keyword():
    """`ufw deny proto icmp` is rejected by ufw itself (its proto keyword
    does not know ICMP), so the panel must not shell out with it."""
    from app.api.v1.firewall import UFW_ICMP_BLOCK_RULES

    for rule in UFW_ICMP_BLOCK_RULES:
        assert rule.startswith("-A ufw")
        assert "-j DROP" in rule

    # The IPv4 chain must use protocol 1 and the IPv6 chain protocol 58.
    assert "-A ufw-before-input -p icmp -j DROP" in UFW_ICMP_BLOCK_RULES
    assert "-A ufw6-before-input -p ipv6-icmp -j DROP" in UFW_ICMP_BLOCK_RULES
    # Plain `icmp` in the IPv6 table resolves to protocol 1, which never
    # matches ICMPv6 traffic.
    assert "-A ufw6-before-input -p icmp -j DROP" not in UFW_ICMP_BLOCK_RULES


def test_icmp_rules_use_the_correct_protocol_for_each_address_family():
    """ip6tables names ICMPv6 `ipv6-icmp`; plain `icmp` resolves to
    protocol 1 and would silently never match."""
    from app.api.v1.firewall import UFW_ICMP_RULES_BY_FILE

    v4 = UFW_ICMP_RULES_BY_FILE["/etc/ufw/before.rules"]
    v6 = UFW_ICMP_RULES_BY_FILE["/etc/ufw/before6.rules"]
    assert all("-p icmp " in rule for rule in v4)
    assert all("-p ipv6-icmp " in rule for rule in v6)


def test_daemon_ufw_validator_allows_explicit_protocols():
    from daemon.nexopanel_daemon import _validate_ufw

    assert _validate_ufw(["rule", "deny", "proto", "tcp"]) is None
    assert _validate_ufw(["rule", "allow", "proto", "tcp"]) is None
    # The protocol name is never taken verbatim from the caller.
    assert _validate_ufw(["rule", "deny", "proto", "icmp; rm -rf /"]) is not None
    assert _validate_ufw(["rule", "deny", "proto"]) is not None


def test_daemon_ufw_validator_accepts_the_command_shapes_the_panel_uses():
    """Every ufw invocation the panel makes must survive the daemon gate."""
    from app.api.v1.firewall import _build_ufw_rule_command
    from daemon.nexopanel_daemon import _validate_ufw

    for args in [
        ["status", "verbose"],
        ["status"],
        ["reload"],
        ["--force", "enable"],
        ["disable"],
        ["default", "deny", "incoming"],
    ]:
        assert _validate_ufw(args) is None, f"rejected: {args}"

    for action, port, protocol, source, delete in [
        ("allow", "80", "tcp", "any", False),
        ("deny", "3306", "tcp", "198.51.100.23", False),
        ("allow", "8000:8100", "tcp", "any", False),
        ("deny", "any", "any", "10.0.0.0/24", False),
        ("allow", "80", "tcp", "any", True),
        ("deny", "3306", "tcp", "198.51.100.23", True),
    ]:
        command = _build_ufw_rule_command(action, port, protocol, source, delete=delete)
        assert _validate_ufw(command[1:]) is None, f"rejected: {command}"

    commented = _build_ufw_rule_command(
        "allow",
        "80",
        "tcp",
        "any",
        comment="Public web application",
    )
    assert _validate_ufw(commented[1:]) is None

    commented_delete = _build_ufw_rule_command(
        "allow",
        "80",
        "tcp",
        "any",
        comment="Public web application",
        delete=True,
    )
    assert _validate_ufw(commented_delete[1:]) is None


def test_ufw_rule_commands_include_the_required_rule_keyword():
    """ufw's allow/deny/reject are ambiguous with its `default` policy
    commands. ufw only auto-inserts the `rule` keyword when `--force` is not
    the first argument, so `ufw --force allow ...` dies with
    "Invalid syntax" on ufw 0.36."""
    from app.api.v1.firewall import _build_ufw_rule_command

    command = _build_ufw_rule_command("allow", "443", "tcp", "any")
    assert command[:4] == ["/usr/sbin/ufw", "--force", "rule", "allow"]

    delete_command = _build_ufw_rule_command("allow", "443", "tcp", "any", delete=True)
    assert delete_command[:5] == ["/usr/sbin/ufw", "--force", "rule", "delete", "allow"]


def test_ufw_rule_commands_are_accepted_by_ufw_itself():
    """Run the generated command through the real ufw in dry-run mode."""
    import os
    import shutil
    import subprocess

    ufw = shutil.which("ufw") or "/usr/sbin/ufw"
    if not os.path.exists(ufw):
        pytest.skip("ufw is not installed on this host")

    from app.api.v1.firewall import _build_ufw_rule_command

    env = dict(os.environ)
    # TESTSTATE keeps ufw away from the live firewall state directory.
    env["TESTSTATE"] = "1"

    for action, port, protocol, source in [
        ("allow", "19997", "tcp", "any"),
        ("deny", "19996", "tcp", "198.51.100.23"),
        ("allow", "8000:8100", "tcp", "any"),
    ]:
        command = _build_ufw_rule_command(action, port, protocol, source)
        proc = subprocess.run(
            [ufw, "--dry-run", *command[1:]],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        assert proc.returncode == 0, f"{command} -> {proc.stderr or proc.stdout}"
        assert "Invalid syntax" not in (proc.stderr + proc.stdout), command


def test_daemon_ufw_validator_still_rejects_hostile_arguments():
    from daemon.nexopanel_daemon import _validate_ufw

    assert _validate_ufw(["--force", "rule", "allow", "proto", "icmp; rm -rf /"]) is not None
    assert _validate_ufw(["--force", "rule", "allow", "from", "not-an-ip", "to", "any"]) is not None
    assert _validate_ufw(["--force", "rule", "allow", "port", "99999", "to", "any"]) is not None
    assert _validate_ufw(["--force", "rule", "allow", "--exec=/bin/sh"]) is not None
    assert _validate_ufw(["--force", "rule", "allow", "comment", "bad#comment"]) is not None
    assert _validate_ufw(["--force", "rule", "allow", "comment", "bad'comment"]) is not None
    assert _validate_ufw(["reset"]) is not None
    assert _validate_ufw(["--force", "rule", "allow", "to", "192.168.1.1"]) is not None
    # The `rule` keyword may not be omitted: ufw would parse the command as
    # a `default` policy command and reject it.
    assert _validate_ufw(["--force", "allow", "proto", "tcp", "to", "any"]) is not None


@pytest.mark.parametrize("path", ["/api/v1/security/overview", "/api/v1/security/ssh/settings"])
async def test_security_endpoints_require_authentication(client: AsyncClient, path):
    resp = await client.get(path)
    assert resp.status_code == 401

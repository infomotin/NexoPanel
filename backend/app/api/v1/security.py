"""Security Operations API: SSH hardening, intrusion posture, trusted addresses.

This router backs the Security section of the panel. It complements the
firewall router (which owns the packet-filter rules) by covering the parts
of a server's security posture that are not expressible as firewall rules:

* the effective SSH daemon configuration and the ability to harden it,
* the SSH authentication audit trail (successful and failed logins),
* the panel's own login history,
* the list of operator-trusted addresses that intrusion protection must
  never block.

Every mutating action is audited and requires the ``security:write``
permission; read endpoints require ``security:read``.
"""
from __future__ import annotations

import ipaddress
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.firewall import _read_live_ufw_snapshot
from app.core.audit import record_audit_event
from app.core.config import settings
from app.core.rbac import require_permission
from app.db.models import AuditLog, TrustedIp, User
from app.db.session import get_db
from app.services.executor import get_node_executor

router = APIRouter(prefix="/security", tags=["Security Operations"])

# The panel manages SSH settings through a dedicated drop-in file rather than
# by rewriting /etc/ssh/sshd_config. The file name sorts before the
# cloud-init drop-ins because sshd uses the *first* value it obtains for a
# keyword - a drop-in named 50- or 60- would silently lose to them.
SSH_DROPIN_PATH = "/etc/ssh/sshd_config.d/00-nexopanel-hardening.conf"
SSH_MAIN_CONFIG = "/etc/ssh/sshd_config"

# sshd unit names differ between distributions.
SSH_UNITS = ("ssh", "sshd")

# The settings the panel is able to manage. These names match the request and
# response model (and therefore build_ssh_dropin); the corresponding sshd
# keywords are listed in SSH_KEYWORD_BY_SETTING.
SSH_MANAGED_KEYS = (
    "port",
    "password_authentication",
    "pubkey_authentication",
    "permit_root_login",
    "max_auth_tries",
)

# Mapping from a panel setting name to the sshd configuration keyword it is
# rendered as.
SSH_KEYWORD_BY_SETTING = {
    "port": "Port",
    "password_authentication": "PasswordAuthentication",
    "pubkey_authentication": "PubkeyAuthentication",
    "permit_root_login": "PermitRootLogin",
    "max_auth_tries": "MaxAuthTries",
}


# --------------------------------------------------------------------------
# Models
# --------------------------------------------------------------------------
class SshSettingsUpdate(BaseModel):
    """Requested SSH hardening changes.

    Every field is optional: only the supplied ones are rewritten, so a
    partial update never silently reverts an unrelated setting.
    """

    port: int | None = Field(default=None, ge=1, le=65535)
    password_authentication: bool | None = None
    pubkey_authentication: bool | None = None
    permit_root_login: Literal["yes", "no", "prohibit-password", "forced-commands-only"] | None = None
    max_auth_tries: int | None = Field(default=None, ge=1, le=100)
    acknowledge_lockout_risk: bool = Field(
        default=False,
        description=(
            "Must be true when disabling password authentication, because a "
            "machine without a usable public key would lose remote access."
        ),
    )


class TrustedIpCreate(BaseModel):
    ip: str = Field(min_length=3, max_length=64)
    label: str = Field(default="", max_length=128)
    comment: str = Field(default="", max_length=255)


# --------------------------------------------------------------------------
# SSH helpers
# --------------------------------------------------------------------------
_JOURNAL_TS_RE = re.compile(r"^([A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2})\s")
_SSHD_FAILED_RE = re.compile(
    r"Failed password for (?:invalid user )?(?P<user>\S+) from (?P<ip>\S+) port (?P<port>\d+)"
)
_SSHD_ACCEPTED_RE = re.compile(
    r"Accepted (?P<method>\S+) for (?P<user>\S+) from (?P<ip>\S+) port (?P<port>\d+)"
)
_SSHD_INVALID_RE = re.compile(r"Invalid user (?P<user>\S+) from (?P<ip>\S+) port (?P<port>\d+)")
_SSHD_REPEAT_RE = re.compile(r"message repeated (?P<count>\d+) times:\s*\[ ?(?P<body>.*?) ?\]")


def parse_sshd_effective(stdout: str) -> dict[str, str]:
    """Parse `sshd -T` output into a flat mapping of the effective options."""
    effective: dict[str, str] = {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition(" ")
        effective[key.strip().lower()] = value.strip()
    return effective


def parse_ssh_login_events(stdout: str, now: datetime | None = None) -> list[dict[str, Any]]:
    """Extract SSH authentication events from a journalctl transcript.

    Handles the three shapes sshd emits:

    * ``Failed password for root from 1.2.3.4 port 1234 ssh2``
    * ``Accepted publickey for alice from 1.2.3.4 port 1234 ssh2``
    * ``Invalid user support from 1.2.3.4 port 1234``

    plus the "message repeated N times" summary line, which sshd emits once
    it starts collapsing repeats. The repetition count is folded into the
    event so the totals stay truthful.
    """
    reference = now or datetime.now(timezone.utc)
    year = reference.year
    events: list[dict[str, Any]] = []

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        timestamp: datetime | None = None
        ts_match = _JOURNAL_TS_RE.match(line)
        if ts_match:
            try:
                timestamp = datetime.strptime(
                    f"{ts_match.group(1)} {year}", "%b %d %H:%M:%S %Y"
                ).replace(tzinfo=timezone.utc)
            except ValueError:
                timestamp = None
            line = line[ts_match.end():]

        count = 1
        repeat = _SSHD_REPEAT_RE.search(line)
        if repeat:
            count = int(repeat.group("count"))
            line = repeat.group("body")

        accepted = _SSHD_ACCEPTED_RE.search(line)
        if accepted:
            events.append(
                {
                    "timestamp": timestamp.isoformat() if timestamp else None,
                    "status": "success",
                    "user": accepted.group("user"),
                    "ip": accepted.group("ip"),
                    "port": int(accepted.group("port")),
                    "method": accepted.group("method"),
                    "count": count,
                    "raw": raw_line.strip(),
                }
            )
            continue

        failed = _SSHD_FAILED_RE.search(line)
        if failed:
            events.append(
                {
                    "timestamp": timestamp.isoformat() if timestamp else None,
                    "status": "failure",
                    "user": failed.group("user"),
                    "ip": failed.group("ip"),
                    "port": int(failed.group("port")),
                    "method": "password",
                    "count": count,
                    "raw": raw_line.strip(),
                }
            )
            continue

        invalid = _SSHD_INVALID_RE.search(line)
        if invalid:
            events.append(
                {
                    "timestamp": timestamp.isoformat() if timestamp else None,
                    "status": "failure",
                    "user": invalid.group("user"),
                    "ip": invalid.group("ip"),
                    "port": int(invalid.group("port")),
                    "method": "invalid-user",
                    "count": count,
                    "raw": raw_line.strip(),
                }
            )

    return events


def build_ssh_dropin(settings_map: dict[str, Any]) -> str:
    """Render the panel-managed SSH drop-in file."""
    lines = [
        "# Managed by NexoPanel - Security module.",
        "# Edits made here are overwritten by the panel.",
        "",
    ]
    if settings_map.get("port") is not None:
        lines.append(f"Port {int(settings_map['port'])}")
    if settings_map.get("password_authentication") is not None:
        lines.append(
            "PasswordAuthentication "
            + ("yes" if settings_map["password_authentication"] else "no")
        )
    if settings_map.get("pubkey_authentication") is not None:
        lines.append(
            "PubkeyAuthentication " + ("yes" if settings_map["pubkey_authentication"] else "no")
        )
    if settings_map.get("permit_root_login") is not None:
        lines.append(f"PermitRootLogin {settings_map['permit_root_login']}")
    if settings_map.get("max_auth_tries") is not None:
        lines.append(f"MaxAuthTries {int(settings_map['max_auth_tries'])}")
    lines.append("")
    return "\n".join(lines)


def _validate_trusted_ip(value: str) -> str:
    """Validate and normalise a single IP address."""
    raw = value.strip()
    if not raw:
        raise HTTPException(status_code=400, detail="IP address must not be empty")
    try:
        parsed = ipaddress.ip_address(raw)
    except ValueError:
        raise HTTPException(
            status_code=400, detail=f"'{raw}' is not a valid IP address"
        ) from None
    if parsed.is_unspecified or parsed.is_multicast or parsed.is_reserved:
        raise HTTPException(
            status_code=400,
            detail=f"'{raw}' is not a usable source address",
        )
    return str(parsed)


async def _ssh_effective(executor: Any) -> tuple[dict[str, str], bool]:
    """Return the effective sshd configuration and whether it could be read."""
    res = await executor.run_command(["/usr/sbin/sshd", "-T"], timeout=30)
    if res.ok and res.stdout.strip():
        return parse_sshd_effective(res.stdout), True
    return {}, False


async def _ssh_service_state(executor: Any) -> str:
    for unit in SSH_UNITS:
        res = await executor.run_command(["/usr/bin/systemctl", "is-active", unit], timeout=15)
        state = (res.stdout or "").strip()
        if state and state != "inactive" and state != "unknown":
            return state
    return "inactive"


async def _fail2ban_jails(executor: Any) -> list[str]:
    res = await executor.run_command(["/usr/bin/fail2ban-client", "status"], timeout=20)
    if not res.ok:
        return []
    jails: list[str] = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if line.startswith("Jail list:"):
            raw = line.split(":", 1)[1].strip()
            jails = [j.strip() for j in raw.split(",") if j.strip()]
            break
    return jails


async def _listening_tcp_ports(executor: Any) -> set[int]:
    """Ports currently bound, used to reject an SSH port change that collides."""
    res = await executor.run_command(["/usr/bin/ss", "-H", "-ltnp"], timeout=20)
    ports: set[int] = set()
    if not res.ok:
        return ports
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        local = parts[3]
        if ":" not in local:
            continue
        try:
            ports.add(int(local.rpartition(":")[2]))
        except ValueError:
            continue
    return ports


# --------------------------------------------------------------------------
# Overview
# --------------------------------------------------------------------------
@router.get("/overview")
async def get_security_overview(
    _: User = Depends(require_permission("security:read")),
) -> dict[str, Any]:
    """Aggregate the host's security posture into a single payload.

    Mirrors the structure of the Security overview screen: one entry per
    protection area, a risk list derived from those entries, and the most
    recent authentication events.
    """
    executor = get_node_executor()

    effective, ssh_readable = await _ssh_effective(executor)
    ssh_state = await _ssh_service_state(executor)
    jails = await _fail2ban_jails(executor)

    ufw_snapshot = await _read_live_ufw_snapshot(executor)
    ufw_active = ufw_snapshot.active
    default_incoming = ufw_snapshot.default_incoming
    live_firewall_rules = ufw_snapshot.rules or []
    firewall_source = ufw_snapshot.source

    banned_total = 0
    banned_ips: list[dict[str, Any]] = []
    for jail in jails:
        res = await executor.run_command(
            ["/usr/bin/fail2ban-client", "status", jail], timeout=20
        )
        if not res.ok:
            continue
        count = 0
        for line in res.stdout.splitlines():
            line = line.strip()
            if line.startswith("Currently banned:"):
                try:
                    count = int(line.split(":", 1)[1].strip())
                except ValueError:
                    count = 0
            elif line.startswith("Banned IP list:"):
                raw = line.split(":", 1)[1].strip()
                for ip in [i.strip() for i in raw.split() if i.strip()]:
                    banned_ips.append({"ip": ip, "jail": jail})
        banned_total += count

    password_auth = effective.get("passwordauthentication", "yes").lower() == "yes"
    permit_root = effective.get("permitrootlogin", "yes").lower()
    ssh_port = int(effective.get("port", "22")) if effective.get("port", "22").isdigit() else 22

    logs = await _read_ssh_journal(executor, lines=500)
    events = parse_ssh_login_events(logs)
    now = datetime.now(timezone.utc)
    failures_24h = sum(e["count"] for e in events if e["status"] == "failure" and _within(e, now, timedelta(hours=24)))

    protections = [
        {
            "key": "firewall",
            "name": "Firewall",
            "status": "active" if ufw_active else "inactive",
            "healthy": ufw_active,
            "detail": (
                (
                    f"Host firewall is enforcing {len(live_firewall_rules)} live "
                    f"ingress rule(s) with incoming default '{default_incoming}'."
                )
                if ufw_active and firewall_source == "live_ufw"
                else (
                    "Host firewall is active, but its complete live rule listing is unavailable."
                    if ufw_active
                    else "Host firewall is installed but not enforcing rules."
                )
            ),
        },
        {
            "key": "ssh",
            "name": "SSH Protection",
            "status": ssh_state,
            "healthy": ssh_state == "active",
            "detail": (
                f"Port {ssh_port} - "
                f"key login {'enabled' if effective.get('pubkeyauthentication', 'yes').lower() == 'yes' else 'disabled'}"
                f" - password login {'enabled' if password_auth else 'disabled'}"
            ),
        },
        {
            "key": "fail2ban",
            "name": "Fail2Ban",
            "status": "active" if jails else "installed",
            "healthy": bool(jails),
            "detail": (
                f"{len(jails)} active jail(s), {banned_total} address(es) currently banned."
                if jails
                else "Fail2Ban is installed but no jail is active, so brute-force bans are not enforced."
            ),
        },
        {
            "key": "root_login",
            "name": "Root Login Policy",
            "status": permit_root,
            "healthy": permit_root in {"no", "prohibit-password"},
            "detail": f"PermitRootLogin is '{permit_root}'.",
        },
        {
            "key": "password_auth",
            "name": "Password Authentication",
            "status": "enabled" if password_auth else "disabled",
            "healthy": not password_auth,
            "detail": (
                "Password logins are accepted for every account."
                if password_auth
                else "Password logins are rejected; public-key authentication only."
            ),
        },
        {
            "key": "intrusion",
            "name": "Intrusion Detection",
            "status": "active" if jails else "not installed",
            "healthy": bool(jails),
            "detail": (
                f"{failures_24h} failed SSH authentication(s) in the last 24 hours."
                if jails
                else "No intrusion-detection jail is active."
            ),
        },
    ]

    risks: list[dict[str, Any]] = []
    if not ufw_active:
        risks.append(
            {
                "severity": "high",
                "title": "Host firewall is not active",
                "detail": "UFW is installed but inactive, so no firewall rules are being enforced.",
                "action": "Enable the firewall from the Firewall tab.",
            }
        )
    if password_auth:
        risks.append(
            {
                "severity": "medium",
                "title": "SSH password authentication is enabled",
                "detail": "Password logins are exposed to brute-force attempts.",
                "action": "Disable password authentication from the SSH tab.",
            }
        )
    if permit_root == "yes":
        risks.append(
            {
                "severity": "medium",
                "title": "Direct root login is permitted",
                "detail": "PermitRootLogin is set to 'yes', so credentials can be attacked directly.",
                "action": "Set PermitRootLogin to 'prohibit-password' from the SSH tab.",
            }
        )
    if not jails:
        risks.append(
            {
                "severity": "medium",
                "title": "No intrusion-detection jail is active",
                "detail": "Fail2Ban has no active jail, so repeated failures are never banned.",
                "action": "Enable the sshd jail in Fail2Ban.",
            }
        )
    if failures_24h > 0:
        risks.append(
            {
                "severity": "high",
                "title": f"{failures_24h} failed SSH authentication(s) in 24 hours",
                "detail": "The host is under active password brute-force pressure.",
                "action": "Review the SSH login log and ban the offending addresses.",
            }
        )

    severity_rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    risks.sort(key=lambda r: severity_rank.get(r["severity"], 9))

    recent = sorted(
        events,
        key=lambda e: e.get("timestamp") or "",
        reverse=True,
    )[:15]

    return {
        "protections": protections,
        "risks": risks,
        "risk_count": len(risks),
        "ssh": {
            "readable": ssh_readable,
            "service": ssh_state,
            "port": ssh_port,
            "password_authentication": password_auth,
            "pubkey_authentication": effective.get("pubkeyauthentication", "yes").lower() == "yes",
            "permit_root_login": permit_root,
            "max_auth_tries": int(effective.get("maxauthtries", "6") or 6),
        },
        "firewall": {
            "active": ufw_active,
            "rule_count": len(live_firewall_rules) if firewall_source == "live_ufw" else None,
            "default_incoming": default_incoming,
            "source": firewall_source,
        },
        "fail2ban": {"jails": jails, "banned_total": banned_total, "banned_ips": banned_ips},
        "events": {
            "total": len(events),
            "failures_24h": failures_24h,
            "recent": recent,
        },
    }


def _within(event: dict[str, Any], now: datetime, window: timedelta) -> bool:
    stamp = event.get("timestamp")
    if not stamp:
        return False
    try:
        when = datetime.fromisoformat(stamp)
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when >= now - window


# --------------------------------------------------------------------------
# SSH configuration
# --------------------------------------------------------------------------
@router.get("/ssh/settings")
async def get_ssh_settings(
    _: User = Depends(require_permission("security:read")),
) -> dict[str, Any]:
    """Return the effective SSH configuration plus the panel-managed subset."""
    executor = get_node_executor()
    effective, readable = await _ssh_effective(executor)
    state = await _ssh_service_state(executor)

    managed = await executor.read_ssh_config(SSH_DROPIN_PATH)
    managed_text = ""
    if managed.ok:
        import base64

        try:
            managed_text = base64.b64decode(managed.stdout or "").decode("utf-8", "replace")
        except Exception:
            managed_text = ""

    port_raw = effective.get("port", "22")
    return {
        "readable": readable,
        "service": state,
        "port": int(port_raw) if port_raw.isdigit() else 22,
        "password_authentication": effective.get("passwordauthentication", "yes").lower() == "yes",
        "pubkey_authentication": effective.get("pubkeyauthentication", "yes").lower() == "yes",
        "permit_root_login": effective.get("permitrootlogin", "yes").lower(),
        "max_auth_tries": int(effective.get("maxauthtries", "6") or 6),
        "max_sessions": int(effective.get("maxsessions", "10") or 10),
        "x11_forwarding": effective.get("x11forwarding", "no").lower() == "yes",
        "allow_tcp_forwarding": effective.get("allowtcpforwarding", "yes").lower() == "yes",
        "managed_dropin": SSH_DROPIN_PATH,
        "managed_content": managed_text,
        "managed_keys": list(SSH_MANAGED_KEYS),
    }


@router.put("/ssh/settings")
async def update_ssh_settings(
    body: SshSettingsUpdate,
    request: Request,
    actor: User = Depends(require_permission("security:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Harden the SSH daemon through a validated drop-in configuration.

    The change is staged into a drop-in file, syntax-checked with `sshd -t`
    and only then applied with a reload. If validation or the reload fails,
    the previous file is restored so the daemon is never left with a broken
    configuration.
    """
    executor = get_node_executor()
    before = await get_ssh_settings(actor)  # type: ignore[arg-type]

    desired: dict[str, Any] = {}
    if body.port is not None:
        desired["port"] = body.port
    if body.password_authentication is not None:
        desired["password_authentication"] = body.password_authentication
    if body.pubkey_authentication is not None:
        desired["pubkey_authentication"] = body.pubkey_authentication
    if body.permit_root_login is not None:
        desired["permit_root_login"] = body.permit_root_login
    if body.max_auth_tries is not None:
        desired["max_auth_tries"] = body.max_auth_tries

    if not desired:
        raise HTTPException(status_code=400, detail="No SSH setting was supplied")

    # --- Safety checks -----------------------------------------------------
    new_port = desired.get("port")
    if new_port is not None and new_port != before["port"]:
        if new_port == settings.PORT:
            raise HTTPException(
                status_code=400,
                detail=f"Port {new_port} is already used by the panel itself.",
            )
        bound = await _listening_tcp_ports(executor)
        if new_port in bound:
            raise HTTPException(
                status_code=400,
                detail=f"Port {new_port} is already in use by another service.",
            )

    disabling_passwords = (
        desired.get("password_authentication") is False
        or desired.get("pubkey_authentication") is False
    )
    if disabling_passwords and not body.acknowledge_lockout_risk:
        raise HTTPException(
            status_code=400,
            detail=(
                "Disabling password or key authentication can lock out every "
                "remote session. Re-send with acknowledge_lockout_risk=true "
                "once you have confirmed key-based access works."
            ),
        )

    # --- Merge with what the panel already manages -------------------------
    # Every managed key is written, not only the requested ones, so the
    # drop-in always describes the complete panel-managed posture.
    merged: dict[str, Any] = {}
    for key in SSH_MANAGED_KEYS:
        if key in desired:
            merged[key] = desired[key]
        else:
            merged[key] = before.get(key)

    content = build_ssh_dropin(merged)
    previous = await executor.read_ssh_config(SSH_DROPIN_PATH)
    previous_content = ""
    if previous.ok:
        import base64

        try:
            previous_content = base64.b64decode(previous.stdout or "").decode("utf-8", "replace")
        except Exception:
            previous_content = ""

    written = await executor.write_ssh_config(SSH_DROPIN_PATH, content, mode=0o600)
    if not written.ok:
        raise HTTPException(
            status_code=500,
            detail=f"Could not write the SSH configuration: {written.stderr or written.stdout}",
        )

    check = await executor.run_command(["/usr/sbin/sshd", "-t"], timeout=30)
    if not check.ok:
        # Roll the file back so the running daemon keeps a valid config.
        await executor.write_ssh_config(SSH_DROPIN_PATH, previous_content, mode=0o600)
        raise HTTPException(
            status_code=400,
            detail=(
                "The resulting SSH configuration was rejected by sshd and was "
                f"rolled back: {(check.stderr or check.stdout).strip()}"
            ),
        )

    reload_res = None
    for unit in SSH_UNITS:
        reload_res = await executor.run_command(
            ["/usr/bin/systemctl", "reload", unit], timeout=60
        )
        if reload_res.ok:
            break
    if reload_res is None or not reload_res.ok:
        await executor.write_ssh_config(SSH_DROPIN_PATH, previous_content, mode=0o600)
        raise HTTPException(
            status_code=500,
            detail=(
                "The SSH service could not be reloaded and the change was rolled "
                f"back: {(reload_res.stderr if reload_res else 'unknown error')}"
            ),
        )

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="security:write",
        action="update_ssh_settings",
        target_resource=f"ssh:{SSH_DROPIN_PATH}",
        before_state=before,
        after_state=merged,
    )
    await db.commit()

    effective, _ = await _ssh_effective(executor)
    return {
        "ok": True,
        "applied": merged,
        "effective": {
            "port": int(effective.get("port", "22")) if effective.get("port", "22").isdigit() else 22,
            "password_authentication": effective.get("passwordauthentication", "yes").lower() == "yes",
            "pubkey_authentication": effective.get("pubkeyauthentication", "yes").lower() == "yes",
            "permit_root_login": effective.get("permitrootlogin", "yes").lower(),
            "max_auth_tries": int(effective.get("maxauthtries", "6") or 6),
        },
        "managed_content": content,
    }


# --------------------------------------------------------------------------
# SSH login audit trail
# --------------------------------------------------------------------------
async def _read_ssh_journal(executor: Any, lines: int = 500) -> str:
    res = await executor.run_command(
        ["/usr/bin/journalctl", "-u", "ssh", "-n", str(lines), "--no-pager"], timeout=30
    )
    if not res.ok:
        # Some distributions name the unit "sshd".
        res = await executor.run_command(
            ["/usr/bin/journalctl", "-u", "sshd", "-n", str(lines), "--no-pager"], timeout=30
        )
    return res.stdout if res.ok else ""


@router.get("/ssh/logs")
async def get_ssh_login_logs(
    lines: int = Query(default=500, ge=50, le=5000),
    _: User = Depends(require_permission("security:read")),
) -> dict[str, Any]:
    """Return parsed SSH authentication events with period statistics."""
    executor = get_node_executor()
    transcript = await _read_ssh_journal(executor, lines=lines)
    events = parse_ssh_login_events(transcript)

    now = datetime.now(timezone.utc)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_midnight = midnight - timedelta(days=1)
    week_ago = midnight - timedelta(days=7)

    def bucket(start: datetime) -> dict[str, int]:
        success = failure = 0
        for event in events:
            stamp = event.get("timestamp")
            if not stamp:
                continue
            try:
                when = datetime.fromisoformat(stamp)
            except ValueError:
                continue
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if when < start:
                continue
            if event["status"] == "success":
                success += event["count"]
            else:
                failure += event["count"]
        return {"success": success, "failure": failure}

    recent = sorted(events, key=lambda e: e.get("timestamp") or "", reverse=True)

    # Top offending addresses over the whole window.
    offenders: dict[str, int] = {}
    for event in events:
        if event["status"] == "failure":
            offenders[event["ip"]] = offenders.get(event["ip"], 0) + event["count"]
    top_ips = [
        {"ip": ip, "count": count}
        for ip, count in sorted(offenders.items(), key=lambda kv: kv[1], reverse=True)[:10]
    ]

    return {
        "events": recent[:200],
        "totals": {
            "success": sum(e["count"] for e in events if e["status"] == "success"),
            "failure": sum(e["count"] for e in events if e["status"] == "failure"),
        },
        "today": bucket(midnight),
        "yesterday": bucket(yesterday_midnight),
        "last_7_days": bucket(week_ago),
        "top_offenders": top_ips,
        "unique_source_ips": len(offenders),
    }


@router.get("/logins")
async def get_panel_login_history(
    limit: int = Query(default=50, ge=10, le=500),
    _: User = Depends(require_permission("security:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """Return the panel's own authentication history from the audit trail."""
    rows = (
        await db.execute(
            select(AuditLog)
            .where(AuditLog.action.in_(["login_success", "login_failed", "login_2fa_success"]))
            .order_by(AuditLog.timestamp.desc())
            .limit(limit)
        )
    ).scalars().all()
    return [
        {
            "id": r.id,
            "timestamp": r.timestamp.isoformat(),
            "username": r.actor_username,
            "source_ip": r.source_ip,
            "status": "success" if r.action != "login_failed" else "failure",
            "method": "2fa" if r.action == "login_2fa_success" else "password",
            "action": r.action,
        }
        for r in rows
    ]


# --------------------------------------------------------------------------
# Trusted addresses
# --------------------------------------------------------------------------
@router.get("/trusted-ips")
async def list_trusted_ips(
    _: User = Depends(require_permission("security:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """List the addresses that intrusion protection must never block."""
    rows = (
        await db.execute(select(TrustedIp).order_by(TrustedIp.id.desc()))
    ).scalars().all()
    return [
        {
            "id": r.id,
            "ip": r.ip,
            "label": r.label,
            "comment": r.comment,
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]


@router.post("/trusted-ips", status_code=201)
async def create_trusted_ip(
    body: TrustedIpCreate,
    request: Request,
    actor: User = Depends(require_permission("security:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Trust an address so brute-force protection never blocks it."""
    normalised = _validate_trusted_ip(body.ip)

    existing = (
        await db.execute(select(TrustedIp).where(TrustedIp.ip == normalised))
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(
            status_code=409, detail=f"{normalised} is already in the trusted list"
        )

    record = TrustedIp(ip=normalised, label=body.label.strip(), comment=body.comment.strip())
    db.add(record)
    await db.flush()
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="security:write",
        action="add_trusted_ip",
        target_resource=f"trusted_ip:{normalised}",
        after_state={"ip": normalised, "label": record.label},
    )
    await db.commit()
    return {
        "id": record.id,
        "ip": record.ip,
        "label": record.label,
        "comment": record.comment,
        "created_at": record.created_at.isoformat(),
    }


@router.delete("/trusted-ips/{ip_id}")
async def delete_trusted_ip(
    ip_id: int,
    request: Request,
    actor: User = Depends(require_permission("security:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Stop trusting an address."""
    record = (
        await db.execute(select(TrustedIp).where(TrustedIp.id == ip_id))
    ).scalar_one_or_none()
    if not record:
        raise HTTPException(status_code=404, detail="Trusted address not found")

    await db.delete(record)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="security:write",
        action="remove_trusted_ip",
        target_resource=f"trusted_ip:{record.ip}",
        before_state={"ip": record.ip, "label": record.label},
    )
    await db.commit()
    return {"deleted": True, "id": ip_id}


@router.post("/trusted-ips/apply")
async def apply_trusted_ips(
    request: Request,
    actor: User = Depends(require_permission("security:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Push the trusted list into every active Fail2Ban jail.

    Fail2Ban accepts runtime ``ignoreip`` additions, which take effect
    immediately without restarting the jail. The change is applied to the
    running jails only; the panel database remains the source of truth so
    the list survives a Fail2Ban restart.
    """
    executor = get_node_executor()
    rows = (await db.execute(select(TrustedIp).order_by(TrustedIp.id))).scalars().all()
    jails = await _fail2ban_jails(executor)

    applied: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    for jail in jails:
        for record in rows:
            res = await executor.run_command(
                ["/usr/bin/fail2ban-client", "set", jail, "ignoreip", record.ip], timeout=20
            )
            entry = {"jail": jail, "ip": record.ip}
            if res.ok:
                applied.append(entry)
            else:
                failed.append({**entry, "error": (res.stderr or res.stdout).strip()})

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="security:write",
        action="apply_trusted_ips",
        target_resource=f"fail2ban:jails={len(jails)}",
        after_state={"applied": len(applied), "failed": len(failed)},
    )
    await db.commit()

    return {
        "jails": jails,
        "applied": applied,
        "failed": failed,
        "message": (
            f"Applied {len(applied)} trusted address(es) across {len(jails)} jail(s)."
            if jails
            else "No Fail2Ban jail is active, so there was nothing to apply the trusted list to."
        ),
    }

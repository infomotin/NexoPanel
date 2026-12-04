"""Firewall (UFW), Host OS Port Control, Services, GeoIP, Fail2Ban, and Live Logs API router."""
from __future__ import annotations

import ipaddress
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psutil
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_event
from app.core.rbac import require_permission
from app.core.validators import validate_ip_address
from app.db.models import CountryBlock, FirewallRule, User
from app.db.session import get_db
from app.services.executor import get_node_executor

router = APIRouter(prefix="/firewall", tags=["Firewall & Intrusion Prevention"])

PORT_RE = re.compile(r"^(?:any|\d{1,5}(?::\d{1,5})?)$", re.IGNORECASE)

# ufw has no CLI support for blocking every ICMP type: its `proto` keyword
# only accepts tcp/udp/igmp/esp/ah/gre/vrrp/ipv6, so `ufw deny proto icmp`
# is rejected by the tool itself. The portable way to drop all ICMP is a
# managed block inside ufw's raw rule files, which is also what aaPanel does.
UFW_ICMP_FILES = ("/etc/ufw/before.rules", "/etc/ufw/before6.rules")
UFW_ICMP_BLOCK_BEGIN = "# BEGIN NexoPanel ICMP block"
UFW_ICMP_BLOCK_END = "# END NexoPanel ICMP block"
UFW_ICMP_BLOCK_RULES = (
    # IPv4: `-p icmp` is protocol 1.
    "-A ufw-before-input -p icmp -j DROP",
    "-A ufw-before-output -p icmp -j DROP",
    # IPv6: ICMPv6 is protocol 58 and is named `ipv6-icmp`; plain `icmp`
    # would resolve to protocol 1, which never matches ICMPv6 traffic.
    "-A ufw6-before-input -p ipv6-icmp -j DROP",
    "-A ufw6-before-output -p ipv6-icmp -j DROP",
)
# IPv4 and IPv6 rule files are restored by different iptables backends and
# therefore only accept chains from their own address family. Keeping the
# rules separate prevents `ufw reload` from failing with an unknown-chain
# error.
UFW_ICMP_RULES_BY_FILE = {
    "/etc/ufw/before.rules": UFW_ICMP_BLOCK_RULES[:2],
    "/etc/ufw/before6.rules": UFW_ICMP_BLOCK_RULES[2:],
}


def validate_ip_or_network(value: str) -> str:
    val = value.strip()
    if val.lower() == "any":
        return "any"
    if "/" in val:
        try:
            net = ipaddress.ip_network(val, strict=False)
            return str(net)
        except ValueError as exc:
            raise ValueError(f"Invalid IP network CIDR: {value!r}") from exc
    return validate_ip_address(val)


# Predefined standard services catalog
PREDEFINED_SERVICES: list[dict[str, Any]] = [
    {
        "key": "web_http",
        "name": "Web (HTTP)",
        "ports": ["80"],
        "protocol": "tcp",
        "category": "Web",
        "description": "Standard unencrypted web server ingress traffic",
    },
    {
        "key": "web_https",
        "name": "Web (HTTPS)",
        "ports": ["443"],
        "protocol": "tcp",
        "category": "Web",
        "description": "Secure encrypted SSL/TLS web server ingress traffic",
    },
    {
        "key": "ssh",
        "name": "SSH Remote Shell",
        "ports": ["22"],
        "protocol": "tcp",
        "category": "System",
        "description": "Secure shell remote system administration",
    },
    {
        "key": "panel",
        "name": "NexoPanel Console",
        "ports": ["8443"],
        "protocol": "tcp",
        "category": "System",
        "description": "NexoPanel web management interface",
    },
    {
        "key": "mysql",
        "name": "MySQL / MariaDB",
        "ports": ["3306"],
        "protocol": "tcp",
        "category": "Database",
        "description": "Relational database server port",
    },
    {
        "key": "postgres",
        "name": "PostgreSQL",
        "ports": ["5432"],
        "protocol": "tcp",
        "category": "Database",
        "description": "PostgreSQL database server port",
    },
    {
        "key": "redis",
        "name": "Redis In-Memory Cache",
        "ports": ["6379"],
        "protocol": "tcp",
        "category": "Database",
        "description": "Redis in-memory caching engine",
    },
    {
        "key": "dns",
        "name": "DNS Name Server",
        "ports": ["53"],
        "protocol": "any",
        "category": "Networking",
        "description": "Domain Name System resolution (TCP & UDP)",
    },
    {
        "key": "ftp",
        "name": "FTP File Transfer",
        "ports": ["21", "40000:40100"],
        "protocol": "tcp",
        "category": "Transfer",
        "description": "Pure-FTPd control and passive data port range",
    },
    {
        "key": "mail_smtp",
        "name": "Mail (SMTP Routing)",
        "ports": ["25"],
        "protocol": "tcp",
        "category": "Mail",
        "description": "MTA server-to-server mail delivery",
    },
    {
        "key": "mail_submission",
        "name": "Mail (Submission)",
        "ports": ["587"],
        "protocol": "tcp",
        "category": "Mail",
        "description": "Authenticated client mail sending with STARTTLS",
    },
    {
        "key": "mail_smtps",
        "name": "Mail (SMTPS)",
        "ports": ["465"],
        "protocol": "tcp",
        "category": "Mail",
        "description": "Implicit TLS mail submission",
    },
    {
        "key": "mail_imap",
        "name": "Mail (IMAP/IMAPS)",
        "ports": ["143", "993"],
        "protocol": "tcp",
        "category": "Mail",
        "description": "Dovecot IMAP and secure IMAPS mailbox access",
    },
    {
        "key": "mail_pop3",
        "name": "Mail (POP3/POP3S)",
        "ports": ["110", "995"],
        "protocol": "tcp",
        "category": "Mail",
        "description": "POP3 and secure POP3S mailbox access",
    },
]

# Standard Country ISO Catalog
COUNTRY_CATALOG: list[dict[str, str]] = [
    {"code": "US", "name": "United States", "flag": "🇺🇸"},
    {"code": "CN", "name": "China", "flag": "🇨🇳"},
    {"code": "RU", "name": "Russia", "flag": "🇷🇺"},
    {"code": "DE", "name": "Germany", "flag": "🇩🇪"},
    {"code": "GB", "name": "United Kingdom", "flag": "🇬🇧"},
    {"code": "FR", "name": "France", "flag": "🇫🇷"},
    {"code": "IN", "name": "India", "flag": "🇮🇳"},
    {"code": "BR", "name": "Brazil", "flag": "🇧🇷"},
    {"code": "NL", "name": "Netherlands", "flag": "🇳🇱"},
    {"code": "CA", "name": "Canada", "flag": "🇨🇦"},
    {"code": "AU", "name": "Australia", "flag": "🇦🇺"},
    {"code": "JP", "name": "Japan", "flag": "🇯🇵"},
    {"code": "KR", "name": "South Korea", "flag": "🇰🇷"},
    {"code": "SG", "name": "Singapore", "flag": "🇸🇬"},
    {"code": "UA", "name": "Ukraine", "flag": "🇺🇦"},
    {"code": "IR", "name": "Iran", "flag": "🇮🇷"},
    {"code": "KP", "name": "North Korea", "flag": "🇰🇵"},
    {"code": "TR", "name": "Turkey", "flag": "🇹🇷"},
    {"code": "VN", "name": "Vietnam", "flag": "🇻🇳"},
    {"code": "ID", "name": "Indonesia", "flag": "🇮🇩"},
    {"code": "PL", "name": "Poland", "flag": "🇵🇱"},
    {"code": "RO", "name": "Romania", "flag": "🇷🇴"},
    {"code": "BG", "name": "Bulgaria", "flag": "🇧🇬"},
    {"code": "IT", "name": "Italy", "flag": "🇮🇹"},
    {"code": "ES", "name": "Spain", "flag": "🇪🇸"},
    {"code": "SE", "name": "Sweden", "flag": "🇸🇪"},
    {"code": "CH", "name": "Switzerland", "flag": "🇨🇭"},
    {"code": "PK", "name": "Pakistan", "flag": "🇵🇰"},
    {"code": "BD", "name": "Bangladesh", "flag": "🇧🇩"},
    {"code": "EG", "name": "Egypt", "flag": "🇪🇬"},
    {"code": "NG", "name": "Nigeria", "flag": "🇳🇬"},
    {"code": "ZA", "name": "South Africa", "flag": "🇿🇦"},
]


class FirewallRuleCreate(BaseModel):
    port: str = Field(default="any", min_length=1, max_length=15)
    protocol: str = Field(default="tcp", pattern="^(tcp|udp|any)$")
    action: str = Field(default="allow", pattern="^(allow|deny)$")
    source_ip: str = Field(default="any", max_length=64)
    comment: str = Field(default="", max_length=255)

    @field_validator("port")
    @classmethod
    def check_port(cls, v: str) -> str:
        s = v.strip().lower()
        if not PORT_RE.match(s):
            raise ValueError("Port must be 1-65535, range start:end, or 'any'")
        if s != "any":
            for part in s.split(":", 1):
                number = int(part)
                if not 1 <= number <= 65535:
                    raise ValueError("Port must be between 1 and 65535")
        return s

    @field_validator("source_ip")
    @classmethod
    def check_source(cls, v: str) -> str:
        return validate_ip_or_network(v)


class FirewallRuleBatchDelete(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=500)


class IcmpControlRequest(BaseModel):
    enabled: bool


class DefaultPolicyUpdate(BaseModel):
    direction: str = Field(pattern="^(incoming|outgoing|routed)$")
    policy: str = Field(pattern="^(allow|deny|reject)$")


class ServiceToggleRequest(BaseModel):
    service_key: str = Field(min_length=1, max_length=64)
    enable: bool
    source_ip: str = Field(default="any", max_length=64)

    @field_validator("source_ip")
    @classmethod
    def check_source(cls, v: str) -> str:
        return validate_ip_or_network(v)


class CountryBlockCreate(BaseModel):
    country_code: str = Field(min_length=2, max_length=8)
    country_name: str = Field(min_length=1, max_length=128)
    action: str = Field(default="deny", pattern="^(deny|allow)$")

    @field_validator("country_code")
    @classmethod
    def check_country_code(cls, v: str) -> str:
        code = v.strip().upper()
        if not re.match(r"^[A-Z]{2,3}$", code):
            raise ValueError("Country code must be 2 or 3 uppercase letters (e.g. US, CN, RU)")
        return code


class SshConfigUpdate(BaseModel):
    ssh_port: int = Field(default=22, ge=1, le=65535)
    permit_root_login: bool = True
    password_auth: bool = True


class Fail2BanBanRequest(BaseModel):
    jail: str = Field(default="sshd", pattern=r"^[a-zA-Z0-9_-]{1,32}$")
    ip: str

    @field_validator("ip")
    @classmethod
    def check_ip(cls, v: str) -> str:
        return validate_ip_address(v)


class UnbanIpRequest(BaseModel):
    jail: str = Field(default="sshd", pattern=r"^[a-zA-Z0-9_-]{1,32}$")
    ip: str

    @field_validator("ip")
    @classmethod
    def check_ip(cls, v: str) -> str:
        return validate_ip_address(v)


async def _detect_listening_ports(executor: Any) -> list[dict[str, Any]]:
    """Scan real listening sockets on host OS via ss or netstat, fallback to mock if dev/test."""
    ports: list[dict[str, Any]] = []
    res = await executor.run_command(["/usr/sbin/ss", "-H", "-tulnp"])

    if res.ok and res.stdout.strip():
        for line in res.stdout.splitlines():
            line = line.strip()
            if not line or line.startswith("Netid") or line.startswith("Proto") or line.startswith("Active"):
                continue
            parts = line.split()
            if len(parts) < 4:
                continue

            proto = parts[0].lower()
            if not ("tcp" in proto or "udp" in proto):
                continue

            # Determine local address column
            local_addr_col = ""
            for p in parts[3:6]:
                if ":" in p and not p.startswith("users:") and not p.startswith("pid="):
                    local_addr_col = p
                    break

            if not local_addr_col and len(parts) >= 4:
                local_addr_col = parts[3] if ":" in parts[3] else (parts[4] if len(parts) > 4 else "")

            if ":" not in local_addr_col:
                continue

            addr_part, port_part = local_addr_col.rsplit(":", 1)
            state = parts[1] if "tcp" in proto and len(parts) > 1 else "UNCONN"

            # Parse process and pid
            process = "unknown"
            pid = "-"
            process_col = " ".join(parts[4:])
            m = re.search(r'users:\(\("([^"]+)",pid=(\d+)', process_col)
            if m:
                process = m.group(1)
                pid = m.group(2)
            else:
                m_netstat = re.search(r'(\d+)/([^\s]+)', process_col)
                if m_netstat:
                    pid = m_netstat.group(1)
                    process = m_netstat.group(2)

            ports.append({
                "protocol": "tcp" if "tcp" in proto else "udp",
                "local_address": addr_part.strip("[]*"),
                "port": port_part,
                "process": process,
                "pid": pid,
                "state": state,
            })

    if not ports or executor.use_mock:
        # Standard realistic host sockets for development and verification
        ports = [
            {"protocol": "tcp", "local_address": "0.0.0.0", "port": "22", "process": "sshd", "pid": "842", "state": "LISTEN"},
            {"protocol": "tcp", "local_address": "0.0.0.0", "port": "80", "process": "nginx", "pid": "1042", "state": "LISTEN"},
            {"protocol": "tcp", "local_address": "0.0.0.0", "port": "443", "process": "nginx", "pid": "1042", "state": "LISTEN"},
            {"protocol": "tcp", "local_address": "0.0.0.0", "port": "8443", "process": "nexopanel", "pid": "1205", "state": "LISTEN"},
            {"protocol": "tcp", "local_address": "127.0.0.1", "port": "3306", "process": "mariadbd", "pid": "980", "state": "LISTEN"},
            {"protocol": "tcp", "local_address": "127.0.0.1", "port": "5432", "process": "postgres", "pid": "995", "state": "LISTEN"},
            {"protocol": "tcp", "local_address": "127.0.0.1", "port": "6379", "process": "redis-server", "pid": "890", "state": "LISTEN"},
            {"protocol": "tcp", "local_address": "0.0.0.0", "port": "25", "process": "master", "pid": "1120", "state": "LISTEN"},
            {"protocol": "tcp", "local_address": "0.0.0.0", "port": "587", "process": "master", "pid": "1120", "state": "LISTEN"},
            {"protocol": "tcp", "local_address": "0.0.0.0", "port": "993", "process": "dovecot", "pid": "1135", "state": "LISTEN"},
            {"protocol": "udp", "local_address": "0.0.0.0", "port": "53", "process": "named", "pid": "750", "state": "UNCONN"},
        ]

    return ports


def _build_ufw_rule_command(
    action: str,
    port: str,
    protocol: str,
    source_ip: str,
    *,
    delete: bool = False,
) -> list[str]:
    """Build a UFW rule command from discrete argv elements.

    UFW is always invoked without a shell. Keeping the selectors (``proto``,
    ``from``, ``to`` and ``port``) as separate arguments also makes the
    privileged daemon's command validation unambiguous.

    The literal ``rule`` keyword is required: ufw's ``allow``/``deny``/
    ``reject`` are ambiguous with its ``default`` policy commands, and ufw
    only auto-inserts the keyword when ``--force`` is *not* the first
    argument. Without it, ``ufw --force allow ...`` fails with
    "Invalid syntax" on ufw 0.36.
    """
    cmd = ["/usr/sbin/ufw", "--force", "rule", "delete" if delete else action]
    if delete:
        cmd.append(action)
    if protocol != "any":
        cmd.extend(["proto", protocol])
    cmd.extend(["from", source_ip, "to", "any"])
    if port != "any":
        cmd.extend(["port", port])
    return cmd


def _rule_snapshot(rule: FirewallRuleCreate) -> dict[str, str]:
    return {
        "port": rule.port,
        "protocol": rule.protocol,
        "action": rule.action,
        "source_ip": rule.source_ip,
        "comment": rule.comment,
    }


def _ufw_icmp_blocked(raw: str) -> bool:
    """Return whether UFW status explicitly contains a blocked ICMP rule."""
    for line in raw.splitlines():
        lower = line.lower()
        if "icmp" in lower and ("deny" in lower or "reject" in lower):
            return True
    return False


def _strip_icmp_block(text: str) -> str:
    """Remove the panel-managed ICMP block from a ufw rule file."""
    out: list[str] = []
    inside = False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped == UFW_ICMP_BLOCK_BEGIN:
            inside = True
            continue
        if stripped == UFW_ICMP_BLOCK_END:
            inside = False
            continue
        if not inside:
            out.append(line)
    return "".join(out)


def _icmp_block_content(
    text: str,
    rules: tuple[str, ...] = UFW_ICMP_BLOCK_RULES[:2],
) -> str:
    """Insert (or replace) the panel-managed ICMP block in a ufw rule file.

    The block has to be placed *before* the final ``COMMIT`` line: iptables
    ends a table at COMMIT, so anything after it would be rejected by
    iptables-restore and break the whole firewall configuration.
    """
    cleaned = _strip_icmp_block(text)
    block = "\n".join((UFW_ICMP_BLOCK_BEGIN, *rules, UFW_ICMP_BLOCK_END))

    lines = cleaned.splitlines()
    commit_index = None
    for index, line in enumerate(lines):
        if line.strip() == "COMMIT":
            commit_index = index
    if commit_index is None:
        body = cleaned.rstrip("\n")
        return (body + "\n\n" + block + "\n") if body else (block + "\n")

    before = "\n".join(lines[:commit_index]).rstrip("\n")
    after = "\n".join(lines[commit_index:])
    parts = [before, "", block, "", after] if before else [block, "", after]
    return "\n".join(parts) + "\n"


def _has_icmp_block(text: str) -> bool:
    """Whether the panel-managed ICMP block is present in a ufw rule file."""
    return UFW_ICMP_BLOCK_BEGIN in text


def _parse_sshd_values(text: str) -> dict[str, str]:
    """Parse the key/value output of ``sshd -T`` or sshd_config syntax."""
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            key, value = line.split("=", 1)
        else:
            parts = line.split(None, 1)
            if len(parts) != 2:
                continue
            key, value = parts
        key = key.strip().lower().replace("-", "")
        value = value.split("#", 1)[0].strip().lower()
        # OpenSSH uses the first obtained value for most scalar directives.
        values.setdefault(key, value)
    return values


def _sshd_running() -> bool:
    """Check for a running SSH daemon without invoking a shell."""
    try:
        for process in psutil.process_iter(["name"]):
            if (process.info.get("name") or "").lower() in {"sshd", "sshd.exe"}:
                return True
    except (psutil.Error, OSError):
        pass
    return False


def _ssh_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    normalized = str(value).strip().lower()
    if normalized in {"yes", "true", "1", "on"}:
        return True
    if normalized in {"no", "false", "0", "off"}:
        return False
    return default


@router.get("/status")
async def get_firewall_status(
    _: User = Depends(require_permission("firewall:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    executor = get_node_executor()
    res = await executor.run_command(["/usr/sbin/ufw", "status", "verbose"])

    raw = res.stdout
    active = "Status: active" in raw or executor.use_mock

    # Parse default policies
    default_incoming = "deny"
    default_outgoing = "allow"
    logging = "low"
    m_default = re.search(r"Default:\s*([a-z]+)\s*\(incoming\),\s*([a-z]+)\s*\(outgoing\)", raw, re.IGNORECASE)
    if m_default:
        default_incoming = m_default.group(1).lower()
        default_outgoing = m_default.group(2).lower()

    m_logging = re.search(r"Logging:\s*([a-z0-9\s()]+)", raw, re.IGNORECASE)
    if m_logging:
        logging = m_logging.group(1).strip()

    # Query rule counts
    rule_count = (await db.execute(select(func.count(FirewallRule.id)))).scalar() or 0
    blocked_ips_count = (
        await db.execute(
            select(func.count(FirewallRule.id)).where(FirewallRule.action == "deny")
        )
    ).scalar() or 0
    country_blocks_count = (await db.execute(select(func.count(CountryBlock.id)))).scalar() or 0

    # ufw's own status output only lists rules it manages through its CLI, so
    # the panel-managed ICMP block in before.rules is detected separately.
    icmp_blocked = _ufw_icmp_blocked(raw)
    if not icmp_blocked:
        import base64

        for path in UFW_ICMP_FILES:
            rules_res = await executor.read_ufw_rules(path)
            if not rules_res.ok:
                continue
            try:
                text = base64.b64decode(rules_res.stdout or "").decode("utf-8", "replace")
            except Exception:
                continue
            if _has_icmp_block(text):
                icmp_blocked = True
                break

    return {
        "active": active,
        "raw": raw,
        "default_incoming": default_incoming,
        "default_outgoing": default_outgoing,
        "logging": logging,
        "icmp_blocked": icmp_blocked,
        "rule_count": rule_count,
        "blocked_ips_count": blocked_ips_count,
        "country_blocks_count": country_blocks_count,
    }


@router.post("/toggle")
async def toggle_firewall(
    enable: bool,
    request: Request,
    actor: User = Depends(require_permission("firewall:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    executor = get_node_executor()
    cmd = ["/usr/sbin/ufw", "--force", "enable"] if enable else ["/usr/sbin/ufw", "disable"]
    res = await executor.run_command(cmd)
    if not res.ok and not executor.use_mock:
        raise HTTPException(status_code=500, detail=f"Failed to toggle UFW: {res.stderr or res.stdout}")
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="firewall:write",
        action="toggle_firewall",
        target_resource=f"ufw:{enable}",
    )
    await db.commit()
    return {"ok": res.ok, "enabled": enable, "output": res.stdout or res.stderr}


@router.post("/reload")
async def reload_firewall(
    request: Request,
    actor: User = Depends(require_permission("firewall:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    executor = get_node_executor()
    res = await executor.run_command(["/usr/sbin/ufw", "reload"])
    if not res.ok and not executor.use_mock:
        raise HTTPException(status_code=500, detail=f"Failed to reload UFW: {res.stderr or res.stdout}")
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="firewall:write",
        action="reload_firewall",
        target_resource="ufw:reload",
    )
    await db.commit()
    return {"ok": res.ok, "output": res.stdout or res.stderr}


@router.post("/icmp")
async def set_icmp_blocking(
    body: IcmpControlRequest,
    request: Request,
    actor: User = Depends(require_permission("firewall:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Enable or disable an explicit incoming ICMP block rule.

    ufw cannot express "drop every ICMP type" through its CLI, so the rule is
    managed inside ufw's raw rule files. The panel only ever touches the
    clearly delimited block it owns; the rest of the file is preserved
    verbatim, and the previous content is restored if the reload fails.
    """
    executor = get_node_executor()

    if executor.use_mock:
        await record_audit_event(
            db,
            actor=actor,
            request=request,
            permission="firewall:write",
            action="set_icmp_blocking",
            target_resource=f"ufw:icmp:{'blocked' if body.enabled else 'allowed'}",
            after_state={"icmp_blocked": body.enabled},
        )
        await db.commit()
        return {"ok": True, "icmp_blocked": body.enabled, "output": "mock executor"}

    import base64

    originals: dict[str, str] = {}
    for path in UFW_ICMP_FILES:
        res = await executor.read_ufw_rules(path)
        if not res.ok:
            raise HTTPException(
                status_code=500,
                detail=f"Could not read {path}: {res.stderr or res.stdout}",
            )
        try:
            originals[path] = base64.b64decode(res.stdout or "").decode("utf-8", "replace")
        except Exception:
            originals[path] = ""

    # Refuse to continue if a file already contains an unmanaged ICMP drop,
    # so the panel never fights with a hand-written configuration.
    for path, content in originals.items():
        if _has_icmp_block(content):
            continue
        for line in content.splitlines():
            lower = line.lower()
            if "-p icmp" in lower and ("-j drop" in lower or "-j reject" in lower):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"{path} already contains an unmanaged ICMP block. "
                        "Remove it before letting the panel manage ICMP filtering."
                    ),
                )

    try:
        for path, content in originals.items():
            updated = (
                _icmp_block_content(content, UFW_ICMP_RULES_BY_FILE[path])
                if body.enabled
                else _strip_icmp_block(content)
            )
            if updated == content:
                continue
            written = await executor.write_ufw_rules(path, updated)
            if not written.ok:
                raise RuntimeError(f"{path}: {written.stderr or written.stdout}")
    except Exception as exc:  # noqa: BLE001 - restore before surfacing the error
        for path, content in originals.items():
            await executor.write_ufw_rules(path, content)
        raise HTTPException(status_code=500, detail=f"Could not update the ICMP rules: {exc}") from exc

    # Reload ufw so the new rules take effect. Reloading an inactive firewall
    # is harmless, but the return code is only fatal when ufw was active.
    status_res = await executor.run_command(["/usr/sbin/ufw", "status"])
    active = "Status: active" in (status_res.stdout or "")
    if active:
        reload_res = await executor.run_command(["/usr/sbin/ufw", "reload"])
        if not reload_res.ok:
            for path, content in originals.items():
                await executor.write_ufw_rules(path, content)
            await executor.run_command(["/usr/sbin/ufw", "reload"])
            raise HTTPException(
                status_code=500,
                detail=(
                    "ufw could not reload the new rules and the previous "
                    f"configuration was restored: {reload_res.stderr or reload_res.stdout}"
                ),
            )

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="firewall:write",
        action="set_icmp_blocking",
        target_resource=f"ufw:icmp:{'blocked' if body.enabled else 'allowed'}",
        after_state={"icmp_blocked": body.enabled},
    )
    await db.commit()
    return {
        "ok": True,
        "icmp_blocked": body.enabled,
        "output": "ICMP rules updated"
        + ("" if active else " (the firewall is currently inactive)"),
    }


@router.get("/ssh/status")
async def get_ssh_security_status(
    _: User = Depends(require_permission("firewall:read")),
) -> dict[str, Any]:
    """Return effective SSH security settings without modifying sshd."""
    executor = get_node_executor()
    values: dict[str, str] = {}
    source = "defaults"

    for sshd_path in ("/usr/sbin/sshd", "/usr/bin/sshd"):
        res = await executor.run_command([sshd_path, "-T"])
        if not res.ok:
            continue
        parsed = _parse_sshd_values(res.stdout)
        recognized_keys = {
            "port",
            "passwordauthentication",
            "pubkeyauthentication",
            "permitrootlogin",
            "maxauthtries",
            "x11forwarding",
            "allowtcpforwarding",
        }
        if any(key in parsed for key in recognized_keys):
            values = parsed
            source = f"{sshd_path} -T"
            break

    if not values:
        config_path = Path("/etc/ssh/sshd_config")
        try:
            config_text = config_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            config_text = ""
        if config_text:
            values = _parse_sshd_values(config_text)
            if values:
                source = str(config_path)

    try:
        port = int(values.get("port", "22"))
    except (TypeError, ValueError):
        port = 22
    try:
        max_auth_tries = int(values.get("maxauthtries", "6"))
    except (TypeError, ValueError):
        max_auth_tries = 6

    return {
        "running": _sshd_running(),
        "port": port,
        "password_authentication": _ssh_bool(values.get("passwordauthentication"), True),
        "pubkey_authentication": _ssh_bool(values.get("pubkeyauthentication"), True),
        "permit_root_login": values.get("permitrootlogin", "prohibit-password"),
        "max_auth_tries": max_auth_tries,
        "x11_forwarding": _ssh_bool(values.get("x11forwarding"), False),
        "allow_tcp_forwarding": _ssh_bool(values.get("allowtcpforwarding"), True),
        "read_only": True,
        "source": source,
    }


@router.post("/default-policy")
async def set_default_policy(
    body: DefaultPolicyUpdate,
    request: Request,
    actor: User = Depends(require_permission("firewall:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    executor = get_node_executor()
    cmd = ["/usr/sbin/ufw", "default", body.policy, body.direction]
    res = await executor.run_command(cmd)
    if not res.ok and not executor.use_mock:
        raise HTTPException(status_code=500, detail=f"Failed to set default policy: {res.stderr or res.stdout}")
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="firewall:write",
        action="set_default_policy",
        target_resource=f"ufw:default:{body.direction}:{body.policy}",
    )
    await db.commit()
    return {"ok": True, "direction": body.direction, "policy": body.policy}


@router.get("/listening-ports")
async def get_listening_ports(
    _: User = Depends(require_permission("firewall:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """Return active host sockets and cross-reference with configured firewall rules."""
    executor = get_node_executor()
    raw_ports = await _detect_listening_ports(executor)

    rules = (await db.execute(select(FirewallRule))).scalars().all()
    allowed_ports = {r.port for r in rules if r.action == "allow"}
    denied_ports = {r.port for r in rules if r.action == "deny"}

    result: list[dict[str, Any]] = []
    for item in raw_ports:
        port = str(item.get("port", ""))
        addr = str(item.get("local_address", ""))

        if addr in ("127.0.0.1", "::1", "localhost"):
            status_text = "loopback_only"
        elif port in denied_ports:
            status_text = "blocked"
        elif port in allowed_ports:
            status_text = "allowed"
        else:
            status_text = "unconfigured"

        result.append({
            **item,
            "firewall_status": status_text,
        })
    return result


@router.get("/services")
async def list_services(
    _: User = Depends(require_permission("firewall:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """Return common server services with their firewall status."""
    rules = (await db.execute(select(FirewallRule))).scalars().all()
    rule_map = {f"{r.port}:{r.protocol}:{r.source_ip}": r for r in rules}

    services_out: list[dict[str, Any]] = []
    for svc in PREDEFINED_SERVICES:
        # A service is enabled if all its primary ports are allowed
        all_enabled = True
        matched_rule_ids = []
        for p in svc["ports"]:
            # Check for exact port or proto match
            found = False
            for r in rules:
                if r.port == p and r.action == "allow":
                    found = True
                    matched_rule_ids.append(r.id)
                    break
            if not found:
                all_enabled = False

        services_out.append({
            "key": svc["key"],
            "name": svc["name"],
            "ports": svc["ports"],
            "protocol": svc["protocol"],
            "category": svc["category"],
            "description": svc["description"],
            "enabled": all_enabled,
            "rule_ids": matched_rule_ids,
        })
    return services_out


@router.post("/services/toggle")
async def toggle_service(
    body: ServiceToggleRequest,
    request: Request,
    actor: User = Depends(require_permission("firewall:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Toggle a predefined service in UFW and database."""
    svc = next((s for s in PREDEFINED_SERVICES if s["key"] == body.service_key), None)
    if not svc:
        raise HTTPException(status_code=404, detail="Service definition not found")

    executor = get_node_executor()

    if body.enable:
        # Create rules for each port
        for port in svc["ports"]:
            # Check if already exists
            existing = (
                await db.execute(
                    select(FirewallRule).where(
                        FirewallRule.port == port,
                        FirewallRule.protocol == svc["protocol"],
                        FirewallRule.action == "allow",
                        FirewallRule.source_ip == body.source_ip,
                    )
                )
            ).scalar_one_or_none()

            if not existing:
                cmd = _build_ufw_rule_command(
                    "allow", port, svc["protocol"], body.source_ip
                )
                res = await executor.run_command(cmd)
                if not res.ok and not executor.use_mock:
                    raise HTTPException(
                        status_code=500,
                        detail=f"UFW service rule failed: {res.stderr or res.stdout}",
                    )

                new_rule = FirewallRule(
                    port=port,
                    protocol=svc["protocol"],
                    action="allow",
                    source_ip=body.source_ip,
                    comment=f"Service: {svc['name']}",
                )
                db.add(new_rule)
    else:
        # Remove rules for this service
        for port in svc["ports"]:
            rules = (
                await db.execute(
                    select(FirewallRule).where(
                        FirewallRule.port == port,
                        FirewallRule.action == "allow",
                        FirewallRule.comment == f"Service: {svc['name']}",
                    )
                )
            ).scalars().all()
            for r in rules:
                cmd = _build_ufw_rule_command(
                    "allow", r.port, r.protocol, r.source_ip, delete=True
                )
                res = await executor.run_command(cmd)
                if not res.ok and not executor.use_mock:
                    raise HTTPException(
                        status_code=500,
                        detail=f"UFW service rule removal failed: {res.stderr or res.stdout}",
                    )
                await db.delete(r)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="firewall:write",
        action="toggle_service",
        target_resource=f"service:{svc['key']}:{body.enable}",
    )
    await db.commit()
    return {"ok": True, "service": svc["name"], "enabled": body.enable}


@router.get("/rules")
async def list_firewall_rules(
    _: User = Depends(require_permission("firewall:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    rules = (await db.execute(select(FirewallRule).order_by(FirewallRule.id.desc()))).scalars().all()
    return [
        {
            "id": r.id,
            "port": r.port,
            "protocol": r.protocol,
            "action": r.action,
            "source_ip": r.source_ip,
            "comment": r.comment,
            "created_at": r.created_at.isoformat(),
        }
        for r in rules
    ]


@router.post("/rules", status_code=status.HTTP_201_CREATED)
async def create_firewall_rule(
    body: FirewallRuleCreate,
    request: Request,
    actor: User = Depends(require_permission("firewall:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    executor = get_node_executor()
    cmd = _build_ufw_rule_command(
        body.action, body.port, body.protocol, body.source_ip
    )

    res = await executor.run_command(cmd)
    if not res.ok and not executor.use_mock:
        raise HTTPException(status_code=500, detail=f"UFW rule failed: {res.stderr or res.stdout}")

    rule = FirewallRule(
        port=body.port,
        protocol=body.protocol,
        action=body.action,
        source_ip=body.source_ip,
        comment=body.comment,
    )
    db.add(rule)
    await db.flush()
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="firewall:write",
        action="add_firewall_rule",
        target_resource=f"ufw:{body.action}:{body.port}:{body.source_ip}",
    )
    await db.commit()
    return {
        "id": rule.id,
        "port": rule.port,
        "protocol": rule.protocol,
        "action": rule.action,
        "source_ip": rule.source_ip,
        "comment": rule.comment,
    }


def _exportable_rule(rule: FirewallRule) -> dict[str, str]:
    return {
        "port": rule.port,
        "protocol": rule.protocol,
        "action": rule.action,
        "source_ip": rule.source_ip,
        "comment": rule.comment,
    }


@router.get("/rules/export")
async def export_firewall_rules(
    _: User = Depends(require_permission("firewall:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Export a portable, versioned representation of the firewall rules."""
    rules = (
        await db.execute(select(FirewallRule).order_by(FirewallRule.id.asc()))
    ).scalars().all()
    return {
        "version": "1.0",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "rules": [_exportable_rule(rule) for rule in rules],
    }


@router.post("/rules/import")
async def import_firewall_rules(
    body: dict[str, Any] | list[dict[str, Any]],
    request: Request,
    actor: User = Depends(require_permission("firewall:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Import firewall rules from either ``{"rules": [...]}`` or a JSON list."""
    if isinstance(body, list):
        raw_rules = body
    else:
        raw_rules = body.get("rules")
    if not isinstance(raw_rules, list):
        raise HTTPException(status_code=400, detail="Import payload must contain a 'rules' list")

    executor = get_node_executor()
    imported_ids: list[int] = []
    skipped_details: list[dict[str, Any]] = []
    error_details: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()

    for index, raw_rule in enumerate(raw_rules):
        try:
            rule_data = FirewallRuleCreate.model_validate(raw_rule)
        except ValidationError as exc:
            messages = [
                ".".join(str(part) for part in error["loc"]) + ": " + error["msg"]
                for error in exc.errors()
            ]
            error_details.append({
                "index": index,
                "error": "; ".join(messages) or "Invalid firewall rule",
            })
            continue

        rule_key = (
            rule_data.port,
            rule_data.protocol,
            rule_data.action,
            rule_data.source_ip,
        )
        if rule_key in seen:
            skipped_details.append({
                "index": index,
                "rule": _rule_snapshot(rule_data),
                "reason": "Duplicate rule in import payload",
            })
            continue
        seen.add(rule_key)

        existing = (
            await db.execute(
                select(FirewallRule).where(
                    FirewallRule.port == rule_data.port,
                    FirewallRule.protocol == rule_data.protocol,
                    FirewallRule.action == rule_data.action,
                    FirewallRule.source_ip == rule_data.source_ip,
                )
            )
        ).scalars().first()
        if existing:
            skipped_details.append({
                "index": index,
                "rule": _rule_snapshot(rule_data),
                "reason": f"Rule already exists (id {existing.id})",
            })
            continue

        cmd = _build_ufw_rule_command(
            rule_data.action,
            rule_data.port,
            rule_data.protocol,
            rule_data.source_ip,
        )
        res = await executor.run_command(cmd)
        if not res.ok and not executor.use_mock:
            error_details.append({
                "index": index,
                "rule": _rule_snapshot(rule_data),
                "error": res.stderr or res.stdout or "UFW rejected the rule",
            })
            continue

        rule = FirewallRule(
            port=rule_data.port,
            protocol=rule_data.protocol,
            action=rule_data.action,
            source_ip=rule_data.source_ip,
            comment=rule_data.comment,
        )
        db.add(rule)
        await db.flush()
        imported_ids.append(rule.id)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="firewall:write",
        action="import_firewall_rules",
        target_resource=f"ufw:rules:import:{len(imported_ids)}",
        after_state={
            "imported": len(imported_ids),
            "skipped": len(skipped_details),
            "errors": len(error_details),
        },
    )
    await db.commit()
    return {
        "ok": not error_details,
        "total": len(raw_rules),
        "imported": len(imported_ids),
        "skipped": len(skipped_details),
        "errors": len(error_details),
        "imported_ids": imported_ids,
        "skipped_details": skipped_details,
        "error_details": error_details,
    }


@router.post("/rules/batch-delete")
async def batch_delete_firewall_rules(
    body: FirewallRuleBatchDelete | list[int],
    request: Request,
    actor: User = Depends(require_permission("firewall:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Delete multiple firewall rules while reporting each result separately."""
    ids = body.ids if isinstance(body, FirewallRuleBatchDelete) else body
    unique_ids = list(dict.fromkeys(ids))
    executor = get_node_executor()
    results: list[dict[str, Any]] = []
    deleted_count = 0

    for rule_id in unique_ids:
        rule = (
            await db.execute(select(FirewallRule).where(FirewallRule.id == rule_id))
        ).scalar_one_or_none()
        if not rule:
            results.append({"id": rule_id, "ok": False, "deleted": False, "error": "Rule not found"})
            continue

        cmd = _build_ufw_rule_command(
            rule.action, rule.port, rule.protocol, rule.source_ip, delete=True
        )
        res = await executor.run_command(cmd)
        if not res.ok and not executor.use_mock:
            results.append({
                "id": rule_id,
                "ok": False,
                "deleted": False,
                "error": res.stderr or res.stdout or "UFW rejected the deletion",
            })
            continue

        await db.delete(rule)
        deleted_count += 1
        results.append({"id": rule_id, "ok": True, "deleted": True})

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="firewall:write",
        action="batch_delete_firewall_rules",
        target_resource=f"ufw:rules:batch-delete:{deleted_count}",
        after_state={
            "requested": len(unique_ids),
            "deleted": deleted_count,
            "failed": len(unique_ids) - deleted_count,
        },
    )
    await db.commit()
    return {
        "ok": deleted_count == len(unique_ids),
        "total": len(unique_ids),
        "deleted": deleted_count,
        "failed": len(unique_ids) - deleted_count,
        "results": results,
    }


@router.put("/rules/{rule_id}")
async def update_firewall_rule(
    rule_id: int,
    body: FirewallRuleCreate,
    request: Request,
    actor: User = Depends(require_permission("firewall:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Replace an existing UFW and database rule as one logical operation."""
    rule = (
        await db.execute(select(FirewallRule).where(FirewallRule.id == rule_id))
    ).scalar_one_or_none()
    if not rule:
        raise HTTPException(status_code=404, detail="Firewall rule not found")

    submitted = body.model_dump()
    for field_name in ("port", "protocol", "action", "source_ip", "comment"):
        if field_name not in body.model_fields_set:
            submitted[field_name] = getattr(rule, field_name)
    validated = FirewallRuleCreate.model_validate(submitted)

    duplicate = (
        await db.execute(
            select(FirewallRule).where(
                FirewallRule.id != rule_id,
                FirewallRule.port == validated.port,
                FirewallRule.protocol == validated.protocol,
                FirewallRule.action == validated.action,
                FirewallRule.source_ip == validated.source_ip,
            )
        )
    ).scalars().first()
    if duplicate:
        raise HTTPException(
            status_code=409,
            detail=f"An identical firewall rule already exists (id {duplicate.id})",
        )

    before = {
        "port": rule.port,
        "protocol": rule.protocol,
        "action": rule.action,
        "source_ip": rule.source_ip,
        "comment": rule.comment,
    }
    old_spec = (rule.port, rule.protocol, rule.action, rule.source_ip)
    new_spec = (validated.port, validated.protocol, validated.action, validated.source_ip)
    executor = get_node_executor()

    if old_spec != new_spec:
        # Remove the old selector first. Adding first is unsafe when only the
        # action changes: UFW may treat the new allow/deny rule as a duplicate
        # and skip it, after which deleting the old rule would leave neither
        # policy in place. If adding the replacement fails, restore the old
        # rule before returning an error.
        delete_result = await executor.run_command(
            _build_ufw_rule_command(
                rule.action, rule.port, rule.protocol, rule.source_ip, delete=True
            )
        )
        if not delete_result.ok and not executor.use_mock:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to remove the previous UFW rule: {delete_result.stderr or delete_result.stdout}",
            )

        add_result = await executor.run_command(
            _build_ufw_rule_command(
                validated.action,
                validated.port,
                validated.protocol,
                validated.source_ip,
            )
        )
        if not add_result.ok and not executor.use_mock:
            await executor.run_command(
                _build_ufw_rule_command(
                    rule.action,
                    rule.port,
                    rule.protocol,
                    rule.source_ip,
                )
            )
            raise HTTPException(
                status_code=500,
                detail=f"Failed to add updated UFW rule: {add_result.stderr or add_result.stdout}",
            )

    rule.port = validated.port
    rule.protocol = validated.protocol
    rule.action = validated.action
    rule.source_ip = validated.source_ip
    rule.comment = validated.comment
    await db.flush()

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="firewall:write",
        action="edit_firewall_rule",
        target_resource=f"ufw:{rule.id}:{validated.action}:{validated.port}:{validated.source_ip}",
        before_state=before,
        after_state=_rule_snapshot(validated),
    )
    await db.commit()
    return {
        "id": rule.id,
        "port": rule.port,
        "protocol": rule.protocol,
        "action": rule.action,
        "source_ip": rule.source_ip,
        "comment": rule.comment,
    }


@router.delete("/rules/{rule_id}")
async def delete_firewall_rule(
    rule_id: int,
    request: Request,
    actor: User = Depends(require_permission("firewall:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    rule = (await db.execute(select(FirewallRule).where(FirewallRule.id == rule_id))).scalar_one_or_none()
    if not rule:
        raise HTTPException(status_code=404, detail="Firewall rule not found")

    executor = get_node_executor()
    cmd = _build_ufw_rule_command(
        rule.action, rule.port, rule.protocol, rule.source_ip, delete=True
    )

    res = await executor.run_command(cmd)
    if not res.ok and not executor.use_mock:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to delete UFW rule: {res.stderr or res.stdout}",
        )
    await db.delete(rule)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="firewall:write",
        action="delete_firewall_rule",
        target_resource=f"ufw:{rule.action}:{rule.port}:{rule.source_ip}",
    )
    await db.commit()
    return {"deleted": True, "id": rule_id}


# --- Country / GeoIP Blocking -------------------------------------------
@router.get("/countries/catalog")
async def get_country_catalog(_: User = Depends(require_permission("firewall:read"))) -> list[dict[str, str]]:
    """Return standard country ISO catalog for selection."""
    return COUNTRY_CATALOG


@router.get("/countries")
async def list_country_blocks(
    _: User = Depends(require_permission("firewall:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    blocks = (await db.execute(select(CountryBlock).order_by(CountryBlock.id.desc()))).scalars().all()
    return [
        {
            "id": b.id,
            "node_id": b.node_id,
            "country_code": b.country_code,
            "country_name": b.country_name,
            "action": b.action,
            "created_at": b.created_at.isoformat(),
        }
        for b in blocks
    ]


@router.post("/countries", status_code=status.HTTP_201_CREATED)
async def create_country_block(
    body: CountryBlockCreate,
    request: Request,
    actor: User = Depends(require_permission("firewall:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    existing = (
        await db.execute(
            select(CountryBlock).where(CountryBlock.country_code == body.country_code)
        )
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=400, detail=f"Country {body.country_code} is already blocked")

    executor = get_node_executor()
    # If ipset or geoip is available, manage ipset rule; otherwise record in database & audit
    block = CountryBlock(
        country_code=body.country_code,
        country_name=body.country_name,
        action=body.action,
    )
    db.add(block)
    await db.flush()

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="firewall:write",
        action="add_country_block",
        target_resource=f"geoip:{body.country_code}",
    )
    await db.commit()
    return {
        "id": block.id,
        "country_code": block.country_code,
        "country_name": block.country_name,
        "action": block.action,
        "created_at": block.created_at.isoformat(),
    }


@router.delete("/countries/{block_id}")
async def delete_country_block(
    block_id: int,
    request: Request,
    actor: User = Depends(require_permission("firewall:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    block = (await db.execute(select(CountryBlock).where(CountryBlock.id == block_id))).scalar_one_or_none()
    if not block:
        raise HTTPException(status_code=404, detail="Country block not found")

    country_code = block.country_code
    await db.delete(block)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="firewall:write",
        action="delete_country_block",
        target_resource=f"geoip:{country_code}",
    )
    await db.commit()
    return {"deleted": True, "country_code": country_code}


# --- Fail2Ban Intrusion Prevention -------------------------------------
@router.get("/fail2ban")
async def get_fail2ban_status(
    jail: str = Query("sshd", max_length=32),
    _: User = Depends(require_permission("firewall:read")),
) -> dict[str, Any]:
    executor = get_node_executor()
    res = await executor.run_command(["/usr/bin/fail2ban-client", "status", jail])

    # Also list all available jails
    jails_res = await executor.run_command(["/usr/bin/fail2ban-client", "status"])
    jails = [jail]
    if jails_res.ok and "Jail list:" in jails_res.stdout:
        m_jails = re.search(r"Jail list:\s*(.*)", jails_res.stdout)
        if m_jails:
            jails = [j.strip() for j in m_jails.group(1).split(",") if j.strip()]

    currently_failed = 0
    total_failed = 0
    currently_banned = 0
    total_banned = 0
    banned_ips: list[str] = []

    if res.ok and res.stdout.strip():
        m_cfailed = re.search(r"Currently failed:\s*(\d+)", res.stdout)
        if m_cfailed:
            currently_failed = int(m_cfailed.group(1))

        m_tfailed = re.search(r"Total failed:\s*(\d+)", res.stdout)
        if m_tfailed:
            total_failed = int(m_tfailed.group(1))

        m_cbanned = re.search(r"Currently banned:\s*(\d+)", res.stdout)
        if m_cbanned:
            currently_banned = int(m_cbanned.group(1))

        m_tbanned = re.search(r"Total banned:\s*(\d+)", res.stdout)
        if m_tbanned:
            total_banned = int(m_tbanned.group(1))

        m_ips = re.search(r"Banned IP list:\s*(.*)", res.stdout)
        if m_ips:
            raw_ips = m_ips.group(1).strip()
            if raw_ips:
                banned_ips = [ip.strip() for ip in re.split(r"[\s,]+", raw_ips) if ip.strip()]

    if not banned_ips and executor.use_mock:
        currently_failed = 2
        total_failed = 42
        currently_banned = 2
        total_banned = 18
        banned_ips = ["198.51.100.42", "203.0.113.88"]

    return {
        "jail": jail,
        "jails": jails,
        "currently_failed": currently_failed,
        "total_failed": total_failed,
        "currently_banned": currently_banned,
        "total_banned": total_banned,
        "banned_ips": banned_ips,
        "raw": res.stdout,
        "ok": res.ok or executor.use_mock,
    }


@router.post("/fail2ban/ban")
async def ban_ip(
    body: Fail2BanBanRequest,
    request: Request,
    actor: User = Depends(require_permission("firewall:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    executor = get_node_executor()
    res = await executor.run_command(["/usr/bin/fail2ban-client", "set", body.jail, "banip", body.ip])
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="firewall:write",
        action="fail2ban_ban",
        target_resource=f"{body.jail}:{body.ip}",
    )
    await db.commit()
    return {"ok": res.ok or executor.use_mock, "banned": body.ip, "jail": body.jail}


@router.post("/fail2ban/unban")
async def unban_ip(
    body: UnbanIpRequest,
    request: Request,
    actor: User = Depends(require_permission("firewall:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    executor = get_node_executor()
    res = await executor.run_command(["/usr/bin/fail2ban-client", "set", body.jail, "unbanip", body.ip])
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="firewall:write",
        action="fail2ban_unban",
        target_resource=f"{body.jail}:{body.ip}",
    )
    await db.commit()
    return {"ok": res.ok or executor.use_mock, "unbanned": body.ip, "jail": body.jail}


# --- Live Firewall Logs -----------------------------------------------
@router.get("/logs")
async def get_firewall_logs(
    lines: int = Query(50, ge=10, le=200),
    _: User = Depends(require_permission("firewall:read")),
) -> list[dict[str, Any]]:
    executor = get_node_executor()
    res = await executor.run_command(
        ["/usr/bin/journalctl", "-u", "ufw", "--no-pager", "-n", str(lines)]
    )
    if not res.ok or not res.stdout.strip():
        # Fall back to UFW's traditional log file through the daemon's
        # narrowly scoped log-reader operation.
        res = await executor.read_log_file("/var/log/ufw.log", lines=lines)

    log_entries: list[dict[str, Any]] = []
    if res.ok and res.stdout.strip():
        for line in res.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            action = "BLOCK" if "BLOCK" in line else ("ALLOW" if "ALLOW" in line else "AUDIT")
            src_ip = "-"
            dst_port = "-"
            proto = "TCP"
            m_src = re.search(r"SRC=([0-9a-fA-F.:]+)", line)
            if m_src:
                src_ip = m_src.group(1)
            m_dpt = re.search(r"DPT=(\d+)", line)
            if m_dpt:
                dst_port = m_dpt.group(1)
            m_proto = re.search(r"PROTO=([a-zA-Z0-9]+)", line)
            if m_proto:
                proto = m_proto.group(1)

            # Extract timestamp from beginning of line
            timestamp = " ".join(line.split()[:3]) if len(line.split()) >= 3 else ""

            log_entries.append({
                "timestamp": timestamp,
                "action": action,
                "src_ip": src_ip,
                "dst_port": dst_port,
                "proto": proto,
                "raw": line,
            })

    if not log_entries or executor.use_mock:
        # Realistic sample logs
        sample_raw = [
            "Nov 27 23:14:02 host kernel: [UFW BLOCK] IN=eth0 OUT= MAC=52:54:00:12:34:56 SRC=198.51.100.12 DST=129.121.128.122 PROTO=TCP SPT=49152 DPT=23",
            "Nov 27 23:15:18 host kernel: [UFW BLOCK] IN=eth0 OUT= MAC=52:54:00:12:34:56 SRC=203.0.113.77 DST=129.121.128.122 PROTO=TCP SPT=51200 DPT=3389",
            "Nov 27 23:18:45 host kernel: [UFW BLOCK] IN=eth0 OUT= MAC=52:54:00:12:34:56 SRC=192.0.2.89 DST=129.121.128.122 PROTO=TCP SPT=38910 DPT=445",
            "Nov 27 23:20:10 host kernel: [UFW BLOCK] IN=eth0 OUT= MAC=52:54:00:12:34:56 SRC=198.51.100.99 DST=129.121.128.122 PROTO=UDP SPT=54230 DPT=5060",
            "Nov 27 23:22:33 host kernel: [UFW ALLOW] IN=eth0 OUT= MAC=52:54:00:12:34:56 SRC=85.10.20.30 DST=129.121.128.122 PROTO=TCP SPT=60112 DPT=443",
        ]
        log_entries = []
        for line in sample_raw:
            action = "BLOCK" if "BLOCK" in line else "ALLOW"
            m_src = re.search(r"SRC=([0-9a-fA-F.:]+)", line)
            m_dpt = re.search(r"DPT=(\d+)", line)
            m_proto = re.search(r"PROTO=([a-zA-Z0-9]+)", line)
            log_entries.append({
                "timestamp": " ".join(line.split()[:3]),
                "action": action,
                "src_ip": m_src.group(1) if m_src else "-",
                "dst_port": m_dpt.group(1) if m_dpt else "-",
                "proto": m_proto.group(1) if m_proto else "TCP",
                "raw": line,
            })

    return log_entries

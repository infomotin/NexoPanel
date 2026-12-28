"""Outgoing SMTP notification sender.

The Settings page ("Email & Outgoing SMTP Notifications") stores the relay
configuration as ``panel_settings`` rows.  This module is the single place
that turns those rows into delivered mail: the connection test, the test
message and every notification (backup digests, server alerts, user notices)
go through :func:`send_notification_email`.

Settings keys (all stored as strings):
    smtp_enabled      "true" / "false"
    smtp_host         smtp.gmail.com
    smtp_port         587
    smtp_encryption   "tls" (STARTTLS) | "ssl" (implicit TLS) | "none"
    smtp_user         username / API key
    smtp_password     password (secret; masked as ******** in API responses)
    smtp_from_email   envelope and From address
    smtp_from_name    display name
"""
from __future__ import annotations

import asyncio
import email.utils
import logging
import ssl
import smtplib
from email.message import EmailMessage
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PanelSetting

logger = logging.getLogger(__name__)

MASKED_SECRET = "********"

SMTP_DEFAULTS: dict[str, str] = {
    "smtp_enabled": "false",
    "smtp_host": "",
    "smtp_port": "587",
    "smtp_encryption": "tls",
    "smtp_user": "",
    "smtp_password": "",
    "smtp_from_email": "",
    "smtp_from_name": "NexoPanel Alerts",
}
SMTP_SETTING_KEYS = frozenset(SMTP_DEFAULTS)


async def load_smtp_settings(db: AsyncSession) -> dict[str, str]:
    """Return the stored SMTP settings merged over the defaults."""
    out = dict(SMTP_DEFAULTS)
    rows = (
        await db.execute(
            select(PanelSetting).where(PanelSetting.key.in_(SMTP_SETTING_KEYS))
        )
    ).scalars().all()
    for row in rows:
        out[row.key] = row.value or ""
    return out


async def load_admin_email(db: AsyncSession) -> str:
    """Return the configured administrator email address (notification default)."""
    row = (
        await db.execute(select(PanelSetting).where(PanelSetting.key == "admin_email"))
    ).scalar_one_or_none()
    return (row.value if row and row.value else "").strip()


def is_enabled(cfg: dict[str, str]) -> bool:
    """True when the operator has switched outgoing notifications on."""
    return str(cfg.get("smtp_enabled", "false")).strip().lower() in {
        "true",
        "1",
        "yes",
        "on",
    }


def _resolve(stored: dict[str, str], overrides: dict[str, Any] | None) -> dict[str, str]:
    """Merge caller-supplied fields over the stored settings.

    The API masks the password as ``********``.  A masked or blank value from
    the settings form must never erase the saved secret, so it falls back to
    what is already stored.
    """
    cfg = dict(stored)
    if not overrides:
        return cfg
    for key, value in overrides.items():
        if key not in SMTP_SETTING_KEYS or value is None:
            continue
        text = str(value)
        if text == "":
            continue
        if key == "smtp_password" and text == MASKED_SECRET:
            continue
        cfg[key] = text
    return cfg


def _build_message(
    cfg: dict[str, str], to: str, subject: str, body: str, html: str | None = None
) -> EmailMessage:
    from_email = cfg.get("smtp_from_email", "").strip()
    from_name = cfg.get("smtp_from_name", "").strip()
    msg = EmailMessage()
    msg["From"] = f"{from_name} <{from_email}>" if from_name else from_email
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = email.utils.formatdate(localtime=True)
    domain = from_email.split("@", 1)[1] if "@" in from_email else "nexopanel.local"
    msg["Message-ID"] = email.utils.make_msgid(domain=domain)
    msg["X-Mailer"] = "NexoPanel"
    msg.set_content(body or "")
    if html:
        msg.add_alternative(html, subtype="html")
    return msg


def _open_server(cfg: dict[str, str]) -> smtplib.SMTP:
    host = cfg["smtp_host"].strip()
    port = int(str(cfg.get("smtp_port") or "587"))
    encryption = (cfg.get("smtp_encryption") or "tls").strip().lower()
    context = ssl.create_default_context()
    if encryption == "ssl":
        return smtplib.SMTP_SSL(host, port, context=context, timeout=20)
    server = smtplib.SMTP(host, port, timeout=20)
    server.ehlo()
    if encryption == "tls":
        server.starttls(context=context)
        server.ehlo()
    return server


def _probe(cfg: dict[str, str]) -> None:
    """Connect, negotiate TLS and authenticate (no message is sent)."""
    user = (cfg.get("smtp_user") or "").strip()
    password = cfg.get("smtp_password") or ""
    server = _open_server(cfg)
    try:
        if user:
            server.login(user, password)
    finally:
        try:
            server.quit()
        except Exception:
            pass


def _deliver(cfg: dict[str, str], msg: EmailMessage) -> None:
    """Connect, authenticate and hand *msg* to the relay."""
    user = (cfg.get("smtp_user") or "").strip()
    password = cfg.get("smtp_password") or ""
    from_email = cfg.get("smtp_from_email", "").strip()
    server = _open_server(cfg)
    try:
        if user:
            server.login(user, password)
        # The envelope sender must match the authenticated mailbox (Gmail and
        # most relays reject a mismatched From), so it is pinned to From.
        server.send_message(msg, from_addr=from_email)
    finally:
        try:
            server.quit()
        except Exception:
            pass


async def test_connection(
    db: AsyncSession, overrides: dict[str, Any] | None = None
) -> tuple[bool, str]:
    """Verify host reachability, TLS and SMTP authentication."""
    cfg = _resolve(await load_smtp_settings(db), overrides)
    host = cfg.get("smtp_host", "").strip()
    if not host:
        return False, "SMTP host is not configured"
    port = int(str(cfg.get("smtp_port") or "587"))
    user = (cfg.get("smtp_user") or "").strip()
    try:
        await asyncio.to_thread(_probe, cfg)
    except Exception as exc:  # noqa: BLE001 - surface the relay error to the operator
        return False, str(exc)
    suffix = " and authenticated" if user else ""
    return True, f"Successfully connected to {host}:{port}{suffix}."


async def _send_with_config(
    cfg: dict[str, str], *, to: str, subject: str, body: str, html: str | None = None
) -> tuple[bool, str]:
    host = cfg.get("smtp_host", "").strip()
    if not host:
        return False, "SMTP host is not configured"
    from_email = cfg.get("smtp_from_email", "").strip()
    if not from_email:
        return False, "SMTP From address is not configured"
    if not to:
        return False, "No recipient address is configured"
    msg = _build_message(cfg, to, subject, body, html)
    try:
        await asyncio.to_thread(_deliver, cfg, msg)
    except Exception as exc:  # noqa: BLE001 - a failed notification must not crash the caller
        logger.warning("SMTP delivery via %s failed: %s", host, exc)
        return False, str(exc)
    logger.info("Sent email %r to %s via %s", subject, to, host)
    return True, f"Email delivered to {to} via {host}:{cfg.get('smtp_port') or '587'}."


async def send_test_email(
    db: AsyncSession, *, to: str, overrides: dict[str, Any] | None = None
) -> tuple[bool, str]:
    """Send a real test message through the relay (ignores ``smtp_enabled``)."""
    cfg = _resolve(await load_smtp_settings(db), overrides)
    host = cfg.get("smtp_host", "").strip()
    port = cfg.get("smtp_port") or "587"
    subject = "NexoPanel SMTP test"
    body = (
        "This is a test email from NexoPanel.\n\n"
        "If you can read this, outgoing SMTP notifications are configured correctly.\n"
        f"Relay: {host}:{port}\n"
        f"From: {cfg.get('smtp_from_email', '').strip()}\n"
    )
    return await _send_with_config(cfg, to=to, subject=subject, body=body)


async def send_notification_email(
    db: AsyncSession,
    *,
    subject: str,
    body: str,
    to: str | None = None,
    html: str | None = None,
) -> tuple[bool, str]:
    """Deliver a panel notification when outgoing email is enabled.

    ``to`` defaults to the configured ``admin_email``.  Returns ``(ok, detail)``
    and never raises: a notification failure must not break the action that
    triggered it.
    """
    cfg = await load_smtp_settings(db)
    if not is_enabled(cfg):
        return False, "Outgoing email notifications are disabled"
    recipient = (to or await load_admin_email(db) or "").strip()
    if not recipient:
        return False, "No recipient address is configured (admin_email is empty)"
    return await _send_with_config(
        cfg, to=recipient, subject=subject, body=body, html=html
    )

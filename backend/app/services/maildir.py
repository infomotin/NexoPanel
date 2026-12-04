"""Maildir storage helpers for managed mailboxes.

The control plane stores virtual mailboxes as Maildir trees below
``/var/mail/vhosts/<domain>/<local-part>/Maildir``.  This module contains the
pure parsing and path-validation logic; privileged filesystem operations are
delegated to the node executor so the unprivileged API worker never needs
access to mailbox contents.
"""
from __future__ import annotations

import hashlib
import re
from datetime import timezone
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

MAILBOX_ROOT = Path("/var/mail/vhosts")
MAILDIR_DIRECTORY = "Maildir"
MAX_MESSAGE_BYTES = 5 * 1024 * 1024
MAX_BODY_CHARACTERS = 250_000

# Dovecot's conventional Maildir subfolder names.
FOLDER_DIRECTORIES: dict[str, str] = {
    "INBOX": "",
    "SENT": ".Sent",
    "DRAFTS": ".Drafts",
    "TRASH": ".Trash",
    "JUNK": ".Junk",
    "ARCHIVE": ".Archive",
}
FOLDER_ALIASES: dict[str, str] = {
    "INBOX": "INBOX",
    "SENT": "SENT",
    "SENT MESSAGES": "SENT",
    "DRAFTS": "DRAFTS",
    "TRASH": "TRASH",
    "DELETED": "TRASH",
    "JUNK": "JUNK",
    "SPAM": "JUNK",
    "ARCHIVE": "ARCHIVE",
}
FOLDER_ORDER: tuple[str, ...] = ("INBOX", "SENT", "DRAFTS", "TRASH", "JUNK", "ARCHIVE")

_LOCAL_PART_RE = re.compile(r"^[a-zA-Z0-9._+-]{1,64}$")
_DOMAIN_RE = re.compile(
    r"^(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}$"
)


class _HTMLTextExtractor(HTMLParser):
    """Small, dependency-free HTML-to-text converter for message previews."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style", "head", "title"}:
            self._ignored_depth += 1
        elif tag.lower() in {"br", "p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "head", "title"} and self._ignored_depth:
            self._ignored_depth -= 1
        elif tag.lower() in {"p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._ignored_depth:
            self.parts.append(data)

    def text(self) -> str:
        return "".join(self.parts)


def normalize_folder(folder: str | None) -> str:
    """Return a canonical supported folder name or raise ``ValueError``."""
    raw = (folder or "INBOX").strip()
    canonical = FOLDER_ALIASES.get(raw.upper())
    if not canonical:
        raise ValueError(f"Unsupported mailbox folder: {folder!r}")
    return canonical


def mailbox_home(email: str) -> Path:
    """Build the managed mailbox home from a validated email address."""
    if email.count("@") != 1:
        raise ValueError(f"Invalid mailbox address: {email!r}")
    local_part, domain = email.lower().split("@", 1)
    if not _LOCAL_PART_RE.fullmatch(local_part) or not _DOMAIN_RE.fullmatch(domain):
        raise ValueError(f"Invalid mailbox address: {email!r}")
    return MAILBOX_ROOT / domain / local_part


def folder_path(home: Path, folder: str) -> Path:
    """Return the Maildir path for a canonical folder."""
    canonical = normalize_folder(folder)
    root = home / MAILDIR_DIRECTORY
    directory = FOLDER_DIRECTORIES[canonical]
    return root if not directory else root / directory


def message_id(folder: str, filename: str) -> str:
    """Return an opaque, stable identifier for a Maildir message."""
    canonical = normalize_folder(folder)
    digest = hashlib.sha256(f"{canonical}\0{filename}".encode("utf-8")).hexdigest()
    return digest[:32]


def maildir_flags(filename: str) -> tuple[str, str]:
    """Split a Maildir filename into its unique name and information flags."""
    if ":2," in filename:
        unique, flags = filename.split(":2,", 1)
        return unique, flags
    return filename, ""


def is_seen(bucket: str, filename: str) -> bool:
    """Maildir ``new`` messages are unread; ``cur`` is read once flagged S."""
    _, flags = maildir_flags(filename)
    return bucket == "cur" and "S" in flags.upper()


def seen_filename(filename: str) -> str:
    """Return a Maildir filename with the standard ``S`` (seen) flag."""
    unique, flags = maildir_flags(filename)
    normalized = "".join(ch for ch in flags.upper() if ch.isalpha())
    if "S" not in normalized:
        normalized += "S"
    return f"{unique}:2,{normalized}"


def unflagged_filename(filename: str) -> str:
    """Return the unique Maildir filename without information flags."""
    return maildir_flags(filename)[0]


def _decode_header(value: Any) -> str:
    if value is None:
        return ""
    try:
        return str(value)
    except Exception:
        return ""


def _message_date(raw_date: str) -> str | None:
    if not raw_date:
        return None
    try:
        parsed = parsedate_to_datetime(raw_date)
    except (TypeError, ValueError, OverflowError):
        return raw_date
    if parsed is None:
        return raw_date
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.isoformat()


def _html_to_text(value: str) -> str:
    parser = _HTMLTextExtractor()
    try:
        parser.feed(value)
        parser.close()
    except Exception:
        return value
    return parser.text()


def parse_message(raw: bytes) -> dict[str, Any]:
    """Parse a raw RFC 5322 message into safe, JSON-serializable fields."""
    if len(raw) > MAX_MESSAGE_BYTES:
        raise ValueError("Mail message exceeds the 5 MB inline limit")
    try:
        message = BytesParser(policy=policy.default).parsebytes(raw)
    except Exception:
        message = BytesParser(policy=policy.compat32).parsebytes(raw)

    plain_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[dict[str, Any]] = []
    try:
        parts = message.walk()
    except Exception:
        parts = []

    for part in parts:
        try:
            disposition = str(part.get("Content-Disposition", "")).lower()
            filename = part.get_filename()
            content_type = part.get_content_type()
            if filename or "attachment" in disposition:
                payload = part.get_payload(decode=True) or b""
                attachments.append(
                    {
                        "filename": str(filename or "attachment"),
                        "content_type": str(content_type or "application/octet-stream"),
                        "size": len(payload),
                    }
                )
                continue
            if content_type == "text/plain":
                content = part.get_content()
                if isinstance(content, str):
                    plain_parts.append(content)
            elif content_type == "text/html":
                content = part.get_content()
                if isinstance(content, str):
                    html_parts.append(content)
        except Exception:
            continue

    body = "\n".join(plain_parts).strip()
    if not body and html_parts:
        body = _html_to_text("\n".join(html_parts)).strip()
    body = body[:MAX_BODY_CHARACTERS]
    preview = " ".join(body.split())[:240]

    subject = _decode_header(message.get("Subject")) or "(no subject)"
    sender = _decode_header(message.get("From")) or "(unknown sender)"
    recipient = _decode_header(message.get("To")) or ""
    cc = _decode_header(message.get("Cc")) or ""
    reply_to = _decode_header(message.get("Reply-To")) or ""
    raw_date = _decode_header(message.get("Date"))

    return {
        "subject": subject,
        "from": sender,
        "to": recipient,
        "cc": cc,
        "reply_to": reply_to,
        "date": _message_date(raw_date),
        "raw_date": raw_date,
        "message_id": _decode_header(message.get("Message-ID")),
        "body": body,
        "preview": preview,
        "attachments": attachments,
        "has_attachments": bool(attachments),
        "size": len(raw),
    }

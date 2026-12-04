"""Tests for the Maildir parsing helpers and mailbox inbox API."""
from __future__ import annotations

from pathlib import Path

from httpx import AsyncClient

from app.services.executor import ExecutionResult
from app.services.maildir import (
    folder_path,
    is_seen,
    mailbox_home,
    message_id,
    normalize_folder,
    parse_message,
    seen_filename,
)


def test_maildir_folder_and_flag_helpers() -> None:
    assert normalize_folder("sent messages") == "SENT"
    assert normalize_folder("Deleted") == "TRASH"
    assert is_seen("new", "message-id") is False
    assert is_seen("cur", "message-id:2,S") is True
    assert seen_filename("message-id") == "message-id:2,S"
    assert seen_filename("message-id:2,RS") == "message-id:2,RS"

    home = mailbox_home("alice@example.com")
    assert home == Path("/var/mail/vhosts/example.com/alice")
    assert folder_path(home, "INBOX") == home / "Maildir"
    assert folder_path(home, "TRASH") == home / "Maildir" / ".Trash"


def test_parse_message_exposes_safe_plain_content_and_metadata() -> None:
    raw = (
        b"From: Alice <alice@example.com>\r\n"
        b"To: bob@example.com\r\n"
        b"Subject: Safe message\r\n"
        b"Date: Sat, 05 Dec 2026 10:30:00 +0000\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n"
        b"\r\n"
        b"<html><body><script>alert('xss')</script>"
        b"<p>Hello <strong>safe</strong> world</p></body></html>\r\n"
    )
    parsed = parse_message(raw)

    assert parsed["subject"] == "Safe message"
    assert parsed["from"] == "Alice <alice@example.com>"
    assert parsed["to"] == "bob@example.com"
    assert "Hello safe world" in parsed["body"]
    assert "<script" not in parsed["body"]
    assert "alert(" not in parsed["body"]
    assert parsed["has_attachments"] is False


class _MaildirExecutor:
    """Small in-memory executor used to exercise the privileged API contract."""

    use_mock = True

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.mtimes: dict[str, float] = {}

    async def list_maildir_files(self, path: str) -> list[dict[str, object]]:
        root = Path(path)
        entries: list[dict[str, object]] = []
        for file_path, data in self.files.items():
            candidate = Path(file_path)
            if candidate.parent.parent != root:
                continue
            bucket = candidate.parent.name
            if bucket not in {"cur", "new"}:
                continue
            entries.append(
                {
                    "bucket": bucket,
                    "filename": candidate.name,
                    "size": len(data),
                    "mtime": self.mtimes.get(file_path, 1.0),
                }
            )
        return sorted(entries, key=lambda entry: str(entry["filename"]))

    async def read_maildir_file(self, path: str, max_bytes: int = 5 * 1024 * 1024) -> bytes:
        return self.files[path][:max_bytes]

    async def move_maildir_file(self, source: str, destination: str) -> ExecutionResult:
        if source not in self.files:
            return ExecutionResult(returncode=1, stdout="", stderr="not found")
        self.files[destination] = self.files.pop(source)
        self.mtimes[destination] = self.mtimes.pop(source, 2.0)
        return ExecutionResult(returncode=0, stdout="moved", stderr="")

    async def delete_maildir_file(self, path: str) -> ExecutionResult:
        self.files.pop(path, None)
        return ExecutionResult(returncode=0, stdout="removed", stderr="")


async def test_mailbox_inbox_list_read_trash_and_restore(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
) -> None:
    domain = await client.post(
        "/api/v1/mail/domains",
        headers=admin_headers,
        json={"domain": "inbox.example.com"},
    )
    assert domain.status_code == 201
    domain_id = domain.json()["id"]

    mailbox = await client.post(
        "/api/v1/mail/mailboxes",
        headers=admin_headers,
        json={
            "mail_domain_id": domain_id,
            "local_part": "hello",
            "password": "MailPassword123!",
        },
    )
    assert mailbox.status_code == 201
    mailbox_id = mailbox.json()["id"]

    from app.api.v1 import mail as mail_module

    executor = _MaildirExecutor()
    monkeypatch.setattr(mail_module, "get_node_executor", lambda: executor)

    root = Path("/var/mail/vhosts/inbox.example.com/hello/Maildir")
    message_path = root / "new" / "message-001"
    executor.files[str(message_path)] = (
        b"From: sender@example.com\r\n"
        b"To: hello@inbox.example.com\r\n"
        b"Subject: Inbox test\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n"
        b"\r\n"
        b"Maildir inbox body\r\n"
    )
    executor.mtimes[str(message_path)] = 10.0

    folders = await client.get(
        f"/api/v1/mail/mailboxes/{mailbox_id}/folders", headers=admin_headers
    )
    assert folders.status_code == 200
    inbox = next(folder for folder in folders.json() if folder["name"] == "INBOX")
    assert inbox["count"] == 1
    assert inbox["unread"] == 1

    listing = await client.get(
        f"/api/v1/mail/mailboxes/{mailbox_id}/messages",
        headers=admin_headers,
        params={"folder": "INBOX", "search": "Inbox"},
    )
    assert listing.status_code == 200
    payload = listing.json()
    assert payload["total"] == 1
    item = payload["items"][0]
    assert item["subject"] == "Inbox test"
    assert item["is_read"] is False
    assert "Maildir inbox body" in item["preview"]

    message = await client.get(
        f"/api/v1/mail/mailboxes/{mailbox_id}/messages/{item['id']}",
        headers=admin_headers,
        params={"folder": "INBOX"},
    )
    assert message.status_code == 200
    assert message.json()["body"].strip() == "Maildir inbox body"

    marked = await client.post(
        f"/api/v1/mail/mailboxes/{mailbox_id}/messages/{item['id']}/read",
        headers=admin_headers,
        params={"folder": "INBOX"},
    )
    assert marked.status_code == 200
    assert marked.json()["is_read"] is True

    refreshed = await client.get(
        f"/api/v1/mail/mailboxes/{mailbox_id}/messages",
        headers=admin_headers,
        params={"folder": "INBOX"},
    )
    read_item = refreshed.json()["items"][0]
    assert read_item["is_read"] is True

    trashed = await client.delete(
        f"/api/v1/mail/mailboxes/{mailbox_id}/messages/{read_item['id']}",
        headers=admin_headers,
        params={"folder": "INBOX"},
    )
    assert trashed.status_code == 200
    assert trashed.json()["moved_to"] == "TRASH"

    trash_listing = await client.get(
        f"/api/v1/mail/mailboxes/{mailbox_id}/messages",
        headers=admin_headers,
        params={"folder": "TRASH"},
    )
    trash_item = trash_listing.json()["items"][0]
    assert trash_item["id"] == trashed.json()["new_id"]

    restored = await client.post(
        f"/api/v1/mail/mailboxes/{mailbox_id}/messages/{trash_item['id']}/restore",
        headers=admin_headers,
    )
    assert restored.status_code == 200
    assert restored.json()["folder"] == "INBOX"
    assert any(path.startswith(str(root / "new")) for path in executor.files)


def test_message_identifier_is_folder_scoped() -> None:
    assert message_id("INBOX", "message-001") != message_id("TRASH", "message-001")


def test_managed_postfix_block_preserves_existing_configuration() -> None:
    from app.api.v1.mail import POSTFIX_MANAGED_BLOCK, _upsert_managed_block

    original = (
        "myhostname = mail.example.com\n"
        "smtpd_recipient_restrictions = permit_mynetworks, reject_unauth_destination\n"
    )
    updated = _upsert_managed_block(
        original,
        POSTFIX_MANAGED_BLOCK,
        "virtual_mailbox_base = /var/mail/vhosts",
    )

    assert "myhostname = mail.example.com" in updated
    assert "smtpd_recipient_restrictions" in updated
    assert "# BEGIN NexoPanel Virtual Mail" in updated
    assert "virtual_mailbox_base = /var/mail/vhosts" in updated

    # Applying the update again replaces the managed block without duplicating it.
    updated_again = _upsert_managed_block(
        updated,
        POSTFIX_MANAGED_BLOCK,
        "virtual_mailbox_base = /var/mail/vhosts",
    )
    assert updated_again.count("# BEGIN NexoPanel Virtual Mail") == 1


def test_daemon_mail_config_read_is_restricted_to_main_cf() -> None:
    from daemon.nexopanel_daemon import MAIL_CONFIG_FILES

    assert MAIL_CONFIG_FILES == ("/etc/postfix/main.cf",)


def test_managed_dovecot_config_enables_postfix_lmtp_delivery() -> None:
    from app.api.v1.mail import _dovecot_config_content

    config = _dovecot_config_content()

    assert "lmtp = yes" in config
    assert "path = /var/spool/postfix/private/dovecot-lmtp" in config
    assert "passwd_file_path = /etc/dovecot/users" in config
    assert "protocol lmtp {\n  auth_username_format = %{user}\n}" in config


def test_managed_postfix_block_uses_numeric_virtual_identity_maps() -> None:
    from app.api.v1.mail import _postfix_managed_block_content

    block = _postfix_managed_block_content(1234, 5678)

    assert "virtual_uid_maps = static:1234" in block
    assert "virtual_gid_maps = static:5678" in block
    assert "virtual_mailbox_uid" not in block
    assert "virtual_mailbox_gid" not in block

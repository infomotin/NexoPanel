"""Regression tests for JWT signing-key consistency and test-state isolation.

These cover a production incident: a test run created
``/var/lib/nexopanel/jwt.key`` containing a key derived from the *test*
master key, owned by root with 0600 permissions. The API worker runs as the
unprivileged ``nexopanel`` user and could not read that file, so it silently
fell back to a master-key-derived signing key. The two processes therefore
disagreed on the signing key and every session token minted by one side was
rejected by the other with a 401.

The invariant these tests protect: **the persisted signing key file must
always contain exactly the key that the code derives**, and the test suite
must never write into the live panel's state directory.
"""
from __future__ import annotations

import hashlib
import stat
from pathlib import Path

import pytest

from app.core import security
from app.core.config import settings


@pytest.fixture
def isolated_key_dir(tmp_path, monkeypatch):
    """Point the signing-key lookup at a throwaway directory.

    Without this the hard-coded `/var/lib/nexopanel/jwt.key` candidate on
    the live host would be picked up and short-circuit the write path.
    """
    monkeypatch.setattr(settings, "DATABASE_PATH", tmp_path / "panel.db")
    monkeypatch.setattr(settings, "MASTER_KEY_PATH", tmp_path / "master.key")
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", None)
    monkeypatch.setattr(
        security,
        "_jwt_key_candidates",
        lambda: [tmp_path / "jwt.key"],
    )
    return tmp_path


def test_test_suite_does_not_use_production_state_directory():
    """The test suite must never point at the live panel's data directory."""
    live_dirs = {
        Path("/var/lib/nexopanel").resolve(),
        Path("/etc/nexopanel").resolve(),
    }
    assert settings.DATABASE_PATH.parent.resolve() not in live_dirs
    assert settings.MASTER_KEY_PATH.parent.resolve() not in live_dirs
    # The state directory must be a throwaway one, not the production path.
    assert str(settings.DATABASE_PATH).startswith("/tmp/")


def test_signing_key_is_persisted_verbatim(isolated_key_dir):
    """The file on disk must contain exactly the key the code returns.

    If these ever diverge, a process that can read the file and a process
    that cannot will compute two different signing keys.
    """
    key_file = isolated_key_dir / "jwt.key"
    key_file.unlink(missing_ok=True)

    derived = security._get_jwt_signing_key()

    assert key_file.exists(), "the signing key must be persisted"
    assert key_file.read_text("utf-8").strip() == derived
    assert len(derived) >= 16


def test_signing_key_is_stable_across_calls(isolated_key_dir):
    """Repeated calls must return the same key, and never rewrite the file."""
    key_file = isolated_key_dir / "jwt.key"
    key_file.unlink(missing_ok=True)

    first = security._get_jwt_signing_key()
    stat_before = key_file.stat()
    second = security._get_jwt_signing_key()

    assert first == second
    assert key_file.stat().st_mtime_ns == stat_before.st_mtime_ns, (
        "an existing signing key file must never be overwritten"
    )


def test_signing_key_survives_master_key_rotation(isolated_key_dir, monkeypatch):
    """A persisted key must keep working after the master key changes.

    This is the reason the key is persisted at all: rotating the Fernet
    master key must not invalidate every outstanding session token.
    """
    key_file = isolated_key_dir / "jwt.key"
    key_file.unlink(missing_ok=True)

    original = security._get_jwt_signing_key()

    # Simulate a master-key rotation.
    new_master = isolated_key_dir / "master.key"
    new_master.write_bytes(b"rotated-master-key-material")
    monkeypatch.setattr(security.secret_manager, "_key_path", new_master)

    assert security._get_jwt_signing_key() == original


def test_unreadable_key_file_is_not_selected(isolated_key_dir, monkeypatch):
    """A key file we cannot open must be skipped, not selected.

    Previously the candidate was chosen on existence alone; the subsequent
    read failed, and the caller fell through to a *different* derived key.
    """
    unreadable = isolated_key_dir / "jwt.key"
    unreadable.write_text("x" * 64, encoding="utf-8")

    real_open = Path.open

    def fake_open(self, *args, **kwargs):
        if self == unreadable:
            raise PermissionError(13, "Permission denied")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fake_open)

    assert security._get_persistent_jwt_key_file() is None


def test_derived_key_matches_master_key_material(isolated_key_dir, monkeypatch):
    """The derived key must be a pure function of the master key material."""
    # The key file takes precedence over the key file path, so the env var
    # must be cleared for the key *path* to be the source of truth.
    monkeypatch.delenv("NEXOPANEL_MASTER_KEY", raising=False)

    master = isolated_key_dir / "master.key"
    master.write_bytes(b"unit-test-master-key")
    monkeypatch.setattr(security.secret_manager, "_key_path", master)

    expected = hashlib.sha256(b"unit-test-master-key" + b":jwt").hexdigest()
    assert security._get_jwt_signing_key() == expected


def test_env_master_key_takes_precedence_over_key_file(isolated_key_dir, monkeypatch):
    """`NEXOPANEL_MASTER_KEY` must win over the configured key file path."""
    monkeypatch.setenv("NEXOPANEL_MASTER_KEY", "env-supplied-master-key")
    master = isolated_key_dir / "master.key"
    master.write_bytes(b"file-supplied-master-key")
    monkeypatch.setattr(security.secret_manager, "_key_path", master)

    expected = hashlib.sha256(b"env-supplied-master-key" + b":jwt").hexdigest()
    assert security._get_jwt_signing_key() == expected


def test_explicit_jwt_secret_takes_precedence(isolated_key_dir, monkeypatch):
    """An explicitly configured secret must win over any persisted file."""
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "an-explicitly-configured-secret")

    assert security._get_jwt_signing_key() == "an-explicitly-configured-secret"


def test_key_file_is_created_with_owner_only_permissions(isolated_key_dir):
    """The persisted key must not be world- or group-readable."""
    key_file = isolated_key_dir / "jwt.key"
    key_file.unlink(missing_ok=True)

    security._get_jwt_signing_key()

    assert key_file.exists()
    mode = key_file.stat().st_mode & 0o777
    assert mode == 0o600, f"expected 0600, got {oct(mode)}"
    # os.open honours the mode only if the file did not already exist.
    assert not (mode & (stat.S_IRGRP | stat.S_IROTH))

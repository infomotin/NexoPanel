"""Pytest async configuration and isolated test fixtures for NexoPanel."""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

# Configure test environment before importing app modules
os.environ["NEXOPANEL_ENVIRONMENT"] = "testing"
os.environ["NEXOPANEL_SKIP_OS_CHECK"] = "true"
os.environ["NEXOPANEL_DAEMON_USE_MOCK_EXECUTOR"] = "true"
os.environ["NEXOPANEL_DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["NEXOPANEL_MASTER_KEY"] = "ZmDfcTF7_60GrrY167zsiPd67pEvs0aGOv2oasOM1Pg="
os.environ["NEXOPANEL_DNS_LIVE_CHECK_ENABLED"] = "false"
os.environ["NEXOPANEL_UPDATE_CHECK_ENABLED"] = "false"
# The local llama.cpp engine is a host-level service. The test suite must not
# depend on whether the machine running it happens to have one installed, so
# it is switched off; the tests that exercise the engine enable it explicitly.
os.environ["NEXOPANEL_LOCAL_ENGINE_ENABLED"] = "false"
# The same applies to the OpenCode CLI agent.
os.environ["NEXOPANEL_AGENT_ENGINE_ENABLED"] = "false"

# Point every filesystem-backed path at a throwaway directory.
#
# Without this, importing the app during a test run created
# `/var/lib/nexopanel/jwt.key` (because `settings.DATABASE_PATH.parent` is
# used to locate the persistent JWT signing key) containing a key derived
# from the *test* master key above. The service, running as the unprivileged
# `nexopanel` user, could not read that root-owned file and therefore fell
# back to a master-key-derived signing key - so every session token minted
# against the two different keys was rejected with a 401.
#
# Isolating the state directory keeps the test suite from mutating the
# live panel's data or key directories at all.
_TEST_STATE_DIR = Path(tempfile.mkdtemp(prefix="nexopanel-test-state-"))
os.environ["NEXOPANEL_DATABASE_PATH"] = str(_TEST_STATE_DIR / "panel.db")
os.environ["NEXOPANEL_MASTER_KEY_PATH"] = str(_TEST_STATE_DIR / "master.key")
# Scheduled task scripts must never be written into the live panel's script
# directory while the test suite runs.
os.environ["NEXOPANEL_CRON_SCRIPT_DIR"] = str(_TEST_STATE_DIR / "cron-scripts")

from app.core.config import settings
from app.db.bootstrap import seed_defaults
from app.db.session import Base, create_engine_and_session, get_db
from app.main import app


@pytest.fixture(scope="session", autouse=True)
def _cleanup_test_state_dir():
    """Remove the throwaway state directory once the session is over."""
    yield
    shutil.rmtree(_TEST_STATE_DIR, ignore_errors=True)


@pytest_asyncio.fixture
async def test_app(tmp_path: Path):
    settings.WEB_ROOT_BASE = tmp_path / "www"
    settings.BACKUP_DIR = tmp_path / "backups"
    settings.DEPLOYMENT_WORKSPACE_DIR = tmp_path / "deployments"
    settings.DEPLOYMENT_LOG_DIR = tmp_path / "deployment-logs"
    settings.ALLOWED_FILE_ROOTS = [str(tmp_path / "www"), str(tmp_path / "backups")]
    settings.WEB_ROOT_BASE.mkdir(parents=True, exist_ok=True)
    settings.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    settings.DEPLOYMENT_WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    settings.DEPLOYMENT_LOG_DIR.mkdir(parents=True, exist_ok=True)

    engine, session_factory = create_engine_and_session("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with session_factory() as db:
        await seed_defaults(db, initial_admin_password="TestAdminPassword123!")

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    yield app
    app.dependency_overrides.clear()
    await engine.dispose()


@pytest_asyncio.fixture
async def client(test_app):
    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


@pytest_asyncio.fixture
async def admin_headers(client: AsyncClient) -> dict[str, str]:
    resp = await client.post("/api/v1/auth/login", json={"username": "admin", "password": "TestAdminPassword123!"})
    assert resp.status_code == 200
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}

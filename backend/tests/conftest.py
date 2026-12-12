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
from app.services import ai_opencode


@pytest.fixture(scope="session", autouse=True)
def _cleanup_test_state_dir():
    """Remove the throwaway state directory once the session is over."""
    yield
    shutil.rmtree(_TEST_STATE_DIR, ignore_errors=True)


@pytest.fixture(scope="session", autouse=True)
def _isolate_agent_files(tmp_path_factory):
    """Keep the test suite away from the live OpenCode configuration.

    The agent configuration and the environment file of the agent live in the
    state directory of the panel.  A test that writes them would change the
    configuration of the running agent - the model of the agent would be
    replaced by a model of the test, for example.  The paths are therefore
    pointed at a throwaway directory for the whole session; the tests that
    need their own files replace them again with their own fixture.
    """
    directory = tmp_path_factory.mktemp("agent")
    config_file = directory / "opencode.json"
    env_file = directory / "agent.env"
    previous_config = ai_opencode.AGENT_CONFIG_FILE
    previous_env = ai_opencode.AGENT_ENV_FILE
    ai_opencode.AGENT_CONFIG_FILE = config_file
    ai_opencode.AGENT_ENV_FILE = env_file
    try:
        from daemon import nexopanel_daemon

        previous_daemon_env = nexopanel_daemon.AGENT_ENV_FILE
        nexopanel_daemon.AGENT_ENV_FILE = env_file
    except Exception:  # noqa: BLE001 - the daemon is optional in a test run
        previous_daemon_env = None
    try:
        yield
    finally:
        ai_opencode.AGENT_CONFIG_FILE = previous_config
        ai_opencode.AGENT_ENV_FILE = previous_env
        if previous_daemon_env is not None:
            from daemon import nexopanel_daemon

            nexopanel_daemon.AGENT_ENV_FILE = previous_daemon_env


@pytest_asyncio.fixture
async def test_app(tmp_path: Path):
    settings.WEB_ROOT_BASE = tmp_path / "www"
    settings.BACKUP_DIR = tmp_path / "backups"
    settings.DEPLOYMENT_WORKSPACE_DIR = tmp_path / "deployments"
    settings.DEPLOYMENT_LOG_DIR = tmp_path / "deployment-logs"
    settings.HOSTING_SITE_STAGING_DIR = tmp_path / "site-staging"
    settings.AI_ATTACHMENT_DIR = tmp_path / "ai-attachments"
    settings.ALLOWED_FILE_ROOTS = [str(tmp_path / "www"), str(tmp_path / "backups")]
    settings.WEB_ROOT_BASE.mkdir(parents=True, exist_ok=True)
    settings.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    settings.DEPLOYMENT_WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    settings.DEPLOYMENT_LOG_DIR.mkdir(parents=True, exist_ok=True)
    settings.HOSTING_SITE_STAGING_DIR.mkdir(parents=True, exist_ok=True)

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

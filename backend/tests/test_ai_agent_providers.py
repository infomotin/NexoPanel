"""Tests for the OpenCode provider connectivity and the direct CLI access.

The feature connects a model provider to the OpenCode coding agent with an
API key and lets the operator run the OpenCode CLI directly from the panel.
The tests cover the catalogue, the agent configuration, the working
directories and the API surface.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from httpx import AsyncClient

from app.services import ai_agent_providers, ai_opencode, ai_providers


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------
@pytest.fixture
def agent_files(tmp_path, monkeypatch):
    """An isolated agent configuration and environment file."""
    config_file = tmp_path / "agent" / "opencode.json"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(
        json.dumps(
            {
                "$schema": "https://opencode.ai/config.json",
                "model": "nexopanel-local/local-model",
                "default_agent": "build",
                "providers": {
                    "nexopanel-local": {
                        "name": "NexoPanel Local (llama.cpp)",
                        "package": "@opencode/ai/providers/openai-compatible",
                        "settings": {
                            "baseURL": "http://127.0.0.1:8091/v1",
                            "apiKey": "{env:LLM_API_KEY}",
                        },
                        "models": {
                            "local-model": {
                                "name": "local-model",
                                "modelID": "local-model",
                                "capabilities": {"tools": True},
                                "limit": {"context": 16384, "output": 4096},
                            }
                        },
                    }
                },
                "permissions": [],
            }
        ),
        encoding="utf-8",
    )
    env_file = tmp_path / "agent.env"
    env_file.write_text(
        "OPENCODE_SERVER_PASSWORD=secret\nOPENCODE_HOST=127.0.0.1\nOPENCODE_PORT=4097\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ai_opencode, "AGENT_CONFIG_FILE", config_file)
    monkeypatch.setattr(ai_opencode, "AGENT_ENV_FILE", env_file)
    return {"config": config_file, "env": env_file}


@pytest.fixture
def workspaces(tmp_path, monkeypatch):
    """An isolated agent workspace and deployment workspace."""
    workspace = tmp_path / "workspace"
    deployments = tmp_path / "deployments"
    workspace.mkdir(parents=True, exist_ok=True)
    deployments.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(ai_agent_providers, "AGENT_WORKSPACE_DIR", workspace)
    monkeypatch.setattr(
        ai_agent_providers.settings, "DEPLOYMENT_WORKSPACE_DIR", deployments
    )
    return {"workspace": workspace, "deployments": deployments}


class _RecordingExecutor:
    """An executor that records the environment writes of the agent.

    It mimics the privileged daemon: the values are written into the agent's
    environment file, exactly like the daemon does it on the host.
    """

    def __init__(self, env_file: Path | None = None, ok: bool = True) -> None:
        self.ok = ok
        self.env_file = env_file
        self.writes: list[tuple[dict[str, str], list[str]]] = []
        self.commands: list[list[str]] = []

    async def write_agent_env(self, values, remove=None):
        from app.services.executor import ExecutionResult

        self.writes.append((dict(values or {}), list(remove or [])))
        if self.env_file is not None and self.ok:
            lines = [
                line
                for line in self.env_file.read_text(encoding="utf-8").splitlines()
                if not any(
                    line.startswith(f"{key}=") for key in list(remove or []) + list(values or {})
                )
            ]
            lines.extend(f"{key}={value}" for key, value in (values or {}).items())
            self.env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return ExecutionResult(
            returncode=0 if self.ok else 1,
            stdout="written",
            stderr="" if self.ok else "denied",
        )

    async def run_command(self, argv, timeout=60):
        from app.services.executor import ExecutionResult

        self.commands.append(list(argv))
        return ExecutionResult(returncode=0, stdout="", stderr="")


# --------------------------------------------------------------------------
# The catalogue
# --------------------------------------------------------------------------
def test_catalogue_contains_the_requested_gateways():
    ids = {preset.id for preset in ai_providers.PROVIDER_PRESETS}
    for expected in (
        "opencode",
        "openrouter",
        "nvidia",
        "openai",
        "deepseek",
        "moonshot",
        "siliconflow",
        "dashscope",
        "zhipu",
        "groq",
        "mistral",
        "together",
        "cerebras",
        "gemini",
        "xai",
        "github",
        "ollama",
    ):
        assert expected in ids, expected


def test_catalogue_entries_carry_a_base_url_and_models():
    for preset in ai_providers.PROVIDER_PRESETS:
        payload = preset.payload()
        assert payload["env_name"].startswith("NEXOPANEL_AGENT_PROVIDER_")
        assert payload["agent_provider_id"] == preset.id
        if preset.id == "custom":
            # The custom preset has no endpoint of its own.
            continue
        assert preset.base_url.startswith("https://") or preset.base_url.startswith(
            "http://"
        )
        assert preset.models


def test_catalogue_marks_the_free_and_chinese_gateways():
    by_id = {preset.id: preset for preset in ai_providers.PROVIDER_PRESETS}
    assert "free" in by_id["openrouter"].tags
    assert "free" in by_id["nvidia"].tags
    assert "china" in by_id["deepseek"].tags
    assert "china" in by_id["siliconflow"].tags
    assert "china" in by_id["dashscope"].tags
    assert "china" in by_id["zhipu"].tags


def test_build_opencode_provider_never_writes_the_key():
    preset = ai_providers.find_preset("openrouter")
    assert preset is not None
    entry = ai_providers.build_opencode_provider(preset)
    settings_block = entry["settings"]
    assert settings_block["baseURL"] == "https://openrouter.ai/api/v1"
    assert settings_block["apiKey"] == "{env:NEXOPANEL_AGENT_PROVIDER_OPENROUTER_API_KEY}"
    # The key itself is never part of the entry.
    assert "sk-or" not in json.dumps(entry)
    assert "deepseek/deepseek-chat" in entry["models"]
    assert entry["models"]["deepseek/deepseek-chat"]["capabilities"]["tools"] is True


def test_build_opencode_provider_rejects_an_unsafe_base_url():
    preset = ai_providers.find_preset("openai")
    assert preset is not None
    with pytest.raises(ai_providers.ProviderPresetError):
        ai_providers.build_opencode_provider(preset, base_url="file:///etc/passwd")
    with pytest.raises(ai_providers.ProviderPresetError):
        ai_providers.build_opencode_provider(preset, base_url="https://host/?x=1")


def test_normalise_models_rejects_an_invalid_model_id():
    with pytest.raises(ai_providers.ProviderPresetError):
        ai_providers.normalise_models(["ok-model", "bad model; rm -rf /"])
    assert ai_providers.normalise_models(["a", "a", "b"]) == ["a", "b"]


def test_agent_model_reference_uses_the_provider_prefix():
    assert (
        ai_providers.agent_model_reference("openrouter", "deepseek/deepseek-chat")
        == "openrouter/deepseek/deepseek-chat"
    )
    with pytest.raises(ai_providers.ProviderPresetError):
        ai_providers.agent_model_reference("openrouter", "")


# --------------------------------------------------------------------------
# The agent configuration
# --------------------------------------------------------------------------
def test_set_and_remove_agent_provider(agent_files):
    preset = ai_providers.find_preset("nvidia")
    assert preset is not None
    entry = ai_providers.build_opencode_provider(preset)
    assert ai_opencode.set_agent_provider("nvidia", entry) is True

    config = json.loads(agent_files["config"].read_text(encoding="utf-8"))
    assert "nvidia" in config["providers"]
    # The local provider is never replaced.
    assert "nexopanel-local" in config["providers"]
    assert config["providers"]["nexopanel-local"]["settings"]["apiKey"] == "{env:LLM_API_KEY}"

    connected = ai_opencode.connected_providers()
    assert [item["provider_id"] for item in connected] == ["nvidia"]
    assert connected[0]["env_name"] == "NEXOPANEL_AGENT_PROVIDER_NVIDIA_API_KEY"

    assert ai_opencode.remove_agent_provider("nvidia") is True
    config = json.loads(agent_files["config"].read_text(encoding="utf-8"))
    assert "nvidia" not in config["providers"]
    assert ai_opencode.remove_agent_provider("nvidia") is False


def test_cli_argv_uses_a_private_server():
    assert ai_opencode.cli_argv("models") == ["models", "--standalone"]
    assert ai_opencode.cli_argv("version") == ["--version"]
    argv = ai_opencode.cli_argv("run", model="openrouter/deepseek/deepseek-chat")
    assert argv[:2] == ["run", "--standalone"]
    assert "--model" in argv
    with pytest.raises(ai_opencode.AgentError):
        ai_opencode.cli_argv("rm")


def test_strip_ansi_removes_the_colour_codes():
    assert ai_opencode.strip_ansi("\x1b[93mhello\x1b[0m") == "hello"


def test_split_model_reference_separates_the_provider():
    assert ai_opencode.split_model_reference("openrouter/deepseek/deepseek-chat") == (
        "openrouter",
        "deepseek/deepseek-chat",
    )
    assert ai_opencode.split_model_reference("local-model") == (
        ai_opencode.LOCAL_PROVIDER_ID,
        "local-model",
    )
    assert ai_opencode.split_model_reference("") == (ai_opencode.LOCAL_PROVIDER_ID, "")


def test_validate_model_reference_rejects_a_broken_reference():
    assert (
        ai_providers.validate_model_reference("openrouter/deepseek/deepseek-chat")
        == "openrouter/deepseek/deepseek-chat"
    )
    with pytest.raises(ai_providers.ProviderPresetError):
        ai_providers.validate_model_reference("openrouter")
    with pytest.raises(ai_providers.ProviderPresetError):
        ai_providers.validate_model_reference("open router/model")


@pytest.mark.asyncio
async def test_create_session_uses_the_provider_of_the_model(monkeypatch):
    captured: dict = {}

    async def fake_post(path, payload, timeout=60.0):
        captured["path"] = path
        captured["payload"] = payload
        return {"id": "session-1"}

    monkeypatch.setattr(ai_opencode, "_post", fake_post)
    session_id = await ai_opencode.create_session(
        title="Test",
        model="openrouter/deepseek/deepseek-chat",
        working_dir="/var/lib/nexopanel/workspace",
    )
    assert session_id == "session-1"
    assert captured["payload"]["model"] == {
        "providerID": "openrouter",
        "id": "deepseek/deepseek-chat",
    }


@pytest.mark.asyncio
async def test_the_agent_model_can_be_changed(client: AsyncClient, admin_headers):
    resp = await client.put(
        "/api/v1/ai/agent",
        headers=admin_headers,
        json={"model": "openrouter/deepseek/deepseek-chat"},
    )
    assert resp.status_code == 200
    assert resp.json()["agent_model"] == "openrouter/deepseek/deepseek-chat"

    invalid = await client.put(
        "/api/v1/ai/agent", headers=admin_headers, json={"model": "openrouter"}
    )
    assert invalid.status_code == 400


# --------------------------------------------------------------------------
# The working directories
# --------------------------------------------------------------------------
def test_validate_working_directory_accepts_the_managed_roots(workspaces):
    workspace = workspaces["workspace"]
    resolved = ai_agent_providers.validate_working_directory(str(workspace))
    assert resolved == workspace.resolve()

    deployment = workspaces["deployments"] / "deployment-1" / "source"
    deployment.mkdir(parents=True)
    resolved = ai_agent_providers.validate_working_directory(str(deployment))
    assert resolved == deployment.resolve()


def test_validate_working_directory_refuses_everything_else(workspaces, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    with pytest.raises(ai_agent_providers.AgentProviderError):
        ai_agent_providers.validate_working_directory(str(outside))
    with pytest.raises(ai_agent_providers.AgentProviderError):
        ai_agent_providers.validate_working_directory("relative/path")
    with pytest.raises(ai_agent_providers.AgentProviderError):
        ai_agent_providers.validate_working_directory(str(workspaces["workspace"] / "missing"))


def test_validate_working_directory_refuses_a_symlink_escape(workspaces, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    link = workspaces["workspace"] / "escape"
    link.symlink_to(outside)
    with pytest.raises(ai_agent_providers.AgentProviderError):
        ai_agent_providers.validate_working_directory(str(link))


# --------------------------------------------------------------------------
# API: the catalogue
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_preset_endpoint_requires_authentication(client: AsyncClient):
    assert (await client.get("/api/v1/ai/providers/presets")).status_code == 401


@pytest.mark.asyncio
async def test_preset_endpoint_lists_the_catalogue(client: AsyncClient, admin_headers):
    resp = await client.get("/api/v1/ai/providers/presets", headers=admin_headers)
    assert resp.status_code == 200
    ids = {preset["id"] for preset in resp.json()["presets"]}
    assert {"opencode", "openrouter", "nvidia", "openai"} <= ids


# --------------------------------------------------------------------------
# API: connecting a provider
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_connect_and_disconnect_a_provider(
    client: AsyncClient, admin_headers, agent_files, workspaces, monkeypatch
):
    executor = _RecordingExecutor(env_file=agent_files["env"])
    monkeypatch.setattr(
        "app.services.executor.get_node_executor", lambda *args, **kwargs: executor
    )
    monkeypatch.setattr("app.api.v1.ai.get_node_executor", lambda *args, **kwargs: executor)

    created = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={
            "name": "OpenRouter Main",
            "kind": "openai",
            "api_key": "sk-or-v1-secret",
            "base_url": "https://openrouter.ai/api/v1",
            "default_model": "deepseek/deepseek-chat",
            "models": ["deepseek/deepseek-chat"],
        },
    )
    assert created.status_code == 200
    provider_id = created.json()["id"]
    assert created.json()["agent"]["agent_provider_id"] == ""

    connected = await client.post(
        f"/api/v1/ai/providers/{provider_id}/agent/connect",
        headers=admin_headers,
        json={"preset_id": "openrouter", "api_key": "sk-or-v1-secret"},
    )
    assert connected.status_code == 200
    body = connected.json()
    assert body["provider"]["agent"]["preset_id"] == "openrouter"
    assert body["provider"]["agent"]["agent_provider_id"] == "openrouter"
    assert body["provider"]["agent"]["env_name"] == (
        "NEXOPANEL_AGENT_PROVIDER_OPENROUTER_API_KEY"
    )

    # The key was handed to the daemon for the agent's environment file.
    assert executor.writes
    values, removals = executor.writes[-1]
    assert values == {"NEXOPANEL_AGENT_PROVIDER_OPENROUTER_API_KEY": "sk-or-v1-secret"}
    assert removals == []

    # The agent configuration references the variable, never the key.
    config = json.loads(agent_files["config"].read_text(encoding="utf-8"))
    entry = config["providers"]["openrouter"]
    assert entry["settings"]["apiKey"] == (
        "{env:NEXOPANEL_AGENT_PROVIDER_OPENROUTER_API_KEY}"
    )
    assert "sk-or-v1-secret" not in json.dumps(config)

    # The agent service was restarted so it picks the key up.
    assert ["/bin/systemctl", "restart", "nexopanel-opencode.service"] in executor.commands

    listed = await client.get("/api/v1/ai/agent/providers", headers=admin_headers)
    assert listed.status_code == 200
    assert [item["preset_id"] for item in listed.json()["providers"]] == ["openrouter"]

    disconnected = await client.post(
        f"/api/v1/ai/providers/{provider_id}/agent/disconnect",
        headers=admin_headers,
    )
    assert disconnected.status_code == 200
    assert disconnected.json()["provider"]["agent"]["agent_provider_id"] == ""
    values, removals = executor.writes[-1]
    assert removals == ["NEXOPANEL_AGENT_PROVIDER_OPENROUTER_API_KEY"]
    config = json.loads(agent_files["config"].read_text(encoding="utf-8"))
    assert "openrouter" not in config["providers"]


@pytest.mark.asyncio
async def test_connect_rejects_an_unknown_preset(client: AsyncClient, admin_headers):
    created = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={"name": "Unknown", "kind": "openai", "api_key": "secret"},
    )
    provider_id = created.json()["id"]
    resp = await client.post(
        f"/api/v1/ai/providers/{provider_id}/agent/connect",
        headers=admin_headers,
        json={"preset_id": "does-not-exist"},
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_connect_requires_an_api_key(client: AsyncClient, admin_headers):
    created = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={"name": "No key", "kind": "openai"},
    )
    provider_id = created.json()["id"]
    resp = await client.post(
        f"/api/v1/ai/providers/{provider_id}/agent/connect",
        headers=admin_headers,
        json={"preset_id": "openrouter"},
    )
    assert resp.status_code == 422
    assert "API key" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_agent_provider_endpoints_require_authentication(client: AsyncClient):
    assert (await client.get("/api/v1/ai/agent/providers")).status_code == 401
    assert (await client.get("/api/v1/ai/agent/cli")).status_code == 401
    assert (await client.get("/api/v1/ai/agent/workspaces")).status_code == 401
    assert (await client.post("/api/v1/ai/agent/cli/run", json={})).status_code == 401
    assert (
        await client.post("/api/v1/ai/providers/1/agent/connect", json={"preset_id": "openai"})
    ).status_code == 401
    assert (await client.post("/api/v1/ai/providers/1/agent/disconnect")).status_code == 401


# --------------------------------------------------------------------------
# The privileged daemon
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_daemon_writes_and_removes_the_provider_keys(tmp_path, monkeypatch):
    from daemon import nexopanel_daemon

    env_file = tmp_path / "agent.env"
    env_file.write_text(
        "OPENCODE_SERVER_PASSWORD=secret\nOPENCODE_HOST=127.0.0.1\n", encoding="utf-8"
    )
    monkeypatch.setattr(nexopanel_daemon, "AGENT_ENV_FILE", env_file)

    result = await nexopanel_daemon.handle_request(
        {
            "op": "write_agent_env",
            "values": {"NEXOPANEL_AGENT_PROVIDER_OPENROUTER_API_KEY": "sk-or-v1-key"},
        }
    )
    assert result["returncode"] == 0
    content = env_file.read_text(encoding="utf-8")
    assert "NEXOPANEL_AGENT_PROVIDER_OPENROUTER_API_KEY=sk-or-v1-key" in content
    # The password of the agent server is never touched.
    assert "OPENCODE_SERVER_PASSWORD=secret" in content
    assert "OPENCODE_HOST=127.0.0.1" in content

    removed = await nexopanel_daemon.handle_request(
        {
            "op": "write_agent_env",
            "values": {},
            "remove": ["NEXOPANEL_AGENT_PROVIDER_OPENROUTER_API_KEY"],
        }
    )
    assert removed["returncode"] == 0
    assert "NEXOPANEL_AGENT_PROVIDER_OPENROUTER_API_KEY" not in env_file.read_text(
        encoding="utf-8"
    )


@pytest.mark.asyncio
async def test_daemon_refuses_a_foreign_environment_key(tmp_path, monkeypatch):
    from daemon import nexopanel_daemon

    env_file = tmp_path / "agent.env"
    env_file.write_text("OPENCODE_SERVER_PASSWORD=secret\n", encoding="utf-8")
    monkeypatch.setattr(nexopanel_daemon, "AGENT_ENV_FILE", env_file)

    result = await nexopanel_daemon.handle_request(
        {"op": "write_agent_env", "values": {"OPENCODE_SERVER_PASSWORD": "hijacked"}}
    )
    assert result["returncode"] == 126
    assert "OPENCODE_SERVER_PASSWORD=secret" in env_file.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_daemon_refuses_a_broken_environment_value(tmp_path, monkeypatch):
    from daemon import nexopanel_daemon

    env_file = tmp_path / "agent.env"
    env_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(nexopanel_daemon, "AGENT_ENV_FILE", env_file)

    result = await nexopanel_daemon.handle_request(
        {
            "op": "write_agent_env",
            "values": {"NEXOPANEL_AGENT_PROVIDER_OPENAI_API_KEY": "key\nINJECTED=1"},
        }
    )
    assert result["returncode"] == 126
    assert env_file.read_text(encoding="utf-8") == ""


def test_the_daemon_quotes_a_complex_environment_value():
    from daemon.nexopanel_daemon import _quote_env_value

    assert _quote_env_value("sk-or-v1-abc") == "sk-or-v1-abc"
    assert _quote_env_value("a b") == '"a b"'
    assert _quote_env_value('a"b') == '"a\\"b"'


def test_the_panel_reads_a_quoted_environment_value(tmp_path, monkeypatch):
    env_file = tmp_path / "agent.env"
    env_file.write_text(
        'NEXOPANEL_AGENT_PROVIDER_OPENAI_API_KEY="a b"\n', encoding="utf-8"
    )
    monkeypatch.setattr(ai_opencode, "AGENT_ENV_FILE", env_file)
    values = ai_opencode.read_agent_env()
    assert values["NEXOPANEL_AGENT_PROVIDER_OPENAI_API_KEY"] == "a b"

# --------------------------------------------------------------------------
# API: the CLI
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_cli_endpoint_describes_the_installation(
    client: AsyncClient, admin_headers, agent_files
):
    resp = await client.get("/api/v1/ai/agent/cli", headers=admin_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["binary"] == str(ai_opencode.AGENT_BINARY)
    assert "models" in body["commands"]
    assert body["workspaces"]
    assert body["model"] == "nexopanel-local/local-model"


@pytest.mark.asyncio
async def test_cli_run_refuses_a_working_directory_outside_the_roots(
    client: AsyncClient, admin_headers, workspaces, tmp_path
):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    resp = await client.post(
        "/api/v1/ai/agent/cli/run",
        headers=admin_headers,
        json={"command": "models", "working_dir": str(outside)},
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_cli_run_refuses_an_unknown_command(
    client: AsyncClient, admin_headers, workspaces
):
    resp = await client.post(
        "/api/v1/ai/agent/cli/run",
        headers=admin_headers,
        json={
            "command": "rm",
            "working_dir": str(workspaces["workspace"]),
        },
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_cli_run_executes_the_command(
    client: AsyncClient, admin_headers, workspaces, monkeypatch
):
    calls: list[dict] = []

    async def fake_run_cli(**kwargs):
        calls.append(kwargs)
        return {
            "command": kwargs["command"],
            "argv": ["models", "--standalone"],
            "working_dir": kwargs["working_dir"],
            "returncode": 0,
            "output": "openrouter/deepseek/deepseek-chat",
            "elapsed_seconds": 0.1,
        }

    monkeypatch.setattr(ai_opencode, "run_cli", fake_run_cli)

    resp = await client.post(
        "/api/v1/ai/agent/cli/run",
        headers=admin_headers,
        json={
            "command": "models",
            "working_dir": str(workspaces["workspace"]),
        },
    )
    assert resp.status_code == 200
    assert resp.json()["returncode"] == 0
    assert calls and calls[0]["command"] == "models"
    assert calls[0]["working_dir"] == str(workspaces["workspace"].resolve())


@pytest.mark.asyncio
async def test_cli_run_refuses_a_model_of_an_unknown_provider(
    client: AsyncClient, admin_headers, workspaces
):
    resp = await client.post(
        "/api/v1/ai/agent/cli/run",
        headers=admin_headers,
        json={
            "command": "run",
            "prompt": "hello",
            "model": "evil/model",
            "working_dir": str(workspaces["workspace"]),
        },
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_workspaces_endpoint_lists_the_deployment_sources(
    client: AsyncClient, test_app, admin_headers, workspaces
):
    source = workspaces["deployments"] / "ingest-1" / "source"
    source.mkdir(parents=True)

    from app.db.models import Deployment
    from app.db.session import get_db

    # The deployment row is created through the session factory of the test
    # application.
    session_context = test_app.dependency_overrides[get_db]()
    session = await session_context.__anext__()
    try:
        session.add(
            Deployment(
                name="Demo",
                domain="demo.example.com",
                source_type="archive",
                source_path=str(source),
            )
        )
        await session.commit()
    finally:
        await session_context.aclose()

    resp = await client.get("/api/v1/ai/agent/workspaces", headers=admin_headers)
    assert resp.status_code == 200
    entries = resp.json()["workspaces"]
    assert entries[0]["kind"] == "workspace"
    deployment_entries = [entry for entry in entries if entry["kind"] == "deployment"]
    assert deployment_entries
    assert deployment_entries[0]["path"] == str(source)
    assert deployment_entries[0]["exists"] is True

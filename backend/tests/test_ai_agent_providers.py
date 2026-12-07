"""Tests for the OpenCode provider connectivity and the direct CLI access.

The feature connects a model provider to the OpenCode coding agent with an
API key and lets the operator run the OpenCode CLI directly from the panel.
The tests cover the catalogue, the agent configuration, the working
directories and the API surface.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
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
    """An isolated agent, deployment and application workspace."""
    workspace = tmp_path / "workspace"
    deployments = tmp_path / "deployments"
    hosted = tmp_path / "hosted-apps"
    web = tmp_path / "web-apps"
    workspace.mkdir(parents=True, exist_ok=True)
    deployments.mkdir(parents=True, exist_ok=True)
    hosted.mkdir(parents=True, exist_ok=True)
    web.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(ai_agent_providers, "AGENT_WORKSPACE_DIR", workspace)
    monkeypatch.setattr(
        ai_agent_providers.settings, "DEPLOYMENT_WORKSPACE_DIR", deployments
    )
    monkeypatch.setattr(ai_agent_providers.settings, "HOSTING_APP_ROOT", hosted)
    monkeypatch.setattr(ai_agent_providers.settings, "WEB_ROOT_BASE", web)
    return {
        "workspace": workspace,
        "deployments": deployments,
        "hosted": hosted,
        "web": web,
    }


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

        # The privileged daemon only manages the provider keys of the agent
        # environment. The test executor follows the same rule.
        for key in list(values or {}) + list(remove or []):
            if not re.fullmatch(r"NEXOPANEL_AGENT_PROVIDER_[A-Z0-9_]{1,48}", key):
                return ExecutionResult(
                    returncode=126,
                    stdout="",
                    stderr=f"Unsupported environment key: {key}",
                )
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
    # Removing an entry that is already absent is a successful no-op.
    assert ai_opencode.remove_agent_provider("nvidia") is True


def test_cli_argv_uses_a_private_server():
    assert ai_opencode.cli_argv("models") == ["models", "--standalone"]
    assert ai_opencode.cli_argv("version") == ["--version"]
    argv = ai_opencode.cli_argv("run", model="openrouter/deepseek/deepseek-chat")
    assert argv[:2] == ["run", "--standalone"]
    assert "--model" in argv
    with pytest.raises(ai_opencode.AgentError):
        ai_opencode.cli_argv("rm")


def test_local_cli_prompt_keeps_the_task_in_the_selected_repository():
    prompt = ai_opencode.prepare_cli_prompt("Fix the failing test")
    assert "Fix the failing test" in prompt
    assert "available file tools" in prompt
    assert "Do not use web search" in prompt

    cloud_prompt = ai_opencode.prepare_cli_prompt(
        "Fix the failing test", "openrouter/deepseek/deepseek-chat"
    )
    assert cloud_prompt == "Fix the failing test"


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
async def test_the_agent_model_can_be_changed(
    client: AsyncClient, admin_headers, agent_files, monkeypatch
):
    monkeypatch.setattr(
        ai_opencode,
        "connected_providers",
        lambda: [
            {
                "provider_id": "openrouter",
                "models": ["deepseek/deepseek-chat"],
            }
        ],
    )
    resp = await client.put(
        "/api/v1/ai/agent",
        headers=admin_headers,
        json={"model": "openrouter/deepseek/deepseek-chat"},
    )
    assert resp.status_code == 200
    assert resp.json()["agent_model"] == "openrouter/deepseek/deepseek-chat"

    # The model is written to the configuration of the agent as well.
    config = json.loads(agent_files["config"].read_text(encoding="utf-8"))
    assert config["model"] == "openrouter/deepseek/deepseek-chat"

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

    hosted = workspaces["hosted"] / "demo-app"
    hosted.mkdir(parents=True)
    resolved = ai_agent_providers.validate_working_directory(str(hosted))
    assert resolved == hosted.resolve()

    one_click = workspaces["web"] / "demo.example.com"
    one_click.mkdir(parents=True)
    resolved = ai_agent_providers.validate_working_directory(str(one_click))
    assert resolved == one_click.resolve()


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

    # The CLI model list comes from the agent configuration, so the panel
    # cannot offer a model that OpenCode does not know.
    cli = await client.get("/api/v1/ai/agent/cli", headers=admin_headers)
    assert cli.status_code == 200
    model_ids = {item["id"] for item in cli.json()["models"]}
    assert "openrouter/deepseek/deepseek-chat" in model_ids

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
async def test_adding_a_provider_with_an_api_key_connects_it_to_the_agent(
    client: AsyncClient, admin_headers, agent_files, monkeypatch
):
    """A gateway that is added in the Providers tab reaches the agent.

    The operator pastes an API key and expects the coding agent to work
    like the agent work: the gateway is registered in ``opencode.json`` and
    its model becomes the model of the agent.
    """
    executor = _RecordingExecutor(env_file=agent_files["env"])
    monkeypatch.setattr(
        "app.services.executor.get_node_executor", lambda *args, **kwargs: executor
    )
    monkeypatch.setattr("app.api.v1.ai.get_node_executor", lambda *args, **kwargs: executor)
    monkeypatch.setattr(ai_opencode, "agent_available", lambda: True)

    created = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={
            "name": "Nvidia",
            "kind": "openai",
            "api_key": "nvapi-secret",
            "base_url": "https://integrate.api.nvidia.com/v1",
            "default_model": "qwen/qwen2.5-coder-32b-instruct",
            "models": ["qwen/qwen2.5-coder-32b-instruct"],
            "is_default": True,
        },
    )
    assert created.status_code == 200
    body = created.json()
    assert body["agent"]["agent_provider_id"] == "nvidia"
    assert body["agent"]["env_name"] == "NEXOPANEL_AGENT_PROVIDER_NVIDIA_API_KEY"

    # The key was handed to the daemon for the agent's environment file.
    assert executor.writes
    values, removals = executor.writes[-1]
    assert values == {"NEXOPANEL_AGENT_PROVIDER_NVIDIA_API_KEY": "nvapi-secret"}
    assert removals == []

    # The configuration references the variable, never the key.
    config = json.loads(agent_files["config"].read_text(encoding="utf-8"))
    entry = config["providers"]["nvidia"]
    assert entry["settings"]["apiKey"] == (
        "{env:NEXOPANEL_AGENT_PROVIDER_NVIDIA_API_KEY}"
    )
    assert "nvapi-secret" not in json.dumps(config)

    # The agent runs on the model of the gateway now, not on the tiny local
    # model of the panel host.  The model the operator picked is not offered
    # by the gateway any more, so the model of the catalogue is used.
    assert config["model"] == "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b"
    agent = await client.get("/api/v1/ai/agent", headers=admin_headers)
    assert agent.json()["agent_model"] == "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b"
    references = {item["reference"] for item in agent.json()["available_models"]}
    assert "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b" in references
    assert "nexopanel-local/local-model" in references

    # The agent service was restarted so it picks the key up.
    assert ["/bin/systemctl", "restart", "nexopanel-opencode.service"] in executor.commands


@pytest.mark.asyncio
async def test_the_agent_follows_a_gateway_to_a_model_that_still_works(
    client: AsyncClient, admin_headers, agent_files, monkeypatch
):
    """A model that reached its end of life is replaced by a live one.

    The catalogue of a gateway changes while the panel runs.  The model the
    agent uses must be one the gateway still answers, otherwise every chat
    fails with the error of the gateway.
    """
    executor = _RecordingExecutor(env_file=agent_files["env"])
    monkeypatch.setattr(
        "app.services.executor.get_node_executor", lambda *args, **kwargs: executor
    )
    monkeypatch.setattr("app.api.v1.ai.get_node_executor", lambda *args, **kwargs: executor)
    monkeypatch.setattr(ai_opencode, "agent_available", lambda: True)

    live_models = [
        "nvidia/nemotron-3.5-lightning-30b-a3b",
        "nvidia/nemotron-3-ultra-550b-a55b",
    ]

    class FakeModels:
        async def list_models(self):
            return list(live_models)

    def fake_client(provider, api_key):
        return FakeModels()

    monkeypatch.setattr(
        "app.services.ai_agent.ProviderClient", fake_client, raising=True
    )

    created = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={
            "name": "Nvidia",
            "kind": "openai",
            "api_key": "nvapi-secret",
            "base_url": "https://integrate.api.nvidia.com/v1",
            "default_model": "qwen/qwen2.5-coder-32b-instruct",
            "models": ["qwen/qwen2.5-coder-32b-instruct"],
            "is_default": True,
        },
    )
    assert created.status_code == 200
    body = created.json()
    # The model the operator picked is not offered any more, so the model of
    # the catalogue that is still live is used.
    assert body["agent_sync"]["agent_model"] == "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b"

    provider = (await client.get("/api/v1/ai/providers", headers=admin_headers)).json()
    entry = next(item for item in provider if item["id"] == created.json()["id"])
    assert entry["models"] == live_models
    assert entry["default_model"] == "nvidia/nemotron-3.5-lightning-30b-a3b"


@pytest.mark.asyncio
async def test_a_provider_without_an_api_key_is_not_connected(
    client: AsyncClient, admin_headers, agent_files, monkeypatch
):
    executor = _RecordingExecutor(env_file=agent_files["env"])
    monkeypatch.setattr(
        "app.services.executor.get_node_executor", lambda *args, **kwargs: executor
    )
    monkeypatch.setattr("app.api.v1.ai.get_node_executor", lambda *args, **kwargs: executor)
    monkeypatch.setattr(ai_opencode, "agent_available", lambda: True)

    created = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={
            "name": "No Key",
            "kind": "openai",
            "base_url": "https://integrate.api.nvidia.com/v1",
        },
    )
    assert created.status_code == 200
    assert created.json()["agent"]["agent_provider_id"] == ""
    assert not executor.writes


@pytest.mark.asyncio
async def test_a_failed_connection_restores_the_agent_configuration(
    client: AsyncClient, admin_headers, agent_files, monkeypatch
):
    executor = _RecordingExecutor(env_file=agent_files["env"], ok=False)
    monkeypatch.setattr(
        "app.services.executor.get_node_executor", lambda *args, **kwargs: executor
    )
    monkeypatch.setattr("app.api.v1.ai.get_node_executor", lambda *args, **kwargs: executor)
    monkeypatch.setattr(ai_opencode, "agent_available", lambda: True)

    before = agent_files["config"].read_text(encoding="utf-8")
    resp = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={
            "name": "Broken Gateway",
            "kind": "openai",
            "api_key": "secret",
            "base_url": "https://integrate.api.nvidia.com/v1",
        },
    )
    assert resp.status_code == 422
    assert agent_files["config"].read_text(encoding="utf-8") == before


@pytest.mark.asyncio
async def test_disconnecting_the_selected_gateway_falls_back_to_the_local_model(
    client: AsyncClient, admin_headers, agent_files, monkeypatch
):
    executor = _RecordingExecutor(env_file=agent_files["env"])
    monkeypatch.setattr(
        "app.services.executor.get_node_executor", lambda *args, **kwargs: executor
    )
    monkeypatch.setattr("app.api.v1.ai.get_node_executor", lambda *args, **kwargs: executor)

    created = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={"name": "Selected Gateway", "kind": "openai"},
    )
    provider_id = created.json()["id"]
    connected = await client.post(
        f"/api/v1/ai/providers/{provider_id}/agent/connect",
        headers=admin_headers,
        json={"preset_id": "openrouter", "api_key": "secret"},
    )
    assert connected.status_code == 200

    selected = await client.put(
        "/api/v1/ai/agent",
        headers=admin_headers,
        json={"model": "openrouter/deepseek/deepseek-chat"},
    )
    assert selected.status_code == 200
    config = json.loads(agent_files["config"].read_text(encoding="utf-8"))
    config["model"] = "openrouter/deepseek/deepseek-chat"
    agent_files["config"].write_text(json.dumps(config), encoding="utf-8")

    disconnected = await client.post(
        f"/api/v1/ai/providers/{provider_id}/agent/disconnect",
        headers=admin_headers,
    )
    assert disconnected.status_code == 200

    config = json.loads(agent_files["config"].read_text(encoding="utf-8"))
    assert config["model"] == "nexopanel-local/local-model"
    agent = await client.get("/api/v1/ai/agent", headers=admin_headers)
    assert agent.json()["agent_model"] == "nexopanel-local/local-model"


@pytest.mark.asyncio
async def test_a_failed_agent_restart_stops_the_stale_process(
    client: AsyncClient, admin_headers, agent_files, monkeypatch
):
    from app.services.executor import ExecutionResult

    class FailingRestartExecutor(_RecordingExecutor):
        async def run_command(self, argv, timeout=60):
            self.commands.append(list(argv))
            if argv[:2] == ["/bin/systemctl", "restart"]:
                return ExecutionResult(
                    returncode=1,
                    stdout="",
                    stderr="restart failed",
                )
            return ExecutionResult(returncode=0, stdout="", stderr="")

    executor = FailingRestartExecutor(env_file=agent_files["env"])
    monkeypatch.setattr(
        "app.services.executor.get_node_executor", lambda *args, **kwargs: executor
    )
    monkeypatch.setattr("app.api.v1.ai.get_node_executor", lambda *args, **kwargs: executor)

    created = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={"name": "Restart Gateway", "kind": "openai"},
    )
    provider_id = created.json()["id"]
    connected = await client.post(
        f"/api/v1/ai/providers/{provider_id}/agent/connect",
        headers=admin_headers,
        json={"preset_id": "openrouter", "api_key": "secret"},
    )
    assert connected.status_code == 200
    assert connected.json()["agent_restarted"] is False
    assert connected.json()["agent_restart_error"]
    assert ["/bin/systemctl", "stop", "nexopanel-opencode.service"] in executor.commands


@pytest.mark.asyncio
async def test_removing_a_missing_gateway_repairs_the_default_model(
    agent_files,
):
    config = json.loads(agent_files["config"].read_text(encoding="utf-8"))
    # The provider is already gone, but the default model still points at it.
    config["model"] = "openrouter/deepseek/deepseek-chat"
    agent_files["config"].write_text(json.dumps(config), encoding="utf-8")

    assert ai_opencode.remove_agent_provider("openrouter") is True

    config = json.loads(agent_files["config"].read_text(encoding="utf-8"))
    assert config["model"] == "nexopanel-local/local-model"


@pytest.mark.asyncio
async def test_a_saved_source_stays_valid_when_the_list_is_truncated(
    client: AsyncClient, test_app, admin_headers, workspaces, monkeypatch
):
    """An application beyond the bounded work-path list is still managed."""
    from app.db.models import Website
    from app.db.session import get_db

    source = workspaces["hosted"] / "old-app"
    source.mkdir(parents=True)
    session_context = test_app.dependency_overrides[get_db]()
    session = await session_context.__anext__()
    try:
        session.add(
            Website(
                domain="old-app.example.com",
                document_root=str(source / "public"),
                app_slug="old-app",
                app_type="hosted",
                status="active",
            )
        )
        await session.commit()
    finally:
        await session_context.aclose()

    # The work-path list is bounded for the user interface. The validation
    # resolves the saved source in the database instead of trusting the list.
    async def truncated_list(_db):
        return [
            {
                "id": "workspace",
                "label": "Agent workspace",
                "path": str(workspaces["workspace"]),
                "kind": "workspace",
                "source_type": "workspace",
                "status": "",
                "exists": True,
                "readable": True,
                "writable": True,
            }
        ]

    monkeypatch.setattr(
        ai_agent_providers, "working_directories", truncated_list
    )

    saved = await client.put(
        "/api/v1/ai/agent",
        headers=admin_headers,
        json={"working_dir": str(source)},
    )
    assert saved.status_code == 200
    assert saved.json()["working_dir"] == str(source.resolve())


@pytest.mark.asyncio
async def test_a_source_with_a_different_spelling_is_still_selectable(
    client: AsyncClient, test_app, admin_headers, workspaces
):
    """A source that is stored with another spelling stays selectable."""
    from app.db.models import Website
    from app.db.session import get_db

    # The web root is a symbolic link, so the stored path and the resolved
    # path are spelled differently.
    real_root = workspaces["web"].parent / "real-web"
    real_root.mkdir(parents=True, exist_ok=True)
    linked_root = workspaces["web"]
    if not linked_root.is_symlink():
        linked_root.rmdir()
        linked_root.symlink_to(real_root, target_is_directory=True)
    source = real_root / "linked-app"
    source.mkdir(parents=True, exist_ok=True)

    session_context = test_app.dependency_overrides[get_db]()
    session = await session_context.__anext__()
    try:
        session.add(
            Website(
                domain="linked-app.example.com",
                document_root=str(linked_root / "linked-app") + "/",
                app_type="hosted",
                status="active",
            )
        )
        await session.commit()
    finally:
        await session_context.aclose()

    listed = await client.get("/api/v1/ai/agent/workspaces", headers=admin_headers)
    assert any(
        entry["path"].startswith(str(linked_root))
        for entry in listed.json()["workspaces"]
    )

    saved = await client.put(
        "/api/v1/ai/agent",
        headers=admin_headers,
        json={"working_dir": str(linked_root / "linked-app")},
    )
    assert saved.status_code == 200
    assert saved.json()["working_dir"] == str(source.resolve())


@pytest.mark.asyncio
async def test_a_failed_commit_restores_the_agent_configuration(
    client: AsyncClient, test_app, admin_headers, agent_files, monkeypatch
):
    from app.db.session import get_db

    executor = _RecordingExecutor(env_file=agent_files["env"])
    monkeypatch.setattr(
        "app.services.executor.get_node_executor", lambda *args, **kwargs: executor
    )
    monkeypatch.setattr("app.api.v1.ai.get_node_executor", lambda *args, **kwargs: executor)

    created = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={"name": "Commit Gateway", "kind": "openai"},
    )
    provider_id = created.json()["id"]

    class FailingSession:
        def __init__(self, session):
            self._session = session

        def __getattr__(self, name):
            return getattr(self._session, name)

        async def commit(self):
            raise RuntimeError("database is unavailable")

    original_get_db = test_app.dependency_overrides[get_db]

    async def failing_get_db():
        generator = original_get_db()
        session = await generator.__anext__()
        yield FailingSession(session)

    test_app.dependency_overrides[get_db] = failing_get_db
    try:
        response = await client.post(
            f"/api/v1/ai/providers/{provider_id}/agent/connect",
            headers=admin_headers,
            json={"preset_id": "openrouter", "api_key": "secret"},
        )
    finally:
        test_app.dependency_overrides[get_db] = original_get_db

    assert response.status_code == 500
    assert "database" in response.json()["detail"].lower()
    # The agent files are restored, so the panel and the agent agree again.
    config = json.loads(agent_files["config"].read_text(encoding="utf-8"))
    assert "openrouter" not in config["providers"]
    env = agent_files["env"].read_text(encoding="utf-8")
    assert "NEXOPANEL_AGENT_PROVIDER_OPENROUTER_API_KEY" not in env


@pytest.mark.asyncio
async def test_the_models_command_ignores_a_stale_model(
    client: AsyncClient, admin_headers, workspaces, monkeypatch
):
    from app.services import ai_opencode

    calls: list[dict] = []

    async def fake_run_cli(**kwargs):
        calls.append(kwargs)
        return {
            "command": kwargs["command"],
            "session_id": "",
            "returncode": 0,
            "output": "model list",
            "elapsed_seconds": 0.1,
        }

    monkeypatch.setattr(ai_opencode, "run_cli", fake_run_cli)
    response = await client.post(
        "/api/v1/ai/agent/cli/run",
        headers=admin_headers,
        json={
            "command": "models",
            "model": "openrouter/gateway/model-that-was-removed",
            "working_dir": str(workspaces["workspace"]),
        },
    )
    assert response.status_code == 200
    assert calls and calls[0]["command"] == "models"


@pytest.mark.asyncio
async def test_a_connected_provider_key_is_not_replaced_when_the_daemon_fails(
    client: AsyncClient, test_app, admin_headers, agent_files, monkeypatch
):
    from sqlalchemy import select

    from app.db.models import AIProvider
    from app.db.session import get_db

    executor = _RecordingExecutor(env_file=agent_files["env"])
    monkeypatch.setattr(
        "app.services.executor.get_node_executor", lambda *args, **kwargs: executor
    )
    monkeypatch.setattr("app.api.v1.ai.get_node_executor", lambda *args, **kwargs: executor)

    created = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={"name": "Protected Key", "kind": "openai"},
    )
    provider_id = created.json()["id"]
    connected = await client.post(
        f"/api/v1/ai/providers/{provider_id}/agent/connect",
        headers=admin_headers,
        json={"preset_id": "openrouter", "api_key": "old-secret"},
    )
    assert connected.status_code == 200

    executor.ok = False
    failed = await client.put(
        f"/api/v1/ai/providers/{provider_id}",
        headers=admin_headers,
        json={"api_key": "new-secret"},
    )
    assert failed.status_code == 502

    session_context = test_app.dependency_overrides[get_db]()
    session = await session_context.__anext__()
    try:
        provider = (
            await session.execute(
                select(AIProvider).where(AIProvider.id == provider_id)
            )
        ).scalar_one()
        from app.services import ai_agent

        assert ai_agent.decrypt_provider_key(provider) == "old-secret"
    finally:
        await session_context.aclose()


@pytest.mark.asyncio
async def test_a_failed_disconnect_restores_the_agent_configuration(
    client: AsyncClient, admin_headers, agent_files, monkeypatch
):
    executor = _RecordingExecutor(env_file=agent_files["env"])
    monkeypatch.setattr(
        "app.services.executor.get_node_executor", lambda *args, **kwargs: executor
    )
    monkeypatch.setattr("app.api.v1.ai.get_node_executor", lambda *args, **kwargs: executor)

    created = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={"name": "Restored Gateway", "kind": "openai"},
    )
    provider_id = created.json()["id"]
    connected = await client.post(
        f"/api/v1/ai/providers/{provider_id}/agent/connect",
        headers=admin_headers,
        json={"preset_id": "openrouter", "api_key": "secret"},
    )
    assert connected.status_code == 200

    executor.ok = False
    disconnected = await client.post(
        f"/api/v1/ai/providers/{provider_id}/agent/disconnect",
        headers=admin_headers,
    )
    assert disconnected.status_code == 422
    config = json.loads(agent_files["config"].read_text(encoding="utf-8"))
    assert "openrouter" in config["providers"]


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
    hosted = workspaces["hosted"] / "demo-app"
    (hosted / "public").mkdir(parents=True)
    one_click = workspaces["web"] / "one-click.example.com"
    one_click.mkdir(parents=True)
    legacy_hosted = workspaces["web"] / "legacy.example.com"
    (legacy_hosted / "public").mkdir(parents=True)

    from app.db.models import Deployment, InstalledApp, Website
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
        session.add(
            Website(
                domain="hosted.example.com",
                document_root=str(hosted / "public"),
                app_slug="demo-app",
                status="active",
            )
        )
        session.add(
            InstalledApp(
                app_slug="laravel",
                domain="one-click.example.com",
                install_path=str(one_click),
                status="running",
            )
        )
        session.add(
            Website(
                domain="legacy.example.com",
                document_root=str(legacy_hosted / "public"),
                status="active",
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

    application_entries = [
        entry for entry in entries if entry["kind"] == "application"
    ]
    paths = {entry["path"] for entry in application_entries}
    assert str(hosted) in paths
    assert str(one_click) in paths
    assert str(legacy_hosted) in paths
    assert all(entry["exists"] is True for entry in application_entries)


@pytest.mark.asyncio
async def test_agent_can_use_a_managed_application_source_as_its_work_path(
    client: AsyncClient, test_app, admin_headers, workspaces
):
    hosted = workspaces["hosted"] / "demo-app"
    (hosted / "public").mkdir(parents=True)

    from app.db.models import Website
    from app.db.session import get_db

    session_context = test_app.dependency_overrides[get_db]()
    session = await session_context.__anext__()
    try:
        session.add(
            Website(
                domain="managed.example.com",
                document_root=str(hosted / "public"),
                app_slug="demo-app",
                status="active",
            )
        )
        await session.commit()
    finally:
        await session_context.aclose()

    resp = await client.put(
        "/api/v1/ai/agent",
        headers=admin_headers,
        json={"working_dir": str(hosted)},
    )
    assert resp.status_code == 200
    assert resp.json()["working_dir"] == str(hosted.resolve())


@pytest.mark.asyncio
async def test_agent_rejects_an_unmanaged_path_below_an_application_root(
    client: AsyncClient, admin_headers, workspaces
):
    unmanaged = workspaces["web"] / "not-managed.example.com"
    unmanaged.mkdir(parents=True)

    resp = await client.put(
        "/api/v1/ai/agent",
        headers=admin_headers,
        json={"working_dir": str(unmanaged)},
    )
    assert resp.status_code == 400
    assert "selected in Work path" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_agent_chat_revalidates_the_saved_work_path(
    client: AsyncClient,
    test_app,
    admin_headers,
    workspaces,
    monkeypatch,
):
    from app.db.session import get_db
    from app.services import ai_agent, ai_opencode

    monkeypatch.setattr(ai_opencode, "agent_available", lambda: True)
    enabled = await client.put(
        "/api/v1/ai/settings",
        headers=admin_headers,
        json={"agentic_mode": True},
    )
    assert enabled.status_code == 200
    selected = await client.put(
        "/api/v1/ai/agent",
        headers=admin_headers,
        json={"working_dir": str(workspaces["workspace"])},
    )
    assert selected.status_code == 200

    # Simulate a source that was removed or replaced after it was saved. The
    # chat must not trust the old database value.
    unmanaged = workspaces["hosted"] / "removed-app"
    unmanaged.mkdir(parents=True)
    session_context = test_app.dependency_overrides[get_db]()
    session = await session_context.__anext__()
    try:
        settings_row = await ai_agent.get_settings_row(session)
        settings_row.agent_working_dir = str(unmanaged)
        await session.commit()
    finally:
        await session_context.aclose()

    response = await client.post(
        "/api/v1/ai/chat",
        headers=admin_headers,
        json={"message": "Inspect the project"},
    )
    assert response.status_code == 502
    assert "selected in Work path" in response.json()["detail"]


@pytest.mark.asyncio
async def test_connect_failure_restores_the_agent_environment(
    client: AsyncClient, admin_headers, agent_files, monkeypatch
):
    executor = _RecordingExecutor(env_file=agent_files["env"])
    monkeypatch.setattr(
        "app.services.executor.get_node_executor", lambda *args, **kwargs: executor
    )
    monkeypatch.setattr("app.api.v1.ai.get_node_executor", lambda *args, **kwargs: executor)
    monkeypatch.setattr(ai_opencode, "set_agent_provider", lambda *args, **kwargs: False)

    created = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={"name": "Broken Agent", "kind": "openai"},
    )
    provider_id = created.json()["id"]
    response = await client.post(
        f"/api/v1/ai/providers/{provider_id}/agent/connect",
        headers=admin_headers,
        json={"preset_id": "openrouter", "api_key": "sk-or-secret"},
    )
    assert response.status_code == 422
    assert "could not be written" in response.json()["detail"]
    assert "NEXOPANEL_AGENT_PROVIDER_OPENROUTER_API_KEY" not in agent_files[
        "env"
    ].read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_an_orphaned_agent_gateway_can_be_removed(
    client: AsyncClient, admin_headers, agent_files, monkeypatch
):
    executor = _RecordingExecutor(env_file=agent_files["env"])
    monkeypatch.setattr(
        "app.services.executor.get_node_executor", lambda *args, **kwargs: executor
    )
    monkeypatch.setattr("app.api.v1.ai.get_node_executor", lambda *args, **kwargs: executor)

    preset = ai_providers.find_preset("nvidia")
    assert preset is not None
    entry = ai_providers.build_opencode_provider(preset)
    assert ai_opencode.set_agent_provider("nvidia", entry) is True
    with agent_files["env"].open("a", encoding="utf-8") as handle:
        handle.write("NEXOPANEL_AGENT_PROVIDER_NVIDIA_API_KEY=secret\n")

    response = await client.delete(
        "/api/v1/ai/agent/providers/nvidia", headers=admin_headers
    )
    assert response.status_code == 200
    assert response.json()["deleted"] is True
    config = json.loads(agent_files["config"].read_text(encoding="utf-8"))
    assert "nvidia" not in config["providers"]
    assert "NEXOPANEL_AGENT_PROVIDER_NVIDIA_API_KEY" not in agent_files[
        "env"
    ].read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_a_cli_run_receives_a_server_generated_session_id(
    client: AsyncClient, admin_headers, workspaces, monkeypatch
):
    calls: list[dict] = []

    async def fake_run_cli(**kwargs):
        calls.append(kwargs)
        return {
            "command": kwargs["command"],
            "argv": ["run", "--standalone"],
            "working_dir": kwargs["working_dir"],
            "session_id": kwargs["session_id"],
            "returncode": 0,
            "output": "done",
            "elapsed_seconds": 0.1,
        }

    monkeypatch.setattr(ai_opencode, "run_cli", fake_run_cli)
    response = await client.post(
        "/api/v1/ai/agent/cli/run",
        headers=admin_headers,
        json={
            "command": "run",
            "prompt": "Inspect the repository",
            "working_dir": str(workspaces["workspace"]),
        },
    )
    assert response.status_code == 200
    session_id = response.json()["session_id"]
    assert session_id.startswith("ses_")
    assert calls[0]["session_id"] == session_id


@pytest.mark.asyncio
async def test_a_rejected_cli_run_is_audited(
    client: AsyncClient, test_app, admin_headers, workspaces, tmp_path
):
    from sqlalchemy import select

    from app.db.models import AuditLog
    from app.db.session import get_db

    outside = tmp_path / "outside"
    outside.mkdir()
    response = await client.post(
        "/api/v1/ai/agent/cli/run",
        headers=admin_headers,
        json={"command": "run", "prompt": "hello", "working_dir": str(outside)},
    )
    assert response.status_code == 400

    session_context = test_app.dependency_overrides[get_db]()
    session = await session_context.__anext__()
    try:
        entry = (
            await session.execute(
                select(AuditLog)
                .where(
                    AuditLog.action == "ai.agent.cli.run",
                    AuditLog.status == "failed",
                )
                .order_by(AuditLog.id.desc())
            )
        ).scalars().first()
        assert entry is not None
        assert entry.target_resource == str(outside)
        assert entry.after_state["command"] == "run"
    finally:
        await session_context.aclose()


@pytest.mark.asyncio
async def test_an_invalid_cli_request_is_audited(
    client: AsyncClient, test_app, admin_headers
):
    from sqlalchemy import select

    from app.db.models import AuditLog
    from app.db.session import get_db

    response = await client.post(
        "/api/v1/ai/agent/cli/run",
        headers=admin_headers,
        json={"command": "not-allowed", "prompt": "hello"},
    )
    assert response.status_code == 422

    session_context = test_app.dependency_overrides[get_db]()
    session = await session_context.__anext__()
    try:
        entry = (
            await session.execute(
                select(AuditLog)
                .where(
                    AuditLog.action == "ai.agent.cli.run",
                    AuditLog.status == "failed",
                )
                .order_by(AuditLog.id.desc())
            )
        ).scalars().first()
        assert entry is not None
        assert entry.after_state["command"] == "not-allowed"
    finally:
        await session_context.aclose()


def test_the_daemon_grants_only_the_selected_application_source(
    tmp_path, monkeypatch
):
    from daemon import nexopanel_daemon

    root = tmp_path / "apps"
    application = root / "demo-app"
    (application / "public").mkdir(parents=True)
    (application / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (application / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (application / "venv").mkdir()
    (application / "venv" / "dependency.py").write_text("x = 1\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    (application / "link.txt").symlink_to(outside)

    monkeypatch.setattr(nexopanel_daemon, "AGENT_SOURCE_PREFIXES", (f"{root}/",))
    monkeypatch.setattr(nexopanel_daemon.shutil, "which", lambda name: "/usr/bin/setfacl")
    granted: list[str] = []

    class Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(command, **kwargs):
        # The daemon addresses the entries through their pinned descriptors.
        for argument in command[command.index("--") + 1 :]:
            assert argument.startswith("/proc/self/fd/")
            granted.append(os.readlink(argument))
        return Completed()

    monkeypatch.setattr(nexopanel_daemon.subprocess, "run", fake_run)
    result = nexopanel_daemon._grant_agent_source_access(str(application))
    assert result["returncode"] == 0
    assert str(application) in granted
    assert str(application / "app.py") in granted
    assert str(application / ".env") not in granted
    assert str(application / "venv") not in granted
    # A symbolic link is never followed, so it cannot redirect the grant to
    # a file outside the selected source.
    assert str(application / "link.txt") not in granted
    assert str(outside) not in granted
    # Every granted directory is sticky, so the agent cannot unlink an
    # owner-owned secret, an excluded dependency tree or a parent directory
    # that contains one of them.
    assert stat.S_ISVTX & application.stat().st_mode
    assert stat.S_ISVTX & (application / "public").stat().st_mode


def test_the_daemon_rolls_back_a_failed_acl_update(tmp_path, monkeypatch):
    from daemon import nexopanel_daemon

    root = tmp_path / "apps"
    application = root / "demo-app"
    application.mkdir(parents=True)
    (application / "app.py").write_text("print('ok')\n", encoding="utf-8")

    monkeypatch.setattr(nexopanel_daemon, "AGENT_SOURCE_PREFIXES", (f"{root}/",))
    setfacl_path = shutil.which("setfacl")
    monkeypatch.setattr(
        nexopanel_daemon.shutil, "which", lambda name: setfacl_path
    )
    real_run = subprocess.run
    calls: list[list[str]] = []

    class Completed:
        stdout = ""
        stderr = "setfacl failed"

        def __init__(self, returncode: int):
            self.returncode = returncode

    def fake_run(command, **kwargs):
        calls.append(list(command))
        if len(calls) > 1:
            # The first entry is granted, the second one fails.
            return Completed(1)
        return real_run(command, **kwargs)

    monkeypatch.setattr(nexopanel_daemon.subprocess, "run", fake_run)
    result = nexopanel_daemon._grant_agent_source_access(str(application))
    assert result["returncode"] == 1
    # The failed grant is compensated: the ACL of the first entry is removed
    # again and the sticky bit is restored.
    assert not stat.S_ISVTX & application.stat().st_mode
    fd = os.open(str(application), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with pytest.raises(OSError):
            os.getxattr(fd, "system.posix_acl_access")
    finally:
        os.close(fd)


def test_the_daemon_grants_a_large_source_with_few_descriptors(
    tmp_path, monkeypatch
):
    """The grant does not depend on the file descriptor limit of the daemon."""
    import resource

    from daemon import nexopanel_daemon

    root = tmp_path / "apps"
    application = root / "demo-app"
    application.mkdir(parents=True)
    for index in range(200):
        (application / f"module-{index}.py").write_text("x = 1\n", encoding="utf-8")

    monkeypatch.setattr(nexopanel_daemon, "AGENT_SOURCE_PREFIXES", (f"{root}/",))
    setfacl_path = shutil.which("setfacl")
    monkeypatch.setattr(
        nexopanel_daemon.shutil, "which", lambda name: setfacl_path
    )
    granted: list[str] = []

    class Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(command, **kwargs):
        granted.extend(
            os.readlink(argument) for argument in command[command.index("--") + 1 :]
        )
        return Completed()

    monkeypatch.setattr(nexopanel_daemon.subprocess, "run", fake_run)

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, hard))
    try:
        result = nexopanel_daemon._grant_agent_source_access(str(application))
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert result["returncode"] == 0
    assert len(granted) == 201


def test_the_daemon_skips_secret_files_and_credential_directories(
    tmp_path, monkeypatch
):
    from daemon import nexopanel_daemon

    root = tmp_path / "apps"
    application = root / "demo-app"
    (application / "config").mkdir(parents=True)
    (application / ".aws").mkdir()
    (application / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (application / "server.pem").write_text("PRIVATE KEY\n", encoding="utf-8")
    (application / "config" / "credentials.yml").write_text("token: x\n", encoding="utf-8")
    (application / ".aws" / "credentials").write_text("secret\n", encoding="utf-8")

    monkeypatch.setattr(nexopanel_daemon, "AGENT_SOURCE_PREFIXES", (f"{root}/",))
    monkeypatch.setattr(nexopanel_daemon.shutil, "which", lambda name: "/usr/bin/setfacl")
    granted: list[str] = []

    class Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(command, **kwargs):
        granted.extend(
            os.readlink(argument) for argument in command[command.index("--") + 1 :]
        )
        return Completed()

    monkeypatch.setattr(nexopanel_daemon.subprocess, "run", fake_run)
    result = nexopanel_daemon._grant_agent_source_access(str(application))
    assert result["returncode"] == 0
    assert str(application / "app.py") in granted
    assert str(application / "server.pem") not in granted
    assert str(application / "config" / "credentials.yml") not in granted
    assert str(application / ".aws" / "credentials") not in granted


def test_the_daemon_does_not_widen_the_rights_of_the_application(
    tmp_path, monkeypatch
):
    """The grant of the panel account must not widen the group access."""
    from daemon import nexopanel_daemon

    root = tmp_path / "apps"
    application = root / "demo-app"
    application.mkdir(parents=True)
    plain = application / "plain.txt"
    plain.write_text("x = 1\n", encoding="utf-8")
    os.chmod(plain, 0o640)
    restricted = application / "restricted.txt"
    restricted.write_text("x = 1\n", encoding="utf-8")
    os.chmod(restricted, 0o600)
    setfacl = shutil.which("setfacl")
    if not setfacl:
        pytest.skip("the acl package is not installed")
    # Another account may read the file, but it may not write it. The mask
    # of the group class limits the entry of that account.
    subprocess.run(
        [setfacl, "-m", "u:nobody:rw-,m::r--", "--", str(restricted)],
        check=True,
        capture_output=True,
    )

    monkeypatch.setattr(nexopanel_daemon, "AGENT_SOURCE_PREFIXES", (f"{root}/",))
    monkeypatch.setattr(nexopanel_daemon.shutil, "which", lambda name: setfacl)
    result = nexopanel_daemon._grant_agent_source_access(str(application))
    assert result["returncode"] == 0

    acl = subprocess.run(
        ["getfacl", "-p", "--", str(restricted)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    # The other account keeps the rights it had before the grant.
    assert "user:nobody:r--" in acl
    # The owning group of a plain file keeps its previous permissions.
    plain_acl = subprocess.run(
        ["getfacl", "-p", "--", str(plain)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "group::r--" in plain_acl


def test_the_daemon_does_not_grant_a_symlinked_application_root(tmp_path, monkeypatch):
    from daemon import nexopanel_daemon

    root = tmp_path / "apps"
    root.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    link = root / "demo-app"
    link.symlink_to(target, target_is_directory=True)

    monkeypatch.setattr(nexopanel_daemon, "AGENT_SOURCE_PREFIXES", (f"{root}/",))
    monkeypatch.setattr(nexopanel_daemon.shutil, "which", lambda name: "/usr/bin/setfacl")

    class Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(
        nexopanel_daemon.subprocess, "run", lambda command, **kwargs: Completed()
    )
    result = nexopanel_daemon._grant_agent_source_access(str(link))
    assert result["returncode"] == 126
    assert "symbolic link" in result["stderr"]


@pytest.mark.asyncio
async def test_the_daemon_refuses_an_application_source_outside_the_roots(tmp_path):
    from daemon import nexopanel_daemon

    outside = tmp_path / "outside"
    outside.mkdir()
    response = await nexopanel_daemon.handle_request(
        {"op": "grant_agent_source_access", "path": str(outside)}
    )
    assert response["returncode"] == 126
    assert "not permitted" in response["stderr"]


def test_the_daemon_uses_the_configured_application_roots(tmp_path, monkeypatch):
    from daemon import nexopanel_daemon

    hosted = tmp_path / "custom-apps"
    web = tmp_path / "custom-web"
    monkeypatch.setenv("NEXOPANEL_HOSTING_APP_ROOT", str(hosted))
    monkeypatch.setenv("NEXOPANEL_WEB_ROOT_BASE", str(web))
    assert nexopanel_daemon._configured_agent_source_prefixes() == (
        f"{hosted.resolve()}/",
        f"{web.resolve()}/",
    )

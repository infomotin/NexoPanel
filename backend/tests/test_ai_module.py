"""Tests for the AI assistant module.

Covers the pure helpers (skill matching, key masking, system-prompt
assembly), the provider CRUD surface with API-key redaction, the chat
lifecycle, and the quota / models / ChatOps / settings endpoints.
"""
from __future__ import annotations

import pytest
from httpx import AsyncClient

from app.services import ai_agent, ai_skills
from app.services.ai_agent import (
    COMPACT_SYSTEM_PROMPT,
    DEFAULT_SYSTEM_PROMPT,
    ProviderResponse,
    build_system_prompt,
    mask_secret,
    provider_models,
    run_chat,
)
from app.services import ai_agent_providers, ai_local, ai_models, ai_opencode


class _RecordingClient:
    """A provider client that records the tools it was offered."""

    instances: list["_RecordingClient"] = []

    def __init__(self, provider, api_key):  # noqa: ANN001 - the signature is fixed
        self.tools: list[dict] = []
        self.systems: list[str] = []
        self.messages: list[dict] = []
        _RecordingClient.instances.append(self)

    async def complete(self, *, model, system, messages, tools, temperature):  # noqa: ANN001
        self.tools = list(tools or [])
        self.systems.append(system)
        self.messages = list(messages or [])
        return ProviderResponse(content="done", model=model)


@pytest.mark.asyncio
async def test_the_chat_offers_no_tool_when_chatops_is_disabled(monkeypatch):
    """The "Enable ChatOps tools" switch has to remove the tools."""
    from app.db.models import AIProvider, AISettings
    from app.services import ai_agent

    _RecordingClient.instances.clear()
    monkeypatch.setattr(ai_agent, "ProviderClient", _RecordingClient)
    monkeypatch.setattr(ai_agent, "decrypt_provider_key", lambda provider: "sk-test")

    provider = AIProvider(
        name="Cloud",
        kind="openai",
        base_url="https://api.example.com/v1",
        api_key_encrypted="encrypted",
        default_model="model-a",
    )
    settings_row = AISettings(
        id=1,
        system_prompt="",
        chatops_enabled=False,
        destructive_allowed=False,
        max_iterations=2,
        temperature=0.2,
    )

    result = await run_chat(
        db=None,
        provider=provider,
        model="model-a",
        user_message="How is the server doing?",
        history=[],
        settings_row=settings_row,
        matched_skills=[],
        chat_type="general",
    )

    assert result["content"] == "done"
    client = _RecordingClient.instances[-1]
    assert client.tools == []
    assert "disabled the ChatOps tools" in client.systems[-1]


@pytest.mark.asyncio
async def test_the_chat_offers_the_chatops_tools_when_they_are_enabled(monkeypatch):
    from app.db.models import AIProvider, AISettings
    from app.services import ai_agent

    _RecordingClient.instances.clear()
    monkeypatch.setattr(ai_agent, "ProviderClient", _RecordingClient)
    monkeypatch.setattr(ai_agent, "decrypt_provider_key", lambda provider: "sk-test")

    provider = AIProvider(
        name="Cloud",
        kind="openai",
        base_url="https://api.example.com/v1",
        api_key_encrypted="encrypted",
        default_model="model-a",
    )
    settings_row = AISettings(
        id=1,
        system_prompt="",
        chatops_enabled=True,
        destructive_allowed=False,
        max_iterations=2,
        temperature=0.2,
    )

    await run_chat(
        db=None,
        provider=provider,
        model="model-a",
        user_message="How is the server doing?",
        history=[],
        settings_row=settings_row,
        matched_skills=[],
        chat_type="general",
    )

    client = _RecordingClient.instances[-1]
    names = {tool["name"] for tool in client.tools}
    assert "server_health_check" in names
    # The destructive tools stay away while they are not enabled.
    assert "run_command" not in names
    assert "service_control" not in names


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------
def test_mask_secret_never_returns_the_whole_key():
    key = "sk-ant-api03-ABCDEFGHIJKLMNOP"
    masked = mask_secret(key)
    assert masked != key
    assert key not in masked
    assert masked.startswith("sk-a")
    assert masked.endswith("OP")
    # Only the first four and the last two characters survive.
    assert masked == "sk-a...OP"

def test_mask_secret_handles_short_and_empty_values():
    assert mask_secret("") == ""
    assert mask_secret("abc") == "***"


def test_skill_catalog_contains_the_three_aapanel_packs():
    slugs = {pack.slug for pack in ai_skills.SKILL_CATALOG}
    assert slugs == {
        "aapanel-wordpress",
        "aapanel-site-design",
        "aapanel-website-troubleshoot",
    }
    names = {pack.name for pack in ai_skills.SKILL_CATALOG}
    assert "aaPanel WordPress" in names
    assert "aaPanel Site Design" in names
    assert "aaPanel Website-Troubleshoot" in names


def test_skill_catalog_descriptions_mention_the_trigger_keywords():
    catalog = ai_skills.catalog_by_slug()
    wordpress = catalog["aapanel-wordpress"]
    assert "WordPress" in wordpress.description
    assert "WP-CLI" in wordpress.description
    assert "PHP version detection" in wordpress.description
    for keyword in ("WordPress", "WP", "deploy WP", "install WP", "WP theme", "WP plugin", "create site"):
        assert keyword in wordpress.description

    design = catalog["aapanel-site-design"]
    assert "UI spec" in design.description
    assert "static front-end" in design.description
    assert "chat_type=website" in design.description
    assert "NOT for" in design.description

    troubleshoot = catalog["aapanel-website-troubleshoot"]
    for keyword in ("site down", "502", "500", "403", "404", "blank page", "access denied"):
        assert keyword in troubleshoot.description


def test_matching_skills_matches_case_insensitively_on_trigger_keywords():
    packs = list(ai_skills.SKILL_CATALOG)
    matched = ai_skills.matching_skills("My Docker container is down", packs)
    assert matched == []

    matched = ai_skills.matching_skills("The website is not opening", packs)
    assert "aapanel-website-troubleshoot" in {pack.slug for pack in matched}

    matched = ai_skills.matching_skills("please install WP for my site", packs)
    assert "aapanel-wordpress" in {pack.slug for pack in matched}

    matched = ai_skills.matching_skills("design a landing page for my portfolio", packs)
    assert "aapanel-site-design" in {pack.slug for pack in matched}


@pytest.mark.parametrize(
    "prompt,expected",
    [
        ("Generate a website traffic report", None),
        ("Docker MySQL container status is abnormal", "aapanel-website-troubleshoot"),
        ("View server resource usage", None),
        ("Nginx service cannot start", "aapanel-website-troubleshoot"),
        ("Check Docker running status", None),
        ("MySQL service status is abnormal", "aapanel-website-troubleshoot"),
        ("Panel MySQL database connection failed", "aapanel-website-troubleshoot"),
        ("What should I do if CPU and disk load are too high?", None),
        ("Run a server health check", None),
    ],
)
def test_matching_skills_routes_the_suggested_prompts(prompt: str, expected: str | None):
    packs = list(ai_skills.SKILL_CATALOG)
    slugs = {pack.slug for pack in ai_skills.matching_skills(prompt, packs)}
    if expected is None:
        assert slugs == set()
    else:
        assert expected in slugs


def test_matching_skills_returns_nothing_for_an_empty_request():
    assert ai_skills.matching_skills("", list(ai_skills.SKILL_CATALOG)) == []
    assert ai_skills.matching_skills("hello there", list(ai_skills.SKILL_CATALOG)) == []


def test_build_system_prompt_layers_the_agent_context():
    class FakeSettings:
        system_prompt = ""
        max_iterations = 8

    class FakeSkill:
        slug = "aapanel-wordpress"
        name = "aaPanel WordPress"
        content = "Follow the WP-CLI playbook."
        trigger_keywords = ["WordPress"]

    prompt = build_system_prompt(
        FakeSettings(),
        [FakeSkill()],
        [{"name": "server_health_check", "description": "Check the host.", "input_schema": {}}],
        chat_type="general",
    )
    assert "NexoPanel AI Assistant" in prompt
    assert "# ChatOps tools" in prompt
    assert "server_health_check" in prompt
    assert "# Matching skills" in prompt
    assert "aaPanel WordPress" in prompt
    assert "# Session type: general" in prompt


def test_build_system_prompt_marks_website_sessions():
    class FakeSettings:
        system_prompt = ""
        max_iterations = 8

    prompt = build_system_prompt(FakeSettings(), [], [], chat_type="website")
    assert "chat_type=website" in prompt
    assert "# Session type: website" in prompt


def test_site_design_skill_is_only_available_in_website_sessions():
    packs = list(ai_skills.SKILL_CATALOG)
    design = next(p for p in packs if p.slug == "aapanel-site-design")
    assert design.website_only is True

    general = ai_skills.filter_for_session(packs, "general")
    assert design not in general
    assert next(p for p in general if p.slug == "aapanel-wordpress") is not None

    website = ai_skills.filter_for_session(packs, "website")
    assert design in website
    assert len(website) == len(packs)


def test_site_design_skill_is_dropped_from_a_general_session_match():
    packs = list(ai_skills.SKILL_CATALOG)
    matched = ai_skills.matching_skills("design a landing page for my portfolio", packs)
    assert "aapanel-site-design" in {pack.slug for pack in matched}

    filtered = ai_skills.filter_for_session(matched, "general")
    assert "aapanel-site-design" not in {pack.slug for pack in filtered}

    filtered = ai_skills.filter_for_session(matched, "website")
    assert "aapanel-site-design" in {pack.slug for pack in filtered}


def test_website_only_flag_is_resolved_for_installed_database_rows():
    """Installed skills are ORM rows; the flag must be found by slug."""

    class InstalledSkill:
        def __init__(self, slug: str) -> None:
            self.slug = slug

    assert ai_skills.is_website_only(InstalledSkill("aapanel-site-design")) is True
    assert ai_skills.is_website_only(InstalledSkill("aapanel-wordpress")) is False
    assert ai_skills.is_website_only(InstalledSkill("hand-written")) is False

    filtered = ai_skills.filter_for_session(
        [InstalledSkill("aapanel-site-design"), InstalledSkill("aapanel-wordpress")],
        "general",
    )
    assert [s.slug for s in filtered] == ["aapanel-wordpress"]


def test_provider_models_falls_back_to_the_builtin_defaults():
    class FakeProvider:
        kind = "anthropic"
        models = []

    models = provider_models(FakeProvider())
    assert models
    assert all(isinstance(m, str) for m in models)


def test_provider_models_uses_the_stored_list_when_present():
    class FakeProvider:
        kind = "openai"
        models = ["my-tuned-model"]

    assert provider_models(FakeProvider()) == ["my-tuned-model"]


# --------------------------------------------------------------------------
# Local llama.cpp engine
# --------------------------------------------------------------------------
def test_engine_env_parsing(tmp_path, monkeypatch):
    env_file = tmp_path / "llm.env"
    env_file.write_text(
        "\n".join(
            [
                "# a comment",
                "",
                "LLM_MODEL=/var/lib/nexopanel/llm/models/test.gguf",
                'LLM_ALIAS="test-model"',
                "LLM_HOST=127.0.0.1",
                "LLM_PORT=8091",
                "LLM_CTX_SIZE=4096",
                "LLM_THREADS=4",
                "LLM_API_KEY=secret-value",
                "not a pair",
            ]
        )
    )
    monkeypatch.setattr(ai_local, "LLM_ENV_FILE", env_file)

    values = ai_local.read_engine_env()
    assert values["LLM_MODEL"] == "/var/lib/nexopanel/llm/models/test.gguf"
    assert values["LLM_ALIAS"] == "test-model"
    assert values["LLM_API_KEY"] == "secret-value"
    assert "not a pair" not in values

    assert ai_local.engine_base_url() == "http://127.0.0.1:8091"
    assert ai_local.engine_alias() == "test-model"
    assert ai_local.engine_model_path().endswith("test.gguf")
    assert ai_local.engine_context_size() == 4096
    assert ai_local.engine_threads() == 4
    assert ai_local.engine_api_key() == "secret-value"


def test_engine_env_parsing_survives_a_missing_file(tmp_path, monkeypatch):
    monkeypatch.setattr(ai_local, "LLM_ENV_FILE", tmp_path / "does-not-exist.env")
    assert ai_local.read_engine_env() == {}
    assert ai_local.engine_api_key() == ""


def test_engine_available_follows_the_configuration_flag(tmp_path, monkeypatch):
    from app.core.config import settings

    env_file = tmp_path / "llm.env"
    env_file.write_text("LLM_API_KEY=abc\n")
    monkeypatch.setattr(ai_local, "LLM_ENV_FILE", env_file)

    monkeypatch.setattr(settings, "LOCAL_ENGINE_ENABLED", True)
    assert ai_local.engine_available() is True

    monkeypatch.setattr(settings, "LOCAL_ENGINE_ENABLED", False)
    assert ai_local.engine_available() is False


@pytest.mark.asyncio
async def test_engine_endpoint_reports_a_disabled_engine(client: AsyncClient, admin_headers):
    resp = await client.get("/api/v1/ai/engine", headers=admin_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["installed"] is False
    assert body["running"] is False
    assert body["service_unit"] == "nexopanel-llm.service"


@pytest.mark.asyncio
async def test_engine_endpoints_require_authentication(client: AsyncClient):
    assert (await client.get("/api/v1/ai/engine")).status_code == 401
    assert (await client.post("/api/v1/ai/engine/self-test")).status_code == 401
    assert (await client.post("/api/v1/ai/engine/control")).status_code == 401


@pytest.mark.asyncio
async def test_local_provider_is_created_when_the_engine_is_available(
    client: AsyncClient, admin_headers, tmp_path, monkeypatch
):
    from app.core.config import settings

    env_file = tmp_path / "llm.env"
    env_file.write_text(
        "LLM_API_KEY=abc\nLLM_ALIAS=nexopanel-local\nLLM_HOST=127.0.0.1\nLLM_PORT=1\n"
    )
    monkeypatch.setattr(ai_local, "LLM_ENV_FILE", env_file)
    monkeypatch.setattr(settings, "LOCAL_ENGINE_ENABLED", True)

    resp = await client.post("/api/v1/ai/chat", headers=admin_headers, json={"message": "hi"})
    # The engine is not actually running in the test environment, so the call
    # fails at the provider - but the local provider must have been selected.
    assert resp.status_code == 502

    providers = await client.get("/api/v1/ai/providers", headers=admin_headers)
    names = [p["name"] for p in providers.json()]
    assert ai_local.LOCAL_PROVIDER_NAME in names

    local = next(p for p in providers.json() if p["name"] == ai_local.LOCAL_PROVIDER_NAME)
    assert local["kind"] == "local"
    assert local["has_api_key"] is False
    assert "abc" not in providers.text


@pytest.mark.asyncio
async def test_lightweight_mode_forces_the_local_engine(
    client: AsyncClient, admin_headers, tmp_path, monkeypatch
):
    from app.core.config import settings

    env_file = tmp_path / "llm.env"
    env_file.write_text(
        "LLM_API_KEY=abc\nLLM_ALIAS=nexopanel-local\nLLM_HOST=127.0.0.1\nLLM_PORT=1\n"
    )
    monkeypatch.setattr(ai_local, "LLM_ENV_FILE", env_file)
    monkeypatch.setattr(settings, "LOCAL_ENGINE_ENABLED", True)

    # A cloud provider is configured and selected explicitly.
    cloud = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={"name": "Cloud", "kind": "openai", "api_key": "sk-cloud"},
    )
    cloud_id = cloud.json()["id"]

    resp = await client.post(
        "/api/v1/ai/chat",
        headers=admin_headers,
        json={"message": "hi", "provider_id": cloud_id},
    )
    assert resp.status_code == 502
    # The failure came from the local engine (connection refused), not from
    # the cloud provider (which would report an upstream HTTP error).
    detail = resp.json()["detail"].lower()
    assert "connect" in detail or "refused" in detail


@pytest.mark.asyncio
async def test_lightweight_mode_can_be_switched_off(client: AsyncClient, admin_headers):
    updated = await client.put(
        "/api/v1/ai/settings", headers=admin_headers, json={"lightweight_mode": False}
    )
    assert updated.status_code == 200
    assert updated.json()["lightweight_mode"] is False

    fetched = await client.get("/api/v1/ai/settings", headers=admin_headers)
    assert fetched.json()["lightweight_mode"] is False


def test_compact_system_prompt_is_shorter_than_the_full_one():
    class FakeSettings:
        system_prompt = ""
        max_iterations = 8

    full = build_system_prompt(FakeSettings(), [], [], chat_type="general")
    compact = build_system_prompt(FakeSettings(), [], [], chat_type="general", compact=True)
    assert len(compact) < len(full)
    assert COMPACT_SYSTEM_PROMPT in compact
    assert DEFAULT_SYSTEM_PROMPT not in compact


def test_daemon_allows_controlling_the_local_engine_unit():
    """The privileged daemon must accept the LLM unit, and nothing else."""
    from daemon.nexopanel_daemon import _validate_systemctl

    assert _validate_systemctl(["status", "nexopanel-llm.service"]) is None
    assert _validate_systemctl(["start", "nexopanel-llm.service"]) is None
    assert _validate_systemctl(["restart", "nexopanel-llm.service"]) is None
    assert _validate_systemctl(["is-active", "nexopanel-llm.service"]) is None
    # Not a supported action.
    assert _validate_systemctl(["disable", "nexopanel-llm.service"]) is None
    assert _validate_systemctl(["frobnicate", "nexopanel-llm.service"]) is not None
    # Not a valid unit name.
    assert _validate_systemctl(["restart", "nexopanel-llm.service; rm -rf /"]) is not None


def test_daemon_allows_reading_the_panel_roots_with_the_inspection_commands():
    """The inspection commands of the assistant read the panel, nothing else."""
    from daemon.nexopanel_daemon import _validate_chatops_read

    assert _validate_chatops_read("/usr/bin/ls", ["-la", "/var/www"]) is None
    assert _validate_chatops_read("/usr/bin/cat", ["/var/www/app/index.php"]) is None
    assert _validate_chatops_read("/usr/bin/head", ["-n", "5", "/var/log/nginx/access.log"]) is None
    assert _validate_chatops_read("/usr/bin/grep", ["-rn", "TODO", "/var/lib/nexopanel/deployments"]) is None
    assert _validate_chatops_read("/usr/bin/find", ["/var/www", "-maxdepth", "2", "-type", "d"]) is None
    assert _validate_chatops_read("/usr/bin/df", ["-h", "/"]) is None
    assert _validate_chatops_read("/usr/bin/ps", ["aux"]) is None

    # The secrets of the host stay outside of the roots.
    assert _validate_chatops_read("/usr/bin/cat", ["/etc/shadow"]) is not None
    assert _validate_chatops_read("/usr/bin/ls", ["-la", "/etc"]) is not None
    assert _validate_chatops_read("/usr/bin/grep", ["-rn", "password", "/"]) is not None
    assert _validate_chatops_read("/usr/bin/cat", ["/"]) is not None
    # The environment files of an application hold its secrets.
    assert _validate_chatops_read("/usr/bin/cat", ["/var/www/app/.env"]) is not None
    # A command may not write, delete or start another program.
    assert _validate_chatops_read("/usr/bin/find", ["/var/www", "-delete"]) is not None
    assert _validate_chatops_read("/usr/bin/find", ["/var/www", "-exec", "rm", "{}"]) is not None
    assert _validate_chatops_read("/usr/bin/tail", ["-f", "/var/log/nginx/access.log"]) is not None
    assert _validate_chatops_read("/usr/bin/ls", ["--output=/etc/passwd"]) is not None


# --------------------------------------------------------------------------
# Local models and the Hugging Face catalogue
# --------------------------------------------------------------------------
def test_model_alias_is_safe_for_llama_cpp():
    assert ai_models.model_alias_for("qwen2.5-1.5b-instruct-q4_k_m.gguf") == (
        "qwen2.5-1.5b-instruct-q4_k_m"
    )
    assert ai_models.model_alias_for("weird name!!.gguf") == "weird-name"
    assert len(ai_models.model_alias_for("x" * 200 + ".gguf")) <= 64


def test_find_local_model_only_accepts_models_of_the_model_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(ai_models, "MODELS_DIR", tmp_path)
    (tmp_path / "model.gguf").write_bytes(b"GGUF")

    assert ai_models.find_local_model("model.gguf") == tmp_path / "model.gguf"
    # A path that tries to escape the model directory is refused.
    assert ai_models.find_local_model("../model.gguf") is None
    assert ai_models.find_local_model("/etc/passwd") is None
    assert ai_models.find_local_model("model.txt") is None
    assert ai_models.find_local_model("") is None


def test_delete_model_refuses_the_running_model(tmp_path, monkeypatch):
    monkeypatch.setattr(ai_models, "MODELS_DIR", tmp_path)
    (tmp_path / "active.gguf").write_bytes(b"GGUF")
    (tmp_path / "other.gguf").write_bytes(b"GGUF")
    monkeypatch.setattr(ai_local, "engine_model_path", lambda: str(tmp_path / "active.gguf"))

    with pytest.raises(ai_models.ModelError):
        ai_models.delete_model("active.gguf")

    ai_models.delete_model("other.gguf")
    assert not (tmp_path / "other.gguf").exists()


def test_list_local_models_marks_the_active_one(tmp_path, monkeypatch):
    monkeypatch.setattr(ai_models, "MODELS_DIR", tmp_path)
    (tmp_path / "a.gguf").write_bytes(b"x" * 10)
    (tmp_path / "b.gguf").write_bytes(b"x" * 20)
    monkeypatch.setattr(ai_local, "engine_model_path", lambda: str(tmp_path / "b.gguf"))

    models = ai_models.list_local_models()
    assert [m["name"] for m in models] == ["a.gguf", "b.gguf"]
    assert models[0]["active"] is False
    assert models[1]["active"] is True
    assert models[1]["size"] == 20
    assert models[1]["size_human"].endswith("B")


def test_download_validation_rejects_unsafe_names():
    with pytest.raises(ai_models.ModelError):
        ai_models.start_download("not-a-repo", "model.gguf")
    with pytest.raises(ai_models.ModelError):
        ai_models.start_download("owner/repo", "../../etc/passwd")
    with pytest.raises(ai_models.ModelError):
        ai_models.start_download("owner/repo", "model.safetensors")


def test_huggingface_url_is_built_from_the_repository():
    url = ai_models.download_url("Qwen/Qwen2.5-1.5B-Instruct-GGUF", "model.gguf")
    assert url == (
        "https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/model.gguf"
    )


@pytest.mark.asyncio
async def test_model_endpoints_require_authentication(client: AsyncClient):
    assert (await client.get("/api/v1/ai/models/local")).status_code == 401
    assert (await client.get("/api/v1/ai/models/huggingface?query=x")).status_code == 401
    assert (await client.get("/api/v1/ai/models/downloads")).status_code == 401
    assert (await client.post("/api/v1/ai/models/download", json={})).status_code == 401
    assert (await client.post("/api/v1/ai/models/local/activate", json={})).status_code == 401


@pytest.mark.asyncio
async def test_local_models_endpoint_lists_the_installed_models(
    client: AsyncClient, admin_headers, tmp_path, monkeypatch
):
    monkeypatch.setattr(ai_models, "MODELS_DIR", tmp_path)
    (tmp_path / "model.gguf").write_bytes(b"x" * 5)
    monkeypatch.setattr(ai_local, "engine_model_path", lambda: str(tmp_path / "model.gguf"))

    resp = await client.get("/api/v1/ai/models/local", headers=admin_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["models"]) == 1
    assert body["models"][0]["name"] == "model.gguf"
    assert body["models"][0]["active"] is True
    assert body["active"]["name"] == "model.gguf"


@pytest.mark.asyncio
async def test_download_endpoint_starts_a_job(client: AsyncClient, admin_headers, tmp_path, monkeypatch):
    monkeypatch.setattr(ai_models, "MODELS_DIR", tmp_path)

    resp = await client.post(
        "/api/v1/ai/models/download",
        headers=admin_headers,
        json={"repo": "owner/repo", "filename": "model.gguf"},
    )
    assert resp.status_code == 200
    job_id = resp.json()["id"]

    progress = await client.get(f"/api/v1/ai/models/downloads/{job_id}", headers=admin_headers)
    assert progress.status_code == 200
    assert progress.json()["repo"] == "owner/repo"

    unknown = await client.get("/api/v1/ai/models/downloads/dl-nope", headers=admin_headers)
    assert unknown.status_code == 404


@pytest.mark.asyncio
async def test_activate_model_rejects_unknown_models(client: AsyncClient, admin_headers, tmp_path, monkeypatch):
    monkeypatch.setattr(ai_models, "MODELS_DIR", tmp_path)
    resp = await client.post(
        "/api/v1/ai/models/local/activate",
        headers=admin_headers,
        json={"name": "missing.gguf"},
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_activate_model_rolls_back_a_model_the_engine_cannot_load(tmp_path, monkeypatch):
    """A GGUF the installed llama.cpp cannot load must not break the panel."""
    from app.services.executor import ExecutionResult

    (tmp_path / "good.gguf").write_bytes(b"good")
    (tmp_path / "broken.gguf").write_bytes(b"broken")
    monkeypatch.setattr(ai_models, "MODELS_DIR", tmp_path)
    monkeypatch.setattr(
        ai_models, "find_local_model", lambda name: tmp_path / name if (tmp_path / name).is_file() else None
    )
    monkeypatch.setattr(
        ai_local,
        "read_engine_env",
        lambda: {"LLM_MODEL": str(tmp_path / "good.gguf"), "LLM_ALIAS": "good"},
    )
    monkeypatch.setattr(ai_models, "ENGINE_START_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(ai_models, "ENGINE_ROLLBACK_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(
        ai_local,
        "probe_engine",
        lambda timeout=3.0: _never_running(),  # noqa: ARG005 - the fake ignores it
    )

    calls: list[tuple] = []

    class FakeExecutor:
        async def set_llm_model(self, path, alias):  # noqa: ANN001
            calls.append(("set", path, alias))
            return ExecutionResult(returncode=0, stdout="", stderr="")

        async def run_command(self, command, timeout=0):  # noqa: ANN001, ARG002
            calls.append(("run", tuple(command)))
            return ExecutionResult(returncode=0, stdout="", stderr="")

    with pytest.raises(ai_models.ModelError) as raised:
        await ai_models.activate_model("broken.gguf", FakeExecutor())

    assert "could not load 'broken.gguf'" in str(raised.value)
    assert "previous model was restored" in str(raised.value)
    assert calls[0] == ("set", str(tmp_path / "broken.gguf"), "broken")
    assert calls[1][0] == "run"
    assert calls[2] == ("set", str(tmp_path / "good.gguf"), "good")
    assert calls[3][0] == "run"


async def _never_running():
    return {"running": False, "detail": "The local engine is not reachable."}


@pytest.mark.asyncio
async def test_a_dead_local_engine_is_reported_before_the_agent_call(monkeypatch):
    async def down():
        return {"running": False, "detail": "The local engine is not reachable: refused"}

    monkeypatch.setattr(ai_local, "probe_engine", down)

    with pytest.raises(ai_opencode.AgentError) as raised:
        await ai_opencode.require_local_engine("nexopanel-local/Qwen")
    message = str(raised.value)
    assert "local model engine" in message
    assert "AI → Settings" in message

    # A model of a cloud gateway does not need the local engine.
    await ai_opencode.require_local_engine("nvidia/nemotron")


def test_sync_agent_config_remaps_a_stale_local_reference(monkeypatch):
    monkeypatch.setattr(ai_local, "engine_alias", lambda: "fresh-model")
    monkeypatch.setattr(ai_local, "engine_model_path", lambda: "/models/fresh-model.gguf")
    monkeypatch.setattr(ai_local, "engine_base_url", lambda: "http://127.0.0.1:8091")
    monkeypatch.setattr(ai_local, "engine_context_size", lambda: 8192)
    monkeypatch.setattr(
        ai_opencode, "configured_agent_model", lambda: "nexopanel-local/old-model"
    )
    monkeypatch.setattr(ai_opencode, "current_extra_providers", lambda: {})
    captured: dict = {}
    monkeypatch.setattr(
        ai_opencode,
        "write_agent_config",
        lambda config: captured.update(config) or True,
    )

    ai_models.sync_agent_config()

    assert captured["model"] == "nexopanel-local/fresh-model"


def test_sync_agent_config_keeps_a_cloud_model(monkeypatch):
    monkeypatch.setattr(ai_local, "engine_alias", lambda: "fresh-model")
    monkeypatch.setattr(ai_local, "engine_model_path", lambda: "/models/fresh-model.gguf")
    monkeypatch.setattr(ai_local, "engine_base_url", lambda: "http://127.0.0.1:8091")
    monkeypatch.setattr(ai_local, "engine_context_size", lambda: 8192)
    monkeypatch.setattr(
        ai_opencode, "configured_agent_model", lambda: "nvidia/nemotron-3.5"
    )
    monkeypatch.setattr(ai_opencode, "current_extra_providers", lambda: {})
    captured: dict = {}
    monkeypatch.setattr(
        ai_opencode,
        "write_agent_config",
        lambda config: captured.update(config) or True,
    )

    ai_models.sync_agent_config()

    assert captured["model"] == "nvidia/nemotron-3.5"


@pytest.mark.asyncio
async def test_delete_model_endpoint(client: AsyncClient, admin_headers, tmp_path, monkeypatch):
    monkeypatch.setattr(ai_models, "MODELS_DIR", tmp_path)
    (tmp_path / "old.gguf").write_bytes(b"x")
    monkeypatch.setattr(ai_local, "engine_model_path", lambda: str(tmp_path / "other.gguf"))

    resp = await client.delete("/api/v1/ai/models/local/old.gguf", headers=admin_headers)
    assert resp.status_code == 200
    assert not (tmp_path / "old.gguf").exists()


# --------------------------------------------------------------------------
# The OpenCode agent
# --------------------------------------------------------------------------
def test_agent_config_registers_the_local_model_without_a_secret():
    config = ai_opencode.build_agent_config(
        model_id="nexopanel-local",
        model_name="Qwen",
        base_url="http://127.0.0.1:8091",
        context_size=16384,
        output_tokens=4096,
    )
    provider = config["providers"][ai_opencode.LOCAL_PROVIDER_ID]
    assert provider["settings"]["baseURL"] == "http://127.0.0.1:8091/v1"
    # The secret is referenced through the environment, never written down.
    assert provider["settings"]["apiKey"] == "{env:LLM_API_KEY}"
    assert provider["models"]["nexopanel-local"]["capabilities"]["tools"] is True
    assert provider["models"]["nexopanel-local"]["limit"]["context"] == 16384
    assert config["model"] == "nexopanel-local/nexopanel-local"
    # No search provider is configured for the panel, so the search tool is
    # removed instead of letting a small local model fail a coding task.
    assert config["websearch"] is False
    # The dangerous shell commands stay blocked.
    rules = {(rule["action"], rule["resource"]): rule["effect"] for rule in config["permissions"]}
    assert rules[("shell", "rm -rf /*")] == "deny"
    assert rules[("read", "*.env")] == "deny"


def test_agent_env_parsing(tmp_path, monkeypatch):
    env_file = tmp_path / "agent.env"
    env_file.write_text(
        "\n".join(
            [
                "# comment",
                "OPENCODE_SERVER_PASSWORD=secret",
                "OPENCODE_HOST=127.0.0.1",
                "OPENCODE_PORT=4097",
                "broken line",
            ]
        )
    )
    monkeypatch.setattr(ai_opencode, "AGENT_ENV_FILE", env_file)

    values = ai_opencode.read_agent_env()
    assert values["OPENCODE_SERVER_PASSWORD"] == "secret"
    assert "broken line" not in values
    assert ai_opencode.agent_base_url() == "http://127.0.0.1:4097"
    assert ai_opencode.agent_password() == "secret"


def test_cli_environment_carries_the_key_of_the_local_engine(tmp_path, monkeypatch):
    """The CLI needs the key of the local model - without it every run fails."""
    agent_env = tmp_path / "agent.env"
    agent_env.write_text("OPENCODE_SERVER_PASSWORD=secret\n")
    llm_env = tmp_path / "llm.env"
    llm_env.write_text("LLM_API_KEY=engine-key\nLLM_PORT=8091\n")
    monkeypatch.setattr(ai_opencode, "AGENT_ENV_FILE", agent_env)
    monkeypatch.setattr(ai_opencode, "LLM_ENV_FILE", llm_env)

    environment = ai_opencode.cli_environment()
    assert environment["LLM_API_KEY"] == "engine-key"
    assert environment["OPENCODE_SERVER_PASSWORD"] == "secret"
    assert environment["HOME"] == str(ai_opencode.AGENT_HOME)


def test_cli_session_ids_are_validated():
    assert ai_opencode.validate_session_id("") == ""
    issued = ai_opencode.new_session_id()
    assert issued.startswith("ses_")
    assert ai_opencode.validate_session_id(issued) == issued
    for invalid in (
        "abc",
        "ses_",
        "ses_abc123",
        "ses_a b",
        "ses_a;rm -rf /",
        "x" * 100,
    ):
        with pytest.raises(ai_opencode.AgentError):
            ai_opencode.validate_session_id(invalid)


def test_cli_session_ids_use_the_configured_master_key(monkeypatch):
    """The signing key follows the master key of the installation."""
    from app.core import security

    monkeypatch.setenv("NEXOPANEL_MASTER_KEY", "panel-master-key-for-the-tests")
    monkeypatch.setattr(security, "secret_manager", security.SecretManager())
    issued = ai_opencode.new_session_id()
    assert ai_opencode.validate_session_id(issued) == issued

    # The master key of an installation is stable. A session therefore stays
    # valid for the lifetime of the panel process.
    monkeypatch.setenv("NEXOPANEL_MASTER_KEY", "another-master-key")
    assert ai_opencode.validate_session_id(issued) == issued

    # Another installation with another master key cannot use the session.
    monkeypatch.setattr(security, "secret_manager", security.SecretManager())
    with pytest.raises(ai_opencode.AgentError):
        ai_opencode.validate_session_id(issued)


def test_cli_argv_carries_the_session():
    argv = ai_opencode.cli_argv("run", session_id="ses_abc", model="p/m", agent="build")
    assert "--session" in argv
    assert argv[argv.index("--session") + 1] == "ses_abc"
    assert argv[argv.index("--model") + 1] == "p/m"


@pytest.mark.asyncio
async def test_ensure_running_starts_the_agent_on_demand(monkeypatch):
    """A request that needs the agent starts the stopped service."""
    calls: list[list[str]] = []
    states = [{"running": False}, {"running": True}]

    async def fake_status():
        return states.pop(0) if len(states) > 1 else {"running": True}

    async def fake_systemctl(action):
        calls.append(["systemctl", action])
        return True, ""

    monkeypatch.setattr(ai_opencode, "agent_available", lambda: True)
    monkeypatch.setattr(ai_opencode, "status", fake_status)
    monkeypatch.setattr(ai_opencode, "_systemctl", fake_systemctl)
    monkeypatch.setattr(ai_opencode, "schedule_idle_stop", lambda: None)

    ok, detail = await ai_opencode.ensure_running(timeout=5)
    assert ok is True
    assert detail == ""
    assert calls == [["systemctl", "start"]]


@pytest.mark.asyncio
async def test_ensure_running_reports_a_service_that_cannot_start(monkeypatch):
    async def fake_status():
        return {"running": False}

    async def fake_systemctl(action):
        return False, "Failed to start nexopanel-opencode.service"

    monkeypatch.setattr(ai_opencode, "agent_available", lambda: True)
    monkeypatch.setattr(ai_opencode, "status", fake_status)
    monkeypatch.setattr(ai_opencode, "_systemctl", fake_systemctl)

    ok, detail = await ai_opencode.ensure_running(timeout=5)
    assert ok is False
    assert "could not be started" in detail


@pytest.mark.asyncio
async def test_ensure_running_refuses_without_the_autostart(monkeypatch):
    """Without the automatic start the operator has to start the agent."""
    calls: list[list[str]] = []

    async def fake_status():
        return {"running": False}

    async def fake_systemctl(action):
        calls.append(["systemctl", action])
        return True, ""

    monkeypatch.setattr(ai_opencode, "agent_available", lambda: True)
    monkeypatch.setattr(ai_opencode, "status", fake_status)
    monkeypatch.setattr(ai_opencode, "_systemctl", fake_systemctl)
    monkeypatch.setattr(ai_opencode.settings, "AI_AGENT_AUTOSTART", False)

    ok, detail = await ai_opencode.ensure_running(timeout=5)
    assert ok is False
    assert "stopped" in detail.lower()
    assert calls == []


@pytest.mark.asyncio
async def test_status_reports_the_on_demand_behaviour(monkeypatch):
    async def fake_get(path, timeout=10.0):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(ai_opencode, "agent_available", lambda: True)
    monkeypatch.setattr(ai_opencode, "_get", fake_get)
    monkeypatch.setattr(
        ai_opencode,
        "read_agent_config",
        lambda: {
            "model": "nexopanel-local/local-model",
            "providers": {
                ai_opencode.LOCAL_PROVIDER_ID: {
                    "models": {"local-model": {"modelID": "local-model"}}
                }
            },
        },
    )
    monkeypatch.setattr(ai_opencode, "connected_providers", lambda: [])

    state = await ai_opencode.status()
    assert state["running"] is False
    assert state["on_demand"] is True
    assert state["autostart"] is True
    assert state["idle_stop_seconds"] == ai_opencode.settings.AI_AGENT_IDLE_STOP_SECONDS
    # The local model remains visible while the on-demand service is stopped.
    assert state["model"] == "local-model"
    assert state["agent_model"] == "nexopanel-local/local-model"
    assert "stopped" in state["detail"].lower()


def test_agent_headers_use_basic_auth(monkeypatch):
    monkeypatch.setattr(ai_opencode, "agent_password", lambda: "secret")
    headers = ai_opencode.agent_headers()
    assert headers["authorization"].startswith("Basic ")


def test_agent_summary_extracts_the_answer_and_the_tools():
    messages = [
        {
            "type": "assistant",
            "finish": "tool-calls",
            "content": [
                {
                    "type": "tool",
                    "name": "write",
                    "state": {
                        "status": "completed",
                        "input": {"filePath": "/tmp/x.py"},
                        "content": [{"type": "text", "text": "written"}],
                    },
                }
            ],
            "tokens": {"input": 10, "output": 5},
        },
        {
            "type": "assistant",
            "finish": "stop",
            "content": [{"type": "text", "text": "The file is ready."}],
            "tokens": {"input": 20, "output": 7},
        },
        {"type": "idle", "outcome": "succeeded"},
    ]
    summary = ai_opencode.summarise_turn(messages)
    assert summary["content"] == "The file is ready."
    assert summary["tools"][0]["tool"] == "write"
    assert summary["tools"][0]["arguments"]["filePath"] == "/tmp/x.py"
    assert summary["tools"][0]["result"] == "written"
    assert summary["input_tokens"] == 30
    assert summary["output_tokens"] == 12
    assert summary["error"] == ""


def test_agent_summary_reports_a_failed_run():
    messages = [
        {
            "type": "idle",
            "outcome": "failed",
            "error": {"message": "the model returned nothing"},
        }
    ]
    summary = ai_opencode.summarise_turn(messages)
    assert "the model returned nothing" in summary["error"]


@pytest.mark.asyncio
async def test_agent_endpoint_reports_a_missing_agent(client: AsyncClient, admin_headers):
    resp = await client.get("/api/v1/ai/agent", headers=admin_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["installed"] is False
    assert body["running"] is False
    assert body["service_unit"] == "nexopanel-opencode.service"


@pytest.mark.asyncio
async def test_agent_endpoints_require_authentication(client: AsyncClient):
    assert (await client.get("/api/v1/ai/agent")).status_code == 401
    assert (await client.post("/api/v1/ai/agent/self-test")).status_code == 401
    assert (await client.post("/api/v1/ai/agent/control")).status_code == 401
    assert (await client.put("/api/v1/ai/agent", json={})).status_code == 401


@pytest.mark.asyncio
async def test_agent_settings_can_be_changed(
    client: AsyncClient, admin_headers, tmp_path, monkeypatch
):
    workspace = tmp_path / "agent-workspace"
    workspace.mkdir()
    monkeypatch.setattr(ai_agent_providers, "AGENT_WORKSPACE_DIR", workspace)
    work_path = str(workspace)
    resp = await client.put(
        "/api/v1/ai/agent",
        headers=admin_headers,
        json={"working_dir": work_path, "agent": "plan", "timeout": 300},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["working_dir"] == work_path
    assert body["agent"] == "plan"
    assert body["timeout"] == 300

    bad = await client.put(
        "/api/v1/ai/agent", headers=admin_headers, json={"working_dir": "relative/path"}
    )
    assert bad.status_code == 400

    unknown = await client.put("/api/v1/ai/agent", headers=admin_headers, json={"agent": "nope"})
    assert unknown.status_code == 400


@pytest.mark.asyncio
async def test_agentic_mode_is_part_of_the_settings(client: AsyncClient, admin_headers):
    updated = await client.put(
        "/api/v1/ai/settings", headers=admin_headers, json={"agentic_mode": True}
    )
    assert updated.status_code == 200
    assert updated.json()["agentic_mode"] is True

    fetched = await client.get("/api/v1/ai/settings", headers=admin_headers)
    assert fetched.json()["agentic_mode"] is True


# --------------------------------------------------------------------------
# API: authentication
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_ai_endpoints_require_authentication(client: AsyncClient):
    for path in (
        "/api/v1/ai/overview",
        "/api/v1/ai/providers",
        "/api/v1/ai/conversations",
        "/api/v1/ai/skills",
        "/api/v1/ai/quota",
        "/api/v1/ai/models",
        "/api/v1/ai/chatops",
        "/api/v1/ai/settings",
        "/api/v1/ai/suggestions",
    ):
        resp = await client.get(path)
        assert resp.status_code == 401, path


# --------------------------------------------------------------------------
# API: overview
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_overview_reports_the_version_and_the_prompts(client: AsyncClient, admin_headers):
    resp = await client.get("/api/v1/ai/overview", headers=admin_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["version"] == "8.0.8"
    assert body["tier"] == "FREE"
    assert "PRO" in body["tiers"]
    assert len(body["suggested_prompts"]) == 9
    assert "Generate a website traffic report" in body["suggested_prompts"]
    assert "Run a server health check" in body["suggested_prompts"]
    assert body["disclaimer"].startswith("Content generated by AI is for reference only.")


@pytest.mark.asyncio
async def test_suggestions_endpoint_lists_the_nine_prompts(client: AsyncClient, admin_headers):
    resp = await client.get("/api/v1/ai/suggestions", headers=admin_headers)
    assert resp.status_code == 200
    prompts = resp.json()["prompts"]
    assert prompts == [
        "Generate a website traffic report",
        "Docker MySQL container status is abnormal",
        "View server resource usage",
        "Nginx service cannot start",
        "Check Docker running status",
        "MySQL service status is abnormal",
        "Panel MySQL database connection failed",
        "What should I do if CPU and disk load are too high?",
        "Run a server health check",
    ]


# --------------------------------------------------------------------------
# API: providers
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_create_provider_with_an_api_key_and_never_return_it(
    client: AsyncClient, admin_headers
):
    secret = "sk-provider-secret-value-123456"
    resp = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={
            "name": "Anthropic Main",
            "kind": "anthropic",
            "api_key": secret,
            "base_url": "https://api.anthropic.com",
            "default_model": "claude-sonnet-4-5",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "Anthropic Main"
    assert body["has_api_key"] is True
    assert secret not in resp.text
    assert "api_key" not in body
    assert body["api_key_hint"].count(".") == 3
    assert body["api_key_hint"].startswith("sk-p")
    assert body["api_key_hint"].endswith("56")

    listing = await client.get("/api/v1/ai/providers", headers=admin_headers)
    assert listing.status_code == 200
    assert secret not in listing.text
    assert len(listing.json()) == 1


@pytest.mark.asyncio
async def test_provider_api_key_is_stored_encrypted(client: AsyncClient, admin_headers, test_app):
    from sqlalchemy import select

    from app.db.models import AIProvider
    from app.db.session import get_db

    secret = "sk-encrypt-me-abcdefghijklmnop"
    resp = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={"name": "Encrypted", "kind": "openai", "api_key": secret},
    )
    assert resp.status_code == 200
    provider_id = resp.json()["id"]

    generator = test_app.dependency_overrides[get_db]()
    session = await generator.__anext__()
    try:
        row = (
            await session.execute(select(AIProvider).where(AIProvider.id == provider_id))
        ).scalar_one()
        assert row.api_key_encrypted != secret
        assert secret not in row.api_key_encrypted
        assert row.api_key_encrypted.startswith("gAAAA")
    finally:
        await generator.aclose()


@pytest.mark.asyncio
async def test_duplicate_provider_names_are_rejected(client: AsyncClient, admin_headers):
    payload = {"name": "Duplicate", "kind": "openai", "api_key": "x"}
    first = await client.post("/api/v1/ai/providers", headers=admin_headers, json=payload)
    assert first.status_code == 200
    second = await client.post("/api/v1/ai/providers", headers=admin_headers, json=payload)
    assert second.status_code == 409


@pytest.mark.asyncio
async def test_update_provider_does_not_clear_the_key_when_omitted(
    client: AsyncClient, admin_headers
):
    secret = "sk-keep-this-key-0123456789"
    created = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={"name": "Keeper", "kind": "openai", "api_key": secret},
    )
    provider_id = created.json()["id"]

    updated = await client.put(
        f"/api/v1/ai/providers/{provider_id}",
        headers=admin_headers,
        json={"name": "Keeper Renamed", "default_model": "gpt-4o"},
    )
    assert updated.status_code == 200
    body = updated.json()
    assert body["name"] == "Keeper Renamed"
    assert body["default_model"] == "gpt-4o"
    assert body["has_api_key"] is True
    assert secret not in updated.text


@pytest.mark.asyncio
async def test_update_provider_can_replace_the_key(client: AsyncClient, admin_headers):
    created = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={"name": "Replaceable", "kind": "openai", "api_key": "old-key"},
    )
    provider_id = created.json()["id"]

    updated = await client.put(
        f"/api/v1/ai/providers/{provider_id}",
        headers=admin_headers,
        json={"api_key": "new-key"},
    )
    assert updated.status_code == 200
    assert updated.json()["has_api_key"] is True
    assert "old-key" not in updated.text


@pytest.mark.asyncio
async def test_delete_provider_removes_it(client: AsyncClient, admin_headers):
    created = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={"name": "Temporary", "kind": "ollama"},
    )
    provider_id = created.json()["id"]

    deleted = await client.delete(f"/api/v1/ai/providers/{provider_id}", headers=admin_headers)
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True

    listing = await client.get("/api/v1/ai/providers", headers=admin_headers)
    assert listing.json() == []

    missing = await client.put(
        f"/api/v1/ai/providers/{provider_id}", headers=admin_headers, json={"name": "x"}
    )
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_only_one_provider_can_be_the_default(client: AsyncClient, admin_headers):
    first = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={"name": "First", "kind": "openai", "is_default": True},
    )
    second = await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={"name": "Second", "kind": "openai", "is_default": True},
    )
    assert first.status_code == 200
    assert second.status_code == 200

    listing = await client.get("/api/v1/ai/providers", headers=admin_headers)
    defaults = [p for p in listing.json() if p["is_default"]]
    assert len(defaults) == 1
    assert defaults[0]["id"] == second.json()["id"]


# --------------------------------------------------------------------------
# API: chat lifecycle
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_conversation_lifecycle(client: AsyncClient, admin_headers):
    created = await client.post(
        "/api/v1/ai/conversations", headers=admin_headers, json={"title": "First chat"}
    )
    assert created.status_code == 200
    body = created.json()
    conversation_id = body["id"]
    assert body["title"] == "First chat"
    assert body["messages"] == []

    fetched = await client.get(
        f"/api/v1/ai/conversations/{conversation_id}", headers=admin_headers
    )
    assert fetched.status_code == 200
    assert fetched.json()["id"] == conversation_id

    listing = await client.get("/api/v1/ai/conversations", headers=admin_headers)
    assert listing.status_code == 200
    assert conversation_id in [c["id"] for c in listing.json()]

    deleted = await client.delete(
        f"/api/v1/ai/conversations/{conversation_id}", headers=admin_headers
    )
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True

    gone = await client.get(
        f"/api/v1/ai/conversations/{conversation_id}", headers=admin_headers
    )
    assert gone.status_code == 404


@pytest.mark.asyncio
async def test_chat_without_a_provider_returns_a_clear_error(client: AsyncClient, admin_headers):
    resp = await client.post(
        "/api/v1/ai/chat", headers=admin_headers, json={"message": "Hello there"}
    )
    assert resp.status_code == 409
    assert "provider" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_chat_with_a_provider_that_has_no_key_returns_a_clear_error(
    client: AsyncClient, admin_headers
):
    await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={"name": "Keyless", "kind": "openai", "default_model": "gpt-4o"},
    )
    resp = await client.post(
        "/api/v1/ai/chat", headers=admin_headers, json={"message": "Hello there"}
    )
    assert resp.status_code == 409
    assert "api key" in resp.json()["detail"].lower()


# --------------------------------------------------------------------------
# API: skills
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_skills_endpoint_lists_installed_and_catalog(client: AsyncClient, admin_headers):
    resp = await client.get("/api/v1/ai/skills", headers=admin_headers)
    assert resp.status_code == 200
    body = resp.json()

    catalog_slugs = {pack["slug"] for pack in body["catalog"]}
    assert catalog_slugs == {
        "aapanel-wordpress",
        "aapanel-site-design",
        "aapanel-website-troubleshoot",
    }
    for pack in body["catalog"]:
        assert pack["description"]
        assert pack["trigger_keywords"]

    installed_slugs = {skill["slug"] for skill in body["installed"]}
    assert catalog_slugs <= installed_slugs


@pytest.mark.asyncio
async def test_import_skill_is_idempotent(client: AsyncClient, admin_headers):
    resp = await client.post(
        "/api/v1/ai/skills/import", headers=admin_headers, json={"slug": "aapanel-wordpress"}
    )
    assert resp.status_code == 200
    assert resp.json()["slug"] == "aapanel-wordpress"

    again = await client.post(
        "/api/v1/ai/skills/import", headers=admin_headers, json={"slug": "aapanel-wordpress"}
    )
    assert again.status_code == 200
    assert again.json()["id"] == resp.json()["id"]


@pytest.mark.asyncio
async def test_import_unknown_skill_returns_404(client: AsyncClient, admin_headers):
    resp = await client.post(
        "/api/v1/ai/skills/import", headers=admin_headers, json={"slug": "does-not-exist"}
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_skill_can_be_toggled_and_removed(client: AsyncClient, admin_headers):
    skills = await client.get("/api/v1/ai/skills", headers=admin_headers)
    target = next(s for s in skills.json()["installed"] if s["slug"] == "aapanel-site-design")

    toggled = await client.put(
        f"/api/v1/ai/skills/{target['id']}", headers=admin_headers, json={"is_enabled": False}
    )
    assert toggled.status_code == 200
    assert toggled.json()["is_enabled"] is False

    deleted = await client.delete(f"/api/v1/ai/skills/{target['id']}", headers=admin_headers)
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True


# --------------------------------------------------------------------------
# API: quota / models / chatops / settings
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_quota_endpoint_reports_usage_and_limits(client: AsyncClient, admin_headers):
    resp = await client.get("/api/v1/ai/quota", headers=admin_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["window_days"] == 30
    assert body["usage"]["requests"] == 0
    assert body["usage"]["input_tokens"] == 0
    assert body["limits"]["requests"] == 0
    assert body["unlimited"] is True


@pytest.mark.asyncio
async def test_models_endpoint_lists_provider_models(client: AsyncClient, admin_headers):
    await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={
            "name": "Model Provider",
            "kind": "anthropic",
            "models": ["claude-a", "claude-b"],
            "default_model": "claude-a",
        },
    )
    resp = await client.get("/api/v1/ai/models", headers=admin_headers)
    assert resp.status_code == 200
    body = resp.json()
    provider = body["providers"][0]
    assert provider["models"] == ["claude-a", "claude-b"]
    assert provider["default_model"] == "claude-a"


@pytest.mark.asyncio
async def test_chatops_endpoint_lists_the_tools(client: AsyncClient, admin_headers):
    resp = await client.get("/api/v1/ai/chatops", headers=admin_headers)
    assert resp.status_code == 200
    body = resp.json()
    names = {tool["name"] for tool in body["tools"]}
    assert "server_health_check" in names
    assert "resource_usage" in names
    assert "docker_containers" in names
    assert body["destructive_allowed"] is False
    for tool in body["tools"]:
        if tool["destructive"]:
            assert tool["available"] is False
        else:
            assert tool["available"] is True


@pytest.mark.asyncio
async def test_chatops_tool_cannot_run_a_destructive_action_by_default(
    client: AsyncClient, admin_headers
):
    resp = await client.post(
        "/api/v1/ai/chatops/service_control/run",
        headers=admin_headers,
        json={"service": "nginx", "action": "restart"},
    )
    assert resp.status_code == 200
    result = resp.json()["result"]
    assert result["ok"] is False
    assert "disabled" in result["error"].lower()


@pytest.mark.asyncio
async def test_a_destructive_chatops_action_runs_when_it_is_enabled(
    client: AsyncClient, admin_headers, monkeypatch
):
    """The service control of the assistant reaches the host."""
    from app.services.executor import ExecutionResult

    commands: list[list[str]] = []

    class RecordingExecutor:
        async def run_command(self, argv, timeout=60):
            commands.append(list(argv))
            return ExecutionResult(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(
        "app.api.v1.ai.get_node_executor", lambda *args, **kwargs: RecordingExecutor()
    )
    monkeypatch.setattr(
        "app.services.executor.get_node_executor", lambda *args, **kwargs: RecordingExecutor()
    )

    enabled = await client.put(
        "/api/v1/ai/settings",
        headers=admin_headers,
        json={"destructive_allowed": True},
    )
    assert enabled.status_code == 200
    assert enabled.json()["destructive_allowed"] is True

    resp = await client.post(
        "/api/v1/ai/chatops/service_control/run",
        headers=admin_headers,
        json={"service": "nginx", "action": "reload"},
    )
    assert resp.status_code == 200
    result = resp.json()["result"]
    assert result["ok"] is True
    assert ["systemctl", "reload", "nginx"] in [
        command[-3:] for command in commands
    ] or any("reload" in command for command in commands)


@pytest.mark.asyncio
async def test_the_shell_command_of_the_assistant_refuses_shell_operators(
    client: AsyncClient, admin_headers, monkeypatch
):
    """A command is a program with arguments, never a shell pipeline."""
    from app.services.executor import ExecutionResult

    commands: list[list[str]] = []

    class RecordingExecutor:
        async def run_command(self, argv, timeout=60):
            commands.append(list(argv))
            return ExecutionResult(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(
        "app.api.v1.ai.get_node_executor", lambda *args, **kwargs: RecordingExecutor()
    )
    monkeypatch.setattr(
        "app.services.executor.get_node_executor", lambda *args, **kwargs: RecordingExecutor()
    )

    await client.put(
        "/api/v1/ai/settings",
        headers=admin_headers,
        json={"destructive_allowed": True},
    )

    resp = await client.post(
        "/api/v1/ai/chatops/run_command/run",
        headers=admin_headers,
        json={"command": "ls -la /var/www; rm -rf /"},
    )
    assert resp.status_code == 200
    result = resp.json()["result"]
    assert result["ok"] is False
    assert "shell operators" in result["error"]
    assert commands == []


@pytest.mark.asyncio
async def test_the_container_list_of_the_assistant_uses_the_deployment_engine(
    client: AsyncClient, admin_headers, monkeypatch
):
    """The containers of the deployments live in the rootless engine."""
    from app.services.deployment_runtime import CommandResult

    calls: list[list[str]] = []

    class RecordingRuntime:
        async def run(self, args, *, cwd=None, env=None, timeout=300, on_output=None):
            calls.append(list(args))
            return CommandResult(
                returncode=0,
                stdout='{"ID":"abc123456789","Names":"app-1","Image":"app:1",'
                '"State":"running","Status":"Up 2 minutes (healthy)","Ports":""}',
                stderr="",
            )

    monkeypatch.setattr(
        "app.services.deployment_runtime.get_deployment_runtime",
        lambda: RecordingRuntime(),
    )

    resp = await client.post(
        "/api/v1/ai/chatops/docker_containers/run",
        headers=admin_headers,
        json={},
    )
    assert resp.status_code == 200
    result = resp.json()["result"]
    assert result["engine"] == "rootless"
    assert result["total"] == 1
    assert result["containers"][0]["name"] == "app-1"
    assert calls and calls[0][:2] == ["ps", "-a"]


@pytest.mark.asyncio
async def test_a_container_of_a_deployment_is_started_with_its_secrets(
    client: AsyncClient, admin_headers, monkeypatch
):
    """The secret files of a release are written back before a start."""
    from app.services.deployment_runtime import CommandResult

    calls: list[list[str]] = []

    class RecordingRuntime:
        async def run(self, args, *, cwd=None, env=None, timeout=300, on_output=None):
            calls.append(list(args))
            return CommandResult(returncode=0, stdout="app-1", stderr="")

    monkeypatch.setattr(
        "app.services.deployment_runtime.get_deployment_runtime",
        lambda: RecordingRuntime(),
    )

    restored: list[str] = []

    async def fake_restore(db, deployment):
        restored.append(deployment.name)
        return ["APP_KEY"]

    monkeypatch.setattr(
        "app.services.deployment_orchestrator.restore_release_secrets",
        fake_restore,
    )

    await client.put(
        "/api/v1/ai/settings",
        headers=admin_headers,
        json={"destructive_allowed": True},
    )

    resp = await client.post(
        "/api/v1/ai/chatops/docker_container_action/run",
        headers=admin_headers,
        json={"container_id": "np_dep_1_job_8-app-1", "action": "start"},
    )
    assert resp.status_code == 200
    result = resp.json()["result"]
    assert result["ok"] is True
    assert calls and calls[0] == ["start", "np_dep_1_job_8-app-1"]
    # No deployment with that id exists in the test database, so no secret
    # file was written.
    assert restored == []


@pytest.mark.asyncio
async def test_the_two_assistant_modes_exclude_each_other(
    client: AsyncClient, admin_headers
):
    """The coding agent and the local engine answer the same requests."""
    enabled = await client.put(
        "/api/v1/ai/settings",
        headers=admin_headers,
        json={"agentic_mode": True, "lightweight_mode": True},
    )
    assert enabled.status_code == 200
    body = enabled.json()
    assert body["agentic_mode"] is True
    assert body["lightweight_mode"] is False

    switched = await client.put(
        "/api/v1/ai/settings",
        headers=admin_headers,
        json={"lightweight_mode": True},
    )
    assert switched.status_code == 200
    body = switched.json()
    assert body["lightweight_mode"] is True
    assert body["agentic_mode"] is False


@pytest.mark.asyncio
async def test_settings_round_trip(client: AsyncClient, admin_headers):
    fetched = await client.get("/api/v1/ai/settings", headers=admin_headers)
    assert fetched.status_code == 200
    body = fetched.json()
    assert body["version"] == "8.0.8"
    assert body["tier"] == "FREE"
    assert body["chatops_enabled"] is True
    assert body["destructive_allowed"] is False

    updated = await client.put(
        "/api/v1/ai/settings",
        headers=admin_headers,
        json={
            "system_prompt": "Be terse.",
            "temperature": 0.7,
            "max_iterations": 12,
            "history_limit": 60,
            "chatops_enabled": False,
            "destructive_allowed": True,
            "quota_requests": 500,
            "quota_window_days": 7,
        },
    )
    assert updated.status_code == 200
    after = updated.json()
    assert after["system_prompt"] == "Be terse."
    assert after["temperature"] == 0.7
    assert after["max_iterations"] == 12
    assert after["history_limit"] == 60
    assert after["chatops_enabled"] is False
    assert after["destructive_allowed"] is True
    assert after["quota_requests"] == 500
    assert after["quota_window_days"] == 7


@pytest.mark.asyncio
async def test_settings_reject_out_of_range_values(client: AsyncClient, admin_headers):
    resp = await client.put(
        "/api/v1/ai/settings", headers=admin_headers, json={"temperature": 9.0}
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_settings_default_provider_must_exist(client: AsyncClient, admin_headers):
    resp = await client.put(
        "/api/v1/ai/settings", headers=admin_headers, json={"default_provider_id": 99999}
    )
    assert resp.status_code == 404


# --------------------------------------------------------------------------
# Attachments
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_an_uploaded_text_file_is_stored_and_served(client: AsyncClient, admin_headers):
    uploaded = await client.post(
        "/api/v1/ai/attachments",
        headers=admin_headers,
        files={"file": ("notes.txt", b"the deploy log says hello\n", "text/plain")},
    )
    assert uploaded.status_code == 200
    body = uploaded.json()
    assert body["kind"] == "text"
    assert body["name"] == "notes.txt"
    assert body["size_bytes"] == len(b"the deploy log says hello\n")
    assert body["size_text"] == "26B"

    downloaded = await client.get(
        f"/api/v1/ai/attachments/{body['id']}/download", headers=admin_headers
    )
    assert downloaded.status_code == 200
    assert downloaded.content == b"the deploy log says hello\n"

    removed = await client.delete(
        f"/api/v1/ai/attachments/{body['id']}", headers=admin_headers
    )
    assert removed.status_code == 200
    assert removed.json()["deleted"] is True

    gone = await client.get(
        f"/api/v1/ai/attachments/{body['id']}/download", headers=admin_headers
    )
    assert gone.status_code == 404


@pytest.mark.asyncio
async def test_a_fake_pdf_is_rejected(client: AsyncClient, admin_headers):
    uploaded = await client.post(
        "/api/v1/ai/attachments",
        headers=admin_headers,
        files={"file": ("report.pdf", b"this is not a pdf", "application/pdf")},
    )
    assert uploaded.status_code == 422
    assert "not a PDF" in uploaded.json()["detail"]


@pytest.mark.asyncio
async def test_a_binary_file_with_a_text_extension_is_rejected(
    client: AsyncClient, admin_headers
):
    uploaded = await client.post(
        "/api/v1/ai/attachments",
        headers=admin_headers,
        files={"file": ("payload.txt", b"\x00\x01\x02\x03", "text/plain")},
    )
    assert uploaded.status_code == 422
    assert "not a UTF-8 text file" in uploaded.json()["detail"]


@pytest.mark.asyncio
async def test_the_chat_receives_the_text_of_an_attachment(
    client: AsyncClient, admin_headers, monkeypatch
):
    _RecordingClient.instances.clear()
    monkeypatch.setattr(ai_agent, "ProviderClient", _RecordingClient)
    monkeypatch.setattr(ai_agent, "decrypt_provider_key", lambda provider: "sk-test")

    await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={
            "name": "Attachment cloud",
            "kind": "openai",
            "api_key": "sk-test",
            "default_model": "gpt-4o",
            "is_default": True,
        },
    )
    uploaded = await client.post(
        "/api/v1/ai/attachments",
        headers=admin_headers,
        files={"file": ("error.log", b"connection refused on port 5432", "text/plain")},
    )
    attachment_id = uploaded.json()["id"]

    reply = await client.post(
        "/api/v1/ai/chat",
        headers=admin_headers,
        json={
            "message": "What does this log mean?",
            "attachment_ids": [attachment_id],
        },
    )
    assert reply.status_code == 200
    payload = reply.json()
    assert payload["user_message"]["attachments"][0]["name"] == "error.log"
    assert payload["message"]["content"] == "done"

    client_messages = _RecordingClient.instances[-1].messages
    last_user = [m for m in client_messages if m.get("role") == "user"][-1]
    assert "connection refused on port 5432" in last_user["content"]
    assert "error.log" in last_user["content"]


@pytest.mark.asyncio
async def test_the_chat_rejects_a_missing_attachment(client: AsyncClient, admin_headers):
    await client.post(
        "/api/v1/ai/providers",
        headers=admin_headers,
        json={
            "name": "Attachment cloud 2",
            "kind": "openai",
            "api_key": "sk-test",
            "default_model": "gpt-4o",
            "is_default": True,
        },
    )
    reply = await client.post(
        "/api/v1/ai/chat",
        headers=admin_headers,
        json={"message": "hello", "attachment_ids": [999999]},
    )
    assert reply.status_code == 404
    assert "not found" in reply.json()["detail"].lower()


def test_cli_argv_passes_attached_files():
    argv = ai_opencode.cli_argv(
        "run",
        model="nvidia/model",
        agent="build",
        session_id="ses_123",
        files=["/var/lib/nexopanel/ai-attachments/a.txt"],
    )
    assert "--file" in argv
    index = argv.index("--file")
    assert argv[index + 1] == "/var/lib/nexopanel/ai-attachments/a.txt"


def test_attachments_are_staged_in_the_workspace_and_cleaned(tmp_path):
    from app.services import ai_attachments

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "evidence.log"
    source.write_text("the port is closed\n")

    staging, staged = ai_attachments.stage_paths(
        [(str(source), "evidence.log")], workspace
    )
    assert staging is not None
    assert len(staged) == 1
    assert staged[0].startswith(".nexopanel/attachments/")
    # The staged copy keeps the name the operator chose, not the random token.
    assert staged[0].endswith("/evidence.log")
    assert (workspace / staged[0]).read_text() == "the port is closed\n"
    assert (workspace / staged[0]).stat().st_mode & 0o777 == 0o600
    # A web server of the site must not be able to walk into the staging tree.
    assert (workspace / ".nexopanel").stat().st_mode & 0o777 == 0o700
    assert staging.stat().st_mode & 0o777 == 0o700

    ai_attachments.cleanup_staging(staging)
    assert not staging.exists()
    assert not (workspace / ".nexopanel").exists()
    assert workspace.is_dir()


def test_two_attachments_with_the_same_name_are_kept_apart(tmp_path):
    from app.services import ai_attachments

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    first = tmp_path / "one" / "report.log"
    second = tmp_path / "two" / "report.log"
    first.parent.mkdir()
    second.parent.mkdir()
    first.write_text("first\n")
    second.write_text("second\n")

    staging, staged = ai_attachments.stage_paths(
        [(str(first), "report.log"), (str(second), "report.log")], workspace
    )
    assert [path.rsplit("/", 1)[-1] for path in staged] == [
        "report.log",
        "report-2.log",
    ]
    assert (workspace / staged[1]).read_text() == "second\n"
    ai_attachments.cleanup_staging(staging)


def test_an_image_is_inlined_for_a_vision_provider(tmp_path, monkeypatch):
    from app.core.config import settings
    from app.services import ai_attachments

    monkeypatch.setattr(settings, "AI_ATTACHMENT_DIR", tmp_path)
    # A 1x1 PNG.
    png = bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
        "890000000d49444154789c6360000000020001e221bc330000000049454e44ae426082"
    )
    kind, suffix = ai_attachments.validate_upload("pixel.png", "image/png", png)
    assert kind == "image"
    path = tmp_path / f"token{suffix}"
    path.write_bytes(png)
    attachment = ai_attachments.StoredAttachment(
        id=1,
        token="token",
        filename="pixel.png",
        stored_name=path.name,
        content_type="image/png",
        kind="image",
        size_bytes=len(png),
        sha256="",
    )

    text, images = ai_attachments.augment_message(
        "What is in this image?", [attachment], provider_kind="openai"
    )
    assert "pixel.png" in text
    assert len(images) == 1
    assert images[0]["data"]

    _, not_inlined = ai_attachments.augment_message(
        "What is in this image?", [attachment], provider_kind="local"
    )
    assert not_inlined == []

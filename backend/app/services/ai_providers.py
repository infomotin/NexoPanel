"""The provider catalogue of the OpenCode CLI agent.

The coding agent talks to an upstream model through the ``providers`` section
of ``opencode.json``.  This module holds the catalogue of the API-key based
gateways an operator can connect: the official ones (OpenAI, Anthropic,
OpenRouter, NVIDIA NIM, OpenCode Zen, ...) and the free or Chinese gateways
that are commonly used from a self-hosted panel.

Security notes:

* The API key never lands in ``opencode.json``.  The configuration references
  an environment variable (``{env:NAME}``) and the panel writes the value
  into the agent's environment file through the privileged daemon.
* A provider id is a fixed slug from this catalogue, so the operator cannot
  inject an arbitrary provider name into the agent configuration.
* The base URL of a preset may be overridden by the operator (a gateway proxy
  or a self-hosted mirror), but it must be an absolute http(s) URL.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

# The model ids are used in the OpenCode configuration and in the CLI
# arguments, so they stay within a conservative character set.
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")

# The maximum number of models a single provider may expose.
MAX_MODELS_PER_PROVIDER = 60

# The default context window and output budget of a cloud model.  They are
# only hints for the agent, the provider itself decides the real limits.
DEFAULT_CONTEXT_WINDOW = 128_000
DEFAULT_OUTPUT_TOKENS = 8_192

# The environment variable prefix used for the provider keys in the agent's
# environment file.
ENV_PREFIX = "NEXOPANEL_AGENT_PROVIDER_"


class ProviderPresetError(ValueError):
    """Raised when a provider preset or one of its values is invalid."""


@dataclass(frozen=True)
class ProviderPreset:
    """One connectable provider."""

    id: str
    label: str
    kind: str  # "openai-compatible" or "anthropic"
    base_url: str
    models: tuple[str, ...] = ()
    docs_url: str = ""
    notes: str = ""
    tags: tuple[str, ...] = ()
    requires_key: bool = True

    def payload(self) -> dict[str, Any]:
        """The JSON representation used by the UI."""
        return {
            "id": self.id,
            "label": self.label,
            "kind": self.kind,
            "base_url": self.base_url,
            "models": list(self.models),
            "docs_url": self.docs_url,
            "notes": self.notes,
            "tags": list(self.tags),
            "requires_key": self.requires_key,
            "env_name": agent_env_name(self.id),
            "agent_provider_id": agent_provider_id(self.id),
        }


# ---------------------------------------------------------------------------
# The catalogue
# ---------------------------------------------------------------------------
PROVIDER_PRESETS: tuple[ProviderPreset, ...] = (
    ProviderPreset(
        id="openai",
        label="OpenAI",
        kind="openai-compatible",
        base_url="https://api.openai.com/v1",
        models=("gpt-5", "gpt-4.1", "gpt-4o", "gpt-4o-mini", "o3"),
        docs_url="https://platform.openai.com/api-keys",
        notes="Official OpenAI API. Requires a funded account.",
        tags=("official",),
    ),
    ProviderPreset(
        id="anthropic",
        label="Anthropic (Claude)",
        kind="anthropic",
        base_url="https://api.anthropic.com",
        models=("claude-opus-4-5", "claude-sonnet-4-5", "claude-haiku-4-5"),
        docs_url="https://console.anthropic.com/settings/keys",
        notes="Claude models through the native Anthropic protocol.",
        tags=("official", "coding"),
    ),
    ProviderPreset(
        id="openrouter",
        label="OpenRouter",
        kind="openai-compatible",
        base_url="https://openrouter.ai/api/v1",
        models=(
            "deepseek/deepseek-chat",
            "openai/gpt-4o-mini",
            "anthropic/claude-sonnet-4.5",
            "meta-llama/llama-3.3-70b-instruct:free",
            "google/gemini-2.0-flash-exp:free",
        ),
        docs_url="https://openrouter.ai/keys",
        notes="One key for hundreds of models. Models ending in :free are free.",
        tags=("official", "free", "many-models", "coding"),
    ),
    ProviderPreset(
        id="nvidia",
        label="NVIDIA NIM",
        kind="openai-compatible",
        base_url="https://integrate.api.nvidia.com/v1",
        models=(
            "nvidia/nemotron-3.5-lightning-30b-a3b",
            "nvidia/nemotron-3-ultra-550b-a55b",
            "poolside/laguna-xs-2.1",
            "moonshotai/kimi-k3.1-pro",
            "z-ai/glm-5.3-flash",
        ),
        docs_url="https://build.nvidia.com/",
        notes="NVIDIA's hosted open model catalogue, including coding models.",
        tags=("official", "free", "coding"),
    ),
    ProviderPreset(
        id="opencode",
        label="OpenCode Zen",
        kind="openai-compatible",
        base_url="https://opencode.ai/zen/v1",
        models=("gpt-5", "claude-sonnet-4-5", "qwen3-coder"),
        docs_url="https://opencode.ai/docs/zen",
        notes="The gateway that ships with OpenCode itself.",
        tags=("official",),
    ),
    ProviderPreset(
        id="deepseek",
        label="DeepSeek",
        kind="openai-compatible",
        base_url="https://api.deepseek.com/v1",
        models=("deepseek-chat", "deepseek-reasoner", "deepseek-coder"),
        docs_url="https://platform.deepseek.com/api_keys",
        notes="Cheap OpenAI-compatible models, including a coding model.",
        tags=("china", "cheap", "coding"),
    ),
    ProviderPreset(
        id="moonshot",
        label="Moonshot AI (Kimi)",
        kind="openai-compatible",
        base_url="https://api.moonshot.cn/v1",
        models=("kimi-k2-0905-preview", "moonshot-v1-32k", "moonshot-v1-128k"),
        docs_url="https://platform.moonshot.cn/console/api-keys",
        notes="Kimi models from Moonshot AI.",
        tags=("china", "coding"),
    ),
    ProviderPreset(
        id="siliconflow",
        label="SiliconFlow",
        kind="openai-compatible",
        base_url="https://api.siliconflow.cn/v1",
        models=(
            "deepseek-ai/DeepSeek-V3",
            "Qwen/Qwen2.5-Coder-32B-Instruct",
            "THUDM/glm-4-9b-chat",
            "moonshotai/Kimi-K2-Instruct",
        ),
        docs_url="https://cloud.siliconflow.cn/account/ak",
        notes="Chinese gateway that hosts many open models.",
        tags=("china", "cheap", "many-models"),
    ),
    ProviderPreset(
        id="dashscope",
        label="Alibaba DashScope (Qwen)",
        kind="openai-compatible",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        models=("qwen-max", "qwen-plus", "qwen3-coder-plus", "qwen-turbo"),
        docs_url="https://bailian.console.aliyun.com/",
        notes="The Qwen models of Alibaba Cloud.",
        tags=("china", "coding"),
    ),
    ProviderPreset(
        id="hunyuan",
        label="Tencent Hunyuan",
        kind="openai-compatible",
        base_url="https://api.hunyuan.cloud.tencent.com/v1",
        models=("hunyuan-turbos-latest", "hunyuan-t1-latest", "hunyuan-a13b"),
        docs_url="https://cloud.tencent.com/product/hunyuan",
        notes="The Hunyuan models of Tencent Cloud.",
        tags=("china",),
    ),
    ProviderPreset(
        id="zhipu",
        label="Zhipu GLM",
        kind="openai-compatible",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        models=("glm-4.6", "glm-4-flash", "glm-4-plus"),
        docs_url="https://open.bigmodel.cn/usercenter/apikeys",
        notes="The GLM models of Zhipu AI.",
        tags=("china", "cheap"),
    ),
    ProviderPreset(
        id="groq",
        label="Groq",
        kind="openai-compatible",
        base_url="https://api.groq.com/openai/v1",
        models=("llama-3.3-70b-versatile", "qwen/qwen3-32b", "moonshotai/kimi-k2-instruct"),
        docs_url="https://console.groq.com/keys",
        notes="Very fast inference with a generous free tier.",
        tags=("free", "fast"),
    ),
    ProviderPreset(
        id="mistral",
        label="Mistral AI",
        kind="openai-compatible",
        base_url="https://api.mistral.ai/v1",
        models=("mistral-large-latest", "codestral-latest", "ministral-small-latest"),
        docs_url="https://console.mistral.ai/api-keys",
        notes="European models, including the Codestral coding model.",
        tags=("official", "coding"),
    ),
    ProviderPreset(
        id="together",
        label="Together AI",
        kind="openai-compatible",
        base_url="https://api.together.xyz/v1",
        models=(
            "meta-llama/Llama-3.3-70B-Instruct-Turbo",
            "Qwen/Qwen2.5-Coder-32B-Instruct",
            "deepseek-ai/DeepSeek-V3",
        ),
        docs_url="https://api.together.ai/settings/api-keys",
        notes="Open models with a pay-per-token free trial.",
        tags=("free", "many-models"),
    ),
    ProviderPreset(
        id="cerebras",
        label="Cerebras",
        kind="openai-compatible",
        base_url="https://api.cerebras.ai/v1",
        models=("llama-3.3-70b", "qwen-3-235b-a22b", "deepseek-r1-distill-llama-70b"),
        docs_url="https://cloud.cerebras.ai",
        notes="Fast open-model inference with a free developer tier.",
        tags=("free", "fast"),
    ),
    ProviderPreset(
        id="gemini",
        label="Google Gemini",
        kind="openai-compatible",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        models=("gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.0-flash"),
        docs_url="https://aistudio.google.com/app/apikey",
        notes="The Gemini models through the OpenAI-compatible endpoint.",
        tags=("official", "free"),
    ),
    ProviderPreset(
        id="xai",
        label="xAI (Grok)",
        kind="openai-compatible",
        base_url="https://api.x.ai/v1",
        models=("grok-4", "grok-3-mini", "grok-code-fast-1"),
        docs_url="https://console.x.ai",
        notes="The Grok models, including the coding model.",
        tags=("official", "coding"),
    ),
    ProviderPreset(
        id="github",
        label="GitHub Models",
        kind="openai-compatible",
        base_url="https://models.github.ai/inference",
        models=("openai/gpt-4.1", "meta/Llama-3.3-70B-Instruct", "mistral-ai/Codestral-2501"),
        docs_url="https://github.com/settings/tokens",
        notes="Uses a GitHub personal access token with the models scope.",
        tags=("free", "coding"),
    ),
    ProviderPreset(
        id="ollama",
        label="Ollama (local)",
        kind="openai-compatible",
        base_url="http://127.0.0.1:11434/v1",
        models=("qwen2.5-coder", "llama3.2", "deepseek-r1"),
        docs_url="https://ollama.com/library",
        notes="A model server on this host. No API key required.",
        tags=("local", "free"),
        requires_key=False,
    ),
    ProviderPreset(
        id="lmstudio",
        label="LM Studio (local)",
        kind="openai-compatible",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen2.5-coder-7b", "llama-3.2-3b-instruct"),
        docs_url="https://lmstudio.ai",
        notes="A local model server. No API key required.",
        tags=("local", "free"),
        requires_key=False,
    ),
    ProviderPreset(
        id="custom",
        label="Custom OpenAI-compatible endpoint",
        kind="openai-compatible",
        base_url="",
        models=(),
        docs_url="",
        notes="Any endpoint that speaks the OpenAI chat-completions protocol.",
        tags=("custom",),
    ),
)


def find_preset(preset_id: str) -> ProviderPreset | None:
    """The preset with the given id."""
    needle = (preset_id or "").strip().lower()
    for preset in PROVIDER_PRESETS:
        if preset.id == needle:
            return preset
    return None


def preset_payloads() -> list[dict[str, Any]]:
    """The whole catalogue as JSON payloads."""
    return [preset.payload() for preset in PROVIDER_PRESETS]


def agent_provider_id(preset_id: str) -> str:
    """The provider id used inside ``opencode.json``."""
    slug = re.sub(r"[^a-z0-9-]+", "-", (preset_id or "").strip().lower()).strip("-")
    if not slug:
        raise ProviderPresetError("The provider id is invalid.")
    return slug


def agent_env_name(preset_id: str) -> str:
    """The environment variable that carries the API key of a provider."""
    slug = agent_provider_id(preset_id).upper().replace("-", "_")
    return f"{ENV_PREFIX}{slug}_API_KEY"


def normalise_models(models: list[str] | tuple[str, ...] | None) -> list[str]:
    """Validate and de-duplicate a list of model ids."""
    result: list[str] = []
    for model in models or []:
        identifier = str(model).strip()
        if not identifier:
            continue
        if not MODEL_ID_RE.match(identifier):
            raise ProviderPresetError(f"The model id '{identifier}' is invalid.")
        if identifier not in result:
            result.append(identifier)
    if len(result) > MAX_MODELS_PER_PROVIDER:
        raise ProviderPresetError(
            f"A provider may not expose more than {MAX_MODELS_PER_PROVIDER} models."
        )
    return result


def validate_base_url(base_url: str, *, required: bool = False) -> str:
    """Validate the base URL of a provider."""
    value = (base_url or "").strip().rstrip("/")
    if not value:
        if required:
            raise ProviderPresetError("The base URL is required.")
        return ""
    if len(value) > 512:
        raise ProviderPresetError("The base URL is too long.")
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https"):
        raise ProviderPresetError("The base URL must use http or https.")
    if not parsed.hostname:
        raise ProviderPresetError("The base URL does not contain a host.")
    if parsed.username or parsed.password:
        raise ProviderPresetError("The base URL may not contain credentials.")
    if parsed.query or parsed.fragment:
        raise ProviderPresetError("The base URL may not contain a query or fragment.")
    return value


def build_opencode_provider(
    preset: ProviderPreset,
    *,
    base_url: str = "",
    models: list[str] | tuple[str, ...] | None = None,
    label: str = "",
) -> dict[str, Any]:
    """Build the ``opencode.json`` entry of a provider.

    The API key is referenced through an environment variable, so the
    configuration file itself never holds a secret.
    """
    resolved_url = validate_base_url(base_url) or preset.base_url
    model_ids = normalise_models(models if models else preset.models)
    if not model_ids:
        raise ProviderPresetError("A provider needs at least one model.")

    settings: dict[str, Any] = {}
    if preset.kind == "openai-compatible":
        if not resolved_url:
            raise ProviderPresetError("The base URL is required.")
        settings["baseURL"] = resolved_url
        settings["apiKey"] = "{env:" + agent_env_name(preset.id) + "}"
    else:
        settings["apiKey"] = "{env:" + agent_env_name(preset.id) + "}"

    package = (
        "@ai-sdk/anthropic"
        if preset.kind == "anthropic"
        else "@opencode/ai/providers/openai-compatible"
    )
    encoded_models: dict[str, Any] = {}
    for model_id in model_ids:
        encoded_models[model_id] = {
            "name": model_id,
            "modelID": model_id,
            "capabilities": {"tools": True, "input": ["text"], "output": ["text"]},
            "limit": {
                "context": DEFAULT_CONTEXT_WINDOW,
                "output": DEFAULT_OUTPUT_TOKENS,
            },
        }

    return {
        "name": (label or preset.label)[:128],
        "package": package,
        "settings": settings,
        "models": encoded_models,
    }


def agent_model_reference(provider_id: str, model_id: str) -> str:
    """The ``provider/model`` reference used by the agent and the CLI."""
    provider = agent_provider_id(provider_id)
    model = (model_id or "").strip()
    if not model:
        raise ProviderPresetError("The model is required.")
    if not MODEL_ID_RE.match(model):
        raise ProviderPresetError(f"The model id '{model}' is invalid.")
    return f"{provider}/{model}"


def validate_model_reference(model: str) -> str:
    """Validate a ``provider/model`` reference.

    Only the first slash separates the provider from the model, so a model id
    may contain slashes itself (``deepseek/deepseek-chat``).
    """
    raw = (model or "").strip()
    if not raw:
        return ""
    provider_id, _, model_id = raw.partition("/")
    if not provider_id or not model_id:
        raise ProviderPresetError("The model must use the provider/model format.")
    if not MODEL_ID_RE.match(provider_id):
        raise ProviderPresetError("The provider id of the model is invalid.")
    if not MODEL_ID_RE.match(model_id):
        raise ProviderPresetError("The model id is invalid.")
    return raw

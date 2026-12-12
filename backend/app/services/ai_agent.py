"""The AI assistant agent.

This module contains the provider-agnostic chat pipeline:

* :func:`build_system_prompt` assembles the system prompt the way a
  terminal agent (OpenCode CLI / Claude Code) does - a role description, the
  operating rules, the available ChatOps tools and the skills that match the
  operator's request.
* :class:`ProviderClient` speaks to the configured upstream provider
  (Anthropic, any OpenAI-compatible endpoint, or Ollama).
* :func:`run_chat` runs the full request loop: call the model, execute the
  requested tools, feed the results back, repeat until the model answers or
  the iteration budget is exhausted.

The agent never returns an API key: provider credentials are decrypted only
for the duration of the upstream call.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import secret_manager
from app.db.models import AIMessage, AIProvider, AISettings, AISkill
from app.services import ai_chatops, ai_local, ai_opencode, ai_skills

# The default system prompt: a terminal-agent style operating manual. It is
# intentionally written as instructions to an agent working on a real server,
# not as a chat-bot persona.
DEFAULT_SYSTEM_PROMPT = """You are the NexoPanel AI Assistant, a terminal-style operations agent working directly on this server's control plane.

Operating rules:
1. Act, do not describe. Use the ChatOps tools to gather real facts (service states, resource usage, container status, logs, traffic) before answering an operational question. Never invent numbers.
2. Prefer the smallest change that fixes the problem, and re-verify after each change.
3. Destructive actions (restarting a service, stopping a container, running a shell command) are only available when the operator has explicitly enabled them. If a tool is refused, explain what the operator needs to enable instead of trying to work around it.
4. Report the commands or actions you actually performed, with their results.
5. Read-only first: inspecting state is always safe, changing state is not.
6. Keep answers concise and operational. Use short paragraphs or bullet lists, and show commands in fenced code blocks.
7. Skills are authoritative playbooks. When a skill matches the request, follow its procedure and its safety rules exactly.

If the request is about the panel UI itself (adding users, changing roles, panel settings), answer from the panel's own conventions rather than guessing at a third-party interface.
"""

# The default endpoints per provider kind.
DEFAULT_BASE_URLS = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com",
    "ollama": "http://127.0.0.1:11434",
}

# Default models offered in the Models tab when a provider does not report any.
DEFAULT_MODELS = {
    "anthropic": ["claude-opus-4-5", "claude-sonnet-4-5", "claude-haiku-4-5"],
    "openai": ["gpt-4o", "gpt-4o-mini", "o3-mini"],
    "ollama": ["llama3.2", "qwen2.5", "deepseek-r1"],
    "custom": [],
    "local": [ai_local.DEFAULT_LOCAL_ALIAS],
}

# The compact operating manual used by the local, lightweight engine.
#
# The models that run on the panel host are small (1-3B parameters), so the
# full prompt would eat most of the context window. The compact variant
# keeps the same rules but says them in far fewer tokens.
COMPACT_SYSTEM_PROMPT = """You are the NexoPanel AI Assistant, a terminal-style operations agent working on this server's control plane.

Rules:
1. Act, do not describe. Use the ChatOps tools to read real state before answering an operational question. Never invent numbers.
2. Change as little as possible, and re-check after each change.
3. Destructive tools are unavailable unless the operator enabled them. Say so instead of trying to work around it.
4. Report the actions you performed and their results.
5. Read-only first. Be concise: short paragraphs or bullet lists, commands in code blocks.
6. When a skill matches, follow its procedure and safety rules exactly.
"""


class ProviderError(RuntimeError):
    """Raised when an upstream provider call fails."""


@dataclass
class ToolCall:
    """A tool invocation requested by the model."""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class ProviderResponse:
    """The normalised result of one upstream completion request."""

    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# System prompt assembly
# ---------------------------------------------------------------------------
def _skill_block(skill: AISkill, compact: bool = False) -> str:
    keywords = ", ".join(skill.trigger_keywords or [])
    content = skill.content.strip()
    if compact:
        # A small model does not need the whole playbook; the headline rules
        # are enough to keep it on the right track.
        content = content[:1400]
    return (
        f"## Skill: {skill.name}\n"
        f"Trigger keywords: {keywords}\n\n"
        f"{content}\n"
    )


def build_system_prompt(
    settings_row: AISettings | None,
    matched_skills: list[AISkill],
    tool_schemas: list[dict[str, Any]],
    chat_type: str = "general",
    compact: bool = False,
    chatops_enabled: bool = True,
) -> str:
    """Build the system prompt for one request.

    The prompt is layered like a terminal agent's context window:

    1. the base role and operating rules,
    2. the operator's custom instructions (if any),
    3. the tool catalogue,
    4. the skills whose trigger keywords matched the request,
    5. the session type (general / website).

    ``compact`` produces a shorter variant for the small models that run on
    the panel host, where the context window is the scarce resource.
    """
    base = (settings_row.system_prompt if settings_row and settings_row.system_prompt else "").strip()
    parts: list[str] = [base or (COMPACT_SYSTEM_PROMPT if compact else DEFAULT_SYSTEM_PROMPT)]

    if settings_row and settings_row.system_prompt.strip():
        parts.append(
            "# Operator instructions\n"
            "The operator has customised the base instructions above. Follow both; "
            "the operator instructions take precedence when they conflict."
        )

    if tool_schemas:
        rendered = []
        for tool in tool_schemas:
            props = tool.get("input_schema", {}).get("properties", {}) or {}
            required = set(tool.get("input_schema", {}).get("required", []) or [])
            args = ", ".join(
                f"{name}{'' if name not in required else ''} ({meta.get('type', 'string')})"
                for name, meta in props.items()
            )
            line = f"- `{tool['name']}`: {tool['description']}"
            if args and not compact:
                line += f" Args: {args}"
            rendered.append(line)
        parts.append("# ChatOps tools\n" + "\n".join(rendered))
    elif not chatops_enabled:
        # The operator switched the ChatOps tools off.  The base instructions
        # tell the assistant to gather real facts with them, so the prompt has
        # to say that they are unavailable - otherwise the model keeps asking
        # for a tool that is not offered any more.
        parts.append(
            "# ChatOps tools\n"
            "The operator disabled the ChatOps tools for this assistant. You have "
            "no tool to inspect the host, so answer from the request and the panel "
            "data you were given, and say plainly that you could not verify the "
            "live state of the server."
        )

    if matched_skills:
        parts.append(
            "# Matching skills\n"
            "The following skill packs matched this request. Follow their procedures.\n\n"
            + "\n".join(_skill_block(skill, compact=compact) for skill in matched_skills)
        )

    if chat_type == "website":
        parts.append(
            "# Session type: website\n"
            "This is a website-type session (`chat_type=website`). The aaPanel Site Design "
            "skill is available here. For panel administration tasks, direct the operator "
            "to a normal chat session instead of acting on the server."
        )
    else:
        parts.append(
            "# Session type: general\n"
            "This is a general panel session. Website UI design work belongs in a "
            "website-type session (`chat_type=website`); point the operator there instead "
            "of authoring a site here."
        )

    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Provider clients
# ---------------------------------------------------------------------------
class ProviderClient:
    """Talks to one upstream model provider."""

    def __init__(self, provider: AIProvider, api_key: str) -> None:
        self.provider = provider
        self.api_key = api_key
        self.kind = (provider.kind or "openai").lower()
        base = (provider.base_url or "").strip() or DEFAULT_BASE_URLS.get(self.kind, "")
        if not base and self.kind == ai_local.LOCAL_PROVIDER_KIND:
            base = ai_local.engine_base_url()
        self.base_url = base.rstrip("/")
        self.timeout = httpx.Timeout(120.0, connect=15.0)

    # -- helpers ---------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        headers = {"content-type": "application/json"}
        if self.kind == "anthropic":
            headers["x-api-key"] = self.api_key
            headers["anthropic-version"] = "2023-06-01"
        elif self.api_key:
            headers["authorization"] = f"Bearer {self.api_key}"
        return headers

    def _endpoint(self, path: str) -> str:
        """Join *path* onto the provider base URL.

        The base URL may or may not already include the ``/v1`` prefix, so
        both ``https://api.example.com`` and ``https://api.example.com/v1``
        resolve to ``https://api.example.com/v1/...``.
        """
        if self.base_url.endswith(path):
            return self.base_url
        if self.base_url.endswith("/v1") and path.startswith("/v1/"):
            return f"{self.base_url}{path[3:]}"
        return f"{self.base_url}{path}"

    # -- public API ------------------------------------------------------
    async def complete(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float = 0.2,
    ) -> ProviderResponse:
        if self.kind == "anthropic":
            return await self._complete_anthropic(
                model=model, system=system, messages=messages, tools=tools, temperature=temperature
            )
        return await self._complete_openai(
            model=model, system=system, messages=messages, tools=tools, temperature=temperature
        )

    async def list_models(self) -> list[str]:
        """Ask the provider which models it exposes."""
        try:
            if self.kind == "anthropic":
                url = self._endpoint("/v1/models")
                async with httpx.AsyncClient(timeout=self.timeout, headers=self._headers()) as client:
                    res = await client.get(url)
                res.raise_for_status()
                payload = res.json()
                data = payload.get("data") or []
                return [str(item.get("id")) for item in data if item.get("id")]
            url = self._endpoint("/v1/models")
            async with httpx.AsyncClient(timeout=self.timeout, headers=self._headers()) as client:
                res = await client.get(url)
            res.raise_for_status()
            payload = res.json()
            data = payload.get("data") or payload.get("models") or []
            names: list[str] = []
            for item in data:
                if isinstance(item, str):
                    names.append(item)
                elif isinstance(item, dict):
                    identifier = item.get("id") or item.get("name") or item.get("model")
                    if identifier:
                        names.append(str(identifier))
            return names
        except Exception as exc:  # noqa: BLE001 - a listing failure is not fatal
            raise ProviderError(f"Could not list models: {exc}") from exc

    # -- Anthropic -------------------------------------------------------
    async def _complete_anthropic(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float,
    ) -> ProviderResponse:
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": 4096,
            "temperature": temperature,
            "system": system,
            "messages": messages,
        }
        if tools:
            payload["tools"] = [
                {
                    "name": tool["name"],
                    "description": tool["description"],
                    "input_schema": tool.get("input_schema", {"type": "object", "properties": {}}),
                }
                for tool in tools
            ]

        url = self._endpoint("/v1/messages")
        async with httpx.AsyncClient(timeout=self.timeout, headers=self._headers()) as client:
            res = await client.post(url, json=payload)
        if res.status_code >= 400:
            raise ProviderError(f"{self.kind} provider returned HTTP {res.status_code}: {res.text[:500]}")
        data = res.json()

        text_parts: list[str] = []
        calls: list[ToolCall] = []
        for block in data.get("content", []) or []:
            block_type = block.get("type")
            if block_type == "text":
                text_parts.append(block.get("text") or "")
            elif block_type == "tool_use":
                calls.append(
                    ToolCall(
                        id=str(block.get("id") or ""),
                        name=str(block.get("name") or ""),
                        arguments=block.get("input") or {},
                    )
                )

        usage = data.get("usage") or {}
        return ProviderResponse(
            content="\n".join(part for part in text_parts if part).strip(),
            tool_calls=calls,
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            model=str(data.get("model") or model),
            raw=data,
        )

    # -- OpenAI-compatible ------------------------------------------------
    async def _complete_openai(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float,
    ) -> ProviderResponse:
        wire_messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for message in messages:
            role = message.get("role", "user")
            content = message.get("content", "")
            if role == "tool":
                wire_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": message.get("tool_call_id", ""),
                        "content": content if isinstance(content, str) else json.dumps(content),
                    }
                )
                continue
            wire_messages.append({"role": role, "content": content})

        payload: dict[str, Any] = {
            "model": model,
            "messages": wire_messages,
            "temperature": temperature,
        }
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool["description"],
                        "parameters": tool.get("input_schema", {"type": "object", "properties": {}}),
                    },
                }
                for tool in tools
            ]

        url = self._endpoint("/v1/chat/completions")
        async with httpx.AsyncClient(timeout=self.timeout, headers=self._headers()) as client:
            res = await client.post(url, json=payload)
        if res.status_code >= 400:
            raise ProviderError(f"{self.kind} provider returned HTTP {res.status_code}: {res.text[:500]}")
        data = res.json()

        choices = data.get("choices") or []
        message: dict[str, Any] = {}
        if choices:
            message = choices[0].get("message") or {}

        content = message.get("content")
        if isinstance(content, list):  # some gateways return content parts
            content = "\n".join(
                part.get("text", "") for part in content if isinstance(part, dict)
            )
        calls: list[ToolCall] = []
        for raw_call in message.get("tool_calls") or []:
            function = raw_call.get("function") or {}
            arguments = function.get("arguments")
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments or "{}")
                except json.JSONDecodeError:
                    arguments = {"_raw": arguments}
            calls.append(
                ToolCall(
                    id=str(raw_call.get("id") or ""),
                    name=str(function.get("name") or ""),
                    arguments=arguments if isinstance(arguments, dict) else {},
                )
            )

        usage = data.get("usage") or {}
        return ProviderResponse(
            content=(content or "").strip(),
            tool_calls=calls,
            input_tokens=int(usage.get("prompt_tokens") or 0),
            output_tokens=int(usage.get("completion_tokens") or 0),
            model=str(data.get("model") or model),
            raw=data,
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def mask_secret(value: str | None) -> str:
    """Return a safe hint for an API key, e.g. ``sk-ab...yz``."""
    if not value:
        return ""
    text = str(value)
    if len(text) <= 10:
        return "*" * len(text)
    return f"{text[:4]}...{text[-2:]}"


def decrypt_provider_key(provider: AIProvider) -> str:
    """Decrypt a provider's API key; returns "" when unset or unreadable."""
    if not provider.api_key_encrypted:
        return ""
    try:
        return secret_manager.decrypt(provider.api_key_encrypted)
    except Exception:  # noqa: BLE001 - a broken key must not crash the listing
        return ""


async def get_settings_row(db: AsyncSession) -> AISettings:
    """Return the singleton settings row, creating it on first use.

    The row always has id 1 so a race between two concurrent requests cannot
    create two different configurations.
    """
    row = await db.get(AISettings, 1)
    if row is None:
        row = AISettings(id=1)
        db.add(row)
        await db.flush()
    return row


async def get_default_provider(db: AsyncSession) -> AIProvider | None:
    """The provider used when the operator has not chosen one explicitly."""
    providers = (
        (await db.execute(select(AIProvider).where(AIProvider.is_enabled.is_(True)))).scalars().all()
    )
    if not providers:
        return None
    for provider in providers:
        if provider.is_default:
            return provider
    return providers[0]


async def get_enabled_skills(db: AsyncSession) -> list[AISkill]:
    """Every enabled skill pack installed on this panel."""
    rows = (
        (
            await db.execute(
                select(AISkill).where(AISkill.is_enabled.is_(True)).order_by(AISkill.id)
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


def provider_models(provider: AIProvider) -> list[str]:
    """The models a provider exposes (stored list plus the built-in defaults)."""
    models = [str(m) for m in (provider.models or []) if m]
    if not models:
        models = list(DEFAULT_MODELS.get((provider.kind or "").lower(), []))
    return models


async def conversation_messages(
    db: AsyncSession, conversation_id: int, limit: int = 40
) -> list[dict[str, Any]]:
    """The recent turns of a conversation, in the shape the providers expect."""
    rows = (
        (
            await db.execute(
                select(AIMessage)
                .where(AIMessage.conversation_id == conversation_id)
                .order_by(AIMessage.id.desc())
                .limit(max(1, min(limit, 200)))
            )
        )
        .scalars()
        .all()
    )
    ordered = list(reversed(rows))
    return [
        {
            "role": row.role,
            "content": row.content,
            "tool_call_id": row.tool_calls[0].get("id") if row.tool_calls else "",
        }
        for row in ordered
        if row.role in {"user", "assistant", "tool"}
    ]


# ---------------------------------------------------------------------------
# The chat loop
# ---------------------------------------------------------------------------
async def run_agent_chat(
    *,
    user_message: str,
    model: str,
    settings_row: AISettings,
    working_dir: str = "",
    agent_session_id: str | None = None,
    conversation_title: str = "",
) -> dict[str, Any]:
    """Run one turn of the OpenCode agent.

    The agent runs its own tool loop (read, edit, shell, grep, web fetch) in a
    working directory on this server. The panel only stores the answer and
    the tool calls it reported.
    """
    directory = (working_dir or settings_row.agent_working_dir or "").strip() or ai_opencode.DEFAULT_WORKING_DIR
    agent = (settings_row.agent_name or "").strip() or "build"
    timeout = max(60, min(int(settings_row.agent_timeout or 900), 3600))

    # The agent runs on demand: a chat that needs it starts the service
    # first, so the operator does not have to start it by hand.  A local
    # model needs the local engine as well; check it before the agent makes
    # a request that can only fail with a bare connection error.
    try:
        await ai_opencode.require_local_engine(model)
    except ai_opencode.AgentError as exc:
        raise ProviderError(str(exc)) from exc
    started, detail = await ai_opencode.ensure_running()
    if not started:
        raise ProviderError(detail or "The OpenCode agent is not available.")

    try:
        result = await ai_opencode.run_agent(
            session_id=agent_session_id,
            title=conversation_title or (user_message.strip().splitlines() or ["New Chat"])[0][:80],
            message=(
                f"{ai_opencode.AGENT_REPORT_GUIDANCE}\n\n{user_message.strip()}"
            ),
            model=model or ai_opencode.configured_model() or "nexopanel-local",
            working_dir=directory,
            agent=agent,
            timeout=timeout,
        )
        # The run counts as activity, so the idle timer starts again.
        ai_opencode.mark_activity()
    except ai_opencode.AgentError as exc:
        raise ProviderError(f"The OpenCode agent failed: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - surfaced as a provider error
        raise ProviderError(f"The OpenCode agent failed: {exc}") from exc

    return {
        "content": result.get("content") or "",
        "tools": result.get("tools") or [],
        "input_tokens": int(result.get("input_tokens") or 0),
        "output_tokens": int(result.get("output_tokens") or 0),
        "model": result.get("model") or model,
        "elapsed_seconds": result.get("elapsed_seconds") or 0,
        "session_id": result.get("session_id") or "",
    }


async def run_chat(
    *,
    db: AsyncSession,
    provider: AIProvider,
    model: str,
    user_message: str,
    history: list[dict[str, Any]],
    settings_row: AISettings,
    matched_skills: list[AISkill],
    chat_type: str = "general",
    executor: Any = None,
    agent_session_id: str | None = None,
    conversation_title: str = "",
    images: list[dict[str, str]] | None = None,
    attachment_paths: list[str | tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Run the assistant turn.

    ``images`` carries the attachments that were converted into base64
    content parts for a vision-capable provider.  The text and PDF
    attachments are already part of ``user_message``.

    Returns a dictionary with the assistant's final text, the tools it used and
    the token counters.
    """
    if executor is None:
        from app.services.executor import get_node_executor

        executor = get_node_executor()

    if (provider.kind or "").lower() == ai_opencode.OPENCODE_PROVIDER_KIND:
        # Full agentic mode: the OpenCode CLI agent owns the session, its
        # tools and its context. Revalidate the saved source before every turn:
        # an application may have been replaced or removed since it was saved,
        # and a hosted source needs its narrow ACL before the agent can use it.
        from app.services.ai_agent_providers import (
            AgentProviderError,
            validate_managed_working_directory,
        )

        requested_directory = (
            (settings_row.agent_working_dir or "").strip()
            or ai_opencode.DEFAULT_WORKING_DIR
        )
        try:
            working_dir = await validate_managed_working_directory(
                db,
                requested_directory,
                executor=executor,
                grant_access=True,
            )
        except AgentProviderError as exc:
            raise ProviderError(str(exc)) from exc

        # The agent's tools are bounded by its working directory, so the
        # attachments are staged inside it for the duration of the turn.
        from app.services import ai_attachments

        try:
            staging_dir, staged_files = ai_attachments.stage_paths(
                list(attachment_paths or []), working_dir
            )
        except ai_attachments.AttachmentError as exc:
            raise ProviderError(str(exc)) from exc
        staged_note = ""
        if staged_files:
            listed = "\n".join(f"- {path}" for path in staged_files)
            staged_note = (
                "\n\nThe attached files are in the working directory:\n" f"{listed}"
            )
        try:
            return await run_agent_chat(
                user_message=f"{user_message}{staged_note}",
                model=model,
                settings_row=settings_row,
                working_dir=str(working_dir),
                agent_session_id=agent_session_id,
                conversation_title=conversation_title,
            )
        finally:
            ai_attachments.cleanup_staging(staging_dir)

    allow_destructive = bool(settings_row.destructive_allowed)
    # The "Enable ChatOps tools" switch has to be honoured: with the tools
    # switched off the assistant gets no tool schema at all and is told that
    # it cannot inspect the host.
    chatops_enabled = bool(settings_row.chatops_enabled)
    schemas = ai_chatops.tool_schemas(allow_destructive) if chatops_enabled else []

    is_local = (provider.kind or "").lower() == ai_local.LOCAL_PROVIDER_KIND
    # The local engine runs a small model with a limited context window, so
    # the prompt and the history are kept short.
    compact = is_local

    # A website-only skill pack is only available inside a website-type
    # session. Outside one it is not injected at all, and the general-session
    # instructions tell the assistant to point the operator at a website
    # session instead.
    matched_skills = [
        skill
        for skill in matched_skills
        if not ai_skills.is_website_only(skill) or chat_type == "website"
    ]

    system = build_system_prompt(
        settings_row,
        matched_skills,
        schemas,
        chat_type=chat_type,
        compact=compact,
        chatops_enabled=chatops_enabled,
    )

    api_key = decrypt_provider_key(provider)
    if not api_key and is_local:
        # The local engine's shared secret lives in /etc/nexopanel/llm.env,
        # not in the database.
        api_key = ai_local.engine_api_key()
    if not api_key and (provider.kind or "").lower() not in {"ollama"}:
        raise ProviderError(
            f"Provider '{provider.name}' has no API key configured. Add one in the Providers tab."
        )

    client = ProviderClient(provider, api_key)
    max_iterations = max(1, min(int(settings_row.max_iterations or 8), 24))

    messages: list[dict[str, Any]] = list(history)
    user_content: Any = user_message
    inline_images = [image for image in (images or []) if image.get("data")]
    if inline_images and (provider.kind or "").lower() == "anthropic":
        user_content = [{"type": "text", "text": user_message}]
        user_content.extend(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": image.get("media_type") or "image/jpeg",
                    "data": image["data"],
                },
            }
            for image in inline_images
        )
    elif inline_images and (provider.kind or "").lower() == "openai":
        user_content = [{"type": "text", "text": user_message}]
        user_content.extend(
            {
                "type": "image_url",
                "image_url": {
                    "url": (
                        f"data:{image.get('media_type') or 'image/jpeg'};"
                        f"base64,{image['data']}"
                    )
                },
            }
            for image in inline_images
        )
    messages.append({"role": "user", "content": user_content})

    tool_log: list[dict[str, Any]] = []
    total_input = 0
    total_output = 0
    final_text = ""
    started = time.monotonic()

    for iteration in range(max_iterations):
        try:
            response = await client.complete(
                model=model,
                system=system,
                messages=messages,
                tools=schemas,
                temperature=float(settings_row.temperature or 0.2),
            )
        except ProviderError:
            if not inline_images or iteration != 0:
                raise
            # The selected model does not accept image content parts. Retry
            # the same turn once without them; the operator still gets an
            # answer about the text of the prompt.
            messages[-1] = {
                "role": "user",
                "content": (
                    f"{user_message}\n\n[The attached image was not sent: "
                    "the selected model cannot read images.]"
                ),
            }
            inline_images = []
            response = await client.complete(
                model=model,
                system=system,
                messages=messages,
                tools=schemas,
                temperature=float(settings_row.temperature or 0.2),
            )
        total_input += response.input_tokens
        total_output += response.output_tokens
        final_text = response.content or final_text

        if not response.tool_calls:
            break

        if provider.kind == "anthropic":
            messages.append(
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments} for c in response.tool_calls],
                }
            )
            for call in response.tool_calls:
                result = await ai_chatops.execute_tool(
                    call.name,
                    call.arguments,
                    executor=executor,
                    db=db,
                    allow_destructive=allow_destructive,
                )
                tool_log.append({"tool": call.name, "arguments": call.arguments, "result": result})
                messages.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": call.id,
                                "content": ai_chatops.json_dumps(result),
                            }
                        ],
                    }
                )
        else:
            messages.append(
                {
                    "role": "assistant",
                    "content": response.content or "",
                    "tool_calls": [
                        {
                            "id": call.id,
                            "type": "function",
                            "function": {
                                "name": call.name,
                                "arguments": json.dumps(call.arguments),
                            },
                        }
                        for call in response.tool_calls
                    ],
                }
            )
            for call in response.tool_calls:
                result = await ai_chatops.execute_tool(
                    call.name,
                    call.arguments,
                    executor=executor,
                    db=db,
                    allow_destructive=allow_destructive,
                )
                tool_log.append({"tool": call.name, "arguments": call.arguments, "result": result})
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": ai_chatops.json_dumps(result),
                    }
                )
    else:
        final_text = final_text or (
            "The assistant reached its tool-iteration limit before producing an answer."
        )

    if not final_text and tool_log:
        final_text = "The requested tools were executed. Review the tool results above."

    return {
        "content": final_text,
        "tools": tool_log,
        "input_tokens": total_input,
        "output_tokens": total_output,
        "model": model,
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }

"""Database bootstrapper: creates tables and seeds default roles & admin user."""
from __future__ import annotations

import secrets

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rbac import ALL_PERMISSIONS
from app.core.security import hash_password
from app.db.models import AIProvider, AISkill, CronScript, PanelSetting, Role, User
from app.db.session import Base, engine
from app.services.ai_skills import SKILL_CATALOG


async def init_db_schema() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Lightweight additive column migration for existing SQLite deployments
        schedule_type_added = False
        for col_sql in (
            "ALTER TABLE ftp_accounts ADD COLUMN password_encrypted TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE ftp_accounts ADD COLUMN note VARCHAR(255) NOT NULL DEFAULT ''",
            "ALTER TABLE ftp_accounts ADD COLUMN expires_at DATETIME",
            # The AI module gained the lightweight-mode switch after the first
            # release that carried the table.
            "ALTER TABLE ai_settings ADD COLUMN lightweight_mode BOOLEAN NOT NULL DEFAULT 1",
            # Full agentic mode (the OpenCode CLI agent) was added later.
            "ALTER TABLE ai_settings ADD COLUMN agentic_mode BOOLEAN NOT NULL DEFAULT 0",
            "ALTER TABLE ai_settings ADD COLUMN agent_working_dir VARCHAR(512) NOT NULL DEFAULT ''",
            "ALTER TABLE ai_settings ADD COLUMN agent_model VARCHAR(128) NOT NULL DEFAULT ''",
            "ALTER TABLE ai_settings ADD COLUMN agent_name VARCHAR(64) NOT NULL DEFAULT 'build'",
            "ALTER TABLE ai_settings ADD COLUMN agent_timeout INTEGER NOT NULL DEFAULT 900",
            # The id of the OpenCode agent session behind a conversation.
            "ALTER TABLE ai_conversations ADD COLUMN agent_session_id VARCHAR(128) NOT NULL DEFAULT ''",
            # The files attached to a user message (name, kind and size).
            "ALTER TABLE ai_messages ADD COLUMN attachments JSON NOT NULL DEFAULT '[]'",
            # The Cron module gained the aaPanel-style task editor (execute
            # cycle builder, execute user, script body) after the first
            # release that carried the table.
            "ALTER TABLE cron_jobs ADD COLUMN schedule_type VARCHAR(16) NOT NULL DEFAULT 'day'",
            "ALTER TABLE cron_jobs ADD COLUMN schedule_time VARCHAR(16) NOT NULL DEFAULT '01:30'",
            "ALTER TABLE cron_jobs ADD COLUMN week_days VARCHAR(64) NOT NULL DEFAULT ''",
            "ALTER TABLE cron_jobs ADD COLUMN month_days VARCHAR(64) NOT NULL DEFAULT ''",
            # Tasks that existed before the task editor keep running
            # unprivileged; only newly created tasks may opt into root.
            "ALTER TABLE cron_jobs ADD COLUMN execute_user VARCHAR(32) NOT NULL DEFAULT 'nexopanel'",
            "ALTER TABLE cron_jobs ADD COLUMN script_type VARCHAR(16) NOT NULL DEFAULT 'bash'",
            "ALTER TABLE cron_jobs ADD COLUMN script_content TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE cron_jobs ADD COLUMN script_id INTEGER",
            "ALTER TABLE cron_jobs ADD COLUMN multiple_executions BOOLEAN NOT NULL DEFAULT 0",
            "ALTER TABLE cron_jobs ADD COLUMN run_count INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE cron_jobs ADD COLUMN backup_to VARCHAR(255) NOT NULL DEFAULT ''",
            "ALTER TABLE cron_jobs ADD COLUMN category VARCHAR(64) NOT NULL DEFAULT 'system'",
            "ALTER TABLE cron_jobs ADD COLUMN remark VARCHAR(255) NOT NULL DEFAULT ''",
            # Provider-specific agent connection metadata. Existing panels
            # need the column before the AI provider queries can start.
            "ALTER TABLE ai_providers ADD COLUMN agent_config JSON NOT NULL DEFAULT '{}'",
            # Automated deployment rollback metadata. New installations get
            # this from create_all(); this ALTER upgrades existing panels.
            "ALTER TABLE deployments ADD COLUMN previous_vhost TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE deployments ADD COLUMN source_revision VARCHAR(128) NOT NULL DEFAULT ''",
            "ALTER TABLE deployments ADD COLUMN active_job_id INTEGER",
            # A deployment may be published under a server address and a port
            # instead of a domain name.  The kind and the port complete the
            # route of the deployment.
            "ALTER TABLE deployments ADD COLUMN binding_type VARCHAR(16) NOT NULL DEFAULT 'domain'",
            "ALTER TABLE deployments ADD COLUMN bind_port INTEGER NOT NULL DEFAULT 0",
            # Immutable pre-deployment route snapshot plus the deletion claim
            # state. Existing installations receive them additively.
            "ALTER TABLE deployments ADD COLUMN original_vhost TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE deployments ADD COLUMN original_vhost_enabled BOOLEAN NOT NULL DEFAULT 0",
            "ALTER TABLE deployments ADD COLUMN vhost_managed BOOLEAN NOT NULL DEFAULT 0",
            "ALTER TABLE deployments ADD COLUMN cleanup_pending BOOLEAN NOT NULL DEFAULT 0",
            "ALTER TABLE deployments ADD COLUMN cleanup_started_at DATETIME",
            # The Rust runtime module. The table shipped with the very first
            # (orphaned) schema, so an installation that already has it needs
            # the newer columns added one by one.
            "ALTER TABLE rust_components ADD COLUMN framework VARCHAR(32) NOT NULL DEFAULT 'rust'",
            "ALTER TABLE rust_components ADD COLUMN crate_path VARCHAR(512) NOT NULL DEFAULT 'app'",
            "ALTER TABLE rust_components ADD COLUMN binary_name VARCHAR(128) NOT NULL DEFAULT 'app'",
            "ALTER TABLE rust_components ADD COLUMN workspace_path VARCHAR(512) NOT NULL DEFAULT ''",
            "ALTER TABLE rust_components ADD COLUMN port INTEGER NOT NULL DEFAULT 3000",
            "ALTER TABLE rust_components ADD COLUMN health_path VARCHAR(64) NOT NULL DEFAULT '/up'",
            "ALTER TABLE rust_components ADD COLUMN repo_url VARCHAR(512) NOT NULL DEFAULT ''",
            "ALTER TABLE rust_components ADD COLUMN repo_ref VARCHAR(128) NOT NULL DEFAULT ''",
            "ALTER TABLE rust_components ADD COLUMN cargo_features VARCHAR(512) NOT NULL DEFAULT ''",
            "ALTER TABLE rust_components ADD COLUMN npm_build BOOLEAN NOT NULL DEFAULT 1",
            "ALTER TABLE rust_components ADD COLUMN deploy_command VARCHAR(255) NOT NULL DEFAULT ''",
            "ALTER TABLE rust_components ADD COLUMN env_json JSON NOT NULL DEFAULT '{}'",
            "ALTER TABLE rust_components ADD COLUMN secrets_encrypted TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE rust_components ADD COLUMN last_build_status VARCHAR(32) NOT NULL DEFAULT ''",
            "ALTER TABLE rust_components ADD COLUMN last_deploy_at DATETIME",
            # The application hosting plane. Every site may own several
            # domains, run its own PHP version or its own Python runtime and
            # is bound to one database instance.
            "ALTER TABLE websites ADD COLUMN primary_domain VARCHAR(255)",
            "ALTER TABLE websites ADD COLUMN domain_aliases JSON NOT NULL DEFAULT '[]'",
            "ALTER TABLE websites ADD COLUMN is_catchall_fallback BOOLEAN NOT NULL DEFAULT 0",
            "ALTER TABLE websites ADD COLUMN ssl_mode VARCHAR(16) NOT NULL DEFAULT 'none'",
            "ALTER TABLE websites ADD COLUMN ssl_status VARCHAR(16) NOT NULL DEFAULT 'none'",
            "ALTER TABLE websites ADD COLUMN ssl_expires_at DATETIME",
            "ALTER TABLE websites ADD COLUMN ssl_cert_path VARCHAR(512) NOT NULL DEFAULT ''",
            "ALTER TABLE websites ADD COLUMN ssl_key_path VARCHAR(512) NOT NULL DEFAULT ''",
            "ALTER TABLE websites ADD COLUMN hsts BOOLEAN NOT NULL DEFAULT 0",
            "ALTER TABLE websites ADD COLUMN runtime_version VARCHAR(16)",
            "ALTER TABLE websites ADD COLUMN db_engine_version VARCHAR(64)",
            "ALTER TABLE websites ADD COLUMN entry_point VARCHAR(255) NOT NULL DEFAULT ''",
            "ALTER TABLE websites ADD COLUMN python_server_mode VARCHAR(32)",
            "ALTER TABLE websites ADD COLUMN mount_path VARCHAR(128) NOT NULL DEFAULT '/'",
            "ALTER TABLE websites ADD COLUMN env_vars TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE websites ADD COLUMN php_settings JSON NOT NULL DEFAULT '{}'",
            "ALTER TABLE websites ADD COLUMN app_slug VARCHAR(64)",
            "ALTER TABLE websites ADD COLUMN app_user VARCHAR(64)",
            # The creation wizard of the site list: a site knows how it was
            # created, what it was created from and where it is published.
            "ALTER TABLE websites ADD COLUMN description VARCHAR(255) NOT NULL DEFAULT ''",
            "ALTER TABLE websites ADD COLUMN category VARCHAR(64) NOT NULL DEFAULT 'default'",
            "ALTER TABLE websites ADD COLUMN source_type VARCHAR(32) NOT NULL DEFAULT 'manual'",
            "ALTER TABLE websites ADD COLUMN source_reference VARCHAR(512) NOT NULL DEFAULT ''",
            "ALTER TABLE websites ADD COLUMN bind_ports JSON NOT NULL DEFAULT '[]'",
            # The backup module records why a scheduled or manual backup failed
            # instead of squeezing the reason into the status column.
            "ALTER TABLE backup_manifests ADD COLUMN error_message TEXT NOT NULL DEFAULT ''",
        ):
            try:
                await conn.execute(text(col_sql))
                if "ADD COLUMN schedule_type" in col_sql:
                    schedule_type_added = True
            except Exception:
                pass

        # The canonical primary domain mirrors the domain of the site.  The
        # rows that existed before the hosting plane receive it here.
        try:
            await conn.execute(
                text(
                    "UPDATE websites SET primary_domain = domain "
                    "WHERE primary_domain IS NULL OR primary_domain = ''"
                )
            )
        except Exception:
            pass
        try:
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_websites_primary_domain "
                    "ON websites(primary_domain)"
                )
            )
        except Exception:
            pass
        try:
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_websites_app_slug "
                    "ON websites(app_slug)"
                )
            )
        except Exception:
            pass

        try:
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_deployments_active_job_id "
                    "ON deployments(active_job_id)"
                )
            )
        except Exception:
            pass
        # The route of a deployment is the host together with the port.  The
        # old unique index on the host alone is replaced: the same address
        # may carry several applications on different ports.
        try:
            await conn.execute(text("DROP INDEX IF EXISTS ux_deployments_domain"))
        except Exception:
            pass
        try:
            await conn.execute(text("DROP INDEX IF EXISTS ix_deployments_domain"))
        except Exception:
            pass
        try:
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_deployments_domain "
                    "ON deployments(domain)"
                )
            )
        except Exception:
            pass
        try:
            await conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS ux_deployments_route "
                    "ON deployments(domain, bind_port)"
                )
            )
        except Exception:
            # Existing installations with historical duplicate routes keep
            # their rows; new writes are still protected by the application
            # invariant and by fresh databases created from the model.
            pass

        # Tasks that existed before the task editor carry a hand-written cron
        # expression. Mark them as "custom" once, so the editor does not
        # silently replace their schedule with the default daily cycle.
        if schedule_type_added:
            try:
                await conn.execute(
                    text(
                        "UPDATE cron_jobs SET schedule_type = 'custom' "
                        "WHERE schedule <> '30 1 * * *'"
                    )
                )
            except Exception:
                pass


async def seed_defaults(db: AsyncSession, initial_admin_password: str | None = None) -> str | None:
    """Seed built-in RBAC roles and default admin user if missing. Returns generated password if created."""
    # 1. Administrator role
    admin_role = (await db.execute(select(Role).where(Role.name == "Administrator"))).scalar_one_or_none()
    if not admin_role:
        admin_role = Role(
            name="Administrator",
            description="Full unrestricted access to all NexoPanel modules",
            permissions=["*"] + ALL_PERMISSIONS,
            is_system=True,
        )
        db.add(admin_role)
        await db.flush()

    # 2. Operator role
    op_role = (await db.execute(select(Role).where(Role.name == "Site Operator"))).scalar_one_or_none()
    if not op_role:
        op_role = Role(
            name="Site Operator",
            description="Manage websites, files, SSL, and databases without system/RBAC privileges",
            permissions=[
                "dashboard:read",
                "websites:read",
                "websites:write",
                "subdomains:read",
                "subdomains:write",
                "apps:read",
                "apps:deploy",
                "rust:read",
                "rust:write",
                "files:read",
                "files:write",
                "ssl:read",
                "ssl:issue",
                "databases:read",
                "databases:write",
                "telemetry:read",
                "logs:read",
                "backups:read",
                "backups:write",
            ],
            is_system=True,
        )
        db.add(op_role)

    # 3. Read-Only Auditor role
    auditor_role = (await db.execute(select(Role).where(Role.name == "Auditor"))).scalar_one_or_none()
    if not auditor_role:
        auditor_role = Role(
            name="Auditor",
            description="Read-only observability and audit inspection",
            permissions=[p for p in ALL_PERMISSIONS if p.endswith(":read")],
            is_system=True,
        )
        db.add(auditor_role)

    await db.flush()

    # Keep built-in roles current when the panel is upgraded in place. The
    # administrator always retains the wildcard grant; auditors gain read-only
    # visibility into the new deployment history without gaining control over
    # application deployments.
    if "*" not in (admin_role.permissions or []):
        admin_role.permissions = ["*", *ALL_PERMISSIONS]
    if "deployments:read" not in (auditor_role.permissions or []):
        auditor_role.permissions = [*sorted(set(auditor_role.permissions or [])), "deployments:read"]

    # 4. Admin user
    admin_user = (await db.execute(select(User).where(User.username == "admin"))).scalar_one_or_none()
    generated_pw: str | None = None
    if not admin_user:
        generated_pw = initial_admin_password or secrets.token_urlsafe(16)
        admin_user = User(
            username="admin",
            email="admin@localhost.localdomain",
            password_hash=hash_password(generated_pw),
            role_id=admin_role.id,
            is_active=True,
        )
        db.add(admin_user)

    # 5. Default panel settings
    defaults = {
        "panel_title": "NexoPanel",
        "session_timeout_minutes": "60",
        "acme_email": "admin@localhost.localdomain",
        "acme_directory": "https://acme-v02.api.letsencrypt.org/directory",
    }
    for k, v in defaults.items():
        existing = (await db.execute(select(PanelSetting).where(PanelSetting.key == k))).scalar_one_or_none()
        if not existing:
            db.add(PanelSetting(key=k, value=v, is_secret=False))

    # 6. The bundled aaPanel skill packs. They ship with the panel so the
    #    assistant already knows how to handle WordPress, site design and
    #    website troubleshooting out of the box.
    for pack in SKILL_CATALOG:
        existing = (
            await db.execute(select(AISkill).where(AISkill.slug == pack.slug))
        ).scalar_one_or_none()
        if existing is None:
            db.add(
                AISkill(
                    slug=pack.slug,
                    name=pack.name,
                    description=pack.description,
                    content=pack.content,
                    trigger_keywords=list(pack.trigger_keywords),
                    source="catalog",
                    is_enabled=True,
                )
            )

    # 7. The built-in local llama.cpp engine. It is registered as a provider
    #    so the assistant works out of the box, without any API key. The
    #    shared secret lives in /etc/nexopanel/llm.env, not in the database.
    from app.services.ai_local import (
        LOCAL_PROVIDER_KIND,
        LOCAL_PROVIDER_NAME,
        engine_alias,
        engine_available,
        engine_base_url,
    )

    if engine_available():
        local_provider = (
            await db.execute(
                select(AIProvider).where(
                    AIProvider.kind == LOCAL_PROVIDER_KIND,
                    AIProvider.name == LOCAL_PROVIDER_NAME,
                )
            )
        ).scalar_one_or_none()
        if local_provider is None:
            db.add(
                AIProvider(
                    name=LOCAL_PROVIDER_NAME,
                    kind=LOCAL_PROVIDER_KIND,
                    base_url=engine_base_url(),
                    api_key_encrypted="",
                    default_model=engine_alias(),
                    models=[engine_alias()],
                    is_enabled=True,
                    is_default=True,
                    note="Local llama.cpp inference engine (no API key required).",
                )
            )

    # 8. The OpenCode CLI agent. It is registered as a provider so the
    #    assistant can be handed over to a real coding agent that runs on
    #    this server.
    from app.services.ai_opencode import (
        AGENT_PROVIDER_NAME,
        OPENCODE_PROVIDER_KIND,
        agent_available,
        agent_base_url,
    )

    if agent_available():
        agent_provider = (
            await db.execute(
                select(AIProvider).where(
                    AIProvider.kind == OPENCODE_PROVIDER_KIND,
                    AIProvider.name == AGENT_PROVIDER_NAME,
                )
            )
        ).scalar_one_or_none()
        if agent_provider is None:
            db.add(
                AIProvider(
                    name=AGENT_PROVIDER_NAME,
                    kind=OPENCODE_PROVIDER_KIND,
                    base_url=agent_base_url(),
                    api_key_encrypted="",
                    default_model="build",
                    models=["build", "plan"],
                    is_enabled=True,
                    is_default=False,
                    note="OpenCode CLI agent running on this server (no API key required).",
                )
            )

    # 9. The built-in script library of the Cron module. The operator gets a
    #    small catalogue of ready-made maintenance scripts they can edit,
    #    duplicate or remove.
    from app.services.cron_library import BUILTIN_SCRIPTS

    for entry in BUILTIN_SCRIPTS:
        existing = (
            await db.execute(
                select(CronScript).where(
                    CronScript.name == entry["name"],
                    CronScript.is_builtin.is_(True),
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            db.add(
                CronScript(
                    name=entry["name"],
                    script_type=entry["script_type"],
                    return_type=entry["return_type"],
                    remark=entry["remark"],
                    content=entry["content"],
                    is_builtin=True,
                )
            )

    await db.commit()
    return generated_pw

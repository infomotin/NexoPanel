# NexoPanel Developer Guide

> **Audience.** Developers who change NexoPanel. This document describes the
> **full structure** of the repository, the request path, the trust
> boundaries, the data model and the workflows of the project.
>
> **Companion documents.** The behaviour of the modules is described in
> [`hosting-plane.md`](./hosting-plane.md),
> [`automated-deployment-architecture.md`](./automated-deployment-architecture.md),
> [`ai-opencode-cli.md`](./ai-opencode-cli.md),
> [`docker-module.md`](./docker-module.md) and
> [`package-manager-module.md`](./package-manager-module.md). The operator
> view is in [`user-manual.md`](./user-manual.md).

---

## 1. The stack

| Layer | Technology |
|---|---|
| Control plane | Python 3.11+, FastAPI, SQLAlchemy 2.0 (async), SQLite 3 (WAL), Pydantic v2 / pydantic-settings |
| Frontend | Nuxt 3 (Vue 3 + TypeScript + Tailwind CSS), Pinia, xterm.js, lucide-vue-next |
| Templates | Jinja2 (the configuration files of the host) |
| Privileged helper | a separate root process (`nexopanel-daemon.service`) that speaks JSON over a `0600` Unix socket |
| Hosting | nginx, PHP-FPM, systemd units for Python, MariaDB/MySQL, PostgreSQL, certbot, BIND |

The panel is served on **one port** (`8443` by default): the API and the
prerendered bundle of the frontend live on the same origin.

---

## 2. Full structure of the repository

```
/opt/nexopanel
├── README.md                       the entry point: the boundaries, the quick start, the install
├── LICENSE                         MIT
├── architecture_spec.md            the UI/feature blueprint the clean-room implementation follows
│
├── backend/                        the FastAPI control plane
│   ├── requirements.txt            the pinned runtime dependencies
│   ├── pyproject.toml              the project metadata and the tool configuration (ruff, pytest)
│   ├── alembic.ini                 the configuration of the migration tool
│   ├── alembic/                    the migration environment (env.py, script.py.mako — no versions yet)
│   ├── app/
│   │   ├── main.py                 the ASGI application: lifespan, middleware, the static SPA
│   │   ├── api/
│   │   │   └── v1/                 one module per API area (24 routers, 23 prefixes — see section 5)
│   │   ├── core/                   the cross-cutting concerns
│   │   │   ├── config.py           the Settings class — every knob of the panel
│   │   │   ├── security.py         the tokens, the Fernet helpers, the password hashing
│   │   │   ├── rbac.py             the permission catalogue and the dependency of the endpoints
│   │   │   ├── audit.py            the append-only audit trail
│   │   │   ├── validators.py       the shared validators (domains, addresses, nginx values)
│   │   │   └── os_gate.py          the distribution gate of the startup
│   │   ├── db/
│   │   │   ├── models.py           the SQLAlchemy models — the whole data model (42 tables)
│   │   │   ├── session.py          the async engine and the session factory
│   │   │   └── bootstrap.py        the additive schema migration and the seed data
│   │   ├── drivers/                the adapters of the host (no business logic)
│   │   │   ├── distro/             the per-distribution paths and the service commands
│   │   │   ├── webserver/          the WebServerProvider and the NginxProvider
│   │   │   ├── acme/               the ACME providers (Cloudflare, DigitalOcean)
│   │   │   ├── mail/               the mail stack adapter
│   │   │   └── storage/            the storage adapter (local, S3-compatible)
│   │   ├── services/               the business logic — the pure part of the panel
│   │   │   ├── executor.py         the NodeExecutor: the narrow, audited interface to the host
│   │   │   ├── hosting/            the hosting plane (see section 7)
│   │   │   ├── deployment_*.py     the automated deployment module (see section 8)
│   │   │   ├── ai_*.py             the assistant, the providers, the agent, the models, the skills
│   │   │   ├── packages.py         the APT policy: the validation and the command construction
│   │   │   ├── apt_index.py        what the repositories of the host really offer
│   │   │   ├── php_runtime.py      the PHP versions of the host: repositories, pins and installation
│   │   │   ├── ftp_accounts.py      the FTP accounts of the host: the Unix accounts, pure-ftpd
│   │   │   ├── docker_manager.py    the Docker module: the parsers, the specification of a container, the catalogues
│   │   │   ├── databases.py        the database service
│   │   │   ├── rust.py             the Rust runtime components
│   │   │   ├── cron.py             the scheduler of the cron jobs
│   │   │   ├── cron_library.py     the built-in script library of the scheduler
│   │   │   ├── backups.py          the backup and the restore
│   │   │   ├── maildir.py          the mailbox of the host
│   │   │   ├── procinfo.py         the processes and the listening ports
│   │   │   ├── scheduler.py        the background scheduler of the panel
│   │   │   └── updater.py          the update check and the banner of the dashboard
│   │   └── templates/              the Jinja2 templates of the host
│   │       ├── nginx_vhost.conf.j2 the vhost of a deployment
│   │       ├── postfix_main.cf.j2  the main configuration of Postfix
│   │       ├── bind_zone.db.j2     the zone file of BIND
│   │       └── hosting/            the templates of the hosting plane
│   │           ├── nginx_site.conf.j2
│   │           ├── nginx_catchall.conf.j2
│   │           ├── nginx_redirect_alias.conf.j2
│   │           ├── php_fpm_pool.conf.j2
│   │           ├── panel_py.service.j2
│   │           ├── panel_py.socket.j2
│   │           ├── panel_py_runner.py
│   │           └── panel_acme_dns_hook.py
│   ├── daemon/
│   │   └── nexopanel_daemon.py     the only component that may change the host
│   └── tests/                      the test suite (35 modules, see section 11)
│
├── frontend/                        the Nuxt 3 application
│   ├── nuxt.config.ts               the configuration (SPA mode, Pinia, Tailwind)
│   ├── package.json                 the dependencies and the scripts
│   ├── layouts/default.vue          the shell: the sidebar, the top bar, the navigation filter
│   ├── middleware/auth.global.ts    the route guard
│   ├── stores/auth.ts               the session and the permission helpers
│   ├── composables/
│   │   ├── useApi.ts                the fetch wrapper with the token and the error handling
│   │   └── useDeploymentStream.ts   the SSE reader of a deployment console
│   ├── assets/css/main.css          the design tokens and the component classes
│   ├── pages/                       one file per page (23 pages)
│   └── .output/                     the built bundle — it is part of the repository
│
├── scripts/
│   ├── install.sh                   the installer of the panel and of the hosting plane
│   ├── update.sh                    the updater (fast-forward, rebuild, restart)
│   ├── build-package.sh             the self-contained release tarball
│   ├── install-llm.sh               the installer of the local inference engine
│   ├── install-agent.sh             the installer of the OpenCode agent service
│   ├── verify-hosting.sh            the check suite of the hosting plane
│   └── verify-ftp.sh                the check suite of the FTP module
│
├── docs/                            the documentation (this directory)
│   ├── user-manual.md               the operator guide
│   ├── developer-guide.md           this document
│   ├── hosting-plane.md             the behaviour of the hosting plane
│   ├── hosting-plane-upgrade.md     the control document of the hosting plane
│   ├── automated-deployment-architecture.md
│   ├── ai-opencode-cli.md
│   ├── docker-module.md             the behaviour of the Docker module
│   └── package-manager-module.md
│
├── client/                          the LEGACY prototype (React + Vite) — not shipped
├── server/                          the LEGACY prototype (Express + SQLite) — not shipped
└── dist/                            the release tarball of build-package.sh
```

> **`client/` and `server/` are historical.** They are the React/Express
> scaffolding of the first prototype. Nothing in the installer, the API or
> the frontend references them; the shipped panel is `backend/` +
> `frontend/`. They are kept for reference only.
>
> **`frontend/dist/` is a stale legacy prerender.** It was committed with the
> first commit and has never been rebuilt; the assets it references do not
> exist. Nothing reads it — the panel serves `frontend/.output/public`.

---

## 3. The runtime topology of an installation

| Component | Where | Notes |
|---|---|---|
| Control plane | `nexopanel.service` | `uvicorn app.main:app --host 0.0.0.0 --port 8443`, runs as `nexopanel` |
| Privileged helper | `nexopanel-daemon.service` | root, listens on `/run/nexopanel/daemon.sock` (mode `0600`) |
| Frontend | served by the control plane | `frontend/.output/public` is mounted at `/_nuxt`; the SPA fallback answers the rest |
| Local engine | `nexopanel-llm.service` | llama.cpp, optional |
| Coding agent | `nexopanel-opencode.service` | **on demand**: started by the request that needs it, stopped after the idle timeout |
| Database | `/var/lib/nexopanel/panel.db` | SQLite in WAL mode |

### The paths of the host

| Path | Owner of the path | Defined in |
|---|---|---|
| `/var/lib/nexopanel/panel.db` | the panel — the database | `Settings.DATABASE_PATH` |
| `/var/lib/nexopanel/deployments/` | the panel — the source and release trees | `Settings.DEPLOYMENT_WORKSPACE_DIR` |
| `/var/lib/nexopanel/cron/scripts/` | the panel — the scripts of the cron jobs | `Settings.CRON_SCRIPT_DIR` |
| `/var/log/nexopanel/` | the panel — the logs, the logs of the deployments | `Settings.LOG_DIR` |
| `/var/backups/nexopanel/` | the panel — the backups | `Settings.BACKUP_DIR` |
| `/etc/nexopanel/` | root — the master key, the ACME credentials, the environment of the agent | `Settings.MASTER_KEY_PATH`, `Settings.HOSTING_ACME_CREDENTIALS_FILE` |
| `/run/nexopanel/daemon.sock` | root — the socket of the privileged daemon | `Settings.DAEMON_SOCKET_PATH` |
| `/srv/apps/<slug>/` | the hosting plane — the root of an application, its virtual environment, its `.env` | `Settings.HOSTING_APP_ROOT` |
| `/var/log/panel/<slug>/` | the hosting plane — the logs of an application | `Settings.HOSTING_LOG_ROOT` |
| `/run/apps/<slug>/` | the hosting plane — the socket of a Python application | `Settings.HOSTING_RUNTIME_ROOT` |
| `/run/php/` | the hosting plane — the sockets of the PHP-FPM pools | `Settings.HOSTING_PHP_FPM_SOCKET_DIR` |
| `/usr/lib/nexopanel/` | the hosting plane — the runner of the Python units, the DNS-01 hook | `Settings.HOSTING_RUNNER_PATH`, `Settings.HOSTING_ACME_HOOK_PATH` |
| `/var/www/_letsencrypt/` | the hosting plane — the web root of the ACME challenge | `Settings.HOSTING_ACME_WEBROOT` |
| `/etc/nginx/sites-available/` | root — the server blocks of the sites and of the deployments | `hosting/templates.py` |
| `/etc/php/<VER>/fpm/pool.d/` | root — the pool of a PHP application | `hosting/php_fpm.py` |
| `/etc/systemd/system/panel-py@*` | root — the units of the Python applications | `hosting/python_app.py` |
| `/var/mail/vhosts/` | root — the mailboxes | `services/maildir.py` |
| `/etc/bind/zones/` | `bind` — the zone files | `drivers/distro/__init__.py` |
| `/var/lib/nexopanel/agent/` | the agent — its home and its workspace | `services/ai_opencode.py` |
| `/var/lib/nexopanel/ai-attachments/` | the panel — the private bytes of a prompt attachment | `Settings.AI_ATTACHMENT_DIR` |
| `/opt/opencode/bin/opencode` | root — the binary of the coding agent | `services/ai_opencode.py` |

The daemon enforces a **second, independent allowlist**: the prefixes it may
write to, the prefixes it may read from, the binaries it may start and the
argument grammar of each of them. A request that passes the validation of
the service layer can still be refused by the daemon.

---

## 4. The request path

```
browser
   │  Authorization: Bearer <jwt>  |  HttpOnly cookie + X-CSRF-Token
   ▼
app/main.py                 CORS, the double-submit CSRF middleware, the safe 422 handler
   ▼
app/api/v1/<area>.py        the request models (Pydantic) and the permission of the endpoint
   ▼
app/services/<module>.py    the policy: the validation, the plan, the rendering — no I/O
   ▼
app/services/executor.py    the NodeExecutor: the narrow, audited interface to the host
   ▼
backend/daemon/…            the privileged daemon: the second, independent allowlist
   ▼
the host                    nginx, systemd, the databases, certbot, BIND
```

Three rules hold everywhere:

1. **No shell.** Every binary is started with `asyncio.create_subprocess_exec`
   and an argument array. The grammar of the arguments is validated before
   the call.
2. **No privilege in the web process.** The worker runs as `nexopanel`; every
   privileged mutation travels over the Unix socket to the daemon, which
   checks the path, the binary and the shape of the arguments again.
3. **The policy is testable.** The modules under `app/services/` take plain
   data and an executor, never a request and never a database session.

---

## 5. The API surface

Every router is registered in `backend/app/api/v1/__init__.py` under the
prefix `/api/v1`.

| Prefix | Module | Permissions | Area |
|---|---|---|---|
| `/auth` | `auth.py` | public for the sign-in, `get_current_user` for the session | sign-in, sign-out, the session, the two-factor authentication |
| `/rbac` | `rbac.py` | `rbac:read`, `rbac:write` | the users, the roles and the permissions |
| `/sites` | `sites.py` | `websites:read|write|delete`, `subdomains:*` | the legacy site and subdomain module |
| `/websites` | `websites.py` | `websites:read|write|delete`, `ssl:issue`, `ssl:revoke`, `databases:write|delete` | **the application hosting plane** |
| `/apps` | `apps.py` | `apps:read`, `apps:deploy` | the one-click applications |
| `/files` | `files.py` | `files:read|write|delete` | the file manager |
| `/ftp` | `ftp.py` | `ftp:read|write|delete` | the FTP accounts and the FTP daemon |
| `/dns` | `dns.py` | `dns:read|write|delete` | the zones and the records |
| `/mail` | `mail.py` | `mail:read|write|delete` | the domains, the accounts, the inbox, the routing |
| `/ssl` | `ssl.py` | `ssl:read`, `ssl:issue`, `ssl:revoke` | the certificates |
| `/databases` | `db_admin.py` | `databases:read|write|delete` | the instances and the databases |
| `/terminal` | `terminal.py` | `terminal:execute` (checked inside the WebSocket) | the web terminal |
| `/backups` | `backups.py` | `backups:read|write|restore` | the backup and the restore |
| `/system` | `system.py` | `telemetry:read`, `dashboard:read`, `settings:read|write`, `logs:read|write`, `security:read` | the telemetry, the logs, the settings, the update check |
| `/system/packages` | `packages.py` | `packages:read|write` | the APT manager |
| `/firewall` | `firewall.py` | `firewall:read|write` | the firewall and the intrusion prevention |
| `/cron` | `cron.py` | `cron:read|write|delete` | the scheduled tasks |
| `/processes` | `processes.py` | `processes:read|write` | the task and process manager |
| `/rust` | `rust.py` | `rust:read|write|delete` | the Rust runtime components |
| `/deployments` | `deployments.py` | `deployments:read|write|delete` | **the automated application deployment** |
| `/deployments` | `deployment_sources.py` | `deployments:read` | the published source of a deployment (same prefix as the deployments above) |
| `/docker` | `docker.py` | `docker:read|write` | **the container manager** — 44 routes, see section 10 |
| `/security` | `security.py` | `security:read|write` | the SSH settings, the two-factor authentication, the audit trail |
| `/ai` | `ai.py` | `ai:read|write` | the assistant, the providers, the agent |

The interactive documentation (`/docs`, `/redoc`, `/openapi.json`) is served
**only outside production**, because it would publish the whole endpoint
inventory to an unauthenticated visitor.

Two details of the catalogue are worth knowing:

* `packages.py` carries the **nested** prefix `/system/packages`, so it is a
  sibling of the `/system` router, not a sub-router of it.
* The catalogue of `backend/app/core/rbac.py` holds 60 permissions. The
  wildcard `*` of the *Administrator* satisfies every one of them, so a
  permission that is missing from the catalogue is still reachable by an
  administrator.
* `/ai` also carries the attachment endpoints: `POST /ai/attachments` (one
  multipart upload), `GET /ai/attachments/{id}/download` and
  `DELETE /ai/attachments/{id}`. A chat turn and a CLI run receive the ids in
  `attachment_ids`; the service in `backend/app/services/ai_attachments.py`
  validates the magic bytes, extracts the text of a PDF and stages the image
  parts. The bytes live in `settings.AI_ATTACHMENT_DIR`
  (`/var/lib/nexopanel/ai-attachments`), never in the database.

### The backup module

`backend/app/services/backups.py` is the orchestration shared by the API,
the legacy cron tasks and the scheduler. `backend/app/api/v1/backups.py`
exposes it under `/backups`:

| Route | Permission | Effect |
|---|---|---|
| `GET /backups/overview` | `backups:read` | the counts, the total size, the last backup, the disk usage and the retention state |
| `GET /backups/targets` | `backups:read` | the website directories, the managed databases (with their engine) and the mail domains |
| `GET/POST /backups/jobs` | `backups:read\|write` | list or create a scheduled job (`website\|database\|mail`, five-field cron, retention count, enabled flag) |
| `PUT/DELETE /backups/jobs/{id}` | `backups:write` | edit or pause a job, or remove only its schedule (existing manifests are detached, not deleted) |
| `POST /backups/jobs/{id}/run` | `backups:write` | run a job immediately and record its manifest |
| `GET /backups/manifests` | `backups:read` | the history with `target_type`, `status` and `search` filters |
| `POST /backups/run` | `backups:write` | run a manual backup for one target |
| `POST /backups/manifests/{id}/verify` | `backups:restore` | recompute the checksum, compare the size and validate every tar member |
| `POST /backups/manifests/{id}/restore` | `backups:restore` | verify, then restore a website, mail directory or SQL dump |
| `GET /backups/manifests/{id}/download` | `backups:read` | download an archive inside `settings.BACKUP_DIR` |
| `DELETE /backups/manifests/{id}` | `backups:write` | delete a manifest and its archive (never a file outside the backup directory) |
| `POST /backups/prune` | `backups:write` | delete the manifests and archives older than `backup_retention_days` (default 14) |

The trust boundary is the same as the daemon's: a target identifier must be
a single path component (no separators, no `..`, no NUL); the archive is
written with a microsecond timestamp so two runs in the same second cannot
overwrite each other; the manifest records the SHA-256 checksum, the size
and, on failure, the `error_message` column added by the additive bootstrap
migration. `restore_backup_archive` validates every member before
extraction and rejects absolute paths, links and special files with
`UnsafeBackupArchive`; a restore first verifies the archive and refuses a
tampered one (`409`). When the panel account cannot read a root-owned website
or the `vmail` mail store, archival and extraction fall back to the
privileged daemon's argument-checked `tar`.

Scheduled jobs are registered in `backend/app/services/scheduler.py`
(`schedule_backup_job`, `unschedule_backup_job`, `_load_backup_job_schedules`)
with the same timezone and cron validation as the cron module. The job CRUD
endpoints update the running scheduler immediately, and startup reloads every
enabled job. Each run keeps the job's `retention_count` newest manifests and
deletes the older archives of that job; the global prune uses the panel
setting `backup_retention_days`. The S3 storage settings are still stored and
validated, but the transfer backend is local-only for now.

---

## 6. The data model

`backend/app/db/models.py` holds the models. The schema is created by
`Base.metadata.create_all()` and upgraded by the **additive** migrations of
`backend/app/db/bootstrap.py`, which run at every startup. There is no
downgrade path: a column is only ever added, and a change of meaning is
handled in the code. The `backend/alembic/` environment exists, but it has
no `versions/` directory yet — the bootstrap is the migration of record.

| Group | Models |
|---|---|
| Identity | `Role`, `User`, `AuditLog`, `PanelSetting` |
| Hosting | `Website`, `WebsiteDatabase`, `Subdomain`, `DatabaseInstance`, `ManagedDatabase`, `InstalledApp` |
| Deployment | `Deployment`, `DeploymentCredential`, `DeploymentSecret`, `DeploymentJob`, `DeploymentLog` |
| Name services | `DnsZone`, `DnsRecord`, `DnsProviderCredential`, `SslCertificate` |
| Mail | `MailDomain`, `Mailbox`, `MailAlias` |
| Host | `RustComponent`, `FirewallRule`, `CountryBlock`, `TrustedIp`, `CronJob`, `CronScript`, `CronLog`, `PackageOperation`, `BackupJob`, `BackupManifest`, `FileTrashItem`, `FtpAccount`, `FtpLogEntry` |
| Docker | `DockerRegistry`, `DockerContainerNote` |
| AI | `AIProvider`, `AIConversation`, `AIMessage`, `AIAttachment`, `AISkill`, `AISettings` |

Every model carries `node_id`, so the move to a real multi-node deployment
does not touch the domain logic.

### The privileged daemon

`backend/daemon/nexopanel_daemon.py` is the only component that may change
the host. It runs as `root`, listens on a `0600` Unix socket and speaks
newline-delimited JSON. It enforces:

* the write prefixes (`/etc/nginx/`, `/etc/bind/`, `/etc/postfix/`,
  `/etc/dovecot/`, `/etc/opendkim/`, `/etc/letsencrypt/`,
  `/etc/systemd/system/`, `/etc/php/`, `/etc/pure-ftpd/`, `/etc/shells`,
  `/srv/apps/`, `/var/log/panel/`, `/usr/lib/nexopanel/`, `/var/www/`,
  `/var/backups/nexopanel/`) and the read prefixes of the hosting
  configuration roots;
* a per-binary allowlist (nginx, systemctl, apt-get, certbot, the database
  clients, the mail tools, the firewall tools, docker, git, curl, tar, the
  PHP-FPM binaries, …) with a strict argument grammar per binary;
* the creation of the Linux accounts of the applications (`panel-<slug>`) and
  the POSIX ACLs that let the coding agent edit the sources of an
  application;
* the accounts of the FTP module (`ensure_ftp_user`, `remove_ftp_user`,
  `ftp_accounts_state`, `write_ftp_config`, `ftp_port_redirect`).

The write prefixes of the daemon and the validators of the services are two
independent sets: a change must pass both.

---

## 7. The hosting plane

The modules under `backend/app/services/hosting/` are free of FastAPI and of
the database. They take a `NodeExecutor` and plain data.

| Module | Responsibility |
|---|---|
| `domains.py` | the hostnames, the aliases, the slugs, the mount paths, the collisions |
| `spec.py` | the declarative description of a site (`SiteSpec`, `CatchAllSpec`) |
| `templates.py` | the validation and the rendering of every configuration file |
| `php_fpm.py` | the per-application PHP-FPM pools |
| `python_app.py` | the virtual environments, the environment files, the systemd units |
| `ssl.py` | the lifecycle of the ACME certificates |
| `databases.py` | the instances of MySQL/MariaDB and the per-application databases |
| `provisioner.py` | the atomic staging, the validation and the rollback |
| `verification.py` | the health-check suite |

The invariant is **one deployment, one root, one failure domain**: every
change of the host is staged, validated and either committed or rolled back
as a unit.

The catch-all of the host is a separate configuration
(`/etc/nginx/sites-available/00-panel-catchall.conf`) and the redirect
aliases of a site live in `<slug>.redirects.conf`, so neither of them can
ever fight with the server block of a site for the `default_server` role.

The details are in [`hosting-plane.md`](./hosting-plane.md).

### The PHP versions of the host

`backend/app/services/php_runtime.py` owns the versions of PHP the host
carries. It is free of FastAPI and of the database: it takes a `NodeExecutor`
and returns plain data.

| Function | Responsibility |
|---|---|
| `candidate_repositories()` | the suites the panel may take a version from: the release of the host first, then the older releases |
| `repository_packages()` | the packages a suite publishes, read over HTTPS and cached for six hours |
| `resolve_repositories()` | the suite that publishes a version, for several versions at once |
| `source_content()` / `preferences_content()` | the deb822 source and the pins of a suite |
| `ensure_repository()` | writes the key, the source and the pins, and refreshes the index of the host |
| `collect_runtimes()` | the state of every version: installed, available, running, and where it comes from |
| `install_version()` / `uninstall_version()` | the installation and the removal, including the repository and the shared package |

Two rules are worth knowing before changing the module:

* **The pins decide the health of the host.** Every package of a suite is
  pinned below the packages of the host (`Pin-Priority: 100`), but
  `php-common` is pinned above them (`Pin-Priority: 600`). The `php-common`
  of the distribution breaks the shared files of every other PHP version, so
  the package of the repository has to win - otherwise no old version can be
  installed next to the version of the distribution.
* **The key is embedded, not fetched blindly.** The public key of the
  repository of Ondřej Surý is part of the module, together with its
  fingerprint. The panel writes it to `/etc/apt/trusted.gpg.d/` and the source
  refers to it with `Signed-By`.

The endpoints are `POST /system/packages/php/install` and
`POST /system/packages/php/uninstall` (both stream their progress), and the
listing is `GET /system/runtimes/php`. Service control goes through
`POST /system/packages/curated/{slug}/control`: besides curated slugs it
accepts any verified `php<version>` from `HOSTING_PHP_VERSIONS`, so the PHP tab
can restart or stop an installed 7.0-7.3 service that is not in
`CURATED_STACK_CATALOG`. `DebianFamilyDriver._SERVICE_MAP` must carry the
matching `php<version>-fpm` units.

`GET /system/runtimes/python` uses `app.services.apt_index.candidates()` to
report `is_available` and `availability_note` for every version, and the
Installed DPKG endpoint (`GET /system/packages`) filters out non-installed
statuses while returning `total`, `offset` and the requested page.

---

## 8. The automated deployment module

| Module | Responsibility |
|---|---|
| `deployment_binding.py` | the route of a deployment: the parsing, the validation, the key of the vhost, the `listen` directives, the locality and the port probes |
| `deployment_source.py` | the ingestion: the safe extraction of an archive, the clone of a repository |
| `deployment_scanner.py` | the static detection of the runtime — it never imports or executes the code of the application |
| `deployment_schemas.py` | the Pydantic models of the plan, the canonical hash |
| `deployment_runtime.py` | the rootless Docker / Compose boundary |
| `deployment_orchestrator.py` | the release: the build, the database, the commands, the health, the route |
| `firewall.py` | the ufw rule of a route that runs on a port of its own |
| `deployment_publish.py` | the published source directory of a deployment below the web root |

### The route of a deployment

The route is the host together with the port. It is stored in `domain`
(the host), `binding_type` (`domain` or `ip_port`) and `bind_port` (`0`
means the standard web ports).

| Kind | Host | Port | Published as |
|---|---|---|---|
| `domain` | a name | `0` | the standard web ports, matched by the `Host` header |
| `domain` | a name | a port | the dedicated port, matched by the `Host` header |
| `ip_port` | an address of the node | a port | the socket `<address>:<port>` of the node |

The uniqueness of a deployment is the pair `(domain, bind_port)`, enforced by
the index `ux_deployments_route`. The ports `80` and `443` belong to the web
server of the host and are reserved; an explicit port has to be in the
range `1024`–`65535`; the address of an `ip_port` route has to be assigned
to the node itself.

A certificate belongs to a name that is reachable on the standard HTTP port,
so an address route and a dedicated port are served over plain HTTP: no
certificate, no managed DNS record and no row in `Website`.

The route may be changed after the creation with
`PUT /deployments/{id}/route`. The route is part of the approval envelope, so
the endpoint releases the route the deployment owned, resets the approval and
returns the deployment to the review state. A route that cannot receive a
certificate switches the TLS options of the plan off.

### The firewall of a dedicated port

A route with a port of its own is only reachable when the firewall of the host
allows that port. `app/services/firewall.py` owns that rule:

| Call | Effect |
|---|---|
| `ensure_route_port_allowed(executor, port=…, comment=…)` | `ufw --force rule allow proto tcp from any to any port <port> comment "NexoPanel deployment <id>"` |
| `release_route_port(executor, port=…, comment=…)` | the same rule with `rule delete allow …` |

The orchestrator opens the port before it publishes the route; the route
release - a route change or the deletion of the deployment - closes it again.
Only the rule with the comment of the deployment is closed, so a port the
operator opened by hand stays open. The command runs through the privileged
daemon, which validates the argument vector (`_validate_ufw`); it is never
passed through a shell. A route on the standard web ports does not touch the
firewall.

### The published source of a deployment

The source of a deployment is published below the web root, in a directory that
carries the name of the application (`/var/www/<application>`).
`app/services/deployment_publish.py` owns that directory:

| Call | Effect |
|---|---|
| `publish_source(db, deployment)` | moves the source of the deployment below the web root and records the new path |
| `published_source_path(deployment)` | the directory the deployment owns |
| `note_source_change(db, path)` | refreshes the digest of the source after a change and returns the deployment to the review state |
| `remove_published_source(path)` | removes the directory of a deleted deployment |

The published directory *is* the source of the deployment: the release is built
from it, and the copy of the tree in the release is verified against the digest
of the reviewed source. The directory belongs to the panel user and is not
readable by the web server, so the source of an application is never published
by accident. Because the file manager may edit the directory, a change
invalidates the approval of the deployment - the approval is bound to the
digest of the reviewed source tree.

The orchestrator accepts a source inside the deployment workspace or inside the
web root; every other directory is refused before the build starts.

### The Laravel options

A Laravel application carries a `laravel` section in its plan
(`DeploymentLaravelPlan` in `deployment_schemas.py`). It is part of the
approved plan and decides the deploy commands and the runtime environment of
the framework:

| Option | Effect |
|---|---|
| `run_migrations` | `/app/bin/<binary> migrate --force`; requires `database.enabled` |
| `optimize` | `/app/bin/<binary> cache:clear`; skipped for a Redis cache and for a database cache whose migrations do not run |
| `storage_link` | the link of `/app/public/storage` is part of the image of the release |
| `log_level` | the `LOG_LEVEL` of the framework |
| `cache_store` | the `CACHE_STORE` of the framework: `memory`, `database`, `redis`, `discard` or `failover` |
| `session_driver` | the `SESSION_DRIVER` of the framework: `file`, `database`, `redis`, `cookie` or `memory` |
| `queue_connection` | the `QUEUE_CONNECTION` of the framework: `database`, `redis`, `sqs`, `sync` or `discard` |

The commands of the framework run **before** the deploy commands of the
operator, because the cache is cleared after the migrations. The scanner sets
the neutral defaults for the plans of the other runtimes, so the section is
always present and always valid. For a Laravel Rust source the scanner reads
the drivers of the repository's `.env.example` and falls back to the stores
that match the release.

### The Laravel runtime

`deployment_scanner.py` resolves the version of a runtime from the **lockfile**
of the project, not from a hardcoded fallback:

| Runtime | Source of the constraints | Resolver |
|---|---|---|
| Node.js | `packages[*].engines.node` of `package-lock.json` / `npm-shrinkwrap.json`, plus the `engines.node` of the root manifest | `_resolve_node_version` |
| PHP / Laravel | the `require.php` of every package of `composer.lock` (`packages` and `packages-dev`), plus the `require.php` of the root `composer.json` | `_resolve_php_version` |

The parser understands the range syntax of npm **and** of Composer: the `||`
and `|` alternatives, the `^ ~ >= > <= < =` operators, bare and partial
versions and hyphen ranges. A range joins its alternatives with "OR", so its
lower bound is the **minimum** over the alternatives; the constraints of a
project are joined with "AND", so the requirement is the **maximum** over the
constraints. The resolver then picks the lowest **approved** release that
satisfies every constraint (`APPROVED_NODE_RELEASES`, `APPROVED_PHP_RELEASES`).
A project that pins an exact release keeps it; a project that needs a release
that is newer than every approved line is refused.

The runtime `laravel` identifies a PHP application of the Laravel framework.
`_detect_laravel` recognises it through the `laravel/framework` dependency of
the root `composer.json`; the generic PHP detection describes the same
application and is therefore not reported as an alternative. A root
`package.json` beside a Laravel application is the frontend build of the
framework, not a competing Node.js application.

The orchestrator builds such a release with `_laravel_dockerfile`: a Node.js
stage that runs the frontend build commands, and a PHP stage that carries the
extensions of the framework, installs the Composer dependencies and serves the
document root. The requests are answered by `_laravel_router`, the
front-controller router of the panel: it serves the static files of the
document root itself and hands every other request to `public/index.php`.

The `APP_KEY` of the framework is generated as `base64:<32 random bytes>`,
stored in the encrypted secret store and delivered as a secret file. The
migrations of the release run with `php artisan migrate --force` before the
release serves traffic.

The details are in
[`automated-deployment-architecture.md`](./automated-deployment-architecture.md).

---

## 9. The FTP module

The panel keeps the FTP accounts in its own database, but the FTP daemon of
the host (pure-ftpd) authenticates the accounts of the system through PAM.
An FTP account therefore needs **two** things: a row in `ftp_accounts` and a
Unix account with a password on the host. A row without the Unix account
shows up in the panel and refuses every login with
`530 Login authentication failed`.

`backend/app/services/ftp_accounts.py` owns that part of the module. It is
free of FastAPI and of the database: it takes a `NodeExecutor` and returns
plain data.

| Function | Responsibility |
|---|---|
| `validate_username()` / `validate_home()` | the name and the document root of an account — the roots of the panel decide |
| `ensure_account()` | creates the Unix account, sets the password, gives it the document root, locks a deactivated account |
| `remove_account()` | removes the Unix account again |
| `account_states()` | the state of the accounts of the host: exists, locked, uid, home |
| `read_configuration()` | the options of pure-ftpd as the host really has them (passive range, anonymous access, TLS and certificate) |
| `apply_configuration()` | writes the options of pure-ftpd and opens the ports in the firewall |
| `set_port()` | points the port the panel advertises to the daemon |
| `ensure_tls()` | enables explicit TLS (`TLS 1`), creates the self-signed certificate of pure-ftpd when none is present and restarts the daemon when it changed |

### The rules of the host

* **The account may not open a session.** It carries the shell
  `/usr/sbin/nologin`, and the PAM configuration of the daemon only accepts
  an account whose shell is listed in `/etc/shells` — the daemon adds it
  idempotently.
* **The account is a normal user.** pure-ftpd only accepts a UID of at least
  1000 (`MinUID`), so the daemon creates the account without `--system`.
* **The daemon always answers on port 21.** pure-ftpd has no option for
  another port, so every other port is reached through a redirect of the
  firewall (`iptables -t nat`), and the panel opens the port as well.
* **The passive range has to be reachable.** The data connection of a
  transfer uses a port of the range, so the panel writes the range to
  `/etc/pure-ftpd/conf/PassivePortRange` and opens it in the firewall.
* **The options live in one file per option.** The wrapper of the daemon
  reads `/etc/pure-ftpd/conf/<Option>`; `/etc/pure-ftpd/pure-ftpd.conf` is
  only a reference. The wrapper dies on an unknown option file, so the panel
  never writes a `Port` file.
* **Explicit TLS is part of a working account.** WinSCP defaults to explicit
  FTPS and refuses a server that answers `AUTH TLS` with “not implemented”.
  The daemon writes `/etc/pure-ftpd/conf/TLS` (`1` — plain FTP and explicit
  FTPS are both accepted), keeps `TLSCipherSuite HIGH`, and creates a
  self-signed certificate (with the host name and its addresses as subject
  alternative names) at `/etc/ssl/private/pure-ftpd.pem` when none exists.
  An existing certificate is never overwritten. The wrapper has no
  `CertFile` option, so pure-ftpd reads its compiled-in default path. The
  certificate contains the certificate and the private key, mode `0600`,
  owned by `root`; clients show the usual self-signed certificate warning
  once and accept it. The operation is idempotent and only restarts
  `pure-ftpd` when something changed. It runs when an account is created,
  when the configuration is written, and through the repair button of the
  page.

### The endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/ftp` | the accounts, with the state of the host |
| `GET` | `/ftp/overview` | the page: the accounts, the port, the passive range, the state of the daemon, the security |
| `POST` | `/ftp` | creates the row of the panel and the account of the host |
| `PUT` / `POST` | `/ftp/{id}/password` | rotates the password of the panel and of the host |
| `POST` | `/ftp/{id}/toggle`, `PUT` / `POST` `/ftp/{id}/status` | activates or deactivates the account — a deactivated account is locked |
| `PUT` | `/ftp/{id}/home` | moves the document root of the account of the host |
| `POST` | `/ftp/{id}/sync` | creates the account of the host again |
| `DELETE` | `/ftp/{id}`, `POST` `/ftp/batch-delete` | removes the account of the host and the row |
| `PUT` | `/ftp/port` | the port the panel advertises — a redirect of the firewall |
| `PUT` | `/ftp/passive-range` | the passive range of the daemon and the firewall |
| `PUT` | `/ftp/security` | the anonymous access of the daemon |
| `POST` | `/ftp/tls` | enables explicit TLS, creates the certificate when needed, restarts pure-ftpd when it changed |

A mutation of the host runs **before** the commit of the row: when the host
refuses, the API answers `502` and the database keeps the old state.

---

## 10. The Docker module

The page `/docker` manages the containers of the host: the overview of the
resources, the containers, the store of the applications, the images, the
compose projects, the networks, the volumes, the repositories and the
settings.

`backend/app/services/docker_manager.py` owns the policy of the module. It is
free of FastAPI and of the database: it parses the answers of the daemon,
validates the specification of a container and holds the catalogues of the
page.

| Function | Responsibility |
|---|---|
| `validate_name()` / `validate_image()` | the name and the image of a container |
| `validate_volume_spec()` / `validate_env_key()` | the volume and the environment variable |
| `parse_port_spec()` / `parse_container_ports()` | the published ports (`8088:80/tcp`) |
| `build_run_args()` | the argument vector of `docker run` — the only place that knows its grammar |
| `parse_container_rows()` / `apply_inspection()` | the containers of the host and their addresses |
| `parse_image_rows()` / `parse_network_rows()` / `parse_volume_rows()` | the images, the networks and the volumes |
| `parse_size()` / `parse_system_df()` | the space the objects of the daemon use |
| `search_one_click()` / `search_cloud_images()` | the fuzzy search of the store and of the catalogue |

### The trust boundary

The Docker daemon is the most privileged program of the host, so **the panel
never runs a `docker` command of its own**. Every command goes through the
privileged daemon, which validates it:

* `DOCKER_ACTIONS` lists the subcommands the daemon accepts;
  `DOCKER_VALUE_FLAGS` and `DOCKER_FLAGS` list the flags that carry a value
  and the flags that carry none. `_validate_docker()` accepts both forms of
  a flag (`--name web` and `--name=web`) and refuses everything else.
* `docker_build` and `docker_load` only read the roots of the panel
  (`DOCKER_BUILD_PREFIXES`: `/var/www/`, `/home/`, `/srv/apps/`,
  `/var/backups/nexopanel/`).
* `truncate_container_log` only accepts a path below
  `/var/lib/docker/containers/` — it empties the log file of a container
  **without** restarting the container.

The API applies the same rules before it calls the daemon, so a path outside
the roots is refused with `400` before anything runs.

### What the panel keeps

The daemon is the state of the containers; the panel keeps only what the
daemon cannot know:

* `docker_container_notes` — the note of a container. A label of a container
  cannot be changed without recreating it, and a container may not be
  restarted because a note was written; the label is only the fallback for a
  container the panel did not create.
* `docker_registries` — the repositories of the panel. The password is
  encrypted with `secret_manager.encrypt()` and is **never** returned by the
  API (`has_password` only); the login uses `docker login --password-stdin`.

### The routes of the page

The ten tabs of the page are `Overview`, `Container`, `One-Click Install`,
`Cloud image`, `Local image`, `Docker Compose`, `Network`, `Volume`,
`Repository` and `Settings`. The endpoints behind them are listed in
[`docker-module.md`](./docker-module.md), together with the parsers, the
failure modes and the tests.

> **The order of the routes matters.** The generic route
> `/containers/{id}/{action}` would swallow `/containers/{id}/clear-logs`,
> so the route of the clearing is registered **before** it. A route that is
> registered later is never reached.

---

## 11. The test suite

```bash
cd backend && ../venv/bin/pytest -q -p no:cacheprovider
```

`backend/tests/conftest.py` isolates every test: an in-memory SQLite
database, a mocked daemon executor and the environment variables of the
testing mode. The suite never touches the host.

The configuration of the OpenCode agent is part of that isolation: the
session fixture points `ai_opencode.AGENT_CONFIG_FILE` and
`ai_opencode.AGENT_ENV_FILE` at a throwaway directory, so a test can never
replace the model of the running agent with a model of the test.

| File | Covers |
|---|---|
| `test_api_modules.py` | the endpoints of the areas that have no own file (the sign-in flow, the RBAC enforcement, DNS/mail/SSL, the firewall, the cron, the packages, the telemetry, the update check) |
| `test_core_and_drivers.py` | the validators, the drivers, the path canonicalisation |
| `test_security_module.py` | the tokens, the hashing, the CSRF, the audit trail |
| `test_hosting_plane.py` | the hosting plane end to end with a fake executor |
| `test_hosting_api.py` | the endpoints of `/websites` |
| `test_hosting_domains.py` | the hostnames, the aliases, the collisions |
| `test_hosting_php_fpm.py` | the pools and the zero-downtime switch |
| `test_hosting_python_app.py` | the virtual environments and the systemd units |
| `test_hosting_databases.py` | the instances and the per-application databases |
| `test_hosting_provisioner.py` | the atomic staging and the rollback |
| `test_hosting_templates.py` | the rendering of the configuration files |
| `test_hosting_verification.py` | the health-check suite |
| `test_deployments.py` | the workflow of a deployment (detection, approval, release, deletion) |
| `test_deployment_bindings.py` | the route of a deployment and the Laravel options |
| `test_deployment_scanner_source.py` | the scanner, the schema bootstrap, the generated artifacts |
| `test_packages.py` | the APT policy |
| `test_packages_availability.py` | what the repositories of the host really offer |
| `test_php_runtime.py` | the PHP versions of the host: the repositories, the pins, the installation and the removal |
| `test_ftp_accounts.py` | the FTP accounts of the host: the Unix accounts, pure-ftpd, the passive range and the firewall |
| `test_docker_module.py` | the Docker module: the parsers, the specification of a container, the catalogues and the endpoints |
| `test_cron_module.py` | the scheduler |
| `test_dashboard_and_processes.py` | the telemetry and the process manager |
| `test_firewall_security.py` | the firewall and the hardening |
| `test_ai_module.py`, `test_ai_agent_providers.py` | the assistant, the attachments of a prompt (upload, validation, extraction, the CLI `--file`), the activation rollback and the local-engine pre-flight, and the agent |
| `test_backups_module.py` | the backup module: overview and targets, job CRUD and scheduling, run-now, per-job retention, verify/download/delete, pruning, and the failed-manifest path |
| `test_features_completion.py` | the backup restore round trips and the safe extraction of a backup archive |
| `test_docker.py`, `test_mail_inbox.py`, `test_settings.py`, `test_jwt_key_consistency.py` | the remaining areas |

The live check of the hosting plane is a shell script, not a pytest file:

```bash
sudo bash scripts/verify-hosting.sh
```

The live check of the FTP module is a shell script as well. It reads the
accounts of the panel, decrypts their passwords with the master key of the
installation and logs in over the public address - a passive transfer and
all, because the data connection is the part that the firewall and the
passive range decide:

```bash
sudo bash scripts/verify-ftp.sh [the public address of the host]
```

---

## 12. The configuration

Every knob is a field of the `Settings` class in `backend/app/core/config.py`.
The environment variable of a field is its name in upper case with the
prefix `NEXOPANEL_` (`NEXOPANEL_PORT`, `NEXOPANEL_DEPLOYMENT_PORT_MIN`, …).
A `.env` file in the working directory is read as well, and an unknown key
is ignored.

The values are resolved **once**, at import time, into the module-level
singleton `settings = Settings()`. Every module imports that object and
reads its attributes directly — there is no `get_settings()` factory and no
dependency container.

The groups of the settings:

| Group | Examples |
|---|---|
| Application | `APP_NAME`, `APP_VERSION`, `ENVIRONMENT`, `DEBUG`, `HOST`, `PORT`, `ALLOWED_ORIGINS` |
| Database & keys | `DATABASE_PATH`, `DATABASE_URL`, `MASTER_KEY_PATH`, `JWT_SECRET_KEY`, `ACCESS_TOKEN_EXPIRE_MINUTES` |
| Security | `AUTH_RATE_LIMIT_*`, `AUTH_LOCKOUT_SECONDS`, `CSRF_COOKIE_NAME`, `CSRF_HEADER_NAME` |
| Daemon | `DAEMON_SOCKET_PATH`, `DAEMON_TEMP_DIR`, `DAEMON_USE_MOCK_EXECUTOR` |
| Node & gate | `LOCAL_NODE_ID`, `SKIP_OS_CHECK` |
| Host paths | `LOG_DIR`, `BACKUP_DIR`, `WEB_ROOT_BASE`, `MAIL_DIR_BASE`, `ALLOWED_FILE_ROOTS` |
| Terminal & cron | `TERMINAL_IDLE_TIMEOUT_SECONDS`, `CRON_SCRIPT_DIR`, `TIMEZONE` |
| DNS & update | `DNS_LIVE_CHECK_ENABLED`, `UPDATE_CHECK_*`, `GITHUB_REPO` |
| Deployment (source) | `DEPLOYMENT_WORKSPACE_DIR`, `DEPLOYMENT_ARCHIVE_*`, `DEPLOYMENT_GIT_*` |
| Deployment (runtime) | `DEPLOYMENT_DOCKER_HOST`, `DEPLOYMENT_REQUIRE_ROOTLESS_DOCKER`, `DEPLOYMENT_PORT_MIN/MAX`, `DEPLOYMENT_MEMORY_LIMIT`, `DEPLOYMENT_CPU_LIMIT`, `DEPLOYMENT_PIDS_LIMIT`, `DEPLOYMENT_DATABASE_HOST`, `DEPLOYMENT_MAIL_HOST` |
| Hosting plane | `HOSTING_APP_ROOT`, `HOSTING_LOG_ROOT`, `HOSTING_RUNTIME_ROOT`, `HOSTING_PHP_VERSIONS`, `HOSTING_PYTHON_VERSIONS`, `HOSTING_ACME_WEBROOT` |
| Packages | `PACKAGE_SOURCE_*`, `PACKAGE_OPERATION_*` |
| AI | `LOCAL_ENGINE_ENABLED`, `AI_AGENT_AUTOSTART`, `AI_AGENT_IDLE_STOP_SECONDS`, `AGENT_ENGINE_ENABLED` |

A few variables are read directly from the environment, outside the
`Settings` class, because the daemon and the agent run in their own
processes: `NEXOPANEL_DAEMON_SOCKET_PATH`, `NEXOPANEL_HOSTING_APP_ROOT`,
`NEXOPANEL_CRON_SCRIPT_DIR`, `NEXOPANEL_MASTER_KEY`, `NEXOPANEL_AGENT_HOME`,
`NEXOPANEL_AGENT_ENV_FILE`, `NEXOPANEL_AGENT_WORKSPACE` and
`NEXOPANEL_GIT_SECRET_FILE` / `NEXOPANEL_GIT_KEY_FILE`.

---

## 13. The development workflow

### The backend

```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export NEXOPANEL_SKIP_OS_CHECK=true
export NEXOPANEL_DAEMON_USE_MOCK_EXECUTOR=true
export NEXOPANEL_DATABASE_URL="sqlite+aiosqlite:///./dev_panel.db"
export NEXOPANEL_MASTER_KEY_PATH=./dev_master.key
uvicorn app.main:app --reload --port 8443
```

### The frontend

```bash
cd frontend
npm install
npm run dev        # the development server, proxies to the API
npm run generate   # the production bundle -> frontend/.output/public
```

> **`generate`, not `build`.** The panel serves the *prerendered* bundle of
> Nuxt. A plain `nuxt build` writes a server bundle instead, and then every
> page answers `404 {"detail":"Frontend not built"}`. The health endpoint
> reports the state (`"frontend": "ok"` or `"missing"`), and the installer
> rebuilds the bundle.

### Before a commit

```bash
cd backend && ../venv/bin/pytest -q -p no:cacheprovider
cd frontend && npm run generate && git add frontend/.output
```

The bundle is part of the repository: the installer and the updater do not
build it, they copy it. A change of the frontend without a rebuild of the
bundle ships the old interface.

---

## 14. Writing a new module

The checklist of a new area of the panel:

1. **The model** — add the table to `backend/app/db/models.py` with an
   `node_id`, and the additive migration to `backend/app/db/bootstrap.py` if
   the column does not exist yet.
2. **The policy** — put the logic in `backend/app/services/<area>.py`. It
   takes plain data and an executor; it never imports FastAPI and never
   touches a database session.
3. **The endpoint** — add `backend/app/api/v1/<area>.py` with a Pydantic
   request model, `Depends(require_permission("<area>:read"))` on every
   route, and the audit event of every mutation. Register the router in
   `backend/app/api/v1/__init__.py`.
4. **The permission** — add the verb to `PERMISSIONS` in
   `backend/app/core/rbac.py`.
5. **The template** — a Jinja2 template in `backend/app/templates/`, rendered
   through the validators of the module. Never concatenate a value into a
   directive.
6. **The test** — `backend/tests/test_<area>.py`, with the isolated fixtures
   of `conftest.py`.
7. **The page** — `frontend/pages/<area>.vue`, an entry in the navigation of
   `frontend/layouts/default.vue` with its permission, and the rebuild of
   the bundle.
8. **The documentation** — the behaviour in `docs/`, the operator view in
   `docs/user-manual.md`.

---

## 15. The conventions of the code

* **Type hints everywhere.** The functions are annotated; the models are
  Pydantic v2.
* **The policy decides, the driver executes.** A service never starts a
  process itself; it builds a plan and hands it to the executor.
* **Fail closed.** A validation that cannot decide refuses. An unparsable
  answer is never treated as a success.
* **The errors are sanitised.** The handler of the validation errors drops
  the submitted value, because a deployment plan or a Git credential may
  carry a secret.
* **The comments explain the *why*.** The invariant of a module is written
  down next to the code that enforces it.

---

## 16. The documentation map

| Document | Answers |
|---|---|
| `README.md` | what the panel is, how it is installed, how it is updated |
| `docs/user-manual.md` | what every page does and which permission it needs |
| `docs/developer-guide.md` | this document: the structure, the request path, the workflows |
| `docs/hosting-plane.md` | how a site is provisioned, validated and rolled back |
| `docs/hosting-plane-upgrade.md` | the control document of the hosting plane |
| `docs/automated-deployment-architecture.md` | how a deployment is detected, approved and released |
| `docs/ai-opencode-cli.md` | how the assistant and the coding agent are wired |
| `docs/docker-module.md` | how the Docker module decides, executes and stores |
| `docs/package-manager-module.md` | how the APT manager decides and executes |

# NexoPanel

**NexoPanel** is an open-source, clean-room, production-grade Linux web hosting control panel built from scratch with **FastAPI**, **SQLAlchemy 2.0 (async)**, **SQLite 3 (WAL)**, and **Nuxt 3 (Vue 3 + TypeScript + Tailwind CSS + xterm.js)**.

* **GitHub Repository:** https://github.com/infomotin/NexoPanel
* **License:** MIT ([LICENSE](LICENSE))

---

## Documentation

| Document | Answers |
|---|---|
| [`docs/user-manual.md`](docs/user-manual.md) | **the user manual** — what every page of the panel does, which permission it needs and which effect an action has on the host |
| [`docs/developer-guide.md`](docs/developer-guide.md) | **the developer documentation** — the full structure of the repository, the request path, the trust boundaries, the data model and the workflows |
| [`docs/hosting-plane.md`](docs/hosting-plane.md) | how a hosted application is provisioned, validated and rolled back |
| [`docs/hosting-plane-upgrade.md`](docs/hosting-plane-upgrade.md) | the control document of the hosting plane (the design it was built from) |
| [`docs/automated-deployment-architecture.md`](docs/automated-deployment-architecture.md) | how an application deployment is detected, approved and released |
| [`docs/ai-opencode-cli.md`](docs/ai-opencode-cli.md) | how the assistant and the coding agent are wired |
| [`docs/docker-module.md`](docs/docker-module.md) | how the Docker module decides, executes and stores |
| [`docs/package-manager-module.md`](docs/package-manager-module.md) | how the APT manager decides and executes |
| [`architecture_spec.md`](architecture_spec.md) | the UI/feature blueprint the clean-room implementation follows |

---

## Architectural Boundaries

### 1. Single-Node Target with Multi-Node Readiness
NexoPanel manages a single Linux host (`localhost`) in this release. Every domain model, audit record, and command execution passes through a `node_id` context (`NodeExecutor` -> `LocalNodeExecutor`), enabling a future `RemoteNodeExecutor` (gRPC/SSH) without refactoring domain logic.

### 2. Bundled (Panel-Owned) vs. Delegated (OS-Managed) Services
* **Bundled (Panel-Owned):**
  * Python 3.11+ virtual environment, FastAPI ASGI control plane (`nexopanel.service`), Nuxt 3 frontend, SQLite 3 WAL database (`/var/lib/nexopanel/panel.db`), Jinja2 configuration templates, and the privilege-separated root helper daemon (`nexopanel-daemon.service` listening on `/run/nexopanel/daemon.sock` mode `0600`).
* **Delegated (OS-Managed via `apt-get` & `systemd`):**
  * **Web Server:** Nginx (`WebServerProvider` -> `NginxProvider`).
  * **Mail Stack:** Postfix, Dovecot, OpenDKIM, Rspamd (`OutboundMailRouter` for Direct Delivery or Authenticated SMTP Relay).
  * **DNS:** Bind9 (`named-checkzone` validation prior to reload).
  * **Databases:** MariaDB/MySQL and PostgreSQL.

### 3. Supported Operating Systems
* **Ubuntu 22.04 LTS**, **Ubuntu 24.04 LTS**, **Ubuntu 26.04 LTS**, and **Debian 12 (Bookworm)** on `x86_64` and `aarch64`.
* Both `scripts/install.sh` and FastAPI startup (`app/core/os_gate.py`) strictly validate `/etc/os-release` and abort with a non-zero exit code on unsupported distributions.

---

## AI Section: the OpenCode CLI Agent

The AI page (`/ai`) bundles the local inference engine (llama.cpp), the
cloud providers and the **OpenCode CLI** — a real coding agent that runs on
the host, owns its own sessions, tools and skills, and edits the code of the
applications of this panel.

* **The interface:** the section **OpenCode CLI** is the console of the agent:
  it shows the installed binary, the configuration and the connected gateways,
  and runs the CLI directly inside the panel — in the workspace of the agent,
  in the source tree of a deployment or in the root of a hosted application.
  A *session* keeps the context of the agent between two runs. The prompt
  accepts **attachments**: an image, a PDF or a text file is uploaded through
  the panel and passed to the CLI with `--file` (the chat composer inlines the
  text and the image parts for a vision provider).
* **On demand:** the agent service (`nexopanel-opencode.service`) is **stopped
  while nothing needs it**. A request that needs it — a chat in Full Agentic
  Mode or the self-test — starts the service and waits until it answers; when
  the agent was idle for 15 minutes, the panel stops it again. The state is
  visible in the UI (*Running* / *Stopped · on demand*).
* **Install:** `sudo bash scripts/install.sh --with-llm --with-agent` installs
  the engine and the agent. The agent stays stopped until a request needs it;
  `--enable` starts it with the host instead.

The details are in [`docs/ai-opencode-cli.md`](docs/ai-opencode-cli.md).

---

## Application Hosting Plane

The panel hosts real applications, not only vhosts. Every site owns its domains, its
runtime, its certificate, its database and its Linux account.

* **Domains:** any hostname is accepted — every TLD and ccTLD, deep subdomains,
  internationalised names (punycode) and wildcards. There is no list of allowed
  suffixes. A site has one primary domain and any number of additional domains
  (alias, `301` redirect or `302` redirect). A domain that collides with the
  primary domain, an alias or the wildcard coverage of another site is refused.
  One site of the host can be the **default server** (catch-all): it answers
  every request for a host name that no other site owns.
* **nginx and SNI:** the server block of a site lives in
  `/etc/nginx/sites-available/<slug>.conf` and serves the domains of the site on
  port 80 and 443. The ACME HTTP-01 challenge is answered from the shared web
  root `/var/www/_letsencrypt/.well-known/acme-challenge/`.
* **PHP:** every application gets its own pool in
  `/etc/php/<VER>/fpm/pool.d/<slug>.conf` and its own socket
  `/run/php/php<VER>-fpm-<slug>.sock`. The version of a site can be switched
  without an interruption: the new pool is validated (`php-fpm<VER> -t`) and
  only then nginx is switched over — a rejected configuration restores the
  previous one.
* **Python:** WSGI and ASGI applications run in their own virtual environment
  (`/srv/apps/<slug>/venv`) under the systemd template `panel-py@<slug>.service`.
  The socket of the application lives in `/run/apps/<slug>/app.sock`; the server
  modes are `gunicorn_wsgi`, `gunicorn_asgi` and `uvicorn_asgi` (with the
  systemd socket activation).
* **SSL:** `http01`, `dns01` (wildcards, through the hook of the panel) and
  `custom` certificates. The optional redirect to HTTPS and HSTS belong to the
  site.
* **Databases:** the MariaDB/MySQL instances of the host are discovered, every
  site is bound to one instance and gets its own database with a
  least-privilege account. The connection parameters are written to
  `/srv/apps/<slug>/.env` (mode `0640`).
* **Isolation:** every application runs under its own Linux account
  (`panel-<slug>`) in its own root, keeps its logs in `/var/log/panel/<slug>/`
  and is never writable by the web server account.

#### Creating a website

The **Create site** dialog of the Websites page (`/websites`) creates a website
in four ways:

| Mode | What it does |
| --- | --- |
| **One-click Deploy** | Installs a pinned release of Drupal, Joomla, Laravel, OpenCart or PrestaShop. The release is downloaded from the upstream project, its SHA-256 digest is verified against the catalogue and only then published into the root of the site. A release that ships its source code (Laravel) gets its dependencies installed with Composer as the account of the application. |
| **Create for Git** | Clones a public Git repository (GitHub) and publishes it into the root of the site. A private repository is not read by the panel. |
| **Batch create** | Creates one website per line of the domain list, each with the same configuration. |
| **Create from backup** | Restores a website from a backup archive of the host, or from an archive that the operator uploads. |

The dialog takes the domains one per line (`example.com`, `*.example.com` or
`www.example.com:88` — a port above 80/443 becomes an additional `listen`
directive of the server block), a description, the path of the website inside
the root of its application, the FTP and the database (the panel never creates
an FTP account; a database is created with `utf8mb4` and a generated
least-privilege account), the PHP version, the category of the site and whether
an `index.html` is written when the site has no index file. The
**Other Config / Edit Config** panel carries the mount path, the runtime, the
redirect to HTTPS, HSTS, the catch-all role, the PHP overrides, the environment
variables and the own nginx directives. The last step confirms the deployment
before anything is written to the host.

The sources are prepared unprivileged in the private staging directory
`/var/lib/nexopanel/site-staging` and published by the privileged daemon
(`install_app_tree`), which only accepts a tree that lies inside a staging
root and a destination inside `/srv/apps/`.

The UI of the plane is the **Websites** page (`/websites`), the API lives under
`/api/v1/websites`. The detailed documentation is in
[`docs/hosting-plane.md`](docs/hosting-plane.md) and
[`docs/hosting-plane-upgrade.md`](docs/hosting-plane-upgrade.md).

#### Checking the state of a host

```bash
sudo bash scripts/verify-hosting.sh
```

The script only reports: it verifies that nginx accepts the configuration, that
every site is enabled, that every PHP pool validates and that every socket is
isolated, that the Python applications are active, that the accounts, the
directories and the log directories exist, and that no document root is
writable by the web server account. It is the same check suite that runs
behind `GET /api/v1/websites/{id}/health`.

---

## Automated Application Deployment

The **Deployments** page (`/deployments`) builds an application from an archive
or from a Git repository, runs it in a rootless container and publishes it
under a route of the host. The workflow is **create → review → approve →
deploy**; the approval is bound to the exact plan, the source digest and the
route by a hash.

* **Routes.** An application is published under a *domain name* on the
  standard web ports, under a *domain name* on a **dedicated port**
  (`app.example.com:8080`), or under a **server address and port**
  (`203.0.113.10:8080`). The address has to be assigned to the node itself,
  the port has to be in `1024`–`65535` (the ports `80` and `443` belong to the
  web server of the host), and the pair `(host, port)` is unique.
* **Certificates.** Only a name on the standard web ports can receive a
  certificate: an address route and a dedicated port are served over plain
  HTTP, with no managed DNS record and no row in the **Websites** page.
* **Laravel options.** A Laravel application carries its own section in the
  plan — migrations, the framework caches, the storage link, the log level,
  the cache store, the session driver and the queue connection. The commands
  of the framework run before the deploy commands of the operator.
* **Runtime detection.** The scanner reads the manifests of the project and
  resolves the version of the runtime from the **lockfile**: a Node.js
  application runs on the lowest approved release that satisfies the
  `engines.node` of its locked packages, and a PHP or Laravel application runs
  on the lowest approved release that satisfies the `require.php` of its
  locked packages. A `package.json` beside a Laravel application is the
  frontend build of the framework, not a competing Node.js application.
* **Isolation.** Every release runs as a non-root user with a read-only root
  filesystem, no capabilities, a CPU/memory/PID ceiling, file-backed secrets
  and a project-scoped network. The source of the application never executes
  on the host.

The details are in
[`docs/automated-deployment-architecture.md`](docs/automated-deployment-architecture.md).

---

## Docker Module

The **Docker** page (`/docker`) manages the containers of the host. Its ten
tabs are **Overview**, **Container**, **One-Click Install**, **Cloud image**,
**Local image**, **Docker Compose**, **Network**, **Volume**, **Repository**
and **Settings**.

* **The overview** answers at a glance what the daemon holds: the containers
  and how many of them run, the space the containers, the images and the
  volumes use, the compose projects, the networks and the repositories.
* **The containers** carry their name, ID, state, image, addresses, published
  ports (**host → container**), creation time and note; they may be started,
  stopped, restarted, inspected, logged, emptied and removed — one by one or
  in a batch. The **note** of a container lives in the database of the panel,
  so writing it never recreates or restarts the container.
* **The creation** has two modes: a **manual** form (image, name, ports,
  environment, volumes, reboot rule, network and the more configuration) and
  a **command** mode, which parses a command of the Docker daemon — the
  command is never handed to a shell.
* **The store** of the one-click applications and the **catalogue of the cloud
  images** are part of the code, so the page works without a network
  connection.
* **The repositories** are stored with an encrypted password that is never
  returned by the API; the panel signs in with `docker login
  --password-stdin`.
* **The trust boundary.** The panel never runs a `docker` command of its
  own: every command goes through the privileged daemon, which accepts only
  the allowlisted subcommands and flags, reads only the roots of the panel
  (`/var/www/`, `/home/`, `/srv/apps/`, `/var/backups/nexopanel/`) for a
  build or an import, and empties only the log file of a container.

The details are in [`docs/docker-module.md`](docs/docker-module.md).

---

## Security & Defensive Engineering
* **Zero Shell Interpolation:** All system binaries are executed via `asyncio.create_subprocess_exec` with explicit argument arrays and strict Pydantic/allowlist validation.
* **Privilege Separation:** The FastAPI worker runs as unprivileged `nexopanel`, delegating privileged file writes and service reloads to `nexopanel_daemon.py` over a `0600` Unix domain socket.
* **Secrets at Rest:** Third-party credentials (DKIM private keys, SMTP relay passwords, DNS-01 API tokens, TOTP secrets) are encrypted with **Fernet** (`AES-128-CBC + HMAC-SHA256`) using `/etc/nexopanel/master.key` (`0600`) and masked (`********`) in API responses and audit logs.
* **Authentication & RBAC:** Argon2id password hashing, optional RFC 6238 TOTP 2FA with single-use recovery codes, sliding-window rate limiting, Double-Submit CSRF protection, immutable append-only Audit Logs, and endpoint-level `Depends(require_permission("..."))`.
* **Cross-Linked Observability:** The dashboard (`GET /api/v1/system/dashboard`) aggregates resource counts, service health, telemetry and process hotspots in one payload, while the Task & Process Manager (`/api/v1/processes`) exposes per-process detail, filtering, sorting and a socket→owner map. The dashboard and the process manager cross-link each other (service cards and PIDs deep-link into pre-filtered process views).

---

## Repository Structure

```
nexopanel/
├── backend/          the FastAPI control plane (app/, daemon/, tests/, alembic/)
├── frontend/         the Nuxt 3 application (pages/, layouts/, composables/, .output/)
├── scripts/          install, update, build-package, verify-hosting, agent/llm installers
├── docs/             the documentation (user manual, developer guide, module docs)
├── dist/             the release tarball of build-package.sh
├── client/, server/  the historical React/Express prototype — not shipped
└── README.md, architecture_spec.md, LICENSE
```

The full structure — every module, every API prefix, every template, every
test file and every path on the host — is documented in
[`docs/developer-guide.md`](docs/developer-guide.md).

---

## Quick Start (Development)

### Backend
```bash
cd backend
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export NEXOPANEL_SKIP_OS_CHECK=true
export NEXOPANEL_DAEMON_USE_MOCK_EXECUTOR=true
export NEXOPANEL_DATABASE_PATH=./dev_panel.db
export NEXOPANEL_MASTER_KEY_PATH=./dev_master.key
uvicorn app.main:app --reload --port 8443
```

### Frontend
```bash
cd frontend
npm install
npm run dev
```

### Production Installation (Ubuntu 22.04 / 24.04 / 26.04 LTS or Debian 12)

**Option A — Install directly from GitHub (`https://github.com/infomotin/NexoPanel`):**
```bash
git clone https://github.com/infomotin/NexoPanel.git
cd NexoPanel
sudo bash scripts/install.sh
```
Or one-line remote install:
```bash
curl -fsSL https://raw.githubusercontent.com/infomotin/NexoPanel/main/scripts/install.sh | sudo bash -s -- --repo https://github.com/infomotin/NexoPanel.git
```

**Option B — Build & install a self-contained release tarball:**
```bash
bash scripts/build-package.sh 1.0.0
scp dist/nexopanel-1.0.0-linux.tar.gz root@your-server:/root/
# On target server:
tar -xzf nexopanel-1.0.0-linux.tar.gz && cd nexopanel-1.0.0 && sudo bash scripts/install.sh
```

The installer provisions the application hosting plane as well: the roots of
the applications (`/srv/apps`), the log directories (`/var/log/panel`), the
runner directory of the Python units (`/usr/lib/nexopanel`) and the web root
of the ACME challenge (`/var/www/_letsencrypt/.well-known/acme-challenge`).
At the end it reports the state of the plane with `scripts/verify-hosting.sh`.

The panel only offers a PHP version that is really installed on the host. The
distributions ship one version; the additional versions are installed either
from the repositories that are configured on the host or from the official
repository of Ondřej Surý, which publishes a build of every version the panel
may offer:

```bash
# 7.4 and 8.3 from the repositories that are configured on the host
sudo NEXOPANEL_PHP_VERSIONS="7.4 8.3" bash scripts/install.sh
```

A version that neither the archive of the distribution nor the configured
repositories carry is taken from the repository of Ondřej Surý: the installer
enables the suite of the release that publishes it, pins that suite below the
packages of the host and installs the runtime together with its extensions.

The same is possible at any time on the `/packages` page, in the tab **PHP**:
the table lists every version the panel manages (7.0 up to 8.5) with its
state and its source, and the installation of a version runs as a stream of
events. Because every application has its own PHP-FPM pool, several versions
may run at the same time — a site on PHP 7.0 next to another one on PHP 8.5.

### Updating an existing installation

The checkout under `/opt/nexopanel` is owned by `root` while the panel service runs as the unprivileged `nexopanel` user, so a plain `git pull` from that account fails with *"detected dubious ownership"*. Update as root instead:

```bash
sudo bash /opt/nexopanel/scripts/update.sh
```

This fast-forwards `main`, updates the bundle of the frontend (it is part of the
repository), re-applies the dependencies and the directories of the hosting
plane and restarts `nexopanel`/`nexopanel-daemon`. The dashboard also shows an
update banner (with recent upstream commits) whenever the installed commit
differs from the GitHub `main` branch.

The updater never discards local work silently: a checkout with modified
tracked files is reported and the update is refused. Commit or stash the
changes first, or discard them explicitly:

```bash
sudo bash /opt/nexopanel/scripts/update.sh --force   # discards local changes
sudo bash /opt/nexopanel/scripts/update.sh --full    # re-runs the whole installer
sudo bash /opt/nexopanel/scripts/update.sh --help    # all options
```

Untracked files are never touched by the update, so they do not block it.
After the update the state of the application hosting plane is reported again
with `scripts/verify-hosting.sh`.

On the servers of this installation the same scripts are also available under
`~/Script/` as `update`, `install` and `verify-hosting.sh` — they call the
scripts of the checkout, so they always match the installed application.


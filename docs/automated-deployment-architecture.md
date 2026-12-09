# NexoPanel Automated Application Deployment Architecture

> **Scope.** This document describes the **behaviour** of the automated
> deployment module. The code layout and the extension points live in
> [`developer-guide.md`](./developer-guide.md); the operator view — the route
> selector, the port rules and the Laravel options — lives in
> [`user-manual.md`](./user-manual.md).

## 1. Scope and status

This document describes the integrated automated-deployment module in this tree. The module ingests an application archive or Git repository, statically detects its runtime, produces an editable deployment plan, requires explicit hash-bound approval, and executes the approved plan in a per-job Docker Compose project on the configured rootless-oriented engine behind NexoPanel's managed Nginx route.

The authoritative implementation areas are:

| Area | Production path |
|---|---|
| HTTP API, request models, state transitions | `backend/app/api/v1/deployments.py` |
| Source ingestion and immutable tree digest | `backend/app/services/deployment_source.py` |
| Runtime and Cargo-manifest detection | `backend/app/services/deployment_scanner.py` |
| Plan validation, normalization, hashing, and redaction | `backend/app/services/deployment_schemas.py` |
| Container, Compose, secret, migration, health, Nginx, and rollback orchestration | `backend/app/services/deployment_orchestrator.py` |
| Firewall rules of the published routes | `backend/app/services/firewall.py` |
| Published source directory of a deployment | `backend/app/services/deployment_publish.py` |
| Rootless Docker/Compose boundary | `backend/app/services/deployment_runtime.py` |
| Privileged host actions | `backend/app/services/executor.py`, `backend/daemon/nexopanel_daemon.py` |
| Nginx rendering | `backend/app/drivers/webserver/__init__.py`, `backend/app/templates/nginx_vhost.conf.j2` |
| Database provisioning | `backend/app/services/databases.py` |
| ORM records | `backend/app/db/models.py` (`Deployment`, `DeploymentCredential`, `DeploymentSecret`, `DeploymentJob`, `DeploymentLog`) |
| Frontend workflow | `frontend/pages/deployments.vue`, `frontend/composables/useDeploymentStream.ts` |

The separate systemd-based Rust component under `backend/app/services/rust.py` is **not** part of this deployment execution path. Automated deployments, including generic Rust and Laravel Rust, use the rootless-oriented Docker/Compose path.

## 2. Trust boundaries

The deployment module separates three trust domains:

1. **NexoPanel control plane** — the unprivileged API worker, control-plane database, audit log, and browser UI.
2. **Deployment execution plane** — the configured rootless-oriented Docker daemon and per-deployment containers. Repository source, dependency installation, frontend builds, Cargo builds, migrations, and application processes do not execute as the NexoPanel service account merely because they came from an uploaded repository.
3. **Privileged host integration** — Nginx, Certbot, firewall and managed-database operations are delegated through the existing privilege-separated daemon and binary/argument allowlists.

The rootful Docker Manager remains a separate administrator feature. The deployment runtime never falls back to `/var/run/docker.sock` or `/run/docker.sock`. Rootless operation is a privilege boundary, not complete tenant isolation: containers still share the host kernel and daemon, and network egress, filesystem, and global resource admission require separate controls.

The source of a deployment is published below the web root
(`/var/www/<application>`), so that the file manager shows and edits the files
of the application. The directory belongs to the panel user and is not readable
by the web server. A user with the file-manager write permission can therefore
change the source of a deployment - the same permission that changes the code
of a hosted website. The approval envelope keeps that change from reaching a
release unnoticed: the approval is bound to the digest of the reviewed source
tree, so an edited source returns the deployment to the review state and needs
a new approval before it is built.

## 3. Lifecycle and state machine

Archive and Git ingestion create a deployment directly in `review`. Ingestion writes the private source snapshot and scanner metadata, but it performs no deployment-side host-integration mutation: it does not provision a database or container, change DNS, obtain a certificate, or mutate an Nginx route. Git ingestion necessarily contacts the configured source host before approval.

```mermaid
stateDiagram-v2
    [*] --> review: source ingested and scanned
    review --> approved: confirm=true and exact plan hash
    approved --> deploying: exact approved_plan_hash
    deploying --> succeeded: build, start, health, and route succeed
    deploying --> failed: a deployment phase fails
    deploying --> cancelled: active stream is cancelled or disconnected
    failed --> review: corrected plan is saved
    failed --> deploying: same approved hash is retried
    approved --> review: plan is edited
    succeeded --> review: plan is edited for a new release
    cancelled --> review: plan is edited
    review --> [*]: delete
    approved --> [*]: delete
    succeeded --> [*]: delete
    failed --> [*]: delete
    cancelled --> [*]: delete
```

The API and UI use these exact status values:

- `review` — source and a plan exist; no current approval is valid.
- `approved` — one exact plan hash has been approved.
- `deploying` — one orchestration job is running; plan edits and deletion are rejected.
- `succeeded` — the new stack passed its health check and the route was activated.
- `failed` — the job failed after compensating cleanup was attempted. The operator may edit the plan and approve it again, or retry the same approved hash.
- `cancelled` — the active request was cancelled and compensating cleanup was attempted. A cancelled record must be edited back to `review` and approved again before it can be run.

A plan edit from any non-`deploying` state clears `approved_plan`, `approved_plan_hash`, approver metadata, and the prior error, and returns the record to `review`. A failed deployment may also be retried directly with the same approved hash; this is an intentional same-plan retry, not a silent replan. A successful deployment does not directly become `approved` for a redeploy: editing its plan returns it to `review` and requires a new approval.

### 3.1 Cancellation semantics

The deployment currently runs in the POST request that streams its log. Aborting that active request cancels the deployment job and triggers compensating cleanup. This includes an explicit browser **Cancel deployment** action and a connection loss that the server propagates as request cancellation.

Closing the console, opening stored logs, or navigating within the Nuxt application does not abort the active request. The frontend deliberately avoids resetting or aborting a live stream for those actions.

There is not yet a separate background-job/worker API with an independent job log stream. A future revision should move orchestration into a durable worker and expose a distinct cancel endpoint.

## 4. Source ingestion

### 4.1 Archive ingestion

`POST /api/v1/deployments/archive` accepts multipart `file`, `name`, and `domain` fields, plus the optional route fields `binding_type` and `bind_port`.

1. Authenticate the caller and enforce `deployments:write`.
2. Validate the application name and the route of the deployment (see section 4.3).
3. Stream the upload into a private mode-`0600` workspace file. The incoming byte count is checked while streaming; a declared `Content-Length` is not trusted.
4. Detect ZIP or TAR by file magic rather than filename extension.
5. Inspect every member before extracting it:
   - reject absolute, drive-style, control-character, and parent-traversal paths;
   - reject symlinks, hard links, devices, FIFOs, sockets, and other special files;
   - reject unsafe setuid/setgid/sticky permission bits;
   - reject duplicate or conflicting normalized paths;
   - enforce per-file, member-count, expanded-byte, compressed-byte, and compression-ratio limits.
6. Extract member-by-member with exclusive, no-follow file creation. The implementation does not call an unchecked `extractall()`.
7. If the archive has one top-level directory, that directory is the application root. Otherwise the extraction directory is the root.
8. Calculate the source digest over the selected regular-file tree, including relative paths and executable bits but excluding the transient `.git` directory.
9. Delete the uploaded archive after extraction. The original archive is not retained by this module.
10. Run the static scanner and store both `detected_plan` and the initial effective `plan` with status `review`.

The release copies remain outside every public web root. The source tree itself is published below the web root, in the directory of the application (`/var/www/<application>`), so that the file manager shows and edits the files of the application. The directory belongs to the panel user and is not readable by the web server; the release copies are the only trees that the build and the container ever see.

### 4.2 Git ingestion

`POST /api/v1/deployments/git` accepts `name`, `domain`, `repository_url`, optional `branch`, and optional `credential_id`, plus the optional route fields `binding_type` and `bind_port`.

1. Normalize the repository URL. Only HTTPS and scp-style SSH are accepted. Local paths, `file://`, `ext::`, URL credentials, control characters, and ambiguous remote helpers are rejected.
2. Enforce `DEPLOYMENT_GIT_ALLOWED_HOSTS`. A host outside the allowlist must resolve only to global addresses. For such a host, DNS answers are checked before acquisition and the validated address is pinned for the transport to resist DNS rebinding. An explicitly allowlisted host may use a private address, but it is still resolved and pinned, so a later DNS change cannot redirect the acquisition to a different host.
3. Apply a conservative branch/ref grammar. A ref cannot begin with `-`, contain control characters, use `..`, contain empty path components, end in `.lock`, or express an unintended revision set.
4. Resolve the selected credential. Its scope must identify the exact normalized repository. Host-only and path-only scopes are rejected, as are wildcards and another owner/repository. An SSH repository without an SSH credential is rejected outright, so the worker never falls back to its own private keys, agent identities, or SSH configuration.
5. Materialize credential material outside the process argument vector:
   - a PAT is supplied through an executable askpass helper and a mode-`0600` secret file;
   - an SSH key is written to a mode-`0600` temporary file and used through an isolated wrapper that always runs OpenSSH with `-F /dev/null`, `BatchMode=yes`, `IdentitiesOnly=yes`, and `StrictHostKeyChecking=yes`, and that connects to the already-pinned address while keeping the original hostname as the host-key alias;
   - SSH credentials require an explicit pinned `known_hosts` entry for the exact scope host; wildcard, hashed, and marker-based entries are rejected. A credential without a pinned entry is refused at use time as well as at creation time.
6. Run a shallow, single-branch Git clone as the unprivileged worker with system/global Git configuration, prompts, hooks, credential helpers, submodules, protocol overrides, LFS smudging, SSH-agent identities, and environment proxy variables disabled. Removing the generic proxy variables and Git-specific proxy variables such as `GIT_PROXY_COMMAND` ensures a validated-and-pinned destination address cannot be bypassed by a proxy-side DNS lookup. `DEPLOYMENT_GIT_TIMEOUT_SECONDS` is always enforced.
7. Enforce the Git file-count and expanded-byte limits while the clone runs. A background guard samples the destination directory and terminates the clone process group as soon as a limit is exceeded, so a hostile repository cannot fill the worker's disk before the post-clone check runs.
8. Reject a checked-out tree containing links or special files. Source traversal never descends into a directory symlink, so a self-referencing link cannot stall ingestion.
9. Record the commit ID and the digest of the checked-out source tree. The commit is provenance and part of the approval envelope; the tree digest is the build-snapshot identity.

### 4.3 The route of a deployment

A deployment is published under a route, which is the host the application answers on together with the port it is served on. The route is stored in the `domain` column (the host), the `binding_type` column (`domain` or `ip_port`), and the `bind_port` column (`0` means "the standard web ports").

Two route kinds exist:

| Kind | Host | Port | Published as |
|---|---|---|---|
| `domain` | a domain name | `0` | the standard web ports, matched by the `Host` header |
| `domain` | a domain name | a dedicated port | the dedicated port, matched by the `Host` header |
| `ip_port` | a server address of the node | a dedicated port | the dedicated socket of that address |

The operator chooses the route in the **Published under** selector of the
creation form. The selector offers *Domain name*, *Domain name and port* and
*Server address and port*. The two routes with a port of their own map onto
the two kinds above: a name with a port is a `domain` route with a
`bind_port`, and an address with a port is an `ip_port` route.

The rules of the route are:

1. The host of a `domain` route is a validated RFC 1123 name. The host of an `ip_port` route is an IP address that must be assigned to the node itself; the unspecified and the multicast addresses are refused.
2. The port of a dedicated route has to be between 1024 and 65535. The ports 80 and 443 belong to the web server of the host and are reserved.
3. The port may also be written into the host value (`203.0.113.10:8080`); the port of the value and the port of the field may not disagree.
4. The route is unique. The database carries a unique index over the pair `(domain, bind_port)`, so two applications may share a server address as long as they use different ports.
5. The port is probed before the route is accepted, so a route that another service already owns is refused. The probe is advisory; the web server reports the real error when it reloads.

The consequences of the route kind are:

- The Nginx configuration of a `domain` route on the standard ports listens on `80` and `[::]:80` and matches the `Host` header. A `domain` route on a dedicated port listens on that port and on `[::]:port`.
- The Nginx configuration of an `ip_port` route listens on the socket `<address>:<port>` and is the default server of that socket, so it answers every request that reaches the address whatever the `Host` header says.
- The file name of the Nginx configuration carries the port for a dedicated route (`203-0-113-10-8080.conf`), so two applications may share an address without overwriting each other.
- A certificate is issued only for a `domain` route on the standard ports, because a certificate belongs to a name that is reachable on the standard HTTP port. A dedicated-port or address-based route receives no certificate, no managed DNS record, and no `Website` row; it is recorded as an `InstalledApp` under its route.
- A dedicated port also needs the firewall of the host. The orchestrator opens the port of the route through the privileged daemon before the route is published (`backend/app/services/firewall.py`), with the rule `ufw --force rule allow proto tcp from any to any port <port> comment "NexoPanel deployment <id>"`. The rule is closed again when the route is given back - when the route is changed or the deployment is deleted. Only the rule with the comment of the deployment is closed, so a port the operator opened by hand stays open. A route on the standard web ports does not touch the firewall; those ports belong to the websites of the panel.
- The `APP_URL` of the release is the URL of the route.
- A route with a port of its own forwards the `Host` header **with the port** to the application (`proxy_set_header Host <host>:<port>;`). An application behind a proxy builds its own links from the host it was called with, so a header without the port would send the visitor to the standard web port of the node instead of the port of the application. A route on the standard web ports keeps forwarding the host of the request (`$host`).

The route may be changed after the creation with `PUT /deployments/{id}/route`.
The endpoint validates the new route with the same rules, releases the route
the deployment owned (restoring the configuration it found, or removing the
file it wrote), resets the approval and returns the deployment to the review
state, because the route is part of the approval envelope. A route that
cannot receive a certificate switches the TLS options of the plan off.

## 5. Detection and review plan

The scanner never imports project code, evaluates package metadata, or runs a detected command. It reads known manifest files and returns both an editable plan and detection metadata (confidence, warnings, evidence, detected files, and alternatives).

Supported application runtimes are:

| Runtime | Detection evidence | Default listener |
|---|---|---|
| Node.js | root `package.json` and lockfile/package-manager conventions | port `3000`, health `/` |
| Python | root `pyproject.toml`, `requirements*.txt`, or `Pipfile` plus framework/dependency conventions | port `8000`, health `/` |
| PHP | root `composer.json` and optional `public/` root | port `8000`, health `/` |
| Laravel | root `composer.json` requiring `laravel/framework`, plus the `public/` root | port `8000`, health `/` |
| Rust | root `Cargo.toml` | port `3000`, health `/` |
| Laravel Rust | root `Cargo.toml` containing the `laravel-rust` dependency | port `3000`, health `/up` |

A root `package.json` beside a Rust manifest or beside a Laravel application is treated as a frontend build input rather than a competing Node.js application.

### 5.0 Version resolution

The version of a runtime is never guessed from a hardcoded fallback when the
project declares one. The scanner reads the constraints of the *locked*
dependencies, because the lockfile pins the exact release of every dependency
and those releases declare the runtime they really need:

- **Node.js** — every `packages[*].engines.node` of `package-lock.json` /
  `npm-shrinkwrap.json`, plus the `engines.node` of the root manifest. The
  range syntax of npm is supported: `||` alternatives, the `^ ~ >= > <= < =`
  operators, bare and partial versions and hyphen ranges.
- **PHP** — the `require.php` constraint of every package of
  `composer.lock` (both `packages` and `packages-dev`), plus the
  `require.php` of the root `composer.json`. The range syntax of Composer is
  supported, including the `|` alternative operator.

A range that joins its alternatives with `||` accepts every version from its
*lowest* accepted bound upwards, so the lower bound of a range is the minimum
over its alternatives. The constraints of a project are joined with "AND", so
the requirement of the project is the *maximum* over its constraints.

The resolver then picks the lowest approved release that satisfies every
constraint. The approved releases are the newest published patch release of
every supported line:

| Line | Node.js | PHP |
|---|---|---|
| 18 / 8.1 | `18.20.8` | `8.1.33` |
| 20 / 8.2 | `20.20.2` | `8.2.29` |
| 22 / 8.3 | `22.23.5` | `8.3.37` |
| 24 / 8.4 | `24.23.0` | `8.4.28` |
| 26 | `26.14.0` | — |

A project that pins an exact release keeps that release, because no approved
patch release exists for it. A project that declares no usable constraint
falls back to the newest approved line (Node.js `24`, PHP `8.2`). A project
that needs a release that is newer than every approved line is **refused**:
the deployment fails closed instead of running on an image that does not
exist or on a release with known incompatibilities.

### 5.1 Canonical plan fields

The effective plan has exactly these fields:

```json
{
  "runtime": "laravel-rust",
  "runtime_version": "1.99.0",
  "document_root": "",
  "build_command": "",
  "build_commands": ["cargo build --release"],
  "frontend_build_commands": ["npm ci --audit=false --fund=false", "npm run build"],
  "deploy_commands": ["/app/bin/example-app migrate --force"],
  "start_command": "/app/bin/example-app",
  "binary_name": "example-app",
  "cargo_features": ["database-postgres"],
  "node_version": "22.18.0",
  "secret_names": ["APP_KEY", "DATABASE_URL", "DB_PASSWORD"],
  "container_port": 3000,
  "health_check_path": "/up",
  "database": { "enabled": true, "engine": "postgresql" },
  "mail": {
    "enabled": false,
    "mode": "local",
    "host": "",
    "port": 25,
    "username": ""
  },
  "enable_tls": false,
  "force_https": false,
  "create_dns_record": false,
  "environment": {}
}
```

The validator enforces these important cross-field rules:

- Commands are simple program/argument vectors. Shell operators, control characters, quoting tricks, and option-like first arguments are rejected.
- `container_port` is between `1000` and `65535`.
- `health_check_path` is an origin-form absolute path without a query or fragment.
- `force_https` cannot be enabled without TLS.
- SMTP mode requires a hostname/IP and port; the password is never a plan field.
- Environment names are valid uppercase identifiers and may not replace runtime-owned variables such as `PORT`, `APP_URL`, `HOST`, `PATH`, `RUSTUP_TOOLCHAIN`, or `SERVER_PORT`.
- A Rust plan has exactly one `cargo build --release` build command and a source-derived binary name.
- A Rust frontend stage requires an approved Node.js version.
- A Laravel plan requires a Node.js version whenever it has frontend build commands, forbids the Rust-specific fields, and requires a document root.
- A Laravel Rust plan is pinned to container port `3000` and the `/up` health path; the backend rejects any other value.
- Laravel Rust with a managed PostgreSQL database requires the `database-postgres` Cargo feature; MariaDB/MySQL requires `database-mysql`.

### 5.2 The Laravel contract

A Laravel application is a PHP application that owns a frontend build. The
runtime `laravel` identifies it unambiguously, so the plan requires the
`APP_KEY` secret of the framework and the orchestrator builds the release with
the Laravel image builder.

The release image of a Laravel application has two stages:

- a **Node.js stage** (`node:<node_version>-alpine`) that runs the frontend
  build commands — `npm ci` and the build script of the project — and produces
  the compiled assets of the framework;
- a **PHP stage** (`php:<runtime_version>-cli-alpine`) that carries the
  extensions the framework needs (`bcmath exif gd intl opcache pcntl
  pdo_mysql pdo_pgsql zip`), installs the Composer dependencies and serves the
  document root with the built-in server of PHP.

The PHP stage runs as `www-data`, the root filesystem is read-only, and the
writable directories of the framework (`/app/storage`, `/app/data`) are named
volumes. The release is served through the front-controller router of the
panel (`/app/nexopanel-router.php`): the router serves the static files of the
document root itself and hands every other request to `public/index.php`. A
path that leaves the document root is never resolved.

The `APP_KEY` of the framework is generated as `base64:<32 random bytes>`,
stored in the encrypted secret store and delivered to the container as a secret
file. It is never returned by the API. The migrations of the release run with
`php artisan migrate --force` before the release serves traffic, when the
plan has a database.

### 5.3 Rust and Laravel Rust contract

For a root Cargo package, the scanner:

- honors a numeric or `stable` channel from `rust-toolchain.toml` (or the legacy `rust-toolchain` file);
- requires Rust `1.99` or newer for Laravel Rust and rejects a pinned toolchain older than the package `rust-version` requirement;
- detects `laravel-rust` through a direct dependency name or a renamed dependency whose `package` is `laravel-rust`, including a dependency inherited from `[workspace.dependencies]` through `{ workspace = true }` and a dependency declared in a target-specific table such as `[target.'cfg(unix)'.dependencies]`;
- treats an optional `laravel-rust` dependency that no default-enabled project feature activates as an inactive dependency: the project is then detected as a generic Rust application, because the default build does not contain the Laravel Rust framework;
- statically derives a Laravel Rust feature-review set from the declared project `[features]` graph rooted at `default`, optional-dependency activation, dependency-declared features, and dependency feature references such as `alias/feature` (including the weak `alias?/feature` form when the dependency is activated elsewhere);
- reports `redis` and `sqs` as separately managed resources that NexoPanel's database plan does not provision;
- selects a generic Rust binary using Cargo semantics: `default-run`, then the binary built from `src/main.rs`, then the only explicit binary;
- uses the Cargo package `name` as the Laravel Rust binary name;
- defaults the build order to frontend commands followed by the fixed `cargo build --release` command; and
- defaults Laravel Rust migrations to `/app/bin/<binary> migrate --force` when a database feature is enabled.

The `cargo_features` field is a **source-derived review and validation set, not a fully effective Cargo build feature set**. The scanner parses `Cargo.toml`; it does not run `cargo metadata`, `cargo tree`, a Cargo resolver, or a build. It does not compute Cargo's final transitive feature graph and cannot account for every Cargo-version, target-configuration, or workspace-resolution effect. The plan validator permits exactly `cargo build --release` and rejects alternate Cargo flags, including `--features`, `--all-features`, `--no-default-features`, and `--config`, because those flags could make the actual build differ from the statically derived set.

For Laravel Rust, the backend requires the approved `cargo_features` list to equal the scanner's source-derived list immediately before the build. It separately revalidates the binary name and toolchain against the source. This prevents an API client from changing those reviewed values, but it does not prove which features Cargo ultimately compiled into the binary. Approval therefore binds the derived review set, not a Cargo-resolved feature graph or an image digest.

The binary name, Rust toolchain, and Laravel Cargo features are source-derived and read-only in the frontend. The generic-Rust Node.js frontend version is operator-editable. The backend's source revalidation is the enforcement boundary; frontend restrictions alone are not.

A Laravel application carries a `laravel` section in its plan. It is part of the approved plan and decides the deploy commands and the runtime environment of the framework:

| Option | Effect |
|---|---|
| `run_migrations` | Runs `/app/bin/<binary> migrate --force` before the release serves traffic. It requires `database.enabled`. |
| `optimize` | Runs `/app/bin/<binary> cache:clear`. The Laravel Rust framework compiles its configuration, its routes and its views while it starts, so it has no cache commands. The command is skipped for a Redis cache and for a database cache whose migrations do not run in the same deployment. |
| `storage_link` | Publishes `/app/public/storage` in the image of the release. The framework has no `storage:link` command, and a container that runs the deploy commands is removed afterwards, so the link is created while the image is built. |
| `log_level` | The `LOG_LEVEL` of the framework. |
| `cache_store` | The `CACHE_STORE` of the framework: `memory`, `database`, `redis`, `discard` or `failover`. |
| `session_driver` | The `SESSION_DRIVER` of the framework: `file`, `database`, `redis`, `cookie` or `memory`. |
| `queue_connection` | The `QUEUE_CONNECTION` of the framework: `database`, `redis`, `sqs`, `sync` or `discard`. |

The commands of the framework run before the deploy commands of the operator, because the cache is cleared after the migrations. The options are ignored by the other runtimes.

The Laravel Rust framework refuses an unknown driver while it boots, so the plan only accepts the names above. The scanner reads the drivers of the repository's `.env.example` and falls back to the stores that match the release: a release with a database uses the shared stores of that database, a release without one keeps the cache in the process, the session in the cookie and the queue synchronous.

Laravel Rust receives these system-owned variables:

```text
APP_ENV=production
APP_DEBUG=false
APP_URL=<the URL of the route>
PORT=<approved container port>
SERVER_HOST=0.0.0.0
SERVER_PORT=<approved container port>
SERVER_SHUTDOWN_TIMEOUT=15
LOG_CHANNEL=stderr
LOG_LEVEL=<the approved log level>
LOG_FORMAT=text
CACHE_STORE=<the approved cache store>
SESSION_DRIVER=<the approved session driver>
QUEUE_CONNECTION=<the approved queue connection>
```

`APP_URL` uses `https` when TLS is enabled and `http` otherwise, and it carries the port of the route when the route has one. `APP_KEY` is also always present in the Laravel Rust secret set and is exported from its secret file by the generated entrypoint.

When `database.enabled` is true, the Laravel Rust service additionally receives:

```text
DB_HOST=<administrator-managed database gateway>
DB_PORT=<MariaDB or PostgreSQL gateway port>
DB_NAME=<generated database name>
DB_DATABASE=<generated database name>
DB_USER=<generated application database user>
DB_USERNAME=<generated application database user>
```

`DB_PASSWORD` and `DATABASE_URL` are conditional Laravel Rust secret-file values, not literal Compose environment entries.

Laravel Rust does not receive a `DB_CONNECTION` value. The framework reads that variable as the *name* of the connection to use, not as a driver name, so injecting a driver name would silently repoint an application-defined connection that happens to use the same name at the managed database. The framework selects the driver from the `DATABASE_URL` scheme instead: `mariadb://` for the managed MariaDB server and `postgresql://` for PostgreSQL. The distinction matters because MySQL and MariaDB share a SQLx driver but not every statement, so the URL scheme also decides which dialect the query and schema builders emit. Other runtimes keep the conventional `mysql://` scheme and receive `DB_CONNECTION` with the engine name.

When `mail.enabled` is true, the service additionally receives:

```text
MAIL_HOST=<approved or administrator-managed mail host>
MAIL_PORT=<approved or administrator-managed port>
MAIL_TRANSPORT=smtp
SMTP_HOST=<same host>
SMTP_PORT=<same port>
SMTP_USERNAME=<approved username>
MAIL_USERNAME=<same username>
```

An SMTP password is operator-supplied encrypted secret material, commonly under an approved name such as `MAIL_PASSWORD` or `SMTP_PASSWORD`; NexoPanel does not synthesize it. Other operator-supplied environment variables are included unless they are reserved by the runtime policy.

The generated Laravel Rust Compose service has a 30-second stop grace period. Generic Rust receives `APP_ENV`, `APP_URL`, the approved `PORT`, and `HOST=::` as its IPv6-capable listener hint; Laravel Rust additionally receives the native `SERVER_PORT`/`SERVER_HOST` pair.

### 5.4 Docker image generation

Rust images are multi-stage and non-root:

- an optional Node.js frontend stage runs the approved frontend command list as the `node` user;
- the Rust builder installs the approved numeric toolchain when needed and compiles as the `app` user;
- Cargo registry, Git, and target directories use BuildKit cache mounts;
- the release executable is copied into `/app/bin` and the runtime image contains no Cargo target directory;
- the runtime stage runs as UID/GID `10001`, uses a read-only root filesystem, and includes the common MySQL/PostgreSQL client runtime libraries.

The generic Node.js, Python, and PHP images also build and run as non-root users. A generated `.dockerignore` excludes `.git`, `.gitignore`, `.env` files (except `.env.example`), `*.log` files, dependency and cache directories, `target`, `.cargo`, and the generated `docker-compose.yml`, `Dockerfile`, and `.dockerignore` metadata from the application build context. The generated `nexopanel-entrypoint.sh` is intentionally present in the build context and final image so Compose can invoke it.

The generated Dockerfiles use mutable image **tags**, not content digests. Examples include `node:<version>-alpine`, `python:<version>-slim`, `php:<version>-cli-alpine`, `node:<version>-bookworm-slim`, `composer:2`, `rust:1-bookworm`, and `debian:bookworm-slim`. The build command is `docker compose build --pull`, so BuildKit refreshes those base references. The Rust `rust:1-bookworm` tag also tracks a moving Rust 1.x toolchain even when the application later installs a pinned toolchain with rustup.

Consequently, the bytes in a built image can change independently of the approved source and plan: a tag can be republished, and packages installed from the base image's configured repositories are not content-addressed by the approval envelope. The source digest and plan hash do not bind the resulting image digest. Operators that require reproducible or attestable builds need digest-pinned bases and an image/provenance policy outside the current approval hash.

## 6. Secret boundaries

Secret values are stored separately from JSON plans in encrypted `DeploymentSecret` rows. Secret names are public approval metadata; secret values never are.

| Secret class | At rest | Public plan/hash | Runtime delivery |
|---|---|---|---|
| Git PAT or SSH private key | encrypted `DeploymentCredential` | never | temporary askpass/SSH helper and mode-`0600` files |
| Deployment environment secret | encrypted `DeploymentSecret` | name only; value never | file-backed Compose secret mounted under `/run/secrets`; the entrypoint exports it |
| Managed database password | encrypted `DeploymentSecret` and managed-database store | name only | file-backed Compose secret mounted under `/run/secrets` |
| Generated `DATABASE_URL` | encrypted `DeploymentSecret` | name only | file-backed Compose secret mounted under `/run/secrets` |
| Laravel Rust `APP_KEY` | encrypted `DeploymentSecret` | name only | file-backed Compose secret mounted under `/run/secrets` |
| Plain environment value | JSON plan | included | Compose environment |

These are local, file-backed Compose secrets, not Swarm-managed encrypted secrets. The database encrypts the control-plane copies at rest with the panel master key; the release-directory files are protected by workspace/directory/file modes and are targeted for removal after use. The generated entrypoint reads each approved secret file and exports it before executing the reviewed application command, so the final process environment contains the secret value even though the Compose environment mapping does not.

The secret classifier recognizes names containing password/passphrase, secret, token, private key, API key, credential, database/Redis URL, connection string, DSN, session/encryption key, and similar sensitive markers. The mask sentinel `********` is valid only for an existing encrypted secret; it is rejected as a plaintext value for a non-secret name.

Approved secret values are materialized under the mode-`0700` release directory in a mode-`0700` `secrets` directory, with mode-`0444` files. Compose implements file-backed secrets as bind mounts, so the host file mode is the mode the container sees; the application container always runs as an unprivileged user whose UID differs from the deployment worker, so the files must be readable by "other". The containing directory stays mode-`0700`, which prevents any other host account from traversing it and reading the values. The deployment fails closed when a secret file is missing, is not a regular file, or is not readable by the container user. The Compose file is mode-`0600`. NexoPanel attempts to remove plaintext release copies after a successful start and during compensating cleanup after failure. A later `compose down` reconstructs the referenced secret files from the encrypted secret rows, or writes empty values when a row cannot be decrypted, because Compose requires referenced secret files to exist even when it only stops an old project; those temporary files are targeted for removal after the teardown attempt.

Generated credentials are reused once they have been committed:

- Laravel Rust `APP_KEY` is generated as a base64-encoded 32-byte random key during preparation and flushed to the encrypted secret set before the build. The surrounding transaction commits it on normal completion and on handled failure or cancellation, so later attempts and releases reuse the committed value.
- `DB_PASSWORD` is generated when no stored value exists and is persisted after managed-database provisioning, so later attempts and releases reuse it for the retained database.
- `DATABASE_URL` is deterministically rebuilt from the generated database name, user, gateway, port, and password, then persisted with `DB_PASSWORD` after provisioning.

There is no stability guarantee for a generated value that was never committed—for example, a database password from an attempt that failed before provisioning, or an `APP_KEY` lost through a hard worker or database failure before the transaction committed. Once a value has been persisted, retries and later releases reuse it. Generated rows remain encrypted even while a feature is temporarily disabled, so re-enabling the managed database or Laravel runtime can reuse the same stored credential. Inactive generated slots are omitted from the current public plan and are not injected unless the approved plan names them.

**No secret value participates in approval hashing**, whether it was supplied by the operator or generated by NexoPanel. The deterministic secret **names** do participate. Replacing an operator secret while retaining the same name therefore does not change the plan hash by itself, although any plan edit still clears the previous approval and requires a new one. An approval does not attest to the current value of a secret slot.

For an authenticated SMTP relay, the operator supplies the password as a secret-looking environment variable such as `SMTP_PASSWORD` or `MAIL_PASSWORD`. The mail plan itself contains only the public host, port, and username.

## 7. Approval and hash binding

The canonical hash is SHA-256 over deterministic JSON. The approval envelope is equivalent to:

```json
{
  "deployment": {
    "id": 7,
    "domain": "app.example.com",
    "source_revision": "<git commit or empty for archive>"
  },
  "source_digest": "<selected source-tree digest>",
  "plan": { "...": "normalized public plan" },
  "secret_names": ["APP_KEY", "DATABASE_URL"]
}
```

A route that is not the default one adds its `binding_type` and its `bind_port` to the `deployment` object of the envelope, so an approval is bound to the route the application is published under:

```json
{
  "deployment": {
    "id": 7,
    "domain": "203.0.113.10",
    "binding_type": "ip_port",
    "bind_port": 8080,
    "source_revision": "<git commit or empty for archive>"
  }
}
```

This binds approval to:

- the deployment's numeric ID and route (not every mutable metadata field, such as its display name, repository URL, branch label, or selected credential);
- the Git commit when one exists, together with the selected source-tree digest for both Git and archive inputs;
- every field in the normalized public plan; and
- the stable names of encrypted secret slots.

Secret **values** are excluded. The envelope also does not bind mutable base-image content, Cargo's final resolved feature graph, the built image digest, or the values currently stored under the approved secret names. Those are separate trust and reproducibility concerns.

Plan edits require the caller's `expected_plan_hash` and use an atomic status/hash update. Approval stores a copy of the approved public plan and recomputes the current envelope hash; deployment independently recomputes the hashes of both the current plan and that approved copy, and requires the client hash to match all of them. A stale hash cannot approve or start a deployment, and deployment executes the stored approved plan rather than silently executing a newer current plan.

The source digest is checked again before copying and again after copying the release tree. A source mutation between review and build fails the deployment.

## 8. Rootless Docker and Compose execution

### 8.1 Runtime preflight

The rootless-oriented runtime:

1. accepts only a `unix://` endpoint;
2. canonicalizes the socket path and rejects the rootful Docker socket paths;
3. requires an auto-discovered socket to remain under the panel user's runtime directory; an explicitly configured endpoint is still required to be a Unix socket owned by that worker;
4. verifies that the endpoint is a Unix socket owned by the worker user;
5. asks Docker for its security options and requires a rootless marker when `DEPLOYMENT_REQUIRE_ROOTLESS_DOCKER` is enabled (it is enabled by default); if an administrator disables that check, socket ownership is not by itself proof that the daemon is rootless;
6. executes Docker with an argument array and never with a host shell; and
7. supplies a private empty Docker/Buildx configuration directory for each command and drops inherited Docker context/TLS settings, preventing an administrator's CLI context, registry credential helper, Buildx state, or TLS material from affecting the deployment.

Docker commands run in a new process group. Timeouts terminate the complete group. Cancellation first requests `SIGTERM` and escalates to `SIGKILL` if the process does not exit promptly. These checks select and constrain the engine endpoint; they do not turn the shared rootless daemon into a per-tenant security boundary.

### 8.2 Generated Compose policy

Each job has a unique project name, project-scoped network, image tag, and release directory. Its loopback host port is a per-release publication, not a globally unique identifier. The generated service policy includes:

- a non-root user;
- `read_only: true`, `cap_drop: [ALL]`, and `no-new-privileges:true`;
- no privileged mode, host PID/IPC/network namespace, devices, `volumes_from`, or Compose `extends`;
- exactly one published port bound to `127.0.0.1` and forwarding the approved container port;
- named `app_data` and, for Laravel Rust and Laravel, `app_storage` volumes;
- CPU, memory, and PID ceilings;
- a bounded `/tmp` tmpfs;
- bounded local container logging;
- file-backed secret files rather than secret values in the Compose environment;
- an exact `host.docker.internal:host-gateway` mapping only when the administrator-managed database or mail gateway uses that name; and
- a build context rooted at the reviewed `./source` copy, into which the generated `Dockerfile`, entrypoint, and `.dockerignore` are added.

The project network is a separate Docker bridge network, but it is not an egress-deny network; the generated policy does not implement per-application firewalling.

The generated Compose document is validated before the build. In production, the effective model returned by `docker compose config --format json` is validated again before execution. The effective model reports service secrets as objects (`{"source": ..., "target": ...}`), so the validator normalizes them back to their source names and requires every secret to be mounted at `/run/secrets/<name>` with a readable mode. The revalidation also covers the exact published container port, the listener environment (`PORT`, `SERVER_PORT`, `SERVER_HOST`, and the other system-owned variables), the build context (which must remain the reviewed release source), the resolved path and readability of every secret file, the read-only root filesystem, the capability drop, `no-new-privileges`, the non-root user, the loopback bind, the named-volume layout, the resource ceilings, the exact host-gateway mapping, and the absence of any secret name in the environment mapping.

Docker Compose expands `$VAR` and `${VAR}` in every value of a Compose file, not only in the environment of a service. Every dollar sign of a generated value is therefore written as `$$`, which Compose resolves back to a literal dollar sign. This protects the environment values of the plan and the script of the health check of a PHP release, whose variables would otherwise be emptied and leave a broken program behind.

The host-port allocator probes `127.0.0.1` over the configured range and closes the probe socket before Compose starts. It is therefore neither an atomic reservation nor a global uniqueness guarantee. The orchestrator allocates a port before preparation and probes again immediately before `compose up`; if the second probe selects a different port, it regenerates and revalidates the effective Compose model before starting the container. It does not retry a failed `compose up` when the selected port is claimed after that second probe, so that remaining race is surfaced as a bounded startup failure followed by compensating cleanup. Safe collision handling must recognize a Compose bind failure, reallocate another free port, and regenerate and revalidate the Compose model before any route activation. Loopback binding prevents publication beyond the host, but it does not itself arbitrate two release attempts.

The container port of the release stays on the loopback interface. The public route of the deployment is served by the web server of the host: a route on the standard ports is matched by the `Host` header, and a route on a dedicated port is bound to the socket `<address>:<port>` of the node.

## 9. Deployment sequence

The orchestrator executes these logical phases:

1. **Preflight** — validate the configured rootless-oriented Docker endpoint.
2. **Prepare** — verify the source digest, revalidate Rust source-derived fields, copy the source into a private release directory, verify the copied digest, resolve or generate approved secret values, and write the secret files (mode-`0444` inside the mode-`0700` release `secrets` directory).
3. **Validate Compose** — generate and validate the effective container policy.
4. **Build** — run `docker compose build --pull` in the rootless engine. Untrusted source never runs on the host.
5. **Database** — provision the managed database when requested.
6. **Deploy commands** — execute each reviewed deploy command in a one-off container. Laravel Rust migrations run through this path. A Laravel release with a managed database runs the migrations of the framework (`php artisan migrate --force`) and, while the deployment has never completed, the seeders of the framework (`php artisan db:seed --force`) after them: they create the accounts of the application, without which nobody could log in to it. A failed seeder (an application without seeders) is reported and does not fail the release. A later release of the same deployment never runs the seeders again, so the data of the application stays untouched.
7. **Start** — start the new Compose project on loopback.
8. **Health** — wait for the approved health endpoint for up to `DEPLOYMENT_HEALTH_TIMEOUT_SECONDS` (120 seconds by default). The mock runtime used by tests does not exercise Docker or the live HTTP health probe and also bypasses effective Compose-model validation.
9. **DNS, route, and TLS** — optionally insert a managed-DNS control-plane record, validate and activate the HTTP Nginx route, then optionally issue a Let's Encrypt HTTP-01 certificate and activate the approved HTTPS route and redirect. The DNS record and the certificate are skipped for a route that cannot receive one: an address-based route and a route on a dedicated port are served over plain HTTP.
10. **Finalize** — commit the active release metadata, then make a best-effort teardown request for the superseded release after the new stack is healthy and routed.

The new stack and old stack can run concurrently during a redeploy. The old stack is not torn down during the new stack's health check and route/TLS work. After health succeeds, Nginx activates the HTTP route to the new loopback port; when TLS is enabled, the HTTPS route and optional redirect are activated only after certificate issuance succeeds. The old stack is not torn down until the new deployment metadata is committed. Teardown of the old Compose project is best effort: a nonzero `compose down` result or an exception is logged as a warning and does not change the new deployment to `failed`. If teardown fails, the old containers, network, and project can remain present or running even though the route already points at the new release. The old release directory and built image are not deleted by `compose down`, and it is issued without `-v`, so persistent named volumes also remain.

## 10. Managed database, mail, DNS, and TLS prerequisites

### 10.1 Database gateway

When `database.enabled` is true, the module provisions a managed MariaDB/MySQL or PostgreSQL database and a dedicated application account through the existing database service. MariaDB grants the account all privileges on the generated database; PostgreSQL creates the account as the database owner and grants database-level privileges. It records the generated password in the encrypted secret store.

The application container reaches the database through an administrator-managed, non-public gateway configured by `DEPLOYMENT_DATABASE_HOST`. The module rejects an empty value, a public literal address, a hostname that resolves to public space, and unspecified, multicast, reserved, or container-local loopback addresses. `host.docker.internal` is supported through the exact Docker host-gateway mapping.

The module does not itself install a database forwarder, NAT gateway, or dedicated bridge network. The administrator must provide and secure that gateway and ensure the configured database account host is correct. There is no public-listener fallback.

The installation provisions the private gateway of the deployment plane
(`scripts/systemd/nexopanel-deployment-gateway.service`), which assigns
`10.77.0.1/32` to the loopback interface, and the forwarder of the managed
MariaDB server (`scripts/systemd/nexopanel-deployment-mariadb-gateway.service`),
which publishes `10.77.0.1:3306` and forwards to `127.0.0.1:3306`. The
MariaDB server itself keeps listening on the loopback interface only, so it is
never reachable from a public network; the forwarder connects from the
loopback interface, so the `localhost` grant of the application account still
matches. The installer and the updater refresh both units, so a deployment
always reaches its managed database. PostgreSQL already listens on the
private gateway address.

The managed password and `DATABASE_URL` are delivered through Docker secret files. `DATABASE_URL` uses `mysql://` for MariaDB/MySQL and `postgresql://` for PostgreSQL. Laravel Rust is the one exception: it addresses the managed MariaDB server with `mariadb://` so the framework emits MariaDB-specific SQL, and it receives no `DB_CONNECTION` value because that variable names a connection rather than a driver. A Laravel application addresses the managed server with `DB_CONNECTION=mysql`.

### 10.2 Mail gateway

Local-mail mode uses the administrator-managed `DEPLOYMENT_MAIL_HOST` and `DEPLOYMENT_LOCAL_MAIL_PORT`. The host must resolve only to private/link-local space; unspecified, multicast, reserved, and container-local loopback addresses are rejected. `host.docker.internal` is supported. The module does not provision Postfix, DKIM, or an anti-spoofing relay boundary; those remain host/operator responsibilities.

External SMTP mode may use a public relay. The password is a deployment secret, not a plan field.

### 10.3 DNS and TLS

When `create_dns_record=true`, the orchestrator looks for the most-specific managed `DnsZone` matching the deployment domain. If that zone exists and there is no exact A record for the requested name, it inserts a control-plane `DnsRecord` with TTL 300. The value is the `dns_public_ip` panel setting when configured; otherwise the orchestrator attempts to detect the host address and can fall back to `127.0.0.1` if detection fails. An existing A record is left unchanged, and a domain outside the managed zones receives no new record.

The deployment orchestrator **does not render the BIND zone file, run `named-checkzone`, synchronize `named.conf.local`, increment the zone serial, or reload/restart BIND** for this record. The row therefore becomes authoritative DNS only after the separate DNS management/publication path renders and publishes the zone; the DNS **Pull Data** action is one way to render all managed zones and reload BIND (falling back to a restart if reload fails). That action renders the zone with the serial already stored on the zone row, and only the DNS record add/update endpoints bump the serial, so an operator who publishes a deployment-created record should also verify that the zone serial advances (for example by editing the record through the DNS API) so that secondary authoritative servers accept the update. The operator must ensure that publication occurs and that public DNS points to the host before relying on the record or requesting ACME validation.

TLS uses Let's Encrypt `certonly --webroot` HTTP-01 issuance after the HTTP route is active. The HTTPS vhost is rendered only after successful issuance, validated with `nginx -t`, and reloaded. A failed TLS or reload operation triggers a best-effort restoration of the previous vhost snapshot; if restoration itself fails, the route requires operator review. Certificates are not copied into application images or plans.

A certificate belongs to a name that is reachable on the standard HTTP port, so only a `domain` route on the standard ports receives one. An address-based route and a route on a dedicated port are served over plain HTTP: they receive no certificate, no managed DNS record, and no `Website` row. The plan of such a deployment cannot ask for TLS, and the API refuses a plan that does.

## 11. Failure, rollback, and cleanup

Before orchestration begins, the orchestrator captures the previous Nginx configuration and enabled state. It reads the current configuration when permitted; if the worker cannot read it, it can use the deployment's stored `previous_vhost` snapshot, and it aborts when neither is available. The first successful takeover of a domain additionally stores an immutable pre-deployment snapshot (`original_vhost` and its enabled state) together with a `vhost_managed` flag. The immutable snapshot is what a later deletion restores; `previous_vhost` keeps describing the route of the latest release and would otherwise point at a release that has already been stopped. After a deployment failure, compensating cleanup is **best effort**:

1. if a Compose `run` or `up` was attempted, it requests `compose down --remove-orphans` for the new project, without `-v`, so named volumes are retained; a failed command or exception can leave containers or project resources present;
2. if the route was mutated, it attempts to restore the captured previous vhost, validate it with `nginx -t`, and reload Nginx; a restoration failure is logged as a warning and can leave the new or partially restored route in place;
3. it retains the managed database and its contents;
4. it does not undo an inserted managed-DNS control-plane record or a newly issued certificate;
5. it attempts to remove plaintext release secret files; and
6. it does not reverse a schema migration, delete the built image, or remove the private release directory.

The original deployment error remains the operator-visible error; cleanup warnings do not replace it. Automatic rollback never drops an application database or reverses a schema migration. The API status remains `failed`; there is no separate `rolled_back` status. A cancelled request similarly reports `cancelled` after the cleanup attempt.

Because superseded-release teardown occurs only after the new stack is healthy, routed, and committed, a failure before that teardown normally leaves the old stack running. If teardown of the old stack fails, the new deployment can still be marked `succeeded` while the old stack remains present; that condition is an operator-cleanup issue, not an automatic rollback trigger. A process failure between route activation and the metadata commit can also require operator review because external Compose, Nginx, certificate, DNS, and database side effects cannot be made perfectly transactional.

Deployment deletion uses a retryable cleanup claim. For every release Compose file it finds, it reconstructs the referenced secret files, requests `compose down --remove-orphans --volumes`, and attempts to remove the locally built release image. If any Compose teardown or Nginx restoration fails, it keeps the deployment row and release metadata, releases the cleanup claim, records a `Cleanup pending` error, and returns HTTP 409 instead of deleting the tracking record. When teardown and route restoration succeed, it removes the associated `Website`/`InstalledApp` records, commits deletion of the deployment metadata, and then makes a best-effort request to remove the private source/release directories; filesystem cleanup errors are ignored, so those directories can remain.

The delete path restores the previously captured Nginx route whenever the deployment owns a managed route, regardless of its terminal status. The route is restored under the key of its own route, so a deployment on a dedicated port does not touch the configuration of another application on the same address. It intentionally retains the managed database and its stored credentials, and it does not remove a managed-DNS record created for the deployment or the `SslCertificate` row. Named volumes are requested for removal by the deletion-time `compose down --volumes`, although a failed Compose command can leave them present. Successful API deletion confirms that the requested Compose and Nginx commands reported success, but it is not a guarantee that every external resource is gone; filesystem cleanup errors are explicitly ignored.

## 12. API, permissions, and audit

The deployment API uses:

- `deployments:read` — list, inspect, credentials, and logs;
- `deployments:write` — create sources/credentials, edit plans, approve, deploy, and rotate credentials;
- `deployments:delete` — delete deployments and credentials.

The creation endpoints take the route of the deployment:

| Endpoint | Route fields | Notes |
|---|---|---|
| `POST /deployments/archive` | `domain` (form), `binding_type` (form), `bind_port` (form) | `bind_port` is optional; an address route needs it |
| `POST /deployments/git` | `domain`, `binding_type`, `bind_port` (JSON) | the same rules |

The serialized deployment carries the resolved route:

```json
{
  "domain": "203.0.113.10",
  "binding_type": "ip_port",
  "bind_port": 8080,
  "route": "203.0.113.10:8080",
  "url": "http://203.0.113.10:8080"
}
```

A route that cannot be used is refused with `422` (an invalid address, a
reserved port, a port outside the unprivileged range, an address that does
not belong to the node). A route that another deployment already owns is
refused with `409`.

Control-plane audit events cover archive/Git creation, plan updates, approvals, deployment success/failure/cancellation, deletion, and credential lifecycle changes. Audit snapshots contain identifiers, hashes, runtime metadata, and outcomes, not secret values.

Deployment logs are bounded separately from container logs. `DEPLOYMENT_LOG_MAX_BYTES` limits persisted/redacted API log output; the generated Compose local logging driver is additionally bounded to 10 MB per file and three files. The same redaction function is used for persisted logs and the live SSE stream.

## 13. Verification

The deployment-focused regression suite covers:

- runtime and Cargo-manifest detection;
- generic Cargo binary selection;
- source-derived Laravel Rust project/dependency feature handling and its limits;
- Rust 1.99 and toolchain rules;
- conditional Rust frontend stages;
- command and environment policy;
- generated-secret preservation and approval-hash stability;
- archive traversal/link/special-file/limit defenses;
- Git URL, ref, host, DNS, credential-scope, and timeout defenses;
- generated Compose/Dockerfile safety;
- archive review → approval → streamed deployment;
- the route of a deployment — the parsing, the validation, the uniqueness of
  the pair of the host and the port, the rendered Nginx configuration and the
  TLS refusal of a route that cannot receive a certificate;
- the Laravel options — the commands they build and their neutral defaults
  in the plans of the other runtimes;
- RBAC and secret non-disclosure.

The route and the Laravel options are covered by
`backend/tests/test_deployment_bindings.py`; the scanner, the source
ingestion and the generated artifacts by
`backend/tests/test_deployment_scanner_source.py`; the whole workflow by
`backend/tests/test_deployments.py`.

Run the backend suite with:

```sh
cd backend
../venv/bin/pytest -q
```

Validate the frontend with:

```sh
cd frontend
npm run generate
```

## 14. Recommended production hardening

Before multi-tenant or internet-facing use, operators should still add or verify:

- network egress policy and DNS-rebinding-safe outbound proxying;
- image allowlists, digest-pinned base images instead of mutable tags, vulnerability scanning, and SBOM/provenance generation;
- automatic managed-DNS zone publication after a deployment inserts a control-plane record;
- atomic or retrying host-port allocation, including recovery from a Compose bind race, before any route switch;
- an expanded automated preflight that verifies both the rootless daemon and filesystem isolation;
- external secret manager/KMS instead of a local master-key file;
- per-tenant CPU, memory, disk, process, network, and log quotas with global admission control;
- database backup/migration policy and application-specific rollback hooks;
- signed approvals or a second-person approval workflow for high-risk deployments;
- TLS renewal/expiry alerting, security-header policy, and ACME rate-limit controls;
- remote immutable audit storage, SIEM integration, and deployment-specific alerting;
- a durable background deployment worker so log-stream disconnection does not control job lifetime;
- regular adversarial tests for archive extraction, Git URL parsing, command validation, Compose interpolation, and log redaction.

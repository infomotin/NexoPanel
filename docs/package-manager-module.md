# NexoPanel Package Manager Module

> **Scope.** This document describes the **behaviour** of the package manager
> module. The code layout lives in
> [`developer-guide.md`](./developer-guide.md) and the operator view in
> [`user-manual.md`](./user-manual.md).

## 1. Scope and status

This document describes the `/packages` page and the `/system/packages` API that
back it. The module manages the host's APT packages (catalogue, curated stacks,
bulk operations, update centre, source builds) and keeps a durable history of
every operation it performed.

The authoritative implementation areas are:

| Area | Production path |
|---|---|
| HTTP API, request models, SSE streaming | `backend/app/api/v1/packages.py` |
| Policy: validation, command construction, parsers, presets | `backend/app/services/packages.py` |
| Privileged host actions | `backend/app/services/executor.py`, `backend/daemon/nexopanel_daemon.py` |
| ORM records | `backend/app/db/models.py` (`PackageOperation`) |
| Frontend page | `frontend/pages/packages.vue` |

The module is registered under the prefix `/system/packages` (the same URLs the
former `system.py` endpoints used) and is guarded by the existing
`packages:read` / `packages:write` permissions.

## 2. Trust boundaries

1. **Control plane** - the unprivileged API worker, the control-plane database
   and the browser UI. Every policy decision (what may be installed, which
   command is built, which hosts may be contacted) is taken here, in
   `app/services/packages.py`, and is unit-testable without a package manager.
2. **Package manager** - APT is driven through the privilege-separated daemon
   (`/usr/bin/apt-get`, `/usr/bin/apt-mark`, `/usr/bin/dpkg-query`,
   `/usr/bin/apt-cache`) with a per-binary argument schema. The worker never
   invokes APT itself.
3. **Upstream source** - downloaded archives, cloned repositories and the
   build systems inside them are untrusted. They are never executed with root
   privileges (see section 6).

## 3. API surface

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/system/packages/catalog` | Curated stack catalogue with the critical flag |
| `POST` | `/system/packages/curated/{slug}/install` | Install a curated stack (SSE) |
| `POST` | `/system/packages/curated/{slug}/uninstall` | Remove a curated stack (SSE) |
| `POST` | `/system/packages/curated/{slug}/control` | Start/stop/restart a curated service or a validated PHP version |
| `GET` | `/system/packages/search` | Search the APT catalogue |
| `GET` | `/system/packages/info` | Detailed information about one package |
| `GET` | `/system/packages/updates` | Upgradable packages and their impact |
| `GET` | `/system/packages/presets` | Source-build presets (single source of truth) |
| `POST` | `/system/packages/simulate` | Dry run of a bulk action (`apt-get -s`) |
| `POST` | `/system/packages/bulk` | Bulk action (SSE) |
| `POST` | `/system/packages/source/install` | Build and install from source (SSE) |
| `GET` | `/system/packages` | Installed DPKG packages |
| `GET` | `/system/packages/operations` | Operation history |
| `GET` | `/system/packages/operations/{id}` | Operation detail including the log |
| `POST` | `/system/packages/operations/clear` | Clear the operation history |
| `POST` | `/system/packages/php/install` | Install one PHP version on the host (SSE) |
| `POST` | `/system/packages/php/uninstall` | Remove one PHP version from the host (SSE) |
| `POST` | `/system/packages/php/security-update` | Update the installed PHP runtime |
| `POST` | `/system/packages/python/security-update` | Update the installed Python runtime |
| `POST` | `/system/packages/{action}` | Legacy single-action entry point (`install`, `remove`, `upgrade`) |

## 4. Bulk operations and the dry run

Supported bulk actions: `install`, `remove`, `purge`, `upgrade`,
`dist-upgrade`, `hold`, `unhold` and `autoremove`. Every action except
`hold`/`unhold` is executed with `apt-get`; hold and unhold use `apt-mark`.

`POST /system/packages/simulate` runs the same action with `apt-get -s` and
returns the plan *before* anything is changed: the new, upgraded and removed
packages plus the download and disk footprint. The UI shows this impact
panel before the operator confirms a bulk operation.

## 5. Critical-package protection

The following packages are protected because removing them takes the panel,
the SSH access, the web server or a hosted site's database down with it:

`apt`, `ca-certificates`, `certbot`, `containerd`, `dpkg`, `docker.io`,
`fail2ban`, `libc6`, `libssl3`, `mariadb-server`, `mysql-server`, `nginx`,
`nginx-core`, `openssh-server`, `postgresql`, `python3`, `python3-minimal`,
`pure-ftpd`, `sudo`, `supervisor`, `systemd`, `systemd-sysv`, `ufw`.

A removal that touches one of them is refused with **HTTP 409** unless the
request explicitly carries `"force": true`. The catalogue and `/info` report
the same information (`is_critical`), so the UI can warn before the request is
sent.

## 6. Source builds

`POST /system/packages/source/install` compiles software from an upstream
tarball or Git repository.

**Acquisition**

* The URL syntax is validated up front (HTTP 422 for an unusable URL).
* The host is resolved and pinned to the validated address, and every redirect
  hop is re-validated, so a public URL cannot bounce the download into the
  cloud metadata service or an internal management interface. The original
  host name is kept for the `Host` header and the TLS SNI.
* Git sources are HTTPS-only (the package builder has no credential store, so
  an SSH source would silently fall back to the worker's private keys).
* A SHA-256 checksum may be supplied and is enforced when present.
* `PACKAGE_SOURCE_ALLOWED_HOSTS` restricts the hosts that may be contacted.
  The package module keeps its own allowlist; it does not inherit the
  deployment allowlist.

**Build and install**

* The workspace is a private directory (`0700`) inside the daemon's staging
  root, created with `mkdtemp` so a pre-existing path or a planted symlink
  can never be reused.
* The command grammar allows only `cmake`, `make`, `ninja`, `pip`, `pip3` and
  `python3` with simple arguments. Shell operators, redirections, command
  substitution, globs and absolute paths are rejected.
* The build and the install step run **unprivileged** with a minimal
  environment. The install command is redirected into the staging area
  (`DESTDIR` for `make`/`ninja`/`cmake`, `--root` for `pip`, `--prefix` for
  `python3 setup.py install`), so no upstream build system ever runs as root
  and nothing is written to the live filesystem during the build.
* The privileged daemon then publishes the staged tree. It copies **regular
  files and directories only**, recreates a symlink only when it is relative
  and stays inside the destination, strips every setuid/setgid bit and every
  group/other write bit, and refuses every destination except `/usr/local`.
* If the install command produces no staged installation, the operation fails
  with a clear message instead of writing to the live system.

**Configuration**

| Setting | Default | Meaning |
|---|---|---|
| `PACKAGE_SOURCE_ALLOWED_HOSTS` | `[]` | Hosts the source builder may contact |
| `PACKAGE_SOURCE_MAX_DOWNLOAD_BYTES` | `256 MiB` | Maximum size of a source archive |
| `PACKAGE_SOURCE_BUILD_TIMEOUT_SECONDS` | `1800` | Timeout of a single build step |
| `PACKAGE_OPERATION_LOG_MAX_BYTES` | `512 KiB` | Size budget of a stored operation log |
| `PACKAGE_OPERATION_HISTORY_LIMIT` | `200` | Number of operations kept in the history |

## 7. PHP runtimes

A distribution carries one PHP version in its archive, and the repository of
Ondřej Surý carries a build of every version the panel may offer (7.0 up to
8.5). The repository publishes one **suite** per release of the distribution,
so a host whose own release has no suite yet can still install an older
version: the panel then enables the suite of the newest release that
publishes it.

**The PHP tab of `/packages`** lists every version the panel manages with its
state (running, stopped, not installed), its source (the archive of the
distribution, the repository of the maintainer, or a compatibility suite), the
package version of the host and the socket of the runtime. A version that no
suite publishes is marked as *not offered by this host* and cannot be
installed.

**`POST /system/packages/php/install`** carries out the installation:

1. The panel asks APT whether the host already offers the version.
2. If it does not, the panel looks for a suite that publishes it, writes the
   key, the source and the pins of that suite, and refreshes the index of the
   host.
3. The packages of the version (`php<version>-fpm`, `-cli`, `-common` and the
   extensions `mysql`, `curl`, `mbstring`, `xml`, `zip` and `gd` - only those
   the index really offers) are installed with
   `apt-get install --no-install-recommends`.
4. The service `php<version>-fpm` is enabled and started.

The **PHP tab** controls every managed version, including installed older
versions (7.0 to 7.3) that have no entry in the curated catalogue. The
`/curated/{slug}/control` endpoint validates a `php<version>` slug against the
supported PHP versions and maps it to the `php<version>-fpm` unit; the distro
service map carries the units for 7.0 through 8.5.

The **Python tab** reads `GET /system/runtimes/python`. The endpoint asks
`apt-cache policy` whether each version is published by the configured
repositories and returns `is_available` and `availability_note`. A version
that is not offered is reported as such and the UI disables its install
button. Installed versions remain visible regardless of repository state.

**`POST /system/packages/php/uninstall`** stops the service, purges the
packages of the version and removes the repository again when it was the last
version of it. The package `php-common` of the distribution is restored
afterwards, so the host keeps only the packages it needs.

### The pins of a compatibility suite

The suite of an older release brings packages that were built for that
release. Two pins keep the host consistent:

| Pin | Priority | Reason |
|---|---|---|
| `Package: *` | `100` | Every package of the suite stays below the packages of the host, so the release of the host always wins. |
| `Package: php-common` | `600` | The `php-common` of the distribution breaks the shared files of every other PHP version, while the `php-common` of the repository supports all of them. |

The suite of the release of the host does not need a compatibility suite, but
it uses the same pins, because the packages of the repository have to be able
to live next to the packages of the distribution.

### Trust

* The key of the repository is embedded in the panel and its fingerprint is
  documented (`B8DC 7E53 9466 56EF BCE4 C1DD 71DE AAB4 4AD4 CAB6` for Ubuntu,
  `1505 8500 A023 5D97 F5D1 0063 B188 E2B6 95BD 4743` for Debian). The key is
  written to `/etc/apt/trusted.gpg.d/nexopanel-php.asc` and the source refers
  to it with `Signed-By`.
* Only the three roots of APT are written: `/etc/apt/sources.list.d/`,
  `/etc/apt/preferences.d/` and `/etc/apt/trusted.gpg.d/`. They are part of
  the allowlist of the privileged daemon.
* The index of a repository is read over HTTPS and cached for six hours. The
  panel never trusts a package name it did not read from the index.

## 8. Operation history

Every operation (bulk action, curated install, source build, legacy action)
is stored in the new `package_operations` table with the action, the affected
packages, the status, the exact command, a detail object, the log, the return
code, the actor and the start/finish timestamps.

The log is kept in a bounded buffer (`_LogBuffer`, a `deque` with an O(1)
append) that drops the oldest lines once the byte budget is reached, so a
chatty compiler cannot exhaust the control-plane database. The history is
readable through `/system/packages/operations` and can be cleared with
`POST /system/packages/operations/clear`.

## 9. Frontend

`frontend/pages/packages.vue` exposes nine tabs: Curated Stack, Global Store,
Bulk Operations, Install from Source, PHP, Python, Installed DPKG, Update
Centre and Operation History. The Store and Installed tables support
multi-selection, the Bulk Operations tab renders the dry-run impact before the
confirmation, the Update Centre lists the upgradable packages with their
suite and candidate versions, and the Operation History tab shows the stored
log of every operation. The source-build form and the presets are driven by
`GET /system/packages/presets`, so the UI and the backend cannot drift apart.

The PHP tab drives the runtimes of the host: it lists every version with its
state and its source, installs a version with
`POST /system/packages/php/install` and removes it with
`POST /system/packages/php/uninstall`. Both run as a stream of events, so the
operator sees the progress of the installation while it runs.

The Installed DPKG tab requests `GET /system/packages?limit=1000` and shows the
`total` returned by the API rather than the length of the loaded page. The
endpoint only lists packages whose DPKG status contains `installed`, so
packages in the `config-files` state are excluded. The Bulk Operations badge
is computed from the live selection, **Stage for upgrade** switches the bulk
action to `upgrade` before selecting the package, and a completed SSE stream
refreshes the active tab.

# NexoPanel User Manual

> **Audience.** Operators of a NexoPanel installation. This manual describes
> what every page of the panel does, which permission it needs and which
> effect an action has on the host.
>
> **Companion documents.** The architecture of the modules behind the pages
> lives in [`hosting-plane.md`](./hosting-plane.md),
> [`automated-deployment-architecture.md`](./automated-deployment-architecture.md),
> [`ai-opencode-cli.md`](./ai-opencode-cli.md),
> [`docker-module.md`](./docker-module.md) and
> [`package-manager-module.md`](./package-manager-module.md). The code layout,
> the request path and the extension points live in
> [`developer-guide.md`](./developer-guide.md).

---

## 1. Conventions

| Term | Meaning |
|---|---|
| **Site** | an application of the *hosting plane* — a PHP or Python application with its own account, root, runtime and database (`/websites`) |
| **Deployment** | an application of the *automated deployment module* — a container built from an archive or a Git repository (`/deployments`) |
| **Route** | the host and the port under which a deployment is published (`example.com`, `example.com:8080`, `203.0.113.10:8080`) |
| **Node** | the host the panel manages. This release manages exactly one node (`local-node-01`) |
| **Permission** | a verb of the role catalogue, for example `websites:write`. A page or an action is only visible when the role of the signed-in user owns it |

**Default deny.** The sidebar of the panel only shows the entries the role of
the signed-in user may open. An entry that is missing is not a bug: the role
does not own the matching permission.

**Every action is audited.** Every mutation writes an immutable record with
the state before and the state after the change. The records are readable in
**Security & Audit** (`/security`).

---

## 2. Signing in and the interface

### 2.1 The sign-in page (`/login`)

The form asks for the user name and the password. A wrong password is
rate-limited: after `10` attempts in `5` minutes the account is locked for
`15` minutes. The lock is reported in the banner of the form.

A user with two-factor authentication enabled receives a one-time code after
the password. The recovery codes are single-use.

The session is a signed token. It is delivered as an `HttpOnly` cookie, so a
script of the browser cannot read it, and every mutating request that uses
the cookie must carry the matching CSRF header.

### 2.2 The shell

* **Left sidebar** — the navigation. It collapses to icons with the button at
  the top; the entry order is fixed and every entry is filtered by the
  permission of the role.
* **Top bar** — the host name, the operating system, the load average, the
  uptime, the CPU, the memory and the disk usage of the host, a shortcut to
  the **Task & Process Manager**, the signed-in user with its role, and the
  **Logout** button.
* **Main area** — the page.

### 2.3 The dashboard (`/`)

* **Managed resources** — the number of sites, deployments, databases, mail
  domains, DNS zones, certificates, FTP accounts, cron jobs, containers and
  firewall rules of the host.
* **Network I/O (Live)** — the traffic of the host, refreshed while the page
  is open.
* **Top processes (CPU)** — the processes with the highest CPU time.
* **System services (Delegated)** — the state of the services the panel
  delegates to the operating system (nginx, MariaDB, PostgreSQL, Postfix,
  Dovecot, the Docker daemon).
* **Recent audit events** — the last changes of the host.

---

## 3. Websites — the application hosting plane (`/websites`)

This page manages real applications: each of them owns its domains, its
runtime, its certificate, its database and its Linux account.

### 3.1 The list

The table is filtered by four views: **All sites**, **PHP projects**,
**Python applications** and **Catch-all**. Every row shows the primary
domain, the aliases, the runtime with its version, the document root, the
certificate, the state of the health check and the actions of the row.

### 3.2 Adding a site

**Add site** opens a form with:

| Field | Meaning |
|---|---|
| Site name | the label of the site in the panel |
| Primary domain | the name the application answers on. Every TLD is accepted, internationalised names are converted to punycode, and a wildcard is only allowed as the leftmost label |
| Runtime | `php` (with the installed PHP version) or `python` (with the WSGI/ASGI server mode) |
| Mount path | `/` by default; a bounded subpath is allowed, `..` is refused |
| Additional domains | aliases (`301`/`302` redirects) of the site |
| Database | bind the site to a database of an instance of the host |
| Environment | the variables of the application. They are encrypted at rest and never returned by the API |
| Catch-all | make this site the default server of the host |

The **Add site** action is atomic: the account, the directories, the runtime,
the configuration files and the certificate are staged, validated
(`php-fpm<VER> -t`, `nginx -t`) and only then committed. If a step fails, the
previous configuration is restored and the site keeps serving requests.

### 3.3 The actions of a site

| Action | Effect |
|---|---|
| **Domains** | add an alias, change its type (`alias`, `redirect_301`, `redirect_302`) or remove it |
| **SSL** | issue, renew or revoke a certificate (`http01`, `dns01` for wildcards, or a certificate the operator manages) |
| **PHP version** | switch the site to another installed PHP version without an interruption |
| **Database** | provision the database of the site, or drop it |
| **Restart** | restart the Python unit of the site |
| **Health** | run the check suite of the site and show the result of every check |
| **Files** | open the file manager in the document root of the site |
| **Apply** | render and publish the configuration of the site again |
| **Delete** | remove the site, its configuration, its database and its account |

### 3.4 The catch-all

Exactly one site of the host may be the **default server**: it answers every
request for a host name that no other site owns. The default server lives in
its own configuration (`/etc/nginx/sites-available/00-panel-catchall.conf`),
so the server block of a site never claims the role and two sites can never
fight for it. The default server forwards the requests to the runtime of the
owning site, so it behaves exactly like the site itself.

When the catch-all is given up — the site is deleted or the role is
released — the default server stays in place and answers with a *not found*
instead of disappearing with the site.

### 3.5 The redirect aliases

A `301` or `302` alias gets its own server block in
`/etc/nginx/sites-available/<slug>.redirects.conf`, with its own symlink in
`sites-enabled`. Enabling or removing an alias therefore never rewrites the
server block of the site itself.

---

## 4. Deployments — automated application deployment (`/deployments`)

This module builds an application from an archive or from a Git repository,
runs it in a rootless container and publishes it under a route of the host.

The workflow has four steps: **create** → **review** → **approve** → **deploy**.

### 4.1 The new deployment form

The form has two tabs.

**Archive** — the name of the application, the route and the archive itself
(ZIP, TAR or TGZ). The archive is inspected before it is extracted: absolute
paths, parent traversal, symlinks, special files, unsafe permission bits,
duplicate members and zip bombs are refused.

**Git** — the name of the application, the route, the repository URL, the
branch and an optional credential. Only HTTPS and scp-style SSH are accepted,
the host of the repository is resolved and pinned, and the clone runs without
any credential helper, agent, proxy or hook of the host.

### 4.2 The route of a deployment

The **Published under** selector of the form offers three routes. The port
field appears for the two routes that have one.

| **Published under** | **Host field** | **Port** | **Reached at** |
|---|---|---|---|
| Domain name | `app.example.com` | the standard web ports | `http://app.example.com` / `https://app.example.com` |
| Domain name and port | `app.example.com` | a port of its own | `http://app.example.com:8080` |
| Server address and port | `203.0.113.10` | a port of its own | `http://203.0.113.10:8080` |

The rules of the port:

* the port has to be an integer between `1024` and `65535`;
* the ports `80` and `443` belong to the web server of the host and are
  refused;
* the port may also be written into the address field
  (`203.0.113.10:8080`); the port of the field and the port of the field
  above it may not disagree;
* the address has to be assigned to the node itself. An address of another
  machine is refused;
* the route is unique. Two applications may share an address, but not the
  same address *and* the same port. The same is true for a name on a port
  of its own.

**What a route changes.**

* A **name on the standard web ports** is the only route that can receive a
  certificate: the web server matches the `Host` header, the managed DNS
  record may be created and the site appears in the **Websites** page.
* A **name on a dedicated port** and an **address with a port** are served
  over plain HTTP. They receive no certificate, no managed DNS record and no
  row in the **Websites** page — the application is only recorded as an
  installed application under its route.
* The configuration file of a route with a port of its own carries the port
  (`/etc/nginx/sites-available/203-0-113-10-8080.conf`), so two
  applications on the same address never overwrite each other.
* An address route binds the socket `<address>:<port>` of the node and
  answers every request that reaches it, whatever the `Host` header says.
  A name on a port of its own answers on the port under its name.
* A route with a port of its own also needs the port in the **firewall** of
  the host. The panel opens the port when the release is published and
  closes it again when the route is given back - when the route is changed
  or the deployment is deleted. The rule carries the comment
  `NexoPanel deployment <id>`, so a port the operator opened by hand stays
  open.

The **Published under** column of the table shows the route of every
deployment. A route with a port of its own is marked *domain name and port*
or *server address and port*.

### 4.3 The review of a deployment

The review modal shows the route of the deployment and the detected plan, and
lets the operator correct the plan:

* the runtime and its version (Node.js, Python, PHP, Laravel, Rust or Laravel Rust),
* the build commands, the frontend build commands and the deploy commands,
* the start command, the container port and the health path,
* the database (MariaDB or PostgreSQL) and the mail plan,
* the environment variables, with the secrets masked,
* **Enable TLS**, **Force HTTPS** and **Create DNS record** — these are
  disabled when the route cannot receive a certificate,
* the **Laravel application** section, when the runtime is Laravel Rust.

**Change route** moves the deployment to another route. The route is part of
the approval, so the deployment returns to the review state and the plan has
to be approved again before the release is published under the new route. The
route that the deployment owned is released immediately, so the application is
no longer reachable under the old address. A route that cannot receive a
certificate switches **Enable TLS** off in the plan.

### 4.4 The Laravel runtimes

The panel knows two Laravel runtimes: **Laravel** — a PHP application of the
Laravel framework with its own frontend build — and **Laravel Rust**, the Rust
implementation of the framework. The plan of a deployment names the runtime
it uses, so the release is built with the matching image builder.

#### The options of Laravel Rust

The Laravel section is part of the approved plan and decides what the
framework does before the release serves traffic:

| Option | Effect |
|---|---|
| **Run migrations** | runs `/app/bin/<binary> migrate --force`. It needs a database and is only offered when the plan has one |
| **Clear the cache** | runs `cache:clear`, which empties the application cache. Laravel Rust compiles its configuration, its routes and its views while it starts, so there is no cache to build |
| **Storage link** | publishes the public storage directory of the release. The link is part of the image, because the framework has no `storage:link` command |
| **Log level** | `debug`, `info`, `notice`, `warning`, `error` or `critical` — the `LOG_LEVEL` of the framework |
| **Cache store** | the `CACHE_STORE` of the framework: `memory`, `database`, `redis`, `discard` or `failover` |
| **Session driver** | the `SESSION_DRIVER` of the framework: `file`, `database`, `redis`, `cookie` or `memory` |
| **Queue connection** | the `QUEUE_CONNECTION` of the framework: `database`, `redis`, `sqs`, `sync` or `discard` |

The commands of the framework run **before** the deploy commands of the
operator, because the cache is cleared after the migrations. The options are
ignored by the other runtimes.

The scanner reads the drivers of the repository's `.env.example`, so a
detected plan uses the stores the application was written for. The framework
refuses an unknown driver while it boots, so only the names above are
accepted.

The Laravel application also receives a set of system-owned variables that
the panel sets: `APP_ENV=production`, `APP_DEBUG=false`, the `APP_URL` of
the route, the `PORT` of the release, `SERVER_HOST`, `SERVER_PORT` and the
chosen log level, cache store, session driver and queue connection. The
database credentials arrive as secret files, never as plain values.

A route with a port of its own also forwards its **port** in the `Host`
header of the request, so the links the application builds keep the port of
the route. Without it, a redirect of the framework would send the visitor to
the standard web port of the node instead of the application.

#### The Laravel application

An application whose `composer.json` requires `laravel/framework` is detected
as the runtime **Laravel**. The release is built in two stages: a Node.js
stage compiles the frontend assets of the framework (Vite), and a PHP stage
installs the Composer dependencies and serves the `public/` directory of the
application.

The version of the PHP runtime is the version the **locked** dependencies
need, not the version the manifest declares. A project whose lockfile pulls in
a Symfony release that needs PHP `8.4.1` therefore runs on PHP `8.4.28`,
even when its `composer.json` only asks for `^8.3`. The same rule applies to
the Node.js version of the frontend stage: the `engines` of the locked
packages decide the version. The plan shows both versions, and the operator
can change them.

The release needs the `APP_KEY` of the framework. The panel generates it as
`base64:<32 random bytes>`, stores it encrypted and delivers it to the
container as a secret file — its value is never returned by the API. The
migrations of the framework run with `php artisan migrate --force` before the
release serves traffic, when the plan has a database.

When the deployment is installed for the first time, the seeders of the
framework run as well (`php artisan db:seed --force`), right after the
migrations: they create the accounts of the application, without which nobody
could log in to it. The seeders run only while the deployment has never
completed — a later release of the same application keeps the data of the
first one and never runs them again. An application without seeders is not an
error: the console of the deployment reports it and the release starts anyway.

The container runs as `www-data`, its root filesystem is read-only, and only
the loopback interface of the host publishes its port. The application is
reachable under the route of the deployment, and the framework builds its own
links from the `Host` header of the request.

### 4.5 Approving and deploying

1. **Approve** stores a copy of the plan and its hash. The approval is bound
   to the identity of the deployment, its route, the digest of the source and
   the whole public plan. The values of the secrets are never part of the
   approval — only their names are.
2. **Deploy** runs the release: preflight of the container runtime, the copy
   of the source, the secrets, the build, the database, the deploy commands,
   the start, the health probe, and finally the route of the host (with the
   certificate when the route allows one).

The console of the deployment streams the log of the release live. The log is
also kept in the database and is readable afterwards.

### 4.6 The source files of a deployment

The source of a deployment is published below the web root, in a directory that
carries the name of the application (`/var/www/<application>`; a deployment
without a usable name uses its route). The **Files** action of a deployment
opens the file manager in that directory, so the files of the application are
edited exactly like the files of a website.

The published directory *is* the source of the deployment: the release is built
from it. A change of a file therefore changes the application and invalidates
the approval, because the approval is bound to the digest of the reviewed
source tree. The deployment returns to the state **Review** and has to be
approved again before it is released.

The directory belongs to the panel user and is not readable by the web server,
so the source of an application is never published by accident.

### 4.7 Repository credentials

The tab **Repository Credentials** stores the personal access tokens and the
SSH keys of the repositories. A secret is encrypted with the master key of
the panel and is never returned by the API — only its fingerprint is. The
scope of a credential has to name the exact repository; a wildcard or a
host-only scope is refused.

### 4.8 Deleting a deployment

The deletion tears down the container project, removes the volumes and the
built image, restores the configuration of the host that existed before the
deployment took the route over and removes the records of the application. If
a step fails, the row is kept with the error *Cleanup pending* and the
deletion can be retried. The published source of the deployment is removed
together with it.

---

## 5. Databases (`/databases`)

The page lists the instances of MariaDB/MySQL and PostgreSQL that the panel
discovered on the host and the databases of each instance.

* **Create** — a database with a least-privilege account. The account only
  receives the privileges of that one database; `GRANT OPTION`, `FILE` and
  `SUPER` are never granted.
* The connection parameters of an application are written into the
  environment file of the application (`/srv/apps/<slug>/.env`, mode `0640`),
  so every application finds its database in the same place.
* The password is handed to the client through `MYSQL_PWD`, so it never
  appears in the process list.

---

## 6. Mail (`/mail`)

The mail page manages the mail server of the host: the domains, the accounts,
the inbox and the routing of the outgoing mail.

* **Domains** — every domain of the host and its aliases.
* **Accounts** — the local accounts of a domain.
* **Inbox** — the messages of the inbox of an account.
* **Routing** — the outgoing delivery is either direct or through an
  authenticated SMTP relay. The password of the relay is encrypted at rest
  and is never returned by the API.

---

## 7. DNS (`/dns`)

* **Zones** — the DNS zones of the host. A zone is rendered into its own
  file, validated with `named-checkzone` and published by reloading BIND.
* **Records** — the records of a zone (`A`, `AAAA`, `CNAME`, `MX`, `TXT`,
  `NS`, `SRV`, `CAA`). The serial of the zone is bumped when a record
  changes, so a secondary server accepts the update.
* **Resolver** — the nameservers of the host and the live check of a name.
* **Pull data** — renders every managed zone and reloads the name server.

---

## 8. SSL / ACME (`/ssl`)

The certificates of the host, with their subject, their SAN list, their
issuer and their expiry.

| Mode | Use |
|---|---|
| `http01` | the usual case; the challenge is answered from the shared web root `/var/www/_letsencrypt` |
| `dns01` | wildcards; the panel installs a hook at `/usr/lib/nexopanel/panel-acme-dns-hook` and publishes the TXT record through Cloudflare or DigitalOcean |
| `custom` | a certificate the operator manages; the panel only references its paths |

A certificate only becomes *active* after it was read back from
`/etc/letsencrypt/live/<name>/fullchain.pem`. The renewal is performed by
the timer of the host; the page also offers an explicit renewal.

---

## 9. Files (`/files`)

The file manager is rooted in the allowed roots of the panel (`/var/www`,
`/var/backups/nexopanel`, `/etc/nginx/sites-available`). It can browse,
upload, download, create, rename, copy, compress, extract, change the
permissions and delete. Every path is canonicalised and refused when it
leaves its root.

The page opens the root of the panel; the **Files** action of a website and
of a deployment opens the directory of the application directly. A change of a
file inside the source of a deployment returns that deployment to the state
**Review**, because the approval of a deployment is bound to the digest of the
reviewed source tree.

---

## 10. FTP (`/ftp`)

The FTP accounts of the host: the user name, the password (masked, changeable
and rotatable), the status, the document root, the quota and the note.

The banner of the page shows the connection data a client asks for:

| Field | Value |
|---|---|
| **Host** | the public address of the server — the bare name, without `ftp://` |
| **Port** | `21` by default (or the control port chosen on the page) |
| **Protocol** | plain FTP or explicit FTPS (TLS) |
| **Passive ports** | the range of the data connections (`39000–40000` by default) |

### Connecting a client (WinSCP, MobaXterm, FileZilla, …)

* Enter the **Host** as the bare address shown in the banner — not
  `ftp://<host>:21`. A URL in the *Host name* field makes WinSCP and
  MobaXterm fail before a connection is made.
* Enter the **Port** (`21`) and the user name and password of the account
  (the **Show** and **Copy** buttons of the table reveal and copy the
  password).
* Choose the protocol **FTP** with **explicit TLS/SSL (FTPS)** — the default
  of WinSCP — or plain FTP. Both work. The server offers a self-signed
  certificate, so the client shows a certificate warning once; accept it to
  continue.
* Keep **passive mode** enabled (the default of every graphical client).

The banner shows **FTPS ready** when explicit TLS is active. **TLS/FTPS off
— enable** appears when the daemon is not configured for TLS yet; the button
creates a self-signed certificate when none is in place and restarts
pure-ftpd. New accounts enable TLS automatically as well.

### The account of the host

The panel keeps the FTP accounts in its own database, but the FTP daemon of
the host (pure-ftpd) authenticates the accounts of the system through PAM.
Every FTP account therefore also exists as an account of the host, with its
password and its document root. The column **Host Account** shows the state
of that account:

| State | Meaning |
|---|---|
| **Ready** | the account exists on the host and may log in |
| **Locked** | the account exists, but its password is locked (the account is deactivated) |
| **Missing — repair** | the account does not exist on the host — a login would be refused; the button creates it again |
| **Unknown** | the host did not answer, so the state of the account could not be read |

The button **repair** in the banner of the page repairs every account that
is missing at once. It is useful after the accounts of the host were changed
outside of the panel.

An account of the host may not open a session on the host: it carries the
shell that refuses every login (`/usr/sbin/nologin`). The shell is listed in
`/etc/shells`, because the PAM configuration of the FTP daemon only accepts
an account whose shell is listed there.

The account of the host follows the panel: a new password, a new document
root and a new activation state are applied to the account of the host as
well, and the account is removed from the host when it is deleted in the
panel.

### The ports of the FTP daemon

* **The control port** (`ftp://<host>:21`) — pure-ftpd always answers on
  port 21, so every other port is reached through a redirect of the firewall.
  The panel creates the redirect and opens the port when the port is
  changed.
* **The passive port range** — the data connection of a transfer uses a port
  of this range (39000–40000 by default). The panel writes the range to the
  configuration of the daemon and opens it in the firewall, so a transfer
  works from the outside. Without the range, the client connects and every
  transfer fails. The banner of the page shows the range the daemon of the
  host really uses.

### The security of the daemon

* **Disable Anonymous Login** — the anonymous access is an option of the
  daemon (`NoAnonymous`), and the panel writes it to the configuration of
  the host.
* **Forbid Root Login** — the panel refuses to create an account for a name
  that belongs to the system (`root`, `www-data`, …), and the daemon only
  accepts accounts with a UID of at least 1000.

---

## 11. Terminal (`/terminal`)

An authenticated web terminal (xterm.js over a WebSocket). The session is
bound to the signed-in user and is closed after `15` minutes of inactivity.

---

## 12. Backups (`/backups`)

The page creates, schedules, verifies, restores and deletes the backups of the
website roots, the databases and the mail directories of the host. Every
backup is a gzip-compressed tar archive stored below
`/var/backups/nexopanel` (`Settings.BACKUP_DIR`).

The permissions are `backups:read` (view the overview, targets and history),
`backups:write` (run, schedule, prune and delete backups) and
`backups:restore` (verify and restore a backup). Every mutation is audited.

### 12.1 The overview tab

* **Summary cards** — the number of backups (completed and failed), the total
  archive size, the free space of the disk that holds the backups, the active
  schedules and the last backup.
* **Recent backups** — the six newest archives with their target, type,
  status, size, creation time and the restore/download actions.
* **Storage & retention** — the backup directory, the space used by the
  archives and the disk, and the retention period from
  **Settings → Backup Destinations & Cloud Storage**
  (`backup_retention_days`, `14` days by default). **Apply retention policy**
  deletes the manifests and the archives that are older than the retention
  period after a confirmation.
* **Scheduled jobs** — the active schedules and their state.
* **Backup targets** — the website directories below the managed web root,
  the managed databases (MariaDB and PostgreSQL) and the mail domains.
  Clicking a target opens the manual backup dialog with that target
  preselected.

### 12.2 Running a backup now

**Run Backup Now** opens a dialog with the target type and the target:

| Type | What is archived |
|---|---|
| Website files | the website directory below the managed web root, wrapped in a tar.gz archive |
| Database dump | a SQL dump produced by `mariadb-dump`/`pg_dump`, stored inside the tar.gz archive (the database engine is taken from the managed database record) |
| Mail directory | the mail domain directory below `/var/mail/vhosts`, including the Maildir folders |

The dialog shows the archive directory and explains that the SHA-256 checksum
of the archive is recorded in the manifest. A failed run is recorded as a
failed manifest with the reason; the reason is shown in the history and in
the banner of the page.

When the panel account cannot read a website root or the virtual mail store
(for example a root-owned legacy directory or the `vmail` mail tree), the
page falls back to the privileged daemon to create the archive. The target
identifier is validated as a single path component: path separators and
`..` are refused.

### 12.3 Backup history

The **Backup History** tab lists every manifest (manual, scheduled, uploaded
for a website and automatic database backups) with filters for type, status
and a text search over the target, the job and the status.

| Action | Effect |
|---|---|
| **Restore** | restores the archive into the managed root (website files, mail directory) or imports the SQL dump into the database; a confirmation is shown first. The checksum, the file size and the safety of every archive member are verified before anything is written; a tampered or missing archive is refused (`409`/`400`) |
| **Verify** | recomputes the SHA-256 checksum, compares the size with the manifest and checks that every tar member stays inside the destination and is a regular file or a directory (no symlinks, hard links or special files) |
| **Download** | downloads the archive, only when it lives inside the backup directory |
| **Delete** | deletes the manifest row and its archive after a confirmation; files outside the backup directory are never deleted |

A failed manifest cannot be restored. The integrity column shows the result of
the last verification of a row in the session, or the short checksum when the
row has not been verified yet.

### 12.4 Scheduled backup jobs

The **Scheduled Jobs** tab manages the recurring backup jobs. A job has a
name, a target type and target, a five-field cron schedule (built from a
daily, weekly or monthly preset, or entered as a custom expression), a
retention count and an active/paused state.

* The schedule follows the server timezone, like the cron tasks of the panel.
* The scheduler registers every active job at service start and applies a
  change immediately when a job is created, edited, paused or resumed.
* **Run now** executes a job immediately; the run is recorded as a manifest
  of the job and shown in the history.
* After every run the job keeps its `retention_count` newest manifests and
  deletes the older archives of the same job.
* Deleting a job removes only the schedule: the existing manifests and
  archives stay in the history with their job link cleared.

---

## 13. App Store (`/apps`)

The one-click applications: the catalogue, the installation of an
application and the list of the installed ones.

---

## 14. Docker (`/docker`)

The container manager of the host. The page carries the badge of the edition,
the version of the module (`8.0.8`) and the button **Upgrade now**; the ten
tabs of the top of the page are:

| Tab | What it shows |
|---|---|
| **Overview** | the resource cards of the host and the state of the engine |
| **Container** | the containers of the host |
| **One-Click Install** | the store of the applications |
| **Cloud image** | the catalogue of the images of the cloud |
| **Local image** | the images the daemon has on its disk |
| **Docker Compose** | the Compose projects of the host |
| **Network** | the virtual networks |
| **Volume** | the persistent storage |
| **Repository** | the registries the panel knows |
| **Settings** | the defaults of the module and the cleanup of the host |

The **Overview** tab answers at a glance what the daemon holds: the number of
containers and how many of them run, the space the containers, the images and
the volumes use, the number of Compose projects, the networks, the volumes and
the configured repositories. The engine box below reports the version of the
daemon, its storage driver, the root of its data and the number of processors;
the box next to it shows the log of the daemon.

### 14.1 The container tab

The table of the containers carries the name, the ID, the state, the image,
the IPv4 and the IPv6 address, the published ports (**host → container**), the
moment of the creation, the note of the container and the actions:

* **Start / Stop / Restart** — the state of the container.
* **Log manage** — the log of the container in a window, with the choice of
  the number of lines, the copy and the clearing.
* **Clear container** — empties the log file of the container **without**
  restarting it.
* **Inspect** — the whole inspection of the daemon in JSON.
* **Delete** — removes the container; the volumes of it are kept.

The search filters on the name, the image and the ID; the list beside it
filters on the state. The check boxes of the first column select several
containers, and **Batch delete** removes the selected ones — one by one, so a
container that refuses to go does not stop the others.

The note of a container is stored by the panel itself: writing it neither
recreates nor restarts the container.

**Create Container** opens the dialog of the creation. It has two modes:

* **Manual create** — the image, the name, the ports, the environment, the
  volumes, the reboot rule and the network of the container, and a
  **More configuration** block with the entrypoint, the working directory,
  the user, the host name, the memory limit, the number of processors, the
  log driver and the size of the log files.
* **Command create** — a command of the Docker daemon is pasted into the
  field; the panel reads the image, the name, the ports, the environment,
  the volumes and the reboot rule out of it and builds the container from
  them. The command is **never** handed to a shell.

### 14.2 The One-Click Install tab

The store of the applications. The categories are `BuildWebsite`, `Database`,
`Storage`, `AI`, `Tools`, `NAS`, `Middleware`, `DevOps`, `Media` and `Email`.
The search is fuzzy: it matches the name of the application, its category and
the words of its description. **Update app list** reads the catalogue again.

The applications of the store are WordPress, MySQL, ALLinSSL, AingDesk,
BillionMail, DeepSeek-R1, HertzBeat and NextCloud. **Install** opens a dialog
with the name of the container, the ports, the environment and the volumes;
the named volumes of the application are created before the container starts.

### 14.3 The image tabs

**Cloud image** lists the images of the catalogue with their number of stars,
their source and their description. Each row offers **Create Container**
(which opens the dialog of the creation with the image already filled in) and
**Pull** (which downloads the image onto the host).

**Local image** lists the images of the daemon: the ID, the name, the size,
the moment of the creation and the number of containers that use the image.
The buttons of the tab pull an image, build one from a `Dockerfile`, import
one from a tar archive and delete the selected images in a batch. The context
of a build and the archive of an import have to live inside the roots of the
panel (`/var/www`, `/home`, `/srv/apps`).

### 14.4 The Docker Compose tab

The projects of the host, read from the labels of the containers, with their
services, their containers and how many of them run. The **Tear down** button
stops a project and removes its containers; the named volumes are only removed
when the box is ticked. The form below the table writes the file of the
project and deploys it; two samples (nginx + Redis and WordPress + MySQL)
fill the form.

### 14.5 The network, the volume, the repository and the settings tabs

* **Network** — the name, the driver, the IPv4 and the IPv6 address, their
  gateways, the tag and the moment of the creation of every network. The
  addresses come from the inspection of the network. A network of the system
  (`bridge`, `host`, `none`) may not be deleted.
* **Volume** — the name, the driver, the scope, the mount point and the
  moment of the creation of every volume.
* **Repository** — the registries the panel knows: the name, the address, the
  user and whether a password is stored. The password is encrypted and is
  **never** sent back to the browser; the panel signs in with
  `docker login --password-stdin`.
* **Settings** — the default repository, the mirror, the size and the number
  of the log files and the reboot rule the panel uses for every container it
  creates, and the cleanup of the host (the stopped containers, the unused
  images and the unused volumes).

> **The daemon may be unreachable.** The rootless daemon of the `nexopanel`
> user is not always running. The page then shows an empty list and an error
> instead of failing; the engine may be started from the header of the page.

---

## 15. Cron jobs (`/cron`)

* **Task scheduling** — the scheduled tasks: the type (a shell script, a site
  backup, a database backup, an HTTP request, a free-memory task), the
  schedule, the account and the script.
* **Script library** — the scripts that the tasks reuse.

---

## 16. Task & Process Manager (`/processes`)

The processes of the host with their owner, their CPU and memory usage and
their state, and the listening network ports with the process that owns
them. The entries cross-link with the dashboard.

---

## 17. Logs (`/logs`)

The log files of the panel and of the delegated services, with a live tail
and a search.

---

## 18. Firewall (`/firewall`)

The firewall of the host: the port rules, the IP rules, the port forwards,
the geographic restrictions and the intrusion prevention. The rules are
applied through the privileged daemon, never through a shell.

---

## 19. Software & Package Manager (`/packages`)

The APT catalogue, the curated stacks, the bulk operations, the update
centre and the builds from a source.

* The **dry run** (`Simulate`) shows what a bulk action would change — the
  new, the upgraded and the removed packages and the disk footprint — before
  anything is touched.
* The **critical packages** (`apt`, `nginx`, `mariadb-server`, `docker.io`,
  `openssh-server`, `systemd`, …) are protected: a removal that touches one
  of them is refused with `409` unless the request carries `"force": true`.
* The **source builds** never run as root: the build happens unprivileged in
  a private directory and only the staged result is published.

### The PHP tab — several PHP versions on one host

The tab **PHP** lists every PHP version the panel manages (7.0 up to 8.5) with
its state and its source:

| Column | Meaning |
|---|---|
| **PHP Version** | the version and whether its release is still maintained |
| **Status** | `Running`, `Stopped`, `Not Installed` or `Not offered by this host` |
| **Source** | the archive of the distribution, the repository of Ondřej Surý, or the release that publishes the version |
| **Socket** | the socket of the runtime of the version |
| **Service Actions** | restart or stop the service of the version |
| **Package Actions** | install or uninstall the version |

A distribution carries one PHP version in its archive. Every other version
comes from the official repository of Ondřej Surý, which publishes one suite
per release of the distribution. When a version is missing, the panel enables
the suite that publishes it, pins it **below** the packages of the host and
installs the runtime together with its extensions (`mysql`, `curl`,
`mbstring`, `xml`, `zip` and `gd`). The stream shows every step, so the
operator sees which repository was enabled and which packages were installed.

The repository is removed again as soon as the last version of it is
uninstalled, and the `php-common` package of the distribution takes its place.
The service actions of the PHP tab also work for installed older versions
(for example PHP 7.0) that predate the curated catalogue entries.

Every application has its own PHP-FPM pool, so several versions may run at the
same time: a site may run on PHP 7.0 while another one runs on PHP 8.5. The
versions that are installed appear in the version switch of a site
(`/websites` → **PHP version**) and in the plan of a deployment.

### The Python, Installed DPKG and Update Centre tabs

* The **Python** tab asks the configured APT repositories which versions are
  actually available on the host. A version that no repository publishes is
  marked **Not offered by this host**, its note explains why, and its
  **Install** button is disabled instead of starting an installation that
  cannot succeed.
* The **Installed DPKG Packages** tab lists the packages that are really
  installed (`install ok installed`; removed packages that only keep their
  configuration files are excluded). It loads up to 1000 matching packages at
  once and shows `Showing X of Y matching packages`, where `Y` is the total
  reported by the server.
* In the **Update Centre**, **Stage for upgrade** adds the package to the
  bulk selection and switches the bulk action to **Upgrade**, so the operation
  never falls back to the default **Install** action. The Bulk Operations tab
  badge follows the current selection, and a completed stream refreshes the
  active tab.

The details are in [`package-manager-module.md`](./package-manager-module.md).

---

## 20. Security & Audit (`/security`)

* **SSH** — the basic settings of the SSH service of the host.
* **Two-factor authentication** — the TOTP secret of the signed-in user and
  its recovery codes.
* **Audit log** — the immutable record of every change of the host, with the
  actor, the permission, the target and the state before and after.

---

## 21. AI (`/ai`)

* **AI Assistant** — a chat with the local inference engine (llama.cpp) or
  with a connected cloud provider.
* **OpenCode CLI** — the console of the coding agent. The agent runs on the
  host, owns its own sessions, tools and skills, and edits the code of the
  applications of the panel — in the workspace of the agent, in the source
  tree of a deployment or in the root of a hosted application.
* **Providers** — the catalogue of the gateways. The API key is stored
  encrypted in the panel database and in the root-owned environment file of
  the agent; it is never returned by the API.
* **Models & skills** — the local models and the installed skill packs.
* **ChatOps** — the operational tools of the assistant.
* **Attachments** — the composer of the chat and the prompt of the OpenCode
  CLI accept a file: an image (JPEG, PNG, GIF, WebP, BMP, TIFF), a PDF or a
  text document (log, CSV, JSON, YAML, source code, …).

The service of the agent is **stopped while nothing needs it** and started
again by the request that needs it. The details are in
[`ai-opencode-cli.md`](./ai-opencode-cli.md).

### 21.1 The gateways and the model of the agent

A gateway that is added in the **Providers** tab with an API key is connected
to the coding agent right away:

* the key is written into the environment file of the agent, the configuration
  of the agent only references the variable — the key itself is never part of
  `opencode.json`;
* the gateway is registered in the configuration of the agent and its model
  becomes the model of the agent, so the coding agent stops running on the
  small local model of the panel host;
* the panel compares the model with the catalogue of the gateway. A model that
  reached its end of life is replaced by a model the gateway still offers, so
  a chat does not fail with the error of the gateway. The comparison also
  happens when a connected provider is saved.

### 21.2 The ChatOps tools

The **ChatOps** tab lists the tools of the assistant and whether they may be
used.

| Tool | What it does | Type |
|---|---|---|
| `server_health_check` | load, memory, disk, the services and the counts of the panel | read-only |
| `resource_usage` | CPU, memory, swap, disk, network and the top processes | read-only |
| `service_status` | the state of the services of the host | read-only |
| `docker_containers` | the containers of the rootless engine of the panel | read-only |
| `website_traffic_report` | the traffic of the websites from the nginx log | read-only |
| `database_status` | the managed databases and the connection of the panel | read-only |
| `list_sites` | the websites of the panel | read-only |
| `read_log` | the last lines of a log file | read-only |
| `service_control` | start, stop, restart or reload a service of the host | destructive |
| `docker_container_action` | start, stop or restart a container of a deployment | destructive |
| `run_command` | run one command on the host | destructive |

* **Enable ChatOps tools** switches the whole catalogue off: the assistant
  receives no tool at all and is told that it cannot inspect the host.
* **Allow destructive actions** unlocks the three destructive tools. Every
  action of the assistant is written to the audit log.
* A command is a program with its arguments, never a shell pipeline. The
  inspection commands (`ls`, `cat`, `head`, `tail`, `grep`, `find`, `ps`,
  `df`, `du`, `stat`, `wc`, `diff`) may only read the source of the
  applications, the workspaces of the panel and the logs. The secrets of the
  host and the environment files of an application stay outside of that
  boundary.
* A container of a deployment needs the secret files of its release. The
  panel writes them back from its own encrypted store before the container is
  started again, so a restart does not break the application.

### 21.3 Files in a prompt

The paper-clip button of the chat composer — and the **Attach file** button of
the OpenCode CLI prompt — opens the file picker. A screenshot pasted into the
text area is uploaded as well. Up to **8 files** may be attached to one
message; one file may be at most **25 MB**. The supported material is:

| Kind | Extensions | What the assistant receives |
|---|---|---|
| Image | `.jpg`, `.jpeg`, `.png`, `.gif`, `.webp`, `.bmp`, `.tif`, `.tiff` | an image content part for a vision-capable provider (OpenAI, Anthropic); otherwise the file name and its private path |
| PDF | `.pdf` | the text layer of the PDF, extracted when the turn runs |
| Text | `.txt`, `.md`, `.csv`, `.log`, `.json`, `.yaml`, `.xml`, `.html`, `.css`, `.js`, `.ts`, `.py`, `.php`, `.rs`, `.go`, `.sql`, `.sh`, `.ini`, `.conf`, `.env`, `.toml`, source code, … | the content of the file, cut to the context of the model |

* The extension and the **magic bytes** of the upload are both checked. A
  `report.pdf` that is not a PDF, or a text file that contains binary data, is
  rejected with a readable error.
* The chips above the textarea show the name and the size. The `×` removes the
  file from the message and deletes the upload; the files are removed from the
  composer after a successful send.
* A chat turn inlines the text (and a PDF's text layer) into the prompt. An
  image is sent as an image part to a vision-capable provider; the local
  engine and a text-only gateway receive the file name and its path instead.
* The OpenCode CLI receives every attachment with `--file`, so the coding
  agent can read the screenshot, the PDF and the log with its own tools. The
  file is staged in a private `0700` directory inside the selected source for
  the duration of the run — the web server of the site cannot serve it — and
  removed when the run ends. A prompt that contains only attachments is
  allowed; the panel adds a short "review the attached file(s)" instruction.
* The bytes are stored in the private directory
  `/var/lib/nexopanel/ai-attachments`, under a random name with mode `0600`.
  The original name is only a label: it is never used as a path. Every upload
  and every deletion is written to the audit trail.

### 21.4 The local models

The **Models** tab lists the GGUF files installed in
`/var/lib/nexopanel/llm/models` and the models a connected gateway offers.

* **Use** hands the file to the engine, restarts
  `nexopanel-llm.service` and waits until the engine answers with the new
  alias.
* If the engine does not come up — an architecture the installed llama.cpp
  does not know, or a damaged file — the panel puts the **previous model
  back** and reports the reason. A switch that leaves every AI feature broken
  is never kept.
* The switch also follows the model of the agent and of the local provider:
  the configuration of the agent, the provider row and the settings are
  updated together, so the chat and the CLI keep using the model that runs.
* An agentic chat and a CLI run that use the local model check the engine
  before the request. A stopped or failed engine is reported with the reason
  and the next step (start it in **AI → Settings**, or pick a gateway model
  in **AI → Models**) instead of a bare connection error.

---

## 22. RBAC & Users (`/rbac`)

The users of the panel, their roles and the permissions of every role. The
permissions are the verbs of the catalogue:

```
dashboard:read        sites:read|write|delete          subdomains:read|write|delete
websites:read|write|delete                            apps:read|deploy|delete
files:read|write|delete                               packages:read|write
dns:read|write|delete                                 mail:read|write|delete
ssl:read|issue|revoke                                 databases:read|write|delete
terminal:execute       telemetry:read                  logs:read
security:read|write    rbac:read|write                 backups:read|write|restore
settings:read|write    firewall:read|write             cron:read|write|delete
processes:read|write   rust:read|write|delete          docker:read|write
deployments:read|write|delete                         ftp:read|write|delete
ai:read|write
```

---

## 23. Settings (`/settings`)

| Section | Content |
|---|---|
| **General & Branding** | the name of the panel, the public address, the address of the administrator and the time zone |
| **Security & Access** | the lifetime of the session, the rate limit of the sign-in and the restriction of the access |
| **Port & SSL Binding** | the port of the panel and the certificate of the administration interface |
| **Email & SMTP** | the outgoing delivery of the alerts, the backups and the notifications |
| **Web & PHP Defaults** | the defaults of a new site: the web server, the PHP version and the database |
| **Backups & S3 Cloud** | the retention and the off-site target |
| **Maintenance & Tools** | the purge of the cache, the restart of the services, the export and the import of the settings |

---

## 24. Checking the state of the host

```bash
sudo bash scripts/verify-hosting.sh
```

The script only reports. It verifies that nginx accepts the configuration,
that every site is enabled, that every PHP pool validates and that every
socket is isolated, that the Python applications are active, that the
accounts, the directories and the log directories exist, and that no document
root is writable by the web server account. It is the same check suite that
runs behind `GET /api/v1/websites/{id}/health`.

The health endpoint of the panel reports the state of the control plane
itself:

```bash
curl -s http://127.0.0.1:8443/health
```

```json
{ "status": "ok", "app": "NexoPanel", "version": "1.0.0", "frontend": "ok" }
```

---

## 25. Troubleshooting

| Symptom | Cause and remedy |
|---|---|
| A page answers `404 {"detail":"Frontend not built"}` | the static bundle is missing. Run `npm run generate` in `frontend/` and restart `nexopanel.service` |
| A deployment answers *cannot connect to the Docker daemon* | the rootless Docker daemon of the `nexopanel` user is not running. Start it; the panel never talks to a rootful socket |
| A deployment on a port of its own times out from outside | the firewall of the host drops the port. The panel opens the port of the route when it publishes the release; check the rule with `ufw status` - a rule with the comment `NexoPanel deployment <id>` belongs to the panel |
| A deployment on a port of its own redirects to the standard web port | the application built the link from a `Host` header without the port. The panel forwards the port of the route in the `Host` header; a release that was published before this fix needs a new deployment |
| The route of a deployment is refused with *not assigned to this node* | the address belongs to another machine. Use the address of the node itself, or publish the application under a name |
| The route of a deployment is refused with *the port … is owned by the web server* | the port `80` or `443` was chosen. Pick a port between `1024` and `65535` |
| The route of a deployment is refused with *the port … is already in use* | another service of the host already owns that port. Pick another one |
| The route of a deployment is refused with *already publishes …* | the host and the port are already taken by another deployment. Edit that deployment or choose another route |
| A certificate is not issued for a deployment | the route cannot receive one: an address route and a dedicated port are served over plain HTTP |
| The **Enable TLS** checkbox of a deployment is greyed out | the route is published under an address or on a port of its own, so it cannot receive a certificate |
| A deployment is not listed in **Websites** | only a name on the standard web ports becomes a site of the hosting plane. The other routes are recorded as installed applications |
| A site answers `502` | the runtime of the site is not running. The **Health** action of the site names the failing check |
| The **Docker** page is empty and the banner reports an error | the Docker daemon is not reachable. The **Overview** tab shows the state of the engine; the header of the page starts it when it is installed but stopped |
| **Clear container** refuses the log of a container | the daemon of the container writes no log file (the log driver is `none` or `journald`) |
| A build or an import is refused | the context or the archive has to live in `/var/www`, `/home` or `/srv/apps` — a build never reads the whole host |
| A repository of the **Repository** tab shows no password | the password is stored encrypted and is never sent back to the browser; the column shows only whether one is stored |
| The deployment is stuck in *deploying* | the release was interrupted. The job may be reset through the database; the deletion of the deployment then performs the cleanup |
| The default server of the host answers *not found* | no site owns the catch-all role. Assign it in **Websites → Catch-all** |

---

## 26. Where to read more

| Document | Answers |
|---|---|
| [`developer-guide.md`](./developer-guide.md) | the full structure of the repository, the request path, the trust boundaries, the data model and the workflows |
| [`hosting-plane.md`](./hosting-plane.md) | how a hosted application is provisioned, validated and rolled back |
| [`hosting-plane-upgrade.md`](./hosting-plane-upgrade.md) | the control document of the hosting plane |
| [`automated-deployment-architecture.md`](./automated-deployment-architecture.md) | how a deployment is detected, approved and released |
| [`ai-opencode-cli.md`](./ai-opencode-cli.md) | how the assistant and the coding agent are wired |
| [`docker-module.md`](./docker-module.md) | how the Docker module decides, executes and stores |
| [`package-manager-module.md`](./package-manager-module.md) | how the APT manager decides and executes |
| [`../README.md`](../README.md) | what the panel is, how it is installed and how it is updated |

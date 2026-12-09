# The Application Hosting Plane

> **Scope.** This document describes the **behaviour** of the hosting plane:
> the modules, the endpoints, the file layout and the verification suite.
> The code layout and the extension points live in
> [`developer-guide.md`](./developer-guide.md); the operator view lives in
> [`user-manual.md`](./user-manual.md); the design the implementation was
> built from lives in [`hosting-plane-upgrade.md`](./hosting-plane-upgrade.md).

This document describes the hosting plane of NexoPanel: the part of the panel
that turns a *website record* into an isolated, multi-tenant application on a
Linux host.

The invariant of the design is **one deployment, one root, one failure
domain**. A deployment owns an application root, a Unix-socket endpoint, a set
of configuration files and a database namespace. Every change of the host is
staged, validated and either committed or rolled back as a unit - a site never
stays behind with a configuration that the services rejected.

```
/api/v1/websites          the API the panel UI uses
        │
        ▼
app/services/hosting/     the pure logic (validators, renderers, plan)
        │
        ▼
app/services/executor.py  the narrow, audited interface to the host
        │
        ▼
backend/daemon/…          the privileged daemon (the only writer)
```

---

## 1. The modules

| Module | Responsibility |
| --- | --- |
| `hosting/domains.py` | hostnames, aliases, slugs, mount paths, collisions |
| `hosting/spec.py` | the declarative description of a site (`SiteSpec`) |
| `hosting/templates.py` | validation + rendering of every configuration file |
| `hosting/php_fpm.py` | the per-application PHP-FPM pools |
| `hosting/python_app.py` | virtualenvs, environment files, systemd units |
| `hosting/ssl.py` | the ACME (Let's Encrypt) certificate lifecycle |
| `hosting/databases.py` | MySQL/MariaDB instances and per-application databases |
| `hosting/provisioner.py` | atomic staging, validation and rollback |
| `hosting/verification.py` | the health-check suite |

Everything in `hosting/` is free of FastAPI and of the database: the modules
take a `NodeExecutor` and plain data, which makes them unit-testable and
keeps the API layer thin.

## 2. Domains

* A hostname is valid when it is a syntactically correct RFC 1123 name. There
  is **no list of allowed suffixes**: every ccTLD, every multi-label TLD
  (`.co.uk`, `.com.bd`) and every deep subdomain is accepted.
* Internationalised names are converted to their punycode form
  (`bücher.example` → `xn--bcher-kva.example`).
* A wildcard is only allowed as the leftmost label (`*.example.com`).
* Labels are limited to 63 bytes, the whole name to 253 bytes. Control
  characters and every character that could end an nginx directive or start a
  shell command are rejected.
* A mount path is `/` or a bounded subpath; `..` is refused.

A site owns one primary domain and any number of additional domains. Every
additional domain has a type:

| Type | Behaviour |
| --- | --- |
| `alias` | served by the application, part of the `server_name` list |
| `redirect_301` | own server block, `301` to the primary domain |
| `redirect_302` | own server block, `302` to the primary domain |

`domain_collision()` compares the primary name, every alias and the wildcard
coverage across **all** sites of the host, so two deployments can never own
the same route. The apex of a wildcard is a separate SNI name and may
therefore coexist with the wildcard itself.

The configuration files are named after the *slug* of the application
(`/etc/nginx/sites-available/<slug>.conf`), never after the domain: an
exotic hostname can therefore never influence a file name.

The redirect aliases of a site live in their own configuration
(`/etc/nginx/sites-available/<slug>.redirects.conf`, with its own symlink in
`sites-enabled`), so enabling or removing an alias never rewrites the server
block of the site itself.

## 3. nginx and SNI

Every site gets one server block per scheme. Both blocks use exactly the same
`server_name` list, so the SNI name of a request selects one site and one
site only:

* HTTP (80) always publishes `/.well-known/acme-challenge/` so the ACME
  validation works for every domain of the host.
* With a certificate, port 443 serves the same locations with TLS 1.2/1.3.
* `force_https` turns the HTTP block into a `301` to the HTTPS URL.
* `hsts` adds the `Strict-Transport-Security` header.

Every server block of the plane adds the marker header `X-NexoPanel-Site`
with the slug of the application. The header answers the question *which
configuration of the host served this request*, which is what the readiness
probe of a site checks.

PHP sites are passed to their own socket
(`/run/php/php<VER>-fpm-<slug>.sock`); Python sites are proxied to their own
Unix socket (`/run/apps/<slug>/app.sock`) with HTTP/1.1, the WebSocket
`Upgrade`/`Connection` headers, `X-Forwarded-*` headers and a `/static/`
bypass.

Free-form nginx directives are restricted to a small allowlist
(`add_header`, `client_max_body_size`, `expires`, `proxy_read_timeout`, …).
A directive that could open a new block (`location`, `server`, `if`) or read
a file (`include`) is refused.

### 3.1 The default server of the host

Exactly one site of the host may own the role of the **default server**: it
answers every request for a host name that no other site owns.

The role is **not** carried by the server block of the site. It lives in its
own configuration:

```
/etc/nginx/sites-available/00-panel-catchall.conf
/etc/nginx/sites-enabled/00-panel-catchall.conf   -> the file above
```

The default server forwards the requests to the runtime of the owning site
(the PHP socket, the Python socket or the static root), so it behaves
exactly like the site itself. Because the role has its own file, the server
block of a site never claims `default_server` and two sites can never fight
for it.

While the role is owned, the stock `default` of the distribution is
disabled, so the host has exactly one `default_server`. When the role is
given up — the site is deleted or the operator releases it — the default
server stays in place and answers with a *not found* instead of
disappearing with the site.

## 4. The atomic change of the host

`hosting/provisioner.py` is the only module that publishes files into `/etc`.
Every change follows the same steps:

1. the account and the directories of the application are prepared,
2. the runtime is prepared (a PHP-FPM pool, or the environment file and the
   systemd units of a Python application),
3. the previous content of every file is snapshotted,
4. the new content is written and the symlink in `sites-enabled` is created,
5. the configuration is validated (`php-fpm<VER> -t`, `nginx -t`),
6. the services are reloaded.

If step 5 or 6 fails, the snapshots are restored, the new pool is removed,
the services are reloaded again and the caller receives the exact output of
the failed command. The site keeps serving requests with its previous
configuration.

The web process never writes to `/etc` itself: every mutation goes through
the executor, and the privileged daemon enforces a second, independent
allowlist of paths, binaries and argument shapes.

## 5. PHP

* The supported versions are the ones the panel is configured for
  (`HOSTING_PHP_VERSIONS`, 7.0 … 8.5 by default); every other value is
  refused.
* A version is only offered when its package is really installed on the
  host. The versions of the host are discovered with `dpkg-query`, so an
  application may run on PHP 7.0 next to another one that runs on PHP 8.5.
* A version that the archive of the distribution does not carry is installed
  from the repository of Ondřej Surý - see
  [`package-manager-module.md`](./package-manager-module.md#7-php-runtimes).
* Every application gets its own pool in
  `/etc/php/<VER>/fpm/pool.d/<slug>.conf` and its own socket
  `/run/php/php<VER>-fpm-<slug>.sock`.
* The pool runs under the account of the application and the socket belongs to
  `www-data` with the mode `0660`, so the web server may use it without world
  permissions.
* The pool restricts the application with `open_basedir` (its own root plus
  the temporary directories) and allows the operator to override
  `memory_limit`, `upload_max_filesize`, `post_max_size`,
  `max_execution_time` and `error_log`.

### Installing a version

The runtimes of the host are managed on the `/packages` page, in the PHP tab.
A version that the host does not carry is installed from the repository of
Ondřej Surý: the panel enables the suite of the release that publishes it,
pins it below the packages of the host and installs the runtime together with
its extensions. The repository is removed again as soon as the last version of
it is uninstalled.

Because every application has its own pool, a version may be installed while
the sites that run on another version keep serving their requests.

### The pools of the old versions

The pool of an application is written for the version the application runs
on, and the directives that the version does not know are left out. The
directive `decorate_workers_output` only arrived with PHP 8.0, so the panel
writes it for the versions from 8.0 onwards and omits it for the older ones -
a pool of PHP 7.0 that carries it would be refused by the runtime with
`unknown entry 'decorate_workers_output'` and the site would never start.

The panel therefore knows the first version that understands every directive
of the pool template (`supports_decorate_workers_output()` in
`backend/app/services/hosting/php_fpm.py`). A new directive needs the same
treatment: the version that introduced it decides whether it is written.

### The zero-downtime version switch

`POST /websites/{id}/php/switch` switches a site to another PHP version
without an interruption:

1. the pool of the new version is written and validated
   (`php-fpm<new> -t`) - the old pool keeps serving the requests,
2. the new PHP-FPM service is reloaded,
3. nginx is switched over to the new socket and validated (`nginx -t`),
4. nginx is reloaded,
5. the old pool is removed.

When a step fails, the previous nginx configuration is restored, the new pool
is removed and the site stays on the old version.

## 6. Python

* The application lives in `/srv/apps/<slug>`, owns the Linux account
  `panel-<slug>` and the group of the same name, and keeps its logs in
  `/var/log/panel/<slug>/`.
* The virtual environment is `/srv/apps/<slug>/venv`; the dependencies come
  from `requirements.txt` or `pyproject.toml`. The installation runs under
  the account of the application - never as root - because a dependency may
  execute arbitrary code.
* The unit is a template unit (`panel-py@<slug>.service`); everything that
  differs per application lives in the drop-in next to the instance and in the
  environment file of the application.
* `RuntimeDirectory=apps/%i` with `RuntimeDirectoryMode=0750` creates the
  runtime directory of the application, and `www-data` is a member of the
  group of the application. The socket therefore belongs to the application
  group and is reachable for the web server without world permissions - the
  classic `502 / Permission denied` cannot occur.
* The server modes are `gunicorn_wsgi` (`--umask 007`), `gunicorn_asgi`
  (`uvicorn.workers.UvicornWorker`) and `uvicorn_asgi` (with the systemd
  socket unit `panel-py@<slug>.socket`, `SocketMode=0660`, `UMask=0007`).
* The socket activated mode hands the socket of systemd to the server
  (`--fd 3`), so the socket is created by systemd and its permissions never
  depend on the umask of the application. The service does not manage the
  runtime directory in that mode - otherwise it would remove the socket on
  every restart.
* The entry point is validated as `module:callable`.

## 7. SSL

* `http01` uses the shared web root `/var/www/_letsencrypt`; every vhost
  publishes the challenge directory.
* `dns01` (wildcards) calls the hook that the panel installs at
  `/usr/lib/nexopanel/panel-acme-dns-hook`. The hook reads the credentials of
  the provider from `/etc/nexopanel/acme/dns-credentials.json` (mode `0600`,
  owned by root) and publishes the TXT record through Cloudflare or
  DigitalOcean.
* `custom` uses a certificate the operator manages themselves; the panel only
  references its paths.
* The renewal is performed by the certbot timer of the host; the panel
  additionally exposes an explicit renewal action and reads the real expiry
  date from the issued certificate with `cryptography`.

`ssl_status` only becomes `active` after the certificate was read back from
`/etc/letsencrypt/live/<name>/fullchain.pem`.

## 8. Databases

* The instances of the host are discovered with `ss -H -ltnp` and
  `ss -H -lxnp` and confirmed with `SELECT VERSION()`. Every instance has its
  own key (`mariadb-3306`, `mysql-3307`, …), its own port and its own socket.
* The operator chooses the instance a site is bound to.
* The panel creates an isolated database and a least-privilege account that
  only receives the privileges of that one database. The password is handed
  over to the client through `MYSQL_PWD`, so it never appears in the process
  list.
* The connection parameters are written into the environment file of the
  application (`/srv/apps/<slug>/.env`, mode `0640`). The file exists for a
  PHP site as well, so every application finds its database in the same
  place:

  ```
  DB_HOST=127.0.0.1
  DB_PORT=3307
  DB_SOCKET=/run/mysqld/mysqld.sock
  DB_DATABASE=my_site
  DB_USERNAME=my_site
  DB_PASSWORD=…
  ```

## 9. The API

All endpoints live under `/api/v1/websites` and require the permissions of
the role catalogue (`websites:read|write|delete`, `ssl:issue`,
`databases:read|write|delete`). Every mutation records an audit event with
the state before and after the change.

| Action | Method & path |
| --- | --- |
| List / detail | `GET /websites`, `GET /websites/{id}` |
| Runtimes of the host | `GET /websites/runtimes` |
| Create / update / delete | `POST /websites`, `PUT /websites/{id}`, `DELETE /websites/{id}` |
| Create several websites at once | `POST /websites/batch` |
| The catalogue of the one-click templates | `GET /websites/templates` |
| The Git providers of the panel | `GET /websites/git/providers`, `GET /websites/git/connection` |
| Connect a Git provider | `POST /websites/git/connect` |
| The backup archives of the host | `GET /websites/backups/files` |
| Upload a backup archive | `POST /websites/backups/upload` |
| Add a domain | `POST /websites/{id}/domains` |
| Change the type of a domain | `PATCH /websites/{id}/domains/{domain}` |
| Remove a domain | `DELETE /websites/{id}/domains/{domain}` |
| Issue / renew / revoke a certificate | `POST /websites/{id}/ssl/issue` (also `POST /websites/{id}/ssl`), `POST /websites/{id}/ssl/renew`, `POST /websites/{id}/ssl/revoke` |
| Switch the PHP version | `POST /websites/{id}/php/switch` |
| Restart a Python application | `POST /websites/{id}/python/restart` |
| Provision / drop the database | `POST /websites/{id}/database`, `DELETE /websites/{id}/database` |
| Catch-all server | `POST /websites/{id}/catchall` |
| Health check | `GET /websites/{id}/health` |
| Apply the configuration again | `POST /websites/{id}/apply` |

### 9.1 The creation of a website

`POST /websites` creates one website. The request carries the discriminator
`source.mode`:

| Mode | The source of the files |
| --- | --- |
| `manual` | no files at all — an empty website with its own PHP pool |
| `one_click` | a pinned release of the catalogue (`source.template`, `source.template_version`) |
| `git` | a public repository (`source.repository_url`, `source.git_ref`) |
| `backup` | a backup archive (`source.backup_manifest_id` or `source.backup_path`) |

The domains are entered one per line (`domains`) or as a single domain
(`domain`). A domain may carry the port the site is published on
(`www.example.com:88`); a port other than 80 and 443 becomes an additional
`listen` directive of the HTTP server block. The first domain is the primary
domain of the site, every further one becomes an additional domain.

`POST /websites/batch` creates one website per line of the domain list. A
website that could not be created does not stop the others: the answer names
the website that failed and why.

The files of a source are prepared unprivileged in the private staging
directory `/var/lib/nexopanel/site-staging` and published by the privileged
daemon with the operation `install_app_tree`. The daemon only accepts a tree
that lies inside a staging root and a destination inside `/srv/apps/`, and it
refuses a tree that contains a symbolic link. A release that ships its source
code gets its dependencies installed with Composer as the account of the
application (`run_as_app_user`); the scripts and the plugins of the packages
stay disabled.

The environment of an application is encrypted at rest (Fernet, master key
file) and is never returned by the API - only the names of the variables are
reported.

## 10. Verification

`GET /websites/{id}/health` runs the check suite of the site:

| Check | What it verifies |
| --- | --- |
| `nginx_configuration` | `nginx -t` accepts the configuration |
| `vhost` | the vhost mentions every domain of the site |
| `certificate` | the certificate exists, is valid and covers every domain |
| `routing_http` / `routing_https` | the domain is answered by the local nginx (`Host`/SNI routing) |
| `php_pool` | the pool exists and `php-fpm<VER> -t` accepts it |
| `application_service` | `systemctl is-active panel-py@<slug>` |
| `application_socket` | the socket exists and the web server account may really connect to it (the host answers the question, the mode alone would not tell) |
| `database` | the application may reach its database |

The routing check is pinned to the loopback interface, so it verifies the
`Host`/SNI routing of the host and never leaves the machine.

### 10.1 The readiness probe

The provisioner does not declare a site ready because the configuration was
written — it asks the host. The probe requests the site through the local
nginx and reads the marker header `X-NexoPanel-Site` of the answer:

```
curl -sS -o /dev/null -w '%{http_code} %header{x-nexopanel-site}' http://127.0.0.1/<host>
```

The header names the configuration that served the request, so a site that
is answered by the default server of the host — or by another site — is not
mistaken for the site that was just published.

The probe fails **only** when the answer carries a parsed status with a
wrong marker. An answer that cannot be parsed is treated as a success: a
syntax difference of the `curl` of the host must never report a healthy
site as broken.

## 11. The privileged boundary

The daemon (`backend/daemon/nexopanel_daemon.py`) is the only component that
may change the host. It enforces:

* the write prefixes `/etc/nginx/`, `/etc/php/`, `/etc/systemd/system/`,
  `/srv/apps/`, `/var/log/panel/`, `/usr/lib/nexopanel/`, `/var/www/` and the
  three roots of APT (`/etc/apt/sources.list.d/`, `/etc/apt/preferences.d/`
  and `/etc/apt/trusted.gpg.d/`), which the package manager uses to enable the
  repository of a PHP version,
* the read prefixes of the hosting configuration roots,
* a per-binary allowlist with a strict argument grammar (`php-fpm<VER> -t`,
  `nginx -t`, `certbot certonly …`, `mariadb …` with a loopback target),
* the account operations (`ensure_app_user`, `run_as_app_user`), which may
  only create a virtual environment, install the requirements of the
  application inside `/srv/apps/` and install the packages of a PHP
  application with Composer (without the scripts and the plugins of the
  packages),
* the publication of a prepared source (`install_app_tree`), which only
  accepts a tree inside a staging root and a destination inside `/srv/apps/`
  and refuses a tree that contains a symbolic link,
* the removal of an application (`remove_app_tree`), which only accepts a path
  inside `/srv/apps/` or inside the log directory of the applications,
* the reachability check of a socket (`check_socket_access`), which answers
  for the account of the web server whether it may connect to the socket of
  an application.

`/etc/nexopanel/` is deliberately **not** part of the generic write
allowlist: the agent environment of the panel is protected from the hosting
plane.

## 12. The configuration of the panel

| Setting | Default | Meaning |
| --- | --- | --- |
| `HOSTING_APP_ROOT` | `/srv/apps` | the root of the applications |
| `HOSTING_LOG_ROOT` | `/var/log/panel` | the log directory of the applications |
| `HOSTING_RUNTIME_ROOT` | `/run/apps` | the runtime directory of the applications |
| `HOSTING_PHP_FPM_SOCKET_DIR` | `/run/php` | the directory of the PHP-FPM sockets |
| `HOSTING_ACME_WEBROOT` | `/var/www/_letsencrypt` | the web root of the ACME challenge |
| `HOSTING_RUNNER_PATH` | `/usr/lib/nexopanel/panel-py-runner` | the runner of the Python units |
| `HOSTING_ACME_HOOK_PATH` | `/usr/lib/nexopanel/panel-acme-dns-hook` | the DNS-01 hook |
| `HOSTING_PHP_VERSIONS` | 7.0 … 8.5 | the PHP versions the panel may use |
| `HOSTING_PYTHON_VERSIONS` | 3.9 … 3.14 | the Python versions the panel may use |
| `HOSTING_CERTBOT_EMAIL` | – | the contact address of the certificates |
| `HOSTING_SITE_STAGING_DIR` | `/var/lib/nexopanel/site-staging` | the private staging directory of the site sources |

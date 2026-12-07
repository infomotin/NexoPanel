# Hosting Plane Upgrade: All-Domain Runtime Provisioning

> **Status.** This document describes the design of the hosting plane. The
> behaviour that is actually implemented - the modules, the endpoints, the
> file layout and the verification suite - is documented in
> [`hosting-plane.md`](./hosting-plane.md). Where the two differ, the
> implementation document wins. The code layout lives in
> [`developer-guide.md`](./developer-guide.md) and the operator view in
> [`user-manual.md`](./user-manual.md).

Control document for the upgrade that turns NexoPanel's single global
runtime into a multi-tenant hosting plane: any hostname, automated SSL,
per-deployment PHP, Python WSGI/ASGI applications and selectable
MySQL/MariaDB instances on one server.

The invariant of this design is *one deployment, one root, one failure
domain*. A deployment owns an application root, a Unix-socket endpoint, a
configuration file set and a database namespace. Every host mutation is
staged, validated and either committed or rolled back as a unit.

## 1. Domain plane

`app.services.hosting.domains` is the side-effect-free validation layer used
by the API, the provisioner and the verification suite.

* Hostnames are normalised to lower-case ASCII/punycode (`xn--...`) with the
  RFC 1123 label rules, a 63 byte label limit and a 253 byte name limit.
* `*.example.com` is accepted only as a leftmost wildcard; aliases and
  catch-all bindings reject wildcards where the router cannot match them.
* No allow-list of suffixes exists. Validity is syntactic, so any ccTLD,
  multi-label TLD (`.com.bd`, `.co.uk`) or deep subdomain is accepted while
  shell/Nginx metacharacters are rejected.
* `normalize_mount_path()` accepts `/` or a bounded subpath, rejects `..`,
  control characters and trailing slashes.
* `domain_collision()` compares the primary name, every alias and wildcard
  coverage so two deployments cannot own the same host or route.

Each binding is `{domain, type}` with `type` in
`alias | redirect_301 | redirect_302`. Aliases are rendered into the same
`server_name` list so one SNI certificate covers them. Redirect aliases get a
dedicated redirect block. `is_catchall_fallback` marks the single
`default_server` vhost; uniqueness is enforced transactionally.

## 1.1 The role of the default server

The role of the default server is **not** carried by the server block of the
site that owns it. It lives in its own configuration:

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
given up, the default server stays in place and answers with a *not found*
instead of disappearing with the site.

## 2. Nginx / SNI plane

`app.services.hosting.templates` renders every file from bounded
`TemplateRenderer` data. No endpoint, path, comment or environment value is
concatenated into a directive without passing a validator.

Generated files:

| Path | Purpose |
| --- | --- |
| `/etc/nginx/sites-available/<slug>.conf` | HTTP vhost, ACME challenge, redirect |
| `/etc/nginx/sites-enabled/<slug>.conf` | symlink to available |
| `/etc/nginx/sites-available/<slug>-redirect-<alias>.conf` | the 301/302 block of a redirect alias |
| `/etc/nginx/sites-available/panel-catchall.conf` | the `default_server` of the host |
| `/etc/php/<VER>/fpm/pool.d/<slug>.conf` | the PHP-FPM pool of the application |
| `/etc/systemd/system/panel-py@.service` | the template unit of a Python application |
| `/etc/systemd/system/panel-py@<slug>.service.d/override.conf` | the per-application drop-in |
| `/etc/systemd/system/panel-py@.socket` | the socket unit of a socket-activated Uvicorn |
| `/srv/apps/<slug>/.env` | the environment of the application (mode `0640`) |

The HTTPS `server` block uses SNI `server_name` with all primary/alias
domains, `listen 443 ssl` together with `http2 on;` and the certificate
paths under `/etc/letsencrypt/live/<name>/` (the name of a wildcard
certificate is its zone). Port 80 always stays open for HTTP-01 renewal and
either redirects to HTTPS (`force_https`) or serves the application.

Python apps proxy to `/run/apps/<slug>/app.sock` with
`proxy_http_version 1.1`, WebSocket `Upgrade` headers, forwarded protocol /
host / address headers, a `/static/` bypass and an optional `mount_path`
prefix (`proxy_pass .../` keeps a trailing slash semantics). PHP apps pass
to `/run/php/php<VER>-fpm-<slug>.sock`.

## 3. Atomic host mutation

`app.services.hosting.provisioner` is the only module allowed to publish
files into `/etc`. It implements a write-ahead transaction:

1. Prepare the account, the directories and the runtime of the application.
2. Render every desired file and snapshot the previous content of the files
   that are about to change.
3. Write the new content and create the symlink in `sites-enabled`.
4. Validate the result with `php-fpm<VER> -t` and `nginx -t`.
5. Reload the services that were changed.
6. On any failure, restore the snapshot, remove the files that were added,
   reload the services again and report the stderr of the failed command to
   the caller (which the API returns as the detail of the error).

Every step is a single daemon operation with a strict argument schema; the
web process never writes to `/etc` itself.

## 4. PHP plane

`app.services.hosting.php_fpm`:

* Discovers installed runtimes from `/etc/php/<VER>/fpm` (7.0 ... current),
  rejecting anything outside an exact `X.Y` allowlist.
* Renders `/etc/php/<VER>/fpm/pool.d/<slug>.conf` with
  `listen = /run/php/php<VER>-fpm-<slug>.sock`, `user/group = <app_user>`,
  and bounded `php_value`/`php_admin_value` overrides.
* Pool rotation is zero-downtime: stage new pool → validate → reload new
  service → render Nginx `fastcgi_pass` → `nginx -t` → reload Nginx →
  remove old pool and reload old service. Any failed step rolls back the
  previous socket.

## 5. Python plane

`app.services.hosting.python_app`:

* Creates `/srv/apps/<slug>/venv` with `python<VER> -m venv`, installs
  `requirements.txt` or `pyproject.toml` with a bounded timeout.
* Uses `panel-py@<slug>.service` with `RuntimeDirectory=apps/%i`,
  `RuntimeDirectoryMode=0750`, `User=<app_user>`, `SupplementaryGroups=www-data`
  and either Gunicorn `--umask 007` on `/run/apps/<slug>/app.sock` or Uvicorn
  with the socket of systemd (`--fd 3`) and the `.socket` activation.
* `RuntimeDirectory` is removed automatically with the unit, so the 502
  "Permission denied" class of failure is prevented structurally rather than
  patched after the fact. A socket activated service does not manage the
  directory - the socket unit owns it.
* `entry_point` is validated as `module:callable`; `restart` and `reload`
  are separate audited actions.

## 6. Database plane

`app.services.hosting.databases` treats each MySQL/MariaDB instance as a
`{key, engine, version, host, port, socket}` record (3306, 3307, or a
dedicated socket). Provisioning creates:

* a database whose name the operator chooses (the slug of the application by
  default) and a user of the same name;
* a least-privilege user restricted to localhost and the named database;
* `GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, INDEX, REFERENCES,
  EXECUTE` — never `GRANT OPTION`, never `FILE/SUPER`.

Credentials are written to `/srv/apps/<slug>/.env` (mode `0640`, owner
`<app_user>:<app_user>`), never to the database itself and never returned
unredacted after creation.

## 7. Data model additions

```
primary_domain          text    normalised, unique
domain_aliases          json    [{domain, type}]
is_catchall_fallback    bool    at most one per node
ssl_enabled             bool
ssl_mode                enum    none|http01|dns01|custom
ssl_status              enum    none|pending|active|failed
ssl_expires_at          ts
force_https             bool
runtime_type            enum    php|python
runtime_version         text    validated installed version
db_engine_version       text    instance id/port/socket
entry_point             text    validated
python_server_mode      enum    gunicorn_wsgi|gunicorn_asgi|uvicorn_asgi
mount_path              text    default "/"
env_vars                json    encrypted at rest
```

`ssl_status=active` is only set after `certbot certonly` (or the configured
DNS-01 hook) succeeds *and* the certificate is read back from
`/etc/letsencrypt/live/<name>/fullchain.pem`.

## 8. API / UI contract

`/api/v1/websites` owns the domain-facing workflow:

| Action | Method & path |
| --- | --- |
| List / detail | `GET /websites`, `GET /websites/{id}` |
| Runtimes of the host | `GET /websites/runtimes` |
| Create / update / delete | `POST /websites`, `PUT /websites/{id}`, `DELETE /websites/{id}` |
| Bind domain | `POST /websites/{id}/domains` |
| Remove alias | `DELETE /websites/{id}/domains/{domain}` |
| Change alias type | `PATCH /websites/{id}/domains/{domain}` |
| Issue/renew/revoke SSL | `POST /websites/{id}/ssl/issue`, `POST /websites/{id}/ssl/renew`, `POST /websites/{id}/ssl/revoke` |
| Switch PHP version | `POST /websites/{id}/php/switch` |
| Restart Python service | `POST /websites/{id}/python/restart` |
| Bind a database | `POST /websites/{id}/database`, `DELETE /websites/{id}/database` |
| Catch-all server | `POST /websites/{id}/catchall` |
| Health | `GET /websites/{id}/health` |

Every write action records an audit event with the previous and the resulting
state and answers with the representation of the site.

## 9. Verification suite

`scripts/verify-hosting.sh` and `backend/tests/test_hosting_*` assert:

* HTTP `Host` routing for primary, alias and deep subdomain names;
* wildcard and catch-all selection (`default_server` ordering);
* `openssl s_client -servername` SNI certificate subject/SAN;
* `certbot renew --dry-run` or an equivalent ACME staging check;
* `nginx -t`, `php-fpm<VER> -t`, pool socket `0660` ownership;
* `systemctl is-active panel-py@<slug>` plus `test -S` on the app socket;
* MySQL connectivity through the selected instance and `.env` mode;
* rollback: publish an invalid vhost and assert the previous config survives.

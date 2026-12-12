# The Docker module

> **Audience.** Developers who change the Docker module of NexoPanel. This
> document describes the files of the module, the trust boundary around the
> Docker daemon, the data the panel keeps and the endpoints of the page.
>
> **Companion documents.** The operator view is in
> [`user-manual.md`](./user-manual.md) (section 14), the code layout and the
> request path are in [`developer-guide.md`](./developer-guide.md).

---

## 1. The module at a glance

| File | Responsibility |
|---|---|
| `backend/app/services/docker_manager.py` | the policy: the parsers, the specification of a container, the catalogues of the page — **no FastAPI, no database** |
| `backend/app/api/v1/docker.py` | the endpoints of the page (44 routes) |
| `backend/app/db/models.py` | `DockerRegistry` and `DockerContainerNote` |
| `backend/app/services/executor.py` | `truncate_container_log()`, `docker_build()`, `docker_load()` — the narrow interface to the host |
| `backend/daemon/nexopanel_daemon.py` | the allowlist of the daemon, the validator of the argument vectors, the three new operations |
| `frontend/pages/docker.vue` | the page: the ten tabs of the top |
| `backend/tests/test_docker_module.py` | the policy and the endpoints |

The module follows the rule of the panel: **the policy decides, the daemon
executes**. `docker_manager.py` never starts a process; it builds a
specification, and the API hands the resulting argument vector to the
privileged daemon.

---

## 2. The trust boundary

The Docker daemon is the most privileged program of the host. The panel
therefore never runs a `docker` command of its own — every command goes
through the privileged daemon, which validates it.

### 2.1 The allowlist of the daemon

`backend/daemon/nexopanel_daemon.py` holds three sets:

| Set | Meaning |
|---|---|
| `DOCKER_ACTIONS` | the subcommands the daemon accepts (`ps`, `run`, `create`, `exec`, `login`, `build`, `load`, `import`, `compose`, …) |
| `DOCKER_VALUE_FLAGS` | the flags that carry a value (`--name`, `-p`, `-v`, `-e`, `--restart`, `--memory`, `--network`, …) |
| `DOCKER_FLAGS` | the flags that carry no value (`--all`, `--force`, `--privileged`, `--password-stdin`, …) |

`_validate_docker()` accepts both forms of a flag (`--name web` and
`--name=web`), rejects an unknown subcommand, an unknown flag and a value
flag without its value. The panel may therefore not turn the daemon into a
general purpose shell.

### 2.2 The roots of a build and of an import

`docker build` and `docker load` read the disk of the host. The daemon
restricts them to the roots of the panel:

```python
DOCKER_BUILD_PREFIXES = ("/var/www/", "/home/", "/srv/apps/", "/var/backups/nexopanel/")
```

The API applies the same rule before it calls the daemon, so a path outside
the roots is refused with `400` before anything runs.

### 2.3 The log of a container

The daemon writes the log of a container into
`/var/lib/docker/containers/<id>-json.log`. The operation
`truncate_container_log` only accepts a path below `DOCKER_LOG_PREFIX`, so a
request may never empty an arbitrary file of the host.

Clearing the log **does not restart the container**: the file is truncated,
not removed.

---

## 3. The policy

`backend/app/services/docker_manager.py` is a pure module. It holds the
regular expressions, the specification of a container and the parsers of the
answers of the daemon.

### 3.1 The specification of a container

```python
spec = ContainerSpec(
    name="web",
    image="nginx:alpine",
    ports=[parse_port_spec("8088:80")],
    env={"TZ": "UTC"},
    volumes=["data:/usr/share/nginx/html"],
    restart_policy="unless-stopped",
    note="the web server",
)
args = build_run_args(spec)
```

`build_run_args()` is the only place that knows the grammar of `docker run`:

* the name, the image, the environment, the volume and the port are
  validated first — an invalid value raises `DockerError`, never a partially
  built command;
* the restart policy comes from `RESTART_POLICIES`, the log driver from
  `LOG_DRIVERS`;
* the note of the container travels as the label `nexopanel.note`, so a
  container that was created by another tool still shows its note;
* the image is the **last** argument before the command of the container.

### 3.2 The parsers of the daemon

| Function | Reads |
|---|---|
| `parse_port_spec()` / `parse_container_ports()` | `8088:80/tcp` |
| `parse_labels()` / `parse_networks()` | the labels and the networks of a row of `docker ps` |
| `parse_container_rows()` | the rows of `docker ps --format "{{json .}}"` |
| `apply_inspection()` | the inspection of a container — the addresses, the label of the note, the reboot rule |
| `parse_image_rows()` | the rows of `docker images --format "{{json .}}"` |
| `parse_network_rows()` | the rows of `docker network ls --format "{{json .}}"` |
| `parse_volume_rows()` | the rows of `docker volume ls --format "{{json .}}"` |
| `parse_size()` | `23.5MB` or a number of bytes |
| `parse_system_df()` | the rows of `docker system df --format "{{json .}}"` |

Two details are worth knowing:

* **The addresses of a network come from the inspection.** The list of the
  daemon only says whether a network has an address of a family (`"IPv4":
  "true"`); the subnet and the gateway are in the IPAM configuration of
  `docker network inspect`. `_apply_network_inspection()` merges them.
* **`docker system df` answers with one object per line.** The parser
  accepts the list of the rows as well as the object of the inspection of
  the daemon.

### 3.3 The catalogues of the page

`ONE_CLICK_CATEGORIES`, `ONE_CLICK_APPS` and `CLOUD_IMAGES` are the data of
the store and of the catalogue of the images. They are part of the code, so
the page works without a network connection.

* The categories are `BuildWebsite`, `Database`, `Storage`, `AI`, `Tools`,
  `NAS`, `Middleware`, `DevOps`, `Media` and `Email`.
* The applications are WordPress, MySQL, ALLinSSL, AingDesk, BillionMail,
  DeepSeek-R1, HertzBeat and NextCloud.
* `search_one_click(query, category)` is fuzzy: it matches the name, the
  category and the words of the description.

---

## 4. The data the panel keeps

The daemon is the state of the containers; the panel keeps only what the
daemon cannot know.

| Table | Holds |
|---|---|
| `docker_registries` | the repositories the panel knows: the name, the address, the user, the **encrypted** password, whether the repository is the default |
| `docker_container_notes` | the note of a container, by the ID of the container and the node |

Two decisions belong to these tables:

* **The note lives in the database of the panel.** A label of a container
  cannot be changed without recreating the container, and a container may
  not be restarted because a note was written. The label is only the
  fallback for a container that the panel did not create.
* **The password of a repository is never returned.** It is encrypted with
  `secret_manager.encrypt()` and the API answers with `has_password: true`.
  The login of the panel uses `docker login --password-stdin`, so the
  password never appears in the argument vector of a process.

---

## 5. The endpoints

All the routes live under the prefix `/api/v1/docker` and need the permission
`docker:read` (the reads) or `docker:write` (the mutations).

### 5.1 The page

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/status` | the state of the engine: installed, active, the version, the information |
| `POST` | `/install` | installs the engine |
| `POST` | `/service/{action}` | starts or stops the engine |
| `GET` | `/overview` | the resource cards of the tab **Overview** |
| `GET` | `/logs` | the log of the daemon |

### 5.2 The containers

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/containers` | the containers of the host |
| `GET` | `/containers/list` | the table of the tab **Container**: the addresses, the ports, the notes |
| `POST` | `/containers` | creates a container from the specification of the page |
| `POST` | `/containers/run` | creates a container from the arguments of the daemon |
| `POST` | `/containers/{id}/{action}` | `start`, `stop`, `restart`, `pause`, `unpause`, `kill`, `rm` |
| `POST` | `/containers/{id}/clear-logs` | empties the log file of the container |
| `GET` | `/containers/{id}/logs` | the log of the container |
| `GET` | `/containers/{id}/inspect` | the inspection of the container |
| `POST` | `/containers/{id}/exec` | a command inside the container |
| `PUT` | `/containers/{id}/note` | the note of the container |
| `POST` | `/containers/batch-delete` | removes a batch of containers |

> **The order of the routes matters.** The generic route
> `/containers/{id}/{action}` would swallow
> `/containers/{id}/clear-logs`, so the route of the clearing is registered
> **before** it. A route that is registered later is never reached.

### 5.3 The images

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/images` | the local images |
| `POST` | `/images/pull` | pulls an image |
| `DELETE` | `/images/{ref}` | removes an image |
| `POST` | `/images/batch-delete` | removes a batch of images |
| `POST` | `/images/build` | builds an image from a `Dockerfile` of the roots of the panel |
| `POST` | `/images/import` | imports an image from a tar archive of the roots of the panel |

### 5.4 The store, the networks, the volumes, the compose and the settings

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/one-click` | the store of the applications |
| `POST` | `/one-click/install` | installs an application of the store |
| `GET` | `/cloud-images` | the catalogue of the images of the cloud |
| `GET` | `/networks`, `POST` `/networks`, `DELETE` `/networks/{name}` | the networks |
| `GET` | `/volumes`, `POST` `/volumes`, `DELETE` `/volumes/{name}` | the volumes |
| `GET` | `/compose` | the compose projects, read from the labels of the containers |
| `POST` | `/compose/deploy`, `/compose/down` | deploys and tears a project down |
| `GET` / `POST` / `PUT` / `DELETE` | `/registries`, `/registries/{id}` | the repositories |
| `GET` / `PUT` | `/settings` | the defaults of the module |
| `POST` | `/prune` | the cleanup of the host |

The **batch** endpoints remove their objects **one by one**: an object that
refuses to go does not stop the others. The answer carries `removed` and
`failed`, so the page may tell the operator what happened.

---

## 6. The page

`frontend/pages/docker.vue` is one file with the ten tabs of the top:

`Overview` · `Container` · `One-Click Install` · `Cloud image` ·
`Local image` · `Docker Compose` · `Network` · `Volume` · `Repository` ·
`Settings`

The page loads its data with `apiFetch()` from the `useApi()` composable and
degrades gracefully: when the daemon is unreachable, the lists are empty and
the error is shown in the banner of the page instead of breaking the layout.

The dialog of the creation of a container has two modes:

* **Manual create** — the image, the name, the ports, the environment, the
  volumes, the reboot rule, the network and the *more configuration*
  (entrypoint, working directory, user, host name, memory, processors, log
  driver);
* **Command create** — the command of the daemon is **parsed** by the page
  (image, name, ports, environment, volumes, reboot rule, network) and the
  container is built from the result. The command is never handed to a
  shell.

---

## 7. When the daemon is unreachable

The rootless daemon of the `nexopanel` user is not always running. The panel
degrades instead of failing:

* the reads answer an empty list and the page shows the banner;
* the writes answer `502` with the message of the daemon.

The **Overview** tab reports the state of the engine, so an operator sees at
once whether the daemon is the reason. The header of the page starts the
engine when it is installed but stopped.

---

## 8. The tests

```bash
cd backend && ../venv/bin/pytest -q -p no:cacheprovider tests/test_docker_module.py
```

The suite covers the policy (the parsers, the validators, the argument
vector) and the endpoints (the overview, the list of the containers, the
creation, the note, the store, the catalogues, the repositories, the
settings, the batches, the build, the import and the clearing of a log)
with a fake executor. It never touches the host.

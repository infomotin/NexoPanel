"""The Docker module of the panel.

The panel talks to the Docker daemon through the ``docker`` command line of
the host.  This module owns the part that is pure policy:

* it turns the output of the daemon into the records the page shows (the
  addresses of a container, the ports, the state of a network, ...),
* it builds the argument vector of ``docker run`` from a specification the
  operator filled in, so every value is validated before it reaches the
  privileged daemon,
* it carries the catalogues of the page: the one-click applications and the
  cloud images.

The module is free of FastAPI and of the database: it takes plain data and
returns plain data.
"""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from typing import Any

#: The name of a container.  Docker accepts more, but the panel keeps the
#: name short and predictable so it can be used in a shell of the host.
CONTAINER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{1,63}$")

#: A reference of an image: the repository, an optional registry and an
#: optional tag or digest.
IMAGE_REF_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/:@-]{1,254}$")

#: A published port: ``8080:80``, ``127.0.0.1:8080:80/tcp`` or ``80``.
PORT_SPEC_RE = re.compile(
    r"^(?:(?P<host_ip>(?:[0-9]{1,3}\.){3}[0-9]{1,3}|\[[0-9A-Fa-f:]+\]))?:?"
    r"(?P<host_port>[0-9]{1,5})"
    r"(?::(?P<container_port>[0-9]{1,5}))?"
    r"(?:/(?P<protocol>tcp|udp))?$"
)

#: The policies of the restart rule of a container.
RESTART_POLICIES = ("no", "always", "unless-stopped", "on-failure")

#: The log drivers of the daemon.
LOG_DRIVERS = ("json-file", "journald", "local", "syslog", "none")

#: The label that carries the note of a container.  The note lives with the
#: container, so it survives a reinstall of the panel.
NOTE_LABEL = "nexopanel.note"

#: The name of the volume of a container.
VOLUME_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")


class DockerError(RuntimeError):
    """Raised when a Docker operation is refused by the policy."""


@dataclass
class PortMapping:
    """A published port of a container."""

    host_port: int
    container_port: int
    protocol: str = "tcp"
    host_ip: str = ""

    @property
    def spec(self) -> str:
        """The mapping as the daemon expects it."""
        suffix = f"/{self.protocol}" if self.protocol != "tcp" else ""
        if self.host_ip:
            return f"{self.host_ip}:{self.host_port}:{self.container_port}{suffix}"
        return f"{self.host_port}:{self.container_port}{suffix}"

    @property
    def label(self) -> str:
        """The mapping as the page shows it: host -> container."""
        return f"{self.host_port} -> {self.container_port}/{self.protocol}"


@dataclass
class ContainerSpec:
    """The specification of a container.

    The panel creates a container from this specification, and the same
    specification is the answer of the form of the page.
    """

    name: str = ""
    image: str = ""
    command: str = ""
    entrypoint: str = ""
    ports: list[PortMapping] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    volumes: list[str] = field(default_factory=list)
    network: str = ""
    restart_policy: str = "unless-stopped"
    labels: dict[str, str] = field(default_factory=dict)
    working_dir: str = ""
    user: str = ""
    hostname: str = ""
    memory_limit: str = ""
    cpus: str = ""
    log_driver: str = ""
    log_max_size: str = ""
    log_max_file: str = ""
    note: str = ""
    privileged: bool = False
    auto_start: bool = True

    def as_dict(self) -> dict[str, Any]:
        """The specification as plain data."""
        return {
            "name": self.name,
            "image": self.image,
            "command": self.command,
            "entrypoint": self.entrypoint,
            "ports": [
                {
                    "host_port": port.host_port,
                    "container_port": port.container_port,
                    "protocol": port.protocol,
                    "host_ip": port.host_ip,
                }
                for port in self.ports
            ],
            "env": dict(self.env),
            "volumes": list(self.volumes),
            "network": self.network,
            "restart_policy": self.restart_policy,
            "labels": dict(self.labels),
            "working_dir": self.working_dir,
            "user": self.user,
            "hostname": self.hostname,
            "memory_limit": self.memory_limit,
            "cpus": self.cpus,
            "log_driver": self.log_driver,
            "log_max_size": self.log_max_size,
            "log_max_file": self.log_max_file,
            "note": self.note,
            "privileged": self.privileged,
            "auto_start": self.auto_start,
        }


def validate_name(name: str) -> str:
    """Validate the name of a container."""
    value = (name or "").strip()
    if not value:
        raise DockerError("The name of a container is required")
    if not CONTAINER_NAME_RE.match(value):
        raise DockerError(
            "The name of a container may only contain letters, numbers, dots, "
            "dashes and underscores, and has to start with a letter or a number"
        )
    return value


def validate_image(image: str) -> str:
    """Validate the reference of an image."""
    value = (image or "").strip()
    if not value:
        raise DockerError("An image is required")
    if not IMAGE_REF_RE.match(value):
        raise DockerError(f"'{value}' is not a valid image reference")
    return value


def parse_port_spec(spec: str) -> PortMapping:
    """Read a published port such as ``8080:80/tcp``."""
    raw = (spec or "").strip()
    if not raw:
        raise DockerError("A port mapping may not be empty")
    match = PORT_SPEC_RE.match(raw)
    if not match:
        raise DockerError(f"'{raw}' is not a valid port mapping")
    host_port = int(match.group("host_port"))
    container_port = match.group("container_port")
    protocol = (match.group("protocol") or "tcp").lower()
    host_ip = match.group("host_ip") or ""
    if host_port > 65535 or (container_port and int(container_port) > 65535):
        raise DockerError(f"'{raw}' is not a valid port mapping")
    if container_port:
        return PortMapping(
            host_port=host_port,
            container_port=int(container_port),
            protocol=protocol,
            host_ip=host_ip,
        )
    return PortMapping(host_port=0, container_port=host_port, protocol=protocol)


def validate_volume_spec(spec: str) -> str:
    """Validate a mounted volume such as ``data:/var/lib/data``."""
    raw = (spec or "").strip()
    if not raw or ":" not in raw:
        raise DockerError(f"'{raw}' is not a valid volume mapping")
    source, _, target = raw.partition(":")
    source = source.strip()
    target = target.strip()
    if not target.startswith("/"):
        raise DockerError(f"'{raw}' is not a valid volume mapping")
    if not source.startswith("/") and not source.startswith("$"):
        if not VOLUME_NAME_RE.match(source):
            raise DockerError(f"'{raw}' is not a valid volume mapping")
    if ".." in target.split("/"):
        raise DockerError(f"'{raw}' is not a valid volume mapping")
    return raw


def validate_env_key(key: str) -> str:
    """Validate the name of an environment variable."""
    value = (key or "").strip()
    if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", value):
        raise DockerError(f"'{key}' is not a valid name of an environment variable")
    return value


def build_run_args(spec: ContainerSpec) -> list[str]:
    """The argument vector of ``docker run`` for a specification.

    Every value is validated here, so the privileged daemon receives a
    command that is already sane.
    """
    image = validate_image(spec.image)
    args: list[str] = ["docker", "run", "-d"]

    # A container may have no name - the daemon then makes one.  A name that
    # is given has to be a valid one.
    if spec.name.strip():
        args.extend(["--name", validate_name(spec.name)])

    if spec.restart_policy:
        if spec.restart_policy not in RESTART_POLICIES:
            raise DockerError(f"'{spec.restart_policy}' is not a valid restart rule")
        args.extend(["--restart", spec.restart_policy])

    if spec.network:
        if not re.match(r"^[a-zA-Z0-9_.-]{1,64}$", spec.network):
            raise DockerError(f"'{spec.network}' is not a valid network")
        args.extend(["--network", spec.network])

    for port in spec.ports:
        args.extend(["-p", port.spec])

    for key, value in spec.env.items():
        args.extend(["-e", f"{validate_env_key(key)}={value}"])

    for volume in spec.volumes:
        args.extend(["-v", validate_volume_spec(volume)])

    labels = dict(spec.labels)
    if spec.note:
        labels[NOTE_LABEL] = spec.note
    for key, value in labels.items():
        if not re.match(r"^[a-zA-Z0-9_.-]{1,128}$", key):
            raise DockerError(f"'{key}' is not a valid label")
        args.extend(["--label", f"{key}={value}"])

    if spec.working_dir:
        if not spec.working_dir.startswith("/"):
            raise DockerError("The working directory has to be an absolute path")
        args.extend(["--workdir", spec.working_dir])

    if spec.user:
        if not re.match(r"^[a-zA-Z0-9_.:-]{1,64}$", spec.user):
            raise DockerError(f"'{spec.user}' is not a valid user")
        args.extend(["--user", spec.user])

    if spec.hostname:
        if not re.match(r"^[a-zA-Z0-9_.-]{1,64}$", spec.hostname):
            raise DockerError(f"'{spec.hostname}' is not a valid hostname")
        args.extend(["--hostname", spec.hostname])

    if spec.memory_limit:
        if not re.match(r"^\d+[bkmgBKMG]$", spec.memory_limit):
            raise DockerError(f"'{spec.memory_limit}' is not a valid memory limit")
        args.extend(["--memory", spec.memory_limit.lower()])

    if spec.cpus:
        if not re.match(r"^\d+(\.\d+)?$", spec.cpus):
            raise DockerError(f"'{spec.cpus}' is not a valid number of CPUs")
        args.extend(["--cpus", spec.cpus])

    if spec.log_driver:
        if spec.log_driver not in LOG_DRIVERS:
            raise DockerError(f"'{spec.log_driver}' is not a valid log driver")
        args.extend(["--log-driver", spec.log_driver])
        if spec.log_max_size:
            if not re.match(r"^\d+[bkmgBKMG]$", spec.log_max_size):
                raise DockerError(f"'{spec.log_max_size}' is not a valid log size")
            args.extend(["--log-opt", f"max-size={spec.log_max_size.lower()}"])
        if spec.log_max_file:
            if not re.match(r"^\d+$", spec.log_max_file):
                raise DockerError(f"'{spec.log_max_file}' is not a valid number of log files")
            args.extend(["--log-opt", f"max-file={spec.log_max_file}"])

    if spec.privileged:
        args.append("--privileged")

    args.append(image)

    if spec.entrypoint:
        args.extend(["--entrypoint", spec.entrypoint])
    if spec.command:
        try:
            tokens = shlex.split(spec.command)
        except ValueError as exc:
            raise DockerError(f"The command of the container is not valid: {exc}") from exc
        args.extend(tokens)

    return args


def parse_container_ports(ports: str | None) -> list[dict[str, str]]:
    """Read the ports of a container as the daemon prints them.

    A published port is printed once per address family (``0.0.0.0`` and
    ``[::]``); the page shows the pair **host → container** only once, so a
    duplicate is dropped.
    """
    if not ports:
        return []
    items: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for part in ports.split(","):
        raw = part.strip()
        if not raw:
            continue
        if "->" in raw:
            host, _, container = raw.partition("->")
            host_port = host.rsplit(":", 1)[-1] if ":" in host else host
            protocol = container.rsplit("/", 1)[-1] if "/" in container else "tcp"
            container_port = container.split("/")[0]
            key = (host_port, container_port, protocol)
            if key in seen:
                continue
            seen.add(key)
            items.append(
                {
                    "host_port": host_port,
                    "container_port": container_port,
                    "protocol": protocol,
                    "full": raw,
                }
            )
        else:
            container_port = raw.split("/")[0]
            protocol = raw.rsplit("/", 1)[-1] if "/" in raw else "tcp"
            key = ("", container_port, protocol)
            if key in seen:
                continue
            seen.add(key)
            items.append(
                {
                    "host_port": "",
                    "container_port": container_port,
                    "protocol": protocol,
                    "full": raw,
                }
            )
    return items


def parse_labels(labels: str | None) -> dict[str, str]:
    """Read the labels of a container as the daemon prints them."""
    result: dict[str, str] = {}
    for pair in (labels or "").split(","):
        if "=" not in pair:
            continue
        key, _, value = pair.partition("=")
        key = key.strip()
        if key:
            result[key] = value.strip()
    return result


def parse_networks(networks: str | None) -> list[dict[str, str]]:
    """Read the networks of a container as the daemon prints them.

    The daemon prints them as ``name address`` per network, separated by
    commas.
    """
    result: list[dict[str, str]] = []
    for part in (networks or "").split(","):
        raw = part.strip()
        if not raw:
            continue
        name, _, address = raw.partition(" ")
        result.append({"name": name.strip(), "address": address.strip()})
    return result


def parse_container_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The containers of the host, as the page shows them."""
    containers: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        labels = parse_labels(str(row.get("Labels") or ""))
        networks = parse_networks(str(row.get("Networks") or ""))
        address = ""
        for network in networks:
            if network.get("address"):
                address = network["address"]
                break
        name = str(row.get("Names") or "").strip()
        containers.append(
            {
                "id": str(row.get("ID") or "")[:12],
                "name": name,
                "image": str(row.get("Image") or ""),
                "command": str(row.get("Command") or ""),
                "state": str(row.get("State") or "").lower(),
                "status": str(row.get("Status") or ""),
                "created": str(row.get("CreatedAt") or row.get("Created") or ""),
                "running_for": str(row.get("RunningFor") or ""),
                "ip": address,
                "ipv6": "",
                "ports": parse_container_ports(str(row.get("Ports") or "")),
                "ports_text": str(row.get("Ports") or ""),
                "networks": networks,
                "labels": labels,
                "note": labels.get(NOTE_LABEL, ""),
                "mounts": [
                    mount.strip()
                    for mount in str(row.get("Mounts") or "").split(",")
                    if mount.strip()
                ],
            }
        )
    return containers


def apply_inspection(
    containers: list[dict[str, Any]], inspected: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Add the addresses of the networks to the containers.

    The list of the daemon knows the IPv4 address of a container, but not its
    IPv6 address - only the inspection of the container has it.
    """
    by_id: dict[str, dict[str, Any]] = {}
    for item in inspected:
        if not isinstance(item, dict):
            continue
        identifier = str(item.get("Id") or "")
        if identifier:
            by_id[identifier] = item

    for container in containers:
        item = by_id.get(str(container.get("id") or ""))
        if item is None:
            # The list prints a shortened id, the inspection the full one.
            for identifier, candidate in by_id.items():
                if identifier.startswith(str(container.get("id") or "")):
                    item = candidate
                    break
        if item is None:
            continue
        settings = item.get("NetworkSettings") or {}
        networks = settings.get("Networks") or {}
        if isinstance(networks, dict):
            for name, network in networks.items():
                if not isinstance(network, dict):
                    continue
                if network.get("IPAddress") and not container.get("ip"):
                    container["ip"] = str(network["IPAddress"])
                if network.get("GlobalIPv6Address"):
                    container["ipv6"] = str(network["GlobalIPv6Address"])
                container.setdefault("networks", [])
                known = {entry.get("name") for entry in container.get("networks", [])}
                if name not in known:
                    container["networks"].append(
                        {
                            "name": name,
                            "address": str(network.get("IPAddress") or ""),
                            "ipv6": str(network.get("GlobalIPv6Address") or ""),
                        }
                    )
        config = item.get("Config") or {}
        labels = config.get("Labels") or {}
        if isinstance(labels, dict):
            note = labels.get(NOTE_LABEL)
            if note:
                container["note"] = str(note)
        host_config = item.get("HostConfig") or {}
        restart = host_config.get("RestartPolicy") or {}
        if isinstance(restart, dict) and restart.get("Name"):
            container["restart_policy"] = str(restart["Name"])
        if host_config.get("LogConfig"):
            log_config = host_config["LogConfig"]
            if isinstance(log_config, dict):
                container["log_driver"] = str(log_config.get("Type") or "")
        container["privileged"] = bool(host_config.get("Privileged"))
    return containers


def parse_image_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The images of the host, as the page shows them."""
    images: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        repository = str(row.get("Repository") or "")
        tag = str(row.get("Tag") or "")
        name = f"{repository}:{tag}" if repository and tag else repository or tag
        images.append(
            {
                "id": str(row.get("ID") or "").replace("sha256:", "")[:12],
                "name": name,
                "repository": repository,
                "tag": tag,
                "size": str(row.get("Size") or ""),
                "size_bytes": parse_size(row.get("SizeBytes") or row.get("Size") or 0),
                "created": str(row.get("CreatedAt") or row.get("CreatedSince") or ""),
                "containers": str(row.get("Containers") or ""),
                "shared_size": str(row.get("SharedSize") or ""),
                "virtual_size": str(row.get("VirtualSize") or ""),
                "dangling": str(row.get("Repository") or "") == "<none>",
            }
        )
    return images


def parse_network_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The networks of the host, as the page shows them.

    The list of the daemon knows the driver and the scope of a network, but
    not its addresses - the fields ``IPv4`` and ``IPv6`` of the list only say
    whether the network has an address of that family.  The addresses come
    from the inspection of the network.
    """
    networks: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        networks.append(
            {
                "id": str(row.get("ID") or "")[:12],
                "name": str(row.get("Name") or ""),
                "driver": str(row.get("Driver") or ""),
                "scope": str(row.get("Scope") or ""),
                "ipv4": "",
                "ipv4_gateway": "",
                "ipv6": "",
                "ipv6_gateway": "",
                "tag": str(row.get("Labels") or ""),
                "created": str(row.get("CreatedAt") or row.get("Created") or ""),
                "internal": str(row.get("Internal") or "").lower() == "true",
            }
        )
    return networks


def parse_volume_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The volumes of the host, as the page shows them."""
    volumes: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        volumes.append(
            {
                "driver": str(row.get("Driver") or ""),
                "name": str(row.get("Name") or ""),
                "mountpoint": str(row.get("Mountpoint") or ""),
                "scope": str(row.get("Scope") or ""),
                "created": str(row.get("CreatedAt") or ""),
                "labels": str(row.get("Labels") or ""),
            }
        )
    return volumes


#: The units the daemon reports the size of an object in.
SIZE_UNITS = {
    "b": 1,
    "kb": 1024,
    "mb": 1024**2,
    "gb": 1024**3,
    "tb": 1024**4,
    "pb": 1024**5,
}


def parse_size(value: Any) -> int:
    """The size of an object in bytes.

    The daemon reports the size either as a number of bytes or as a value
    with a unit (``1.25GB``); both are read.
    """
    if isinstance(value, (int, float)):
        return int(value)
    if not isinstance(value, str):
        return 0
    raw = value.strip()
    if not raw:
        return 0
    match = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*([a-zA-Z]*)$", raw)
    if not match:
        return 0
    number = float(match.group(1))
    unit = (match.group(2) or "b").lower()
    if unit not in SIZE_UNITS:
        return 0
    return int(number * SIZE_UNITS[unit])


def parse_system_df(payload: Any) -> dict[str, int]:
    """The space the objects of the daemon use.

    The daemon reports the usage in two ways: as a list of rows (the format
    of the ``system df`` command) and as an object with one key per kind of
    object (the format of the inspection of the daemon).  Both are read.
    """
    usage: dict[str, int] = {
        "images": 0,
        "containers": 0,
        "volumes": 0,
        "build_cache": 0,
    }
    if isinstance(payload, dict):
        for key, target in (
            ("Images", "images"),
            ("Containers", "containers"),
            ("Volumes", "volumes"),
            ("BuildCache", "build_cache"),
        ):
            entries = payload.get(key)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                size = parse_size(
                    entry.get("Size")
                    or entry.get("SizeRw")
                    or (entry.get("UsageData") or {}).get("Size")
                )
                usage[target] += size
        return usage

    if isinstance(payload, list):
        for row in payload:
            if not isinstance(row, dict):
                continue
            kind = str(row.get("Type") or row.get("type") or "").lower()
            size = parse_size(row.get("Size") or row.get("size"))
            if kind == "images":
                usage["images"] += size
            elif kind == "containers":
                usage["containers"] += size
            elif kind in ("local volumes", "volumes"):
                usage["volumes"] += size
            elif kind == "build cache":
                usage["build_cache"] += size
    return usage


#: The categories of the one-click applications.
ONE_CLICK_CATEGORIES: tuple[str, ...] = (
    "BuildWebsite",
    "Database",
    "Storage",
    "AI",
    "Tools",
    "NAS",
    "Middleware",
    "DevOps",
    "Media",
    "Email",
)

#: The one-click applications of the page.  Every entry carries the image,
#: the ports and the volumes of the application, so a click deploys a
#: container that is ready to use.
ONE_CLICK_APPS: tuple[dict[str, Any], ...] = (
    {
        "slug": "wordpress",
        "name": "WordPress",
        "category": "BuildWebsite",
        "image": "wordpress:latest",
        "description": (
            "One-click installation, quick access. Install the MySQL service of "
            "the app store first."
        ),
        "ports": ["80:80"],
        "env": {},
        "volumes": ["wordpress_data:/var/www/html"],
        "command": "",
        "help": "",
    },
    {
        "slug": "mysql",
        "name": "MySQL",
        "category": "Database",
        "image": "mysql:8.4",
        "description": (
            "MySQL is a relational database management system, which can be "
            "managed in the database module of the panel after installation."
        ),
        "ports": ["3306:3306"],
        "env": {"MYSQL_ROOT_PASSWORD": "ChangeThisRootPassword123!"},
        "volumes": ["mysql_data:/var/lib/mysql"],
        "command": "",
        "help": "",
    },
    {
        "slug": "allinssl",
        "name": "ALLinSSL",
        "category": "Tools",
        "image": "allinssl/allinssl:latest",
        "description": (
            "Open source and free SSL certificate automation management "
            "platform, one-click automatic application, renewal, deployment, and "
            "monitoring of all SSL/TLS certificates, support cross-cloud "
            "environments and multi-CA, say goodbye to cumbersome configuration "
            "and high costs."
        ),
        "ports": ["8888:8888"],
        "env": {},
        "volumes": ["allinssl_data:/app/data"],
        "command": "",
        "help": "",
    },
    {
        "slug": "aingdesk",
        "name": "AingDesk",
        "category": "AI",
        "image": "aingdesk/aingdesk:latest",
        "description": (
            "Aing Desk is an open-source, free, simple and easy-to-use AI "
            "assistant that supports knowledge base, model API, sharing, network "
            "search, and agents."
        ),
        "ports": ["3000:3000"],
        "env": {},
        "volumes": ["aingdesk_data:/app/data"],
        "command": "",
        "help": "",
    },
    {
        "slug": "billionmail",
        "name": "BillionMail",
        "category": "Email",
        "image": "billionmail/billionmail:latest",
        "description": (
            "BillionMail provides you with an open-source mail server, email "
            "marketing - fully self-hosted, developer-friendly, and free."
        ),
        "ports": ["80:80", "443:443", "25:25", "465:465", "587:587"],
        "env": {},
        "volumes": ["billionmail_data:/opt/billionmail"],
        "command": "",
        "help": "",
    },
    {
        "slug": "deepseek-r1",
        "name": "DeepSeek-R1",
        "category": "AI",
        "image": "ollama/ollama:latest",
        "description": (
            "The latest and most powerful inference AI model. The installation "
            "speed is determined according to the network situation."
        ),
        "ports": ["11434:11434"],
        "env": {"OLLAMA_KEEP_ALIVE": "24h"},
        "volumes": ["ollama_data:/root/.ollama"],
        "command": "",
        "help": "The model is pulled after the deployment: ollama pull deepseek-r1:7b",
    },
    {
        "slug": "hertzbeat",
        "name": "HertzBeat",
        "category": "Tools",
        "image": "apache/hertzbeat:latest",
        "description": (
            "HertzBeat is an easy-to-use and friendly open source real-time "
            "monitoring system."
        ),
        "ports": ["8080:8080"],
        "env": {},
        "volumes": ["hertzbeat_data:/opt/hertzbeat/data"],
        "command": "",
        "help": "",
    },
    {
        "slug": "nextcloud",
        "name": "NextCloud",
        "category": "Storage",
        "image": "nextcloud:29-apache",
        "description": (
            "A modern local content collaboration platform for real-time "
            "document editing, video chat and groupware on mobile, desktop and "
            "web."
        ),
        "ports": ["80:80"],
        "env": {},
        "volumes": ["nextcloud_data:/var/www/html"],
        "command": "",
        "help": "",
    },
)


#: The images the page offers in the cloud.  The list is the catalogue of the
#: official images - the number is the number of the stars of the image.
CLOUD_IMAGES: tuple[dict[str, Any], ...] = (
    {
        "name": "nginx",
        "stars": 19712,
        "source": "Official",
        "description": "Official build of Nginx.",
        "tags": ["latest", "alpine", "stable"],
    },
    {
        "name": "ubuntu",
        "stars": 16960,
        "source": "Official",
        "description": (
            "Ubuntu is a Debian-based Linux operating system based on free "
            "software."
        ),
        "tags": ["latest", "24.04", "22.04"],
    },
    {
        "name": "mysql",
        "stars": 14947,
        "source": "Official",
        "description": (
            "MySQL is a widely used, open-source relational database management "
            "system (RDBMS)."
        ),
        "tags": ["latest", "8.4", "8.0"],
    },
    {
        "name": "node",
        "stars": 13334,
        "source": "Official",
        "description": (
            "Node.js is a JavaScript-based platform for server-side and "
            "networking applications."
        ),
        "tags": ["latest", "22-alpine", "20-alpine"],
    },
    {
        "name": "postgres",
        "stars": 13219,
        "source": "Official",
        "description": (
            "The PostgreSQL object-relational database system provides "
            "reliability and data integrity."
        ),
        "tags": ["latest", "17-alpine", "16-alpine"],
    },
    {
        "name": "redis",
        "stars": 12731,
        "source": "Official",
        "description": (
            "Redis is an open source key-value store that functions as a data "
            "structure server."
        ),
        "tags": ["latest", "7-alpine", "7"],
    },
    {
        "name": "alpine",
        "stars": 10758,
        "source": "Official",
        "description": (
            "A minimal Docker image based on Alpine Linux with a complete "
            "package index and only 5 MB in size!"
        ),
        "tags": ["latest", "3.20", "3.19"],
    },
    {
        "name": "mongo",
        "stars": 10141,
        "source": "Official",
        "description": (
            "MongoDB document databases provide high availability and easy "
            "scalability."
        ),
        "tags": ["latest", "8", "7"],
    },
    {
        "name": "python",
        "stars": 9506,
        "source": "Official",
        "description": (
            "Python is an interpreted, interactive, object-oriented, open-source "
            "programming language."
        ),
        "tags": ["latest", "3.13-alpine", "3.12-slim"],
    },
    {
        "name": "centos",
        "stars": 7717,
        "source": "Official",
        "description": "DEPRECATED; the official build of CentOS.",
        "tags": ["latest", "7"],
    },
)


def search_one_click(query: str, category: str = "") -> list[dict[str, Any]]:
    """The one-click applications that match a search.

    The search is fuzzy: it looks at the name of the application, at its
    category and at every word of its description, so a word of the
    description finds the application as well.
    """
    needle = (query or "").strip().lower()
    wanted = (category or "").strip().lower()
    results: list[dict[str, Any]] = []
    for app in ONE_CLICK_APPS:
        if wanted and wanted not in ("all", "installed") and app["category"].lower() != wanted:
            continue
        if not needle:
            results.append(dict(app))
            continue
        haystack = " ".join(
            [
                str(app.get("name", "")),
                str(app.get("category", "")),
                str(app.get("description", "")),
                str(app.get("image", "")),
                str(app.get("help", "")),
            ]
        ).lower()
        if needle in haystack:
            results.append(dict(app))
    return results


def search_cloud_images(query: str) -> list[dict[str, Any]]:
    """The cloud images that match a search."""
    needle = (query or "").strip().lower()
    if not needle:
        return [dict(image) for image in CLOUD_IMAGES]
    return [
        dict(image)
        for image in CLOUD_IMAGES
        if needle in str(image.get("name", "")).lower()
        or needle in str(image.get("description", "")).lower()
    ]

"""Docker Container, Image, Volume, Network, and Template Management API router."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_event
from app.core.security import secret_manager
from app.drivers.distro import get_distro_driver
from app.core.rbac import require_permission
from app.db.models import DockerContainerNote, DockerRegistry, PanelSetting, User
from app.db.session import get_db
from app.services import docker_manager
from app.services.executor import get_node_executor
from app.services.docker_manager import DockerError

router = APIRouter(prefix="/docker", tags=["Docker Manager"])

CONTAINER_ID_RE = re.compile(r"^[a-zA-Z0-9_.-]{2,128}$")
IMAGE_REF_RE = re.compile(r"^[a-zA-Z0-9._/:@-]{2,255}$")
NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{1,63}$")
PORT_SPEC_RE = re.compile(r"^(?:(?:[0-9]{1,3}\.){3}[0-9]{1,3}:)?([0-9]{1,5}):([0-9]{1,5})(?:/(?:tcp|udp))?$")

# Curated App Stack Templates
TEMPLATES_CATALOG = [
    {
        "id": "redis",
        "name": "Redis In-Memory Cache",
        "category": "Cache & Queue",
        "description": "Blazing fast in-memory key-value store, cache, and message broker.",
        "icon": "lightning",
        "image": "redis:7-alpine",
        "default_name": "redis-server",
        "default_ports": ["6379:6379"],
        "default_env": {},
        "default_volumes": ["redis_data:/data"],
        "command": "redis-server --appendonly yes",
    },
    {
        "id": "postgres",
        "name": "PostgreSQL 16 Database",
        "category": "Databases",
        "description": "Enterprise-grade open-source relational database with JSON support.",
        "icon": "database",
        "image": "postgres:16-alpine",
        "default_name": "postgres-db",
        "default_ports": ["5432:5432"],
        "default_env": {
            "POSTGRES_DB": "nexopanel",
            "POSTGRES_USER": "nexo_user",
            "POSTGRES_PASSWORD": "ChangeThisSecurePassword123!",
        },
        "default_volumes": ["pg_data:/var/lib/postgresql/data"],
        "command": "",
    },
    {
        "id": "mariadb",
        "name": "MariaDB 10.11 (MySQL)",
        "category": "Databases",
        "description": "High performance community-developed MySQL drop-in relational database.",
        "icon": "database",
        "image": "mariadb:10.11",
        "default_name": "mariadb-server",
        "default_ports": ["3306:3306"],
        "default_env": {
            "MARIADB_ROOT_PASSWORD": "ChangeThisRootPassword123!",
            "MARIADB_DATABASE": "app_db",
            "MARIADB_USER": "dbuser",
            "MARIADB_PASSWORD": "ChangeThisUserPassword123!",
        },
        "default_volumes": ["mariadb_data:/var/lib/mysql"],
        "command": "",
    },
    {
        "id": "nginx",
        "name": "Nginx Web & Reverse Proxy",
        "category": "Web Servers",
        "description": "High-performance HTTP server, reverse proxy, and static file server.",
        "icon": "globe",
        "image": "nginx:alpine",
        "default_name": "nginx-web",
        "default_ports": ["8088:80"],
        "default_env": {},
        "default_volumes": ["nginx_html:/usr/share/nginx/html"],
        "command": "",
    },
    {
        "id": "portainer",
        "name": "Portainer CE",
        "category": "Management",
        "description": "Powerful container management web GUI for managing Docker environments.",
        "icon": "cube",
        "image": "portainer/portainer-ce:latest",
        "default_name": "portainer-ce",
        "default_ports": ["9000:9000", "9443:9443"],
        "default_env": {},
        "default_volumes": [
            "/var/run/docker.sock:/var/run/docker.sock",
            "portainer_data:/data",
        ],
        "command": "",
    },
    {
        "id": "adminer",
        "name": "Adminer DB Management",
        "category": "Tools",
        "description": "Lightweight single-file database management tool in a single container.",
        "icon": "table",
        "image": "adminer:latest",
        "default_name": "adminer-web",
        "default_ports": ["8081:8080"],
        "default_env": {},
        "default_volumes": [],
        "command": "",
    },
    {
        "id": "uptime-kuma",
        "name": "Uptime Kuma Monitoring",
        "category": "Monitoring",
        "description": "Self-hosted monitoring tool for HTTP, TCP, Ping, DNS, and SSL certificates.",
        "icon": "chart",
        "image": "louislam/uptime-kuma:1",
        "default_name": "uptime-kuma",
        "default_ports": ["3001:3001"],
        "default_env": {},
        "default_volumes": ["uptime_kuma_data:/app/data"],
        "command": "",
    },
    {
        "id": "node",
        "name": "Node.js 20 LTS Runtime",
        "category": "Development",
        "description": "Node.js JavaScript runtime environment with npm and yarn on Alpine Linux.",
        "icon": "code",
        "image": "node:20-alpine",
        "default_name": "node-app",
        "default_ports": ["3000:3000"],
        "default_env": {"NODE_ENV": "production"},
        "default_volumes": ["node_app_data:/app"],
        "command": "node -e 'console.log(\"Node.js container ready\")'",
    },
    {
        "id": "python",
        "name": "Python 3.11 Runtime",
        "category": "Development",
        "description": "Lightweight Python environment for running web APIs and background workers.",
        "icon": "code",
        "image": "python:3.11-slim",
        "default_name": "python-app",
        "default_ports": ["8000:8000"],
        "default_env": {"PYTHONUNBUFFERED": "1"},
        "default_volumes": ["python_app_data:/app"],
        "command": "python -c 'print(\"Python container ready\")'",
    },
    {
        "id": "vaultwarden",
        "name": "Vaultwarden Password Vault",
        "category": "Security",
        "description": "Lightweight self-hosted Bitwarden server implementation written in Rust.",
        "icon": "shield",
        "image": "vaultwarden/server:latest",
        "default_name": "vaultwarden",
        "default_ports": ["8085:80"],
        "default_env": {"SIGNUPS_ALLOWED": "true"},
        "default_volumes": ["vaultwarden_data:/data"],
        "command": "",
    },
    {
        "id": "rabbitmq",
        "name": "RabbitMQ Message Broker",
        "category": "Cache & Queue",
        "description": "Robust message broker with AMQP messaging and web administration console.",
        "icon": "mail",
        "image": "rabbitmq:3-management-alpine",
        "default_name": "rabbitmq-server",
        "default_ports": ["5672:5672", "15672:15672"],
        "default_env": {
            "RABBITMQ_DEFAULT_USER": "admin",
            "RABBITMQ_DEFAULT_PASS": "ChangeThisRabbitMQPassword123!",
        },
        "default_volumes": ["rabbitmq_data:/var/lib/rabbitmq"],
        "command": "",
    },
]


# Schemas
class ImagePullRequest(BaseModel):
    image: str = Field(min_length=2, max_length=255)


class ContainerRunRequest(BaseModel):
    name: str = Field(default="", max_length=64)
    image: str = Field(min_length=2, max_length=255)
    ports: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    volumes: list[str] = Field(default_factory=list)
    restart_policy: str = Field(default="unless-stopped")
    memory_limit: str = Field(default="")
    network: str = Field(default="")
    command: str = Field(default="")


class ContainerExecRequest(BaseModel):
    command: str = Field(min_length=1, max_length=512)


class VolumeCreateRequest(BaseModel):
    name: str = Field(min_length=2, max_length=64)
    driver: str = Field(default="local", max_length=32)


class NetworkCreateRequest(BaseModel):
    name: str = Field(min_length=2, max_length=64)
    driver: str = Field(default="bridge", max_length=32)


class PruneRequest(BaseModel):
    all: bool = Field(default=False)
    volumes: bool = Field(default=False)


class TemplateDeployRequest(BaseModel):
    template_id: str = Field(min_length=2, max_length=64)
    name: str = Field(default="", max_length=64)
    ports: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    volumes: list[str] = Field(default_factory=list)


class ComposeDeployRequest(BaseModel):
    project_name: str = Field(min_length=2, max_length=64)
    compose_yaml: str = Field(min_length=10, max_length=65536)


class ComposeProjectRequest(BaseModel):
    """The name of a compose project.

    The teardown of a project reads the file of the project from the disk of
    the host, so it needs nothing but the name of the project.
    """

    project_name: str = Field(min_length=2, max_length=64)


class ContainerCreateRequest(BaseModel):
    """The specification of a container, as the form of the page sends it."""

    name: str = Field(default="", max_length=64)
    image: str = Field(min_length=2, max_length=255)
    command: str = Field(default="", max_length=4096)
    entrypoint: str = Field(default="", max_length=1024)
    ports: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    volumes: list[str] = Field(default_factory=list)
    network: str = Field(default="", max_length=64)
    restart_policy: str = Field(default="unless-stopped")
    labels: dict[str, str] = Field(default_factory=dict)
    working_dir: str = Field(default="", max_length=512)
    user: str = Field(default="", max_length=64)
    hostname: str = Field(default="", max_length=64)
    memory_limit: str = Field(default="", max_length=32)
    cpus: str = Field(default="", max_length=16)
    log_driver: str = Field(default="", max_length=32)
    log_max_size: str = Field(default="", max_length=32)
    log_max_file: str = Field(default="", max_length=16)
    note: str = Field(default="", max_length=255)
    privileged: bool = False
    auto_start: bool = True


class ContainerNoteRequest(BaseModel):
    """The note of a container."""

    note: str = Field(default="", max_length=255)


class RegistryRequest(BaseModel):
    """A registry the daemon may pull an image from."""

    name: str = Field(min_length=1, max_length=128)
    url: str = Field(min_length=3, max_length=255)
    username: str = Field(default="", max_length=128)
    password: str = Field(default="", max_length=512)
    is_default: bool = False


class DockerSettingsRequest(BaseModel):
    """The settings of the Docker module of the panel."""

    default_registry: str = Field(default="", max_length=255)
    registry_mirror: str = Field(default="", max_length=512)
    log_max_size: str = Field(default="", max_length=32)
    log_max_file: str = Field(default="", max_length=16)
    default_restart_policy: str = Field(default="unless-stopped")


# Helpers
def _parse_container_ports(ports_str: str | None) -> list[dict[str, str]]:
    """Parse Docker port string like '0.0.0.0:80->80/tcp, 0.0.0.0:443->443/tcp' into structured items."""
    return docker_manager.parse_container_ports(ports_str)


async def _docker_containers(executor: Any) -> list[dict[str, Any]]:
    """The containers of the host, with their addresses.

    The list of the daemon knows the IPv4 address of a container and its
    ports; only the inspection of a container knows its IPv6 address and its
    labels.  Both are read, so the page may show the whole state.
    """
    res = await executor.run_command(
        ["/usr/bin/docker", "ps", "-a", "--format", "{{json .}}"], timeout=60
    )
    if not res.ok:
        return []
    rows: list[dict[str, Any]] = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    containers = docker_manager.parse_container_rows(rows)

    identifiers = [str(container.get("id") or "") for container in containers]
    identifiers = [identifier for identifier in identifiers if identifier]
    if identifiers:
        inspected = await executor.run_command(
            ["/usr/bin/docker", "inspect", *identifiers], timeout=60
        )
        if inspected.ok and inspected.stdout.strip():
            try:
                payload = json.loads(inspected.stdout)
            except json.JSONDecodeError:
                payload = []
            if isinstance(payload, dict):
                payload = [payload]
            if isinstance(payload, list):
                containers = docker_manager.apply_inspection(containers, payload)
    return containers


async def _docker_images(executor: Any) -> list[dict[str, Any]]:
    """The images of the host, with their size and their containers."""
    res = await executor.run_command(
        ["/usr/bin/docker", "images", "--format", "{{json .}}"], timeout=60
    )
    if not res.ok:
        return []
    rows: list[dict[str, Any]] = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return docker_manager.parse_image_rows(rows)


async def _docker_networks(executor: Any) -> list[dict[str, Any]]:
    """The networks of the host, with their addresses.

    The list of the daemon knows the driver and the scope of a network, but
    not its addresses - only the inspection of a network knows them.
    """
    res = await executor.run_command(
        ["/usr/bin/docker", "network", "ls", "--format", "{{json .}}"], timeout=60
    )
    if not res.ok:
        return []
    rows: list[dict[str, Any]] = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    networks = docker_manager.parse_network_rows(rows)

    identifiers = [str(network.get("name") or "") for network in networks]
    identifiers = [identifier for identifier in identifiers if identifier]
    if identifiers:
        inspected = await executor.run_command(
            ["/usr/bin/docker", "network", "inspect", *identifiers], timeout=60
        )
        if inspected.ok and inspected.stdout.strip():
            try:
                payload = json.loads(inspected.stdout)
            except json.JSONDecodeError:
                payload = []
            if isinstance(payload, dict):
                payload = [payload]
            if isinstance(payload, list):
                _apply_network_inspection(networks, payload)
    return networks


def _apply_network_inspection(
    networks: list[dict[str, Any]], inspected: list[dict[str, Any]]
) -> None:
    """Add the addresses of the networks to the list of the page."""
    by_name: dict[str, dict[str, Any]] = {}
    for item in inspected:
        if isinstance(item, dict) and item.get("Name"):
            by_name[str(item["Name"])] = item

    for network in networks:
        item = by_name.get(str(network.get("name") or ""))
        if item is None:
            continue
        config = item.get("IPAM") or {}
        if not isinstance(config, dict):
            continue
        for entry in config.get("Config") or []:
            if not isinstance(entry, dict):
                continue
            subnet = str(entry.get("Subnet") or "")
            gateway = str(entry.get("Gateway") or "")
            if ":" in subnet:
                network["ipv6"] = subnet
                network["ipv6_gateway"] = gateway
            elif subnet:
                network["ipv4"] = subnet
                network["ipv4_gateway"] = gateway


async def _docker_volumes(executor: Any) -> list[dict[str, Any]]:
    """The volumes of the host."""
    res = await executor.run_command(
        ["/usr/bin/docker", "volume", "ls", "--format", "{{json .}}"], timeout=60
    )
    if not res.ok:
        return []
    rows: list[dict[str, Any]] = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return docker_manager.parse_volume_rows(rows)


def _spec_from_request(body: ContainerCreateRequest) -> docker_manager.ContainerSpec:
    """The specification of a container, from the request of the page."""
    ports: list[docker_manager.PortMapping] = []
    for raw in body.ports:
        text = raw.strip()
        if not text:
            continue
        ports.append(docker_manager.parse_port_spec(text))
    return docker_manager.ContainerSpec(
        name=body.name.strip(),
        image=body.image.strip(),
        command=body.command.strip(),
        entrypoint=body.entrypoint.strip(),
        ports=ports,
        env={key: str(value) for key, value in body.env.items()},
        volumes=[volume.strip() for volume in body.volumes if volume.strip()],
        network=body.network.strip(),
        restart_policy=body.restart_policy or "unless-stopped",
        labels={key: str(value) for key, value in body.labels.items()},
        working_dir=body.working_dir.strip(),
        user=body.user.strip(),
        hostname=body.hostname.strip(),
        memory_limit=body.memory_limit.strip(),
        cpus=body.cpus.strip(),
        log_driver=body.log_driver.strip(),
        log_max_size=body.log_max_size.strip(),
        log_max_file=body.log_max_file.strip(),
        note=body.note.strip(),
        privileged=body.privileged,
        auto_start=body.auto_start,
    )


# Routes
@router.get("/status")
async def get_docker_status(_: User = Depends(require_permission("docker:read"))) -> dict[str, Any]:
    """Retrieve Docker daemon status, version information, system resource counts, and disk usage."""
    executor = get_node_executor()
    distro = get_distro_driver()

    # In mock mode, return rich mock data
    if getattr(executor, "use_mock", False):
        return {
            "installed": True,
            "active": True,
            "service_status": "active",
            "version": {
                "Client": {"Version": "26.1.3", "ApiVersion": "1.45"},
                "Server": {"Version": "26.1.3", "ApiVersion": "1.45", "Os": "linux", "Arch": "amd64"},
            },
            "info": {
                "Containers": 3,
                "ContainersRunning": 2,
                "ContainersPaused": 0,
                "ContainersStopped": 1,
                "Images": 4,
                "Driver": "overlay2",
                "OperatingSystem": "Ubuntu 22.04.4 LTS",
                "NCPU": 4,
                "MemTotal": 8589934592,
                "DockerRootDir": "/var/lib/docker",
            },
            "disk_usage": {
                "Images": {"TotalCount": 4, "ActiveCount": 2, "Size": 1420000000},
                "Containers": {"TotalCount": 3, "ActiveCount": 2, "Size": 45000000},
                "Volumes": {"TotalCount": 3, "ActiveCount": 2, "Size": 120000000},
                "BuildCache": {"TotalCount": 0, "ActiveCount": 0, "Size": 0},
            },
            "error": "",
        }

    # Check system service status
    svc_res = await executor.run_command(distro.build_service_control_cmd("docker", "is-active"))
    service_status = svc_res.stdout.strip() if svc_res.ok else "inactive"
    is_active = service_status == "active"

    # Check docker version
    ver_res = await executor.run_command(["/usr/bin/docker", "version", "--format", "{{json .}}"])
    installed = ver_res.returncode != 127 and "Executable not found" not in ver_res.stderr

    version_data: dict[str, Any] = {}
    if ver_res.ok and ver_res.stdout.strip():
        try:
            version_data = json.loads(ver_res.stdout.strip())
        except json.JSONDecodeError:
            version_data = {"raw": ver_res.stdout.strip()}

    info_data: dict[str, Any] = {}
    if is_active:
        inf_res = await executor.run_command(["/usr/bin/docker", "info", "--format", "{{json .}}"])
        if inf_res.ok and inf_res.stdout.strip():
            try:
                info_data = json.loads(inf_res.stdout.strip())
            except json.JSONDecodeError:
                pass

    disk_usage: dict[str, Any] = {}
    if is_active:
        df_res = await executor.run_command(["/usr/bin/docker", "system", "df", "--format", "{{json .}}"])
        if df_res.ok and df_res.stdout.strip():
            df_rows: list[dict[str, Any]] = []
            for line in df_res.stdout.splitlines():
                try:
                    df_rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
            disk_usage = {"rows": df_rows}

    err_msg = ""
    if not installed:
        err_msg = "Docker is not installed on this server."
    elif not is_active:
        err_msg = f"Docker daemon is not running (service is {service_status})."

    return {
        "installed": installed,
        "active": is_active,
        "service_status": service_status,
        "version": version_data,
        "info": info_data,
        "disk_usage": disk_usage,
        "error": err_msg,
    }


@router.post("/install")
async def install_docker(
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Install Docker Engine and Docker Compose via distro package manager and start service."""
    executor = get_node_executor()
    distro = get_distro_driver()

    if getattr(executor, "use_mock", False):
        await record_audit_event(
            db, actor=actor, request=request, permission="docker:write", action="install_docker", target_resource="docker"
        )
        await db.commit()
        return {"ok": True, "message": "Docker Engine installed and started successfully (mock)."}

    # Update package index and install docker.io and docker-compose-v2
    update_cmd = distro.build_update_pkg_cache_cmd()
    await executor.run_command(update_cmd, timeout=300)

    install_cmd = distro.build_install_package_cmd(["docker.io", "docker-compose-v2"])
    res = await executor.run_command(install_cmd, timeout=600)
    if not res.ok:
        # Fallback to docker.io alone if compose v2 package name is different
        res = await executor.run_command(distro.build_install_package_cmd(["docker.io"]), timeout=600)

    # Enable and start docker service
    await executor.run_command(distro.build_service_control_cmd("docker", "enable"))
    start_res = await executor.run_command(distro.build_service_control_cmd("docker", "start"))

    await record_audit_event(
        db, actor=actor, request=request, permission="docker:write", action="install_docker", target_resource="docker"
    )
    await db.commit()

    return {
        "ok": start_res.ok or res.ok,
        "stdout": res.stdout + "\n" + start_res.stdout,
        "stderr": res.stderr + "\n" + start_res.stderr,
        "message": "Docker installation finished." if (res.ok and start_res.ok) else "Docker installation encountered warnings.",
    }


@router.post("/service/{action}")
async def control_docker_service(
    action: str,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Control the Docker system service (start, stop, restart)."""
    if action not in {"start", "stop", "restart"}:
        raise HTTPException(status_code=400, detail="Invalid service action")
    executor = get_node_executor()
    distro = get_distro_driver()

    if getattr(executor, "use_mock", False):
        return {"ok": True, "action": action, "status": "active" if action != "stop" else "inactive"}

    cmd = distro.build_service_control_cmd("docker", action)
    res = await executor.run_command(cmd)

    status_cmd = distro.build_service_control_cmd("docker", "is-active")
    stat_res = await executor.run_command(status_cmd)
    current_status = stat_res.stdout.strip() if stat_res.ok else "inactive"

    await record_audit_event(
        db, actor=actor, request=request, permission="docker:write", action=f"docker_service_{action}", target_resource="docker"
    )
    await db.commit()
    return {"ok": res.ok, "status": current_status, "stderr": res.stderr}


@router.get("/containers")
async def list_containers(
    status: str = Query(default="all", pattern=r"^(all|running|stopped|paused)$"),
    _: User = Depends(require_permission("docker:read")),
) -> dict[str, Any]:
    """List Docker containers with parsed port mappings and live resource statistics."""
    executor = get_node_executor()

    if getattr(executor, "use_mock", False):
        mock_containers = [
            {
                "ID": "1a2b3c4d5e6f",
                "Names": "nexopanel-redis",
                "Image": "redis:7-alpine",
                "State": "running",
                "Status": "Up 3 hours",
                "Created": "3 hours ago",
                "Ports": "0.0.0.0:6379->6379/tcp",
                "parsed_ports": [{"host_port": "6379", "container_port": "6379", "protocol": "tcp", "full": "0.0.0.0:6379->6379/tcp"}],
                "cpu_perc": "0.15%",
                "mem_usage": "14.2MiB / 1GiB",
                "mem_perc": "1.38%",
                "net_io": "2.4MB / 1.8MB",
            },
            {
                "ID": "2b3c4d5e6f7a",
                "Names": "nexopanel-nginx",
                "Image": "nginx:alpine",
                "State": "running",
                "Status": "Up 5 hours",
                "Ports": "0.0.0.0:8088->80/tcp",
                "parsed_ports": [{"host_port": "8088", "container_port": "80", "protocol": "tcp", "full": "0.0.0.0:8088->80/tcp"}],
                "cpu_perc": "0.08%",
                "mem_usage": "8.5MiB / 1GiB",
                "mem_perc": "0.83%",
                "net_io": "5.4MB / 12.1MB",
            },
            {
                "ID": "3c4d5e6f7a8b",
                "Names": "app-postgres",
                "Image": "postgres:16-alpine",
                "State": "exited",
                "Status": "Exited (0) 1 hour ago",
                "Created": "2 days ago",
                "Ports": "5432/tcp",
                "parsed_ports": [{"host_port": "", "container_port": "5432", "protocol": "tcp", "full": "5432/tcp"}],
                "cpu_perc": "0%",
                "mem_usage": "0B / 0B",
                "mem_perc": "0%",
                "net_io": "0B / 0B",
            },
        ]
        if status != "all":
            mock_containers = [c for c in mock_containers if c["State"].lower() == status]
        return {"available": True, "containers": mock_containers, "error": ""}

    res = await executor.run_command(["/usr/bin/docker", "ps", "-a", "--format", "{{json .}}"])
    containers: list[dict[str, Any]] = []
    if res.ok and res.stdout.strip():
        for line in res.stdout.splitlines():
            try:
                item = json.loads(line)
                item["parsed_ports"] = _parse_container_ports(item.get("Ports"))
                # Default empty stats
                item["cpu_perc"] = "0%"
                item["mem_usage"] = "0B"
                item["mem_perc"] = "0%"
                item["net_io"] = "0B"
                containers.append(item)
            except json.JSONDecodeError:
                continue

    # Attempt to fetch live stats for running containers
    if containers:
        stats_res = await executor.run_command(["/usr/bin/docker", "stats", "--no-stream", "--format", "{{json .}}"], timeout=10)
        if stats_res.ok and stats_res.stdout.strip():
            stats_map: dict[str, dict[str, str]] = {}
            for line in stats_res.stdout.splitlines():
                try:
                    s = json.loads(line)
                    c_id = s.get("ID", "")
                    c_name = s.get("Name", "")
                    stats_map[c_id] = s
                    if c_name:
                        stats_map[c_name] = s
                except json.JSONDecodeError:
                    continue
            for c in containers:
                cid = c.get("ID", "")
                cname = c.get("Names", "")
                matched = stats_map.get(cid) or stats_map.get(cname)
                if matched:
                    c["cpu_perc"] = matched.get("CPUPerc", "0%")
                    c["mem_usage"] = matched.get("MemUsage", "0B")
                    c["mem_perc"] = matched.get("MemPerc", "0%")
                    c["net_io"] = matched.get("NetIO", "0B")

    if status != "all":
        containers = [c for c in containers if c.get("State", "").lower() == status]

    return {"available": res.ok, "containers": containers, "error": res.stderr if not res.ok else ""}


@router.get("/overview")
async def get_docker_overview(
    _: User = Depends(require_permission("docker:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """The resource overview of the Docker module.

    The page shows this overview above every tab: the objects of the host,
    the space they use and the registries the panel knows.
    """
    executor = get_node_executor()
    if getattr(executor, "use_mock", False):
        return {
            "available": True,
            "containers": 0,
            "containers_running": 0,
            "compose_projects": 0,
            "images": 0,
            "networks": 3,
            "volumes": 0,
            "registries": 1,
            "space": {"images": 0, "containers": 0, "volumes": 0, "build_cache": 0},
            "space_text": {"images": "0B", "containers": "0B", "volumes": "0B"},
        }

    containers = await _docker_containers(executor)
    images = await _docker_images(executor)
    networks = await _docker_networks(executor)
    volumes = await _docker_volumes(executor)
    registries = (await db.execute(select(DockerRegistry))).scalars().all()

    space: dict[str, int] = {
        "images": 0,
        "containers": 0,
        "volumes": 0,
        "build_cache": 0,
    }
    df = await executor.run_command(
        ["/usr/bin/docker", "system", "df", "--format", "{{json .}}"], timeout=60
    )
    if df.ok and df.stdout.strip():
        rows: list[dict[str, Any]] = []
        for line in df.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                rows.append(item)
        space = docker_manager.parse_system_df(rows)

    projects = _compose_projects(containers)
    return {
        "available": True,
        "containers": len(containers),
        "containers_running": sum(1 for c in containers if c.get("state") == "running"),
        "compose_projects": len(projects),
        "images": len(images),
        "networks": len(networks),
        "volumes": len(volumes),
        "registries": len(registries),
        "space": space,
        "space_text": {
            "images": _human_size(space.get("images", 0)),
            "containers": _human_size(space.get("containers", 0)),
            "volumes": _human_size(space.get("volumes", 0)),
            "build_cache": _human_size(space.get("build_cache", 0)),
        },
    }


def _human_size(size: int) -> str:
    """A size as the page shows it."""
    value = float(size or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)}{unit}"
            return f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}TB"


def _compose_projects(containers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The compose projects of the host.

    The daemon labels every container of a stack with the name of the project
    and the name of its service.
    """
    projects: dict[str, dict[str, Any]] = {}
    for container in containers:
        labels = container.get("labels") or {}
        if not isinstance(labels, dict):
            continue
        project = labels.get("com.docker.compose.project")
        if not project:
            continue
        entry = projects.setdefault(
            project,
            {
                "name": project,
                "services": [],
                "containers": 0,
                "running": 0,
                "working_dir": labels.get("com.docker.compose.project.working_dir", ""),
                "config_files": labels.get("com.docker.compose.project.config_files", ""),
            },
        )
        service = labels.get("com.docker.compose.service") or container.get("name", "")
        entry["services"].append(
            {
                "name": service,
                "container": container.get("name", ""),
                "state": container.get("state", ""),
                "image": container.get("image", ""),
            }
        )
        entry["containers"] += 1
        if container.get("state") == "running":
            entry["running"] += 1
    return list(projects.values())


@router.post("/containers/run")
async def run_container(
    body: ContainerRunRequest,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Deploy and start a new Docker container with port mappings, environment variables, and volume mounts."""
    if not IMAGE_REF_RE.match(body.image):
        raise HTTPException(status_code=400, detail="Invalid Docker image reference")
    if body.name and not NAME_RE.match(body.name):
        raise HTTPException(status_code=400, detail="Invalid container name (use letters, numbers, dash, underscore)")

    executor = get_node_executor()

    if getattr(executor, "use_mock", False):
        await record_audit_event(
            db, actor=actor, request=request, permission="docker:write", action="docker_run", target_resource=body.name or body.image
        )
        await db.commit()
        return {"ok": True, "container_id": "mock_new_c12345", "stdout": "mock_new_c12345", "stderr": ""}

    args: list[str] = ["/usr/bin/docker", "run", "-d"]
    if body.name:
        args.extend(["--name", body.name])
    if body.restart_policy in {"no", "always", "unless-stopped", "on-failure"}:
        args.extend(["--restart", body.restart_policy])
    if body.memory_limit and re.match(r"^\d+[bkmgBKMG]$", body.memory_limit):
        args.extend(["--memory", body.memory_limit.lower()])
    if body.network and re.match(r"^[a-zA-Z0-9_-]+$", body.network):
        args.extend(["--network", body.network])

    for p in body.ports:
        p_clean = p.strip()
        if p_clean and (PORT_SPEC_RE.match(p_clean) or re.match(r"^\d+:\d+$", p_clean)):
            args.extend(["-p", p_clean])

    for k, v in body.env.items():
        if re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", k):
            args.extend(["-e", f"{k}={v}"])

    for v in body.volumes:
        v_clean = v.strip()
        if v_clean and ":" in v_clean:
            args.extend(["-v", v_clean])

    args.append(body.image)

    if body.command.strip():
        # Append safe command tokens
        import shlex
        args.extend(shlex.split(body.command.strip()))

    res = await executor.run_command(args, timeout=120)
    await record_audit_event(
        db, actor=actor, request=request, permission="docker:write", action="docker_run", target_resource=body.name or body.image
    )
    await db.commit()

    if not res.ok:
        raise HTTPException(status_code=400, detail=res.stderr or "Failed to start container")

    return {"ok": True, "container_id": res.stdout.strip(), "stdout": res.stdout, "stderr": res.stderr}


@router.get("/containers/{container_id}/logs")
async def get_container_logs(
    container_id: str,
    tail: int = Query(default=100, ge=10, le=2000),
    timestamps: bool = Query(default=False),
    _: User = Depends(require_permission("docker:read")),
) -> dict[str, Any]:
    """Retrieve tail logs for a specific container."""
    if not CONTAINER_ID_RE.match(container_id):
        raise HTTPException(status_code=400, detail="Invalid container ID or name")

    executor = get_node_executor()

    if getattr(executor, "use_mock", False):
        mock_log_lines = [
            f"[2026-11-28 00:00:{i:02d}] Container {container_id} healthy and serving connections"
            for i in range(1, 20)
        ]
        return {"container_id": container_id, "logs": "\n".join(mock_log_lines)}

    cmd = ["/usr/bin/docker", "logs", "--tail", str(tail)]
    if timestamps:
        cmd.append("-t")
    cmd.append(container_id)

    res = await executor.run_command(cmd, timeout=30)
    logs_output = res.stdout + ("\n" + res.stderr if res.stderr else "")
    return {"container_id": container_id, "logs": logs_output, "ok": res.ok}


@router.get("/containers/{container_id}/inspect")
async def inspect_container(
    container_id: str,
    _: User = Depends(require_permission("docker:read")),
) -> dict[str, Any]:
    """Retrieve detailed low-level JSON configuration for a container."""
    if not CONTAINER_ID_RE.match(container_id):
        raise HTTPException(status_code=400, detail="Invalid container ID or name")

    executor = get_node_executor()

    if getattr(executor, "use_mock", False):
        return {
            "Id": container_id,
            "Name": f"/{container_id}",
            "State": {"Status": "running", "Running": True, "StartedAt": "2026-11-28T00:00:00Z"},
            "Config": {"Image": "redis:7-alpine", "Env": ["PATH=/usr/local/bin:/usr/bin"]},
            "NetworkSettings": {"IPAddress": "172.17.0.2", "Ports": {"6379/tcp": [{"HostPort": "6379"}]}},
        }

    res = await executor.run_command(["/usr/bin/docker", "inspect", container_id])
    if not res.ok:
        raise HTTPException(status_code=404, detail=res.stderr or "Container not found")
    try:
        data = json.loads(res.stdout)
        return data[0] if isinstance(data, list) and data else data
    except json.JSONDecodeError:
        return {"raw": res.stdout}


@router.post("/containers/{container_id}/exec")
async def exec_in_container(
    container_id: str,
    body: ContainerExecRequest,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Execute a single diagnostic or management command inside a running container."""
    if not CONTAINER_ID_RE.match(container_id):
        raise HTTPException(status_code=400, detail="Invalid container ID or name")

    executor = get_node_executor()

    if getattr(executor, "use_mock", False):
        return {"ok": True, "stdout": f"[mock-exec] Ran '{body.command}' in {container_id}\nAll systems operational.", "stderr": ""}

    import shlex
    cmd_tokens = shlex.split(body.command.strip())
    args = ["/usr/bin/docker", "exec", container_id] + cmd_tokens

    res = await executor.run_command(args, timeout=60)
    await record_audit_event(
        db, actor=actor, request=request, permission="docker:write", action="docker_exec", target_resource=container_id
    )
    await db.commit()
    return {"ok": res.ok, "stdout": res.stdout, "stderr": res.stderr, "exit_code": res.returncode}


@router.post("/containers/{container_id}/clear-logs")
async def clear_container_logs(
    container_id: str,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Empty the log file of a container.

    The daemon writes the log of a container into a file of its own, so the
    file is emptied - the container keeps running.

    The route is registered **before** the generic route of the actions of a
    container: ``/containers/{id}/clear-logs`` would otherwise be read as the
    action ``clear-logs`` and refused.
    """
    if not CONTAINER_ID_RE.match(container_id):
        raise HTTPException(status_code=400, detail="Invalid container ID or name")

    executor = get_node_executor()
    if getattr(executor, "use_mock", False):
        await record_audit_event(
            db,
            actor=actor,
            request=request,
            permission="docker:write",
            action="docker_clear_logs",
            target_resource=container_id,
        )
        await db.commit()
        return {"ok": True, "message": "The logs of the container were cleared"}

    inspect = await executor.run_command(
        ["/usr/bin/docker", "inspect", "-f", "{{.LogPath}}", container_id], timeout=60
    )
    if not inspect.ok:
        raise HTTPException(status_code=404, detail=inspect.stderr or "Container not found")
    log_path = inspect.stdout.strip()
    if not log_path or not log_path.startswith("/"):
        raise HTTPException(status_code=404, detail="The container has no log file")

    cleared = await executor.truncate_container_log(log_path)
    if not cleared.ok:
        raise HTTPException(
            status_code=400, detail=cleared.stderr or "The logs could not be cleared"
        )

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="docker:write",
        action="docker_clear_logs",
        target_resource=container_id,
    )
    await db.commit()
    return {"ok": True, "message": "The logs of the container were cleared"}


@router.post("/containers/{container_id}/action/{action}")
@router.post("/containers/{container_id}/{action}")
async def control_container(
    container_id: str,
    action: str,
    request: Request,
    force: bool = Query(default=False),
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Control a Docker container (start, stop, restart, pause, unpause, kill, rm)."""
    if not CONTAINER_ID_RE.match(container_id):
        raise HTTPException(status_code=400, detail="Invalid container ID or name")
    valid_actions = {"start", "stop", "restart", "pause", "unpause", "kill", "rm"}
    if action not in valid_actions:
        raise HTTPException(status_code=400, detail=f"Invalid docker action. Choose from {valid_actions}")

    executor = get_node_executor()

    if getattr(executor, "use_mock", False):
        await record_audit_event(
            db, actor=actor, request=request, permission="docker:write", action=f"docker_{action}", target_resource=container_id
        )
        await db.commit()
        return {"ok": True, "stdout": f"Container {container_id} {action}ed (mock)", "stderr": ""}

    cmd = ["/usr/bin/docker", action]
    if action == "rm" and force:
        cmd.append("-f")
    cmd.append(container_id)

    res = await executor.run_command(cmd, timeout=60)
    await record_audit_event(
        db, actor=actor, request=request, permission="docker:write", action=f"docker_{action}", target_resource=container_id
    )
    await db.commit()

    if not res.ok:
        raise HTTPException(status_code=400, detail=res.stderr or f"Failed to {action} container {container_id}")

    return {"ok": res.ok, "stdout": res.stdout, "stderr": res.stderr}


# Images
@router.get("/images")
async def list_images(_: User = Depends(require_permission("docker:read"))) -> dict[str, Any]:
    """List local Docker images with repository, tag, size, and creation timestamp."""
    executor = get_node_executor()

    if getattr(executor, "use_mock", False):
        return {
            "images": [
                {
                    "id": "redis7",
                    "name": "redis:7-alpine",
                    "repository": "redis",
                    "tag": "7-alpine",
                    "size": "36.2MB",
                    "size_bytes": 37986304,
                    "created": "2 weeks ago",
                    "containers": "0",
                    "shared_size": "0B",
                    "virtual_size": "36.2MB",
                    "dangling": False,
                },
                {
                    "id": "nginx1",
                    "name": "nginx:alpine",
                    "repository": "nginx",
                    "tag": "alpine",
                    "size": "23.5MB",
                    "size_bytes": 24641536,
                    "created": "3 weeks ago",
                    "containers": "1",
                    "shared_size": "0B",
                    "virtual_size": "23.5MB",
                    "dangling": False,
                },
                {
                    "id": "pg16",
                    "name": "postgres:16-alpine",
                    "repository": "postgres",
                    "tag": "16-alpine",
                    "size": "98.4MB",
                    "size_bytes": 103187200,
                    "created": "1 month ago",
                    "containers": "0",
                    "shared_size": "0B",
                    "virtual_size": "98.4MB",
                    "dangling": False,
                },
            ]
        }

    return {"images": await _docker_images(executor)}


@router.post("/images/pull")
async def pull_image(
    body: ImagePullRequest,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Pull an image from Docker Hub or a remote container registry."""
    if not IMAGE_REF_RE.match(body.image):
        raise HTTPException(status_code=400, detail="Invalid Docker image reference")

    executor = get_node_executor()

    if getattr(executor, "use_mock", False):
        await record_audit_event(
            db, actor=actor, request=request, permission="docker:write", action="docker_pull", target_resource=body.image
        )
        await db.commit()
        return {"ok": True, "stdout": f"Status: Downloaded newer image for {body.image} (mock)", "stderr": ""}

    res = await executor.run_command(["/usr/bin/docker", "pull", body.image], timeout=600)
    await record_audit_event(
        db, actor=actor, request=request, permission="docker:write", action="docker_pull", target_resource=body.image
    )
    await db.commit()

    if not res.ok:
        raise HTTPException(status_code=400, detail=res.stderr or f"Failed to pull image {body.image}")

    return {"ok": res.ok, "stdout": res.stdout, "stderr": res.stderr}


@router.delete("/images/{image_id}")
async def remove_image(
    image_id: str,
    request: Request,
    force: bool = Query(default=False),
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Remove a local Docker image."""
    if not IMAGE_REF_RE.match(image_id):
        raise HTTPException(status_code=400, detail="Invalid Docker image ID or reference")

    executor = get_node_executor()

    if getattr(executor, "use_mock", False):
        await record_audit_event(
            db, actor=actor, request=request, permission="docker:write", action="docker_rmi", target_resource=image_id
        )
        await db.commit()
        return {"ok": True, "stdout": f"Untagged: {image_id} (mock)", "stderr": ""}

    cmd = ["/usr/bin/docker", "rmi"]
    if force:
        cmd.append("-f")
    cmd.append(image_id)

    res = await executor.run_command(cmd, timeout=60)
    await record_audit_event(
        db, actor=actor, request=request, permission="docker:write", action="docker_rmi", target_resource=image_id
    )
    await db.commit()

    if not res.ok:
        raise HTTPException(status_code=400, detail=res.stderr or f"Failed to delete image {image_id}")

    return {"ok": res.ok, "stdout": res.stdout, "stderr": res.stderr}


# Volumes
@router.get("/volumes")
async def list_volumes(_: User = Depends(require_permission("docker:read"))) -> dict[str, Any]:
    """List Docker storage volumes."""
    executor = get_node_executor()

    if getattr(executor, "use_mock", False):
        return {
            "volumes": [
                {
                    "driver": "local",
                    "name": "redis_data",
                    "mountpoint": "/var/lib/docker/volumes/redis_data/_data",
                    "scope": "local",
                    "created": "2 days ago",
                    "labels": "",
                },
                {
                    "driver": "local",
                    "name": "pg_data",
                    "mountpoint": "/var/lib/docker/volumes/pg_data/_data",
                    "scope": "local",
                    "created": "3 days ago",
                    "labels": "",
                },
                {
                    "driver": "local",
                    "name": "nginx_html",
                    "mountpoint": "/var/lib/docker/volumes/nginx_html/_data",
                    "scope": "local",
                    "created": "4 days ago",
                    "labels": "",
                },
            ]
        }

    return {"volumes": await _docker_volumes(executor)}


@router.post("/volumes")
async def create_volume(
    body: VolumeCreateRequest,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Create a persistent Docker storage volume."""
    if not NAME_RE.match(body.name):
        raise HTTPException(status_code=400, detail="Invalid volume name")

    executor = get_node_executor()

    if getattr(executor, "use_mock", False):
        await record_audit_event(
            db, actor=actor, request=request, permission="docker:write", action="docker_volume_create", target_resource=body.name
        )
        await db.commit()
        return {"ok": True, "volume": body.name}

    cmd = ["/usr/bin/docker", "volume", "create", "-d", body.driver, body.name]
    res = await executor.run_command(cmd)

    await record_audit_event(
        db, actor=actor, request=request, permission="docker:write", action="docker_volume_create", target_resource=body.name
    )
    await db.commit()

    if not res.ok:
        raise HTTPException(status_code=400, detail=res.stderr or f"Failed to create volume {body.name}")

    return {"ok": res.ok, "volume": res.stdout.strip()}


@router.delete("/volumes/{name}")
async def remove_volume(
    name: str,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Remove a Docker storage volume."""
    if not NAME_RE.match(name):
        raise HTTPException(status_code=400, detail="Invalid volume name")

    executor = get_node_executor()

    if getattr(executor, "use_mock", False):
        await record_audit_event(
            db, actor=actor, request=request, permission="docker:write", action="docker_volume_rm", target_resource=name
        )
        await db.commit()
        return {"ok": True}

    res = await executor.run_command(["/usr/bin/docker", "volume", "rm", name])
    await record_audit_event(
        db, actor=actor, request=request, permission="docker:write", action="docker_volume_rm", target_resource=name
    )
    await db.commit()

    if not res.ok:
        raise HTTPException(status_code=400, detail=res.stderr or f"Failed to remove volume {name}")

    return {"ok": res.ok, "stdout": res.stdout}


# Networks
@router.get("/networks")
async def list_networks(_: User = Depends(require_permission("docker:read"))) -> dict[str, Any]:
    """List Docker virtual networks."""
    executor = get_node_executor()

    if getattr(executor, "use_mock", False):
        return {
            "networks": [
                {
                    "id": "bridge1",
                    "name": "bridge",
                    "driver": "bridge",
                    "scope": "local",
                    "ipv4": "172.17.0.0/16",
                    "ipv4_gateway": "172.17.0.1",
                    "ipv6": "",
                    "ipv6_gateway": "",
                    "tag": "",
                    "created": "2 days ago",
                    "internal": False,
                },
                {
                    "id": "host1",
                    "name": "host",
                    "driver": "host",
                    "scope": "local",
                    "ipv4": "",
                    "ipv4_gateway": "",
                    "ipv6": "",
                    "ipv6_gateway": "",
                    "tag": "",
                    "created": "2 days ago",
                    "internal": False,
                },
                {
                    "id": "nexo1",
                    "name": "nexopanel-net",
                    "driver": "bridge",
                    "scope": "local",
                    "ipv4": "172.18.0.0/16",
                    "ipv4_gateway": "172.18.0.1",
                    "ipv6": "",
                    "ipv6_gateway": "",
                    "tag": "",
                    "created": "1 day ago",
                    "internal": False,
                },
            ]
        }

    return {"networks": await _docker_networks(executor)}


@router.post("/networks")
async def create_network(
    body: NetworkCreateRequest,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Create a Docker virtual network."""
    if not NAME_RE.match(body.name):
        raise HTTPException(status_code=400, detail="Invalid network name")

    executor = get_node_executor()

    if getattr(executor, "use_mock", False):
        await record_audit_event(
            db, actor=actor, request=request, permission="docker:write", action="docker_network_create", target_resource=body.name
        )
        await db.commit()
        return {"ok": True, "network": body.name}

    cmd = ["/usr/bin/docker", "network", "create", "-d", body.driver, body.name]
    res = await executor.run_command(cmd)

    await record_audit_event(
        db, actor=actor, request=request, permission="docker:write", action="docker_network_create", target_resource=body.name
    )
    await db.commit()

    if not res.ok:
        raise HTTPException(status_code=400, detail=res.stderr or f"Failed to create network {body.name}")

    return {"ok": res.ok, "network": res.stdout.strip()}


@router.delete("/networks/{name}")
async def remove_network(
    name: str,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Remove a Docker virtual network."""
    if not NAME_RE.match(name):
        raise HTTPException(status_code=400, detail="Invalid network name")

    executor = get_node_executor()

    if getattr(executor, "use_mock", False):
        await record_audit_event(
            db, actor=actor, request=request, permission="docker:write", action="docker_network_rm", target_resource=name
        )
        await db.commit()
        return {"ok": True}

    res = await executor.run_command(["/usr/bin/docker", "network", "rm", name])
    await record_audit_event(
        db, actor=actor, request=request, permission="docker:write", action="docker_network_rm", target_resource=name
    )
    await db.commit()

    if not res.ok:
        raise HTTPException(status_code=400, detail=res.stderr or f"Failed to remove network {name}")

    return {"ok": res.ok, "stdout": res.stdout}


# System Prune
@router.post("/prune")
async def prune_system(
    body: PruneRequest,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Prune unused Docker resources (stopped containers, dangling images, unused networks, and optional volumes)."""
    executor = get_node_executor()

    if getattr(executor, "use_mock", False):
        await record_audit_event(
            db, actor=actor, request=request, permission="docker:write", action="docker_prune", target_resource="system"
        )
        await db.commit()
        return {"ok": True, "output": "Deleted Containers: 1\nTotal reclaimed space: 1.25GB (mock)"}

    cmd = ["/usr/bin/docker", "system", "prune", "-f"]
    if body.all:
        cmd.append("-a")
    if body.volumes:
        cmd.append("--volumes")

    res = await executor.run_command(cmd, timeout=180)
    await record_audit_event(
        db, actor=actor, request=request, permission="docker:write", action="docker_prune", target_resource="system"
    )
    await db.commit()

    return {"ok": res.ok, "output": res.stdout + ("\n" + res.stderr if res.stderr else "")}


# 1-Click App Templates
@router.get("/templates")
async def list_templates(_: User = Depends(require_permission("docker:read"))) -> list[dict[str, Any]]:
    """Retrieve catalog of curated ready-to-run 1-click Docker application templates."""
    return TEMPLATES_CATALOG


@router.post("/templates/deploy")
async def deploy_template(
    body: TemplateDeployRequest,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Deploy a curated 1-click template container with customizable ports, environment variables, and persistent volumes."""
    tmpl = next((t for t in TEMPLATES_CATALOG if t["id"] == body.template_id), None)
    if not tmpl:
        raise HTTPException(status_code=404, detail="Template not found")

    container_name = body.name.strip() or tmpl["default_name"]
    ports = body.ports or tmpl["default_ports"]
    env = {**tmpl["default_env"], **body.env}
    volumes = body.volumes or tmpl["default_volumes"]

    run_req = ContainerRunRequest(
        name=container_name,
        image=tmpl["image"],
        ports=ports,
        env=env,
        volumes=volumes,
        restart_policy="unless-stopped",
        command=tmpl.get("command", ""),
    )
    return await run_container(run_req, request=request, actor=actor, db=db)


# Docker Compose / Stack Deployer
@router.post("/compose/deploy")
async def deploy_compose_stack(
    body: ComposeDeployRequest,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Deploy or update a multi-container Docker Compose stack from raw YAML configuration."""
    if not NAME_RE.match(body.project_name):
        raise HTTPException(status_code=400, detail="Invalid project name (use letters, numbers, dash, underscore)")

    executor = get_node_executor()

    if getattr(executor, "use_mock", False):
        await record_audit_event(
            db, actor=actor, request=request, permission="docker:write", action="docker_compose_deploy", target_resource=body.project_name
        )
        await db.commit()
        return {"ok": True, "output": f"Creating network and starting stack for {body.project_name} (mock)", "project": body.project_name}

    stack_dir = Path(f"/var/www/compose/{body.project_name}")
    await executor.ensure_directory(str(stack_dir), owner="root", group="root", mode=0o755)

    compose_file = str(stack_dir / "docker-compose.yml")
    write_res = await executor.write_privileged_file(compose_file, body.compose_yaml, mode=0o644)
    if not write_res.ok:
        raise HTTPException(status_code=500, detail="Failed to write docker-compose.yml configuration")

    cmd = ["/usr/bin/docker", "compose", "-p", body.project_name, "-f", compose_file, "up", "-d"]
    res = await executor.run_command(cmd, timeout=300)

    await record_audit_event(
        db, actor=actor, request=request, permission="docker:write", action="docker_compose_deploy", target_resource=body.project_name
    )
    await db.commit()

    if not res.ok:
        raise HTTPException(status_code=400, detail=res.stderr or "Failed to deploy Docker Compose stack")

    return {"ok": res.ok, "output": res.stdout + ("\n" + res.stderr if res.stderr else ""), "project": body.project_name}


@router.post("/compose/down")
async def teardown_compose_stack(
    body: ComposeProjectRequest,
    request: Request,
    remove_volumes: bool = Query(default=False),
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Tear down and stop a Docker Compose stack."""
    if not NAME_RE.match(body.project_name):
        raise HTTPException(status_code=400, detail="Invalid project name")

    executor = get_node_executor()

    if getattr(executor, "use_mock", False):
        await record_audit_event(
            db, actor=actor, request=request, permission="docker:write", action="docker_compose_down", target_resource=body.project_name
        )
        await db.commit()
        return {"ok": True, "output": f"Stopping and removing stack {body.project_name} (mock)"}

    compose_file = f"/var/www/compose/{body.project_name}/docker-compose.yml"
    cmd = ["/usr/bin/docker", "compose", "-p", body.project_name, "-f", compose_file, "down"]
    if remove_volumes:
        cmd.append("--volumes")

    res = await executor.run_command(cmd, timeout=180)
    await record_audit_event(
        db, actor=actor, request=request, permission="docker:write", action="docker_compose_down", target_resource=body.project_name
    )
    await db.commit()

    return {"ok": res.ok, "output": res.stdout + ("\n" + res.stderr if res.stderr else "")}


# --- The overview of the module --------------------------------------------


@router.get("/containers/list")
async def list_containers_detailed(
    status: str = Query(default="all", pattern=r"^(all|running|stopped|paused)$"),
    _: User = Depends(require_permission("docker:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """The containers of the host, with their addresses, ports and notes.

    The list of the daemon knows the IPv4 address of a container and its
    ports; only the inspection of a container knows its IPv6 address and its
    labels.  Both are read, so the page may show the whole state.
    """
    executor = get_node_executor()
    if getattr(executor, "use_mock", False):
        listing = await list_containers(status=status, _=None)  # type: ignore[arg-type]
        return listing

    containers = await _docker_containers(executor)
    notes = (await db.execute(select(DockerContainerNote))).scalars().all()
    _merge_notes(containers, notes)
    if status != "all":
        containers = [c for c in containers if c.get("state") == status]
    return {"available": True, "containers": containers, "error": ""}


def _merge_notes(
    containers: list[dict[str, Any]], notes: list[DockerContainerNote]
) -> None:
    """The notes of the panel over the labels of the containers."""
    by_id = {note.container_id: note for note in notes if note.container_id}
    by_name = {note.name: note for note in notes if note.name}
    for container in containers:
        note = by_id.get(str(container.get("id") or ""))
        if note is None:
            note = by_name.get(str(container.get("name") or ""))
        if note is not None and note.note:
            container["note"] = note.note


@router.post("/containers", status_code=201)
async def create_container(
    body: ContainerCreateRequest,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Create a container from the specification of the page."""
    try:
        spec = _spec_from_request(body)
        args = docker_manager.build_run_args(spec)
    except DockerError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    executor = get_node_executor()
    if getattr(executor, "use_mock", False):
        await record_audit_event(
            db,
            actor=actor,
            request=request,
            permission="docker:write",
            action="docker_create",
            target_resource=spec.name or spec.image,
        )
        await db.commit()
        return {"ok": True, "container_id": "mock_container", "stdout": "mock_container", "stderr": ""}

    # The volumes of a container have to exist before it starts.
    for volume in spec.volumes:
        source, _, _target = volume.partition(":")
        source = source.strip()
        if source and not source.startswith("/") and not source.startswith("$"):
            await executor.run_command(
                ["/usr/bin/docker", "volume", "create", source], timeout=60
            )

    res = await executor.run_command(["/usr/bin/docker", *args[1:]], timeout=300)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="docker:write",
        action="docker_create",
        target_resource=spec.name or spec.image,
        after_state={"image": spec.image, "ports": [port.label for port in spec.ports]},
    )
    await db.commit()

    if not res.ok:
        raise HTTPException(status_code=400, detail=res.stderr or "Failed to create the container")
    return {"ok": True, "container_id": res.stdout.strip(), "stdout": res.stdout, "stderr": res.stderr}


class OneClickInstallRequest(BaseModel):
    """The installation of an application of the store of the page."""

    slug: str = Field(min_length=1, max_length=64)
    name: str = Field(default="", max_length=64)
    ports: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    volumes: list[str] = Field(default_factory=list)
    note: str = Field(default="", max_length=255)


@router.post("/one-click/install", status_code=201)
async def install_one_click_app(
    body: OneClickInstallRequest,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Install an application of the store of the page.

    The application of the store carries the image, the ports and the
    volumes of the application, so a click deploys a container that is ready
    to use.  The operator may change the name, the ports and the
    environment of the installation.
    """
    app = next(
        (item for item in docker_manager.ONE_CLICK_APPS if item["slug"] == body.slug),
        None,
    )
    if app is None:
        raise HTTPException(status_code=404, detail="Application not found")

    ports = [port.strip() for port in body.ports if port.strip()] or list(
        app.get("ports") or []
    )
    env = {**dict(app.get("env") or {}), **body.env}
    volumes = [volume.strip() for volume in body.volumes if volume.strip()] or list(
        app.get("volumes") or []
    )
    name = body.name.strip() or app["slug"]

    spec = docker_manager.ContainerSpec(
        name=name,
        image=str(app["image"]),
        command=str(app.get("command") or ""),
        ports=[docker_manager.parse_port_spec(port) for port in ports],
        env=env,
        volumes=volumes,
        restart_policy="unless-stopped",
        note=body.note.strip() or str(app.get("description") or "")[:255],
    )
    try:
        args = docker_manager.build_run_args(spec)
    except DockerError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    executor = get_node_executor()
    if getattr(executor, "use_mock", False):
        await record_audit_event(
            db,
            actor=actor,
            request=request,
            permission="docker:write",
            action="docker_one_click_install",
            target_resource=app["slug"],
        )
        await db.commit()
        return {"ok": True, "container_id": "mock_container", "stdout": "mock_container"}

    for volume in spec.volumes:
        source, _, _target = volume.partition(":")
        source = source.strip()
        if source and not source.startswith("/") and not source.startswith("$"):
            await executor.run_command(
                ["/usr/bin/docker", "volume", "create", source], timeout=60
            )

    res = await executor.run_command(["/usr/bin/docker", *args[1:]], timeout=600)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="docker:write",
        action="docker_one_click_install",
        target_resource=app["slug"],
        after_state={"image": spec.image, "name": spec.name},
    )
    await db.commit()

    if not res.ok:
        raise HTTPException(
            status_code=400, detail=res.stderr or "Failed to install the application"
        )
    return {"ok": True, "container_id": res.stdout.strip(), "stdout": res.stdout}


class ContainerBatchRequest(BaseModel):
    """The identifiers of a batch of containers."""

    container_ids: list[str] = Field(default_factory=list, max_length=200)
    force: bool = True


@router.post("/containers/batch-delete")
async def batch_delete_containers(
    body: ContainerBatchRequest,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Remove a batch of containers.

    Every container of the batch is removed on its own, so a container that
    refuses to go does not stop the others.
    """
    identifiers = [
        identifier.strip()
        for identifier in body.container_ids
        if identifier.strip() and CONTAINER_ID_RE.match(identifier.strip())
    ]
    if not identifiers:
        raise HTTPException(status_code=400, detail="No container was selected")

    executor = get_node_executor()
    removed: list[str] = []
    failed: list[dict[str, str]] = []

    for identifier in identifiers:
        if getattr(executor, "use_mock", False):
            removed.append(identifier)
            continue
        cmd = ["/usr/bin/docker", "rm"]
        if body.force:
            cmd.append("-f")
        cmd.append(identifier)
        res = await executor.run_command(cmd, timeout=120)
        if res.ok:
            removed.append(identifier)
        else:
            failed.append({"container": identifier, "error": res.stderr.strip()})

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="docker:write",
        action="docker_container_batch_delete",
        target_resource=f"{len(removed)} containers",
        after_state={"removed": removed, "failed": failed},
    )
    await db.commit()

    return {"ok": not failed, "removed": removed, "failed": failed}


class ImageBatchRequest(BaseModel):
    """The references of a batch of images."""

    image_ids: list[str] = Field(default_factory=list, max_length=200)
    force: bool = False


@router.post("/images/batch-delete")
async def batch_delete_images(
    body: ImageBatchRequest,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Remove a batch of local images."""
    references = [
        reference.strip()
        for reference in body.image_ids
        if reference.strip() and IMAGE_REF_RE.match(reference.strip())
    ]
    if not references:
        raise HTTPException(status_code=400, detail="No image was selected")

    executor = get_node_executor()
    removed: list[str] = []
    failed: list[dict[str, str]] = []

    for reference in references:
        if getattr(executor, "use_mock", False):
            removed.append(reference)
            continue
        cmd = ["/usr/bin/docker", "rmi"]
        if body.force:
            cmd.append("-f")
        cmd.append(reference)
        res = await executor.run_command(cmd, timeout=120)
        if res.ok:
            removed.append(reference)
        else:
            failed.append({"image": reference, "error": res.stderr.strip()})

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="docker:write",
        action="docker_image_batch_delete",
        target_resource=f"{len(removed)} images",
        after_state={"removed": removed, "failed": failed},
    )
    await db.commit()

    return {"ok": not failed, "removed": removed, "failed": failed}


class ImageBuildRequest(BaseModel):
    """The build of an image from a Dockerfile."""

    context_path: str = Field(min_length=1, max_length=512)
    dockerfile: str = Field(default="Dockerfile", max_length=255)
    tag: str = Field(min_length=1, max_length=255)
    build_args: dict[str, str] = Field(default_factory=dict)


@router.post("/images/build")
async def build_image(
    body: ImageBuildRequest,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Build an image from a Dockerfile of the host.

    The context of the build has to live inside the roots of the panel, so
    a build may never read the whole host.
    """
    if not IMAGE_REF_RE.match(body.tag):
        raise HTTPException(status_code=400, detail="Invalid name of the image")

    context = Path(body.context_path).resolve()
    allowed_roots = (Path("/var/www"), Path("/home"), Path("/srv/apps"))
    if not any(
        context == root or root in context.parents for root in allowed_roots
    ):
        raise HTTPException(
            status_code=400,
            detail="The context of the build has to live in /var/www, /home or /srv/apps",
        )
    if not context.is_dir():
        raise HTTPException(status_code=400, detail="The context of the build does not exist")

    dockerfile = body.dockerfile.strip() or "Dockerfile"
    if "/" in dockerfile or ".." in dockerfile:
        raise HTTPException(status_code=400, detail="Invalid name of the Dockerfile")

    executor = get_node_executor()
    if getattr(executor, "use_mock", False):
        await record_audit_event(
            db,
            actor=actor,
            request=request,
            permission="docker:write",
            action="docker_image_build",
            target_resource=body.tag,
        )
        await db.commit()
        return {"ok": True, "output": f"Successfully built {body.tag} (mock)"}

    cmd = ["/usr/bin/docker", "build", "-t", body.tag, "-f", str(context / dockerfile)]
    for key, value in body.build_args.items():
        if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", key):
            raise HTTPException(status_code=400, detail=f"Invalid build argument: {key}")
        cmd.extend(["--build-arg", f"{key}={value}"])
    cmd.append(str(context))

    res = await executor.docker_build(
        str(context), dockerfile, body.tag, body.build_args
    )
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="docker:write",
        action="docker_image_build",
        target_resource=body.tag,
    )
    await db.commit()

    if not res.ok:
        raise HTTPException(status_code=400, detail=res.stderr or "Failed to build the image")
    return {"ok": True, "output": res.stdout + ("\n" + res.stderr if res.stderr else "")}


class ImageImportRequest(BaseModel):
    """The import of an image from a tar archive of the host."""

    archive_path: str = Field(min_length=1, max_length=512)
    repository: str = Field(default="", max_length=128)
    tag: str = Field(default="latest", max_length=128)


@router.post("/images/import")
async def import_image(
    body: ImageImportRequest,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Import an image from a tar archive of the host.

    The archive has to live inside the roots of the panel, so an import may
    never read the whole host.
    """
    archive = Path(body.archive_path).resolve()
    allowed_roots = (Path("/var/www"), Path("/home"), Path("/srv/apps"))
    if not any(archive == root or root in archive.parents for root in allowed_roots):
        raise HTTPException(
            status_code=400,
            detail="The archive has to live in /var/www, /home or /srv/apps",
        )
    if not archive.is_file():
        raise HTTPException(status_code=400, detail="The archive does not exist")

    repository = body.repository.strip()
    if repository and not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._/-]{0,127}$", repository):
        raise HTTPException(status_code=400, detail="Invalid name of the repository")
    tag = body.tag.strip() or "latest"
    if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$", tag):
        raise HTTPException(status_code=400, detail="Invalid tag of the image")

    executor = get_node_executor()
    if getattr(executor, "use_mock", False):
        await record_audit_event(
            db,
            actor=actor,
            request=request,
            permission="docker:write",
            action="docker_image_import",
            target_resource=repository or str(archive),
        )
        await db.commit()
        return {"ok": True, "output": f"Imported {repository or archive.name} (mock)"}

    # ``docker import`` reads the archive as the root filesystem of the new
    # image; ``docker load`` reads an archive the daemon itself wrote.  The
    # panel tries the load first, because it keeps the layers of the image.
    loaded = await executor.docker_load(str(archive))
    if loaded.ok:
        await record_audit_event(
            db,
            actor=actor,
            request=request,
            permission="docker:write",
            action="docker_image_import",
            target_resource=str(archive),
        )
        await db.commit()
        return {"ok": True, "output": loaded.stdout}

    cmd = ["/usr/bin/docker", "import"]
    if repository:
        cmd.extend(["--change", "CMD [\"/bin/sh\"]"])
        cmd.append(str(archive))
        cmd.append(f"{repository}:{tag}")
    else:
        cmd.append(str(archive))
    res = await executor.run_command(cmd, timeout=600)

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="docker:write",
        action="docker_image_import",
        target_resource=repository or str(archive),
    )
    await db.commit()

    if not res.ok:
        raise HTTPException(status_code=400, detail=res.stderr or "Failed to import the image")
    return {"ok": True, "output": res.stdout + ("\n" + res.stderr if res.stderr else "")}


@router.put("/containers/{container_id}/note")
async def set_container_note(
    container_id: str,
    body: ContainerNoteRequest,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """The note of a container.

    The note is kept in the panel and merged over the label of the container:
    a label cannot be changed without recreating the container, and a
    container must not be restarted because a note was written.
    """
    if not CONTAINER_ID_RE.match(container_id):
        raise HTTPException(status_code=400, detail="Invalid container ID or name")

    executor = get_node_executor()
    name = container_id
    if not getattr(executor, "use_mock", False):
        inspect = await executor.run_command(
            ["/usr/bin/docker", "inspect", "-f", "{{.Name}}", container_id], timeout=60
        )
        if inspect.ok and inspect.stdout.strip():
            name = inspect.stdout.strip().lstrip("/")

    row = (
        await db.execute(
            select(DockerContainerNote).where(DockerContainerNote.container_id == container_id)
        )
    ).scalar_one_or_none()
    if row is None and name and name != container_id:
        row = (
            await db.execute(
                select(DockerContainerNote).where(DockerContainerNote.name == name)
            )
        ).scalar_one_or_none()
    if row is None:
        row = DockerContainerNote(container_id=container_id, name=name)
        db.add(row)
    row.container_id = container_id
    row.name = name
    row.note = body.note.strip()

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="docker:write",
        action="docker_container_note",
        target_resource=container_id,
        after_state={"note": row.note},
    )
    await db.commit()
    return {"ok": True, "note": row.note, "name": name}


@router.get("/compose")
async def list_compose_projects(
    _: User = Depends(require_permission("docker:read")),
) -> dict[str, Any]:
    """The compose projects of the host."""
    executor = get_node_executor()
    if getattr(executor, "use_mock", False):
        return {"projects": []}
    containers = await _docker_containers(executor)
    return {"projects": _compose_projects(containers)}


@router.get("/one-click")
async def list_one_click_apps(
    search: str = Query(default=""),
    category: str = Query(default=""),
    _: User = Depends(require_permission("docker:read")),
) -> dict[str, Any]:
    """The one-click applications of the page.

    The search is fuzzy: it looks at the name of the application, at its
    category and at every word of its description.
    """
    apps = docker_manager.search_one_click(search, category)
    executor = get_node_executor()
    installed: dict[str, bool] = {}
    if not getattr(executor, "use_mock", False):
        containers = await _docker_containers(executor)
        images = {str(image.get("repository") or "").lower() for image in await _docker_images(executor)}
        for app in apps:
            repository = str(app.get("image", "")).split(":")[0].lower()
            installed[app["slug"]] = bool(
                repository in images
                or any(
                    str(container.get("image", "")).split(":")[0].lower() == repository
                    for container in containers
                )
            )
    else:
        for app in apps:
            installed[app["slug"]] = False
    for app in apps:
        app["installed"] = installed.get(app["slug"], False)
    return {
        "apps": apps,
        "categories": list(docker_manager.ONE_CLICK_CATEGORIES),
    }


@router.get("/cloud-images")
async def list_cloud_images(
    search: str = Query(default=""),
    _: User = Depends(require_permission("docker:read")),
) -> dict[str, Any]:
    """The images the page offers in the cloud."""
    return {"images": docker_manager.search_cloud_images(search)}


# --- The repositories of the module ----------------------------------------


def _serialize_registry(registry: DockerRegistry) -> dict[str, Any]:
    """A registry, without its password."""
    return {
        "id": registry.id,
        "name": registry.name,
        "url": registry.url,
        "username": registry.username,
        "has_password": bool(registry.password_encrypted),
        "is_default": registry.is_default,
        "created_at": registry.created_at.isoformat() if registry.created_at else None,
    }


@router.get("/registries")
async def list_registries(
    _: User = Depends(require_permission("docker:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """The registries the panel knows."""
    rows = (
        await db.execute(select(DockerRegistry).order_by(DockerRegistry.id.desc()))
    ).scalars().all()
    return [_serialize_registry(row) for row in rows]


async def _login_to_registry(
    executor: Any, registry: DockerRegistry, password: str
) -> tuple[bool, str]:
    """Log the daemon into a registry.

    The password never reaches the argument vector of the process - it is
    written to its standard input.
    """
    args = ["/usr/bin/docker", "login", "--password-stdin"]
    if registry.username:
        args.extend(["-u", registry.username])
    args.append(registry.url)
    res = await executor.run_command(args, timeout=120, stdin=f"{password}\n")
    return res.ok, (res.stderr or res.stdout).strip()


@router.post("/registries", status_code=201)
async def create_registry(
    body: RegistryRequest,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Add a registry the daemon may pull an image from."""
    url = body.url.strip()
    if not re.match(r"^[a-zA-Z0-9._:/-]{3,255}$", url):
        raise HTTPException(status_code=400, detail="Invalid registry address")
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="The name of the registry is required")

    existing = (
        await db.execute(select(DockerRegistry).where(DockerRegistry.url == url))
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail=f"Registry [{url}] already exists")

    executor = get_node_executor()
    registry = DockerRegistry(
        name=name,
        url=url,
        username=body.username.strip(),
        password_encrypted=secret_manager.encrypt(body.password) if body.password else "",
        is_default=body.is_default,
    )
    if body.is_default:
        for other in (await db.execute(select(DockerRegistry))).scalars().all():
            other.is_default = False
    db.add(registry)
    await db.flush()

    if body.password and not getattr(executor, "use_mock", False):
        ok, message = await _login_to_registry(executor, registry, body.password)
        if not ok:
            await db.rollback()
            raise HTTPException(status_code=400, detail=message or "The registry refused the login")

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="docker:write",
        action="docker_registry_create",
        target_resource=f"docker-registry:{url}",
    )
    await db.commit()
    return _serialize_registry(registry)


@router.put("/registries/{registry_id}")
async def update_registry(
    registry_id: int,
    body: RegistryRequest,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Change a registry of the panel."""
    registry = (
        await db.execute(select(DockerRegistry).where(DockerRegistry.id == registry_id))
    ).scalar_one_or_none()
    if not registry:
        raise HTTPException(status_code=404, detail="Registry not found")

    url = body.url.strip()
    if not re.match(r"^[a-zA-Z0-9._:/-]{3,255}$", url):
        raise HTTPException(status_code=400, detail="Invalid registry address")

    executor = get_node_executor()
    if body.is_default:
        for other in (await db.execute(select(DockerRegistry))).scalars().all():
            other.is_default = other.id == registry_id

    registry.name = body.name.strip() or registry.name
    registry.url = url
    registry.username = body.username.strip()
    if body.password:
        registry.password_encrypted = secret_manager.encrypt(body.password)
        if not getattr(executor, "use_mock", False):
            ok, message = await _login_to_registry(executor, registry, body.password)
            if not ok:
                await db.rollback()
                raise HTTPException(status_code=400, detail=message or "The registry refused the login")

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="docker:write",
        action="docker_registry_update",
        target_resource=f"docker-registry:{url}",
    )
    await db.commit()
    return _serialize_registry(registry)


@router.delete("/registries/{registry_id}")
async def delete_registry(
    registry_id: int,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Remove a registry of the panel and log the daemon out of it."""
    registry = (
        await db.execute(select(DockerRegistry).where(DockerRegistry.id == registry_id))
    ).scalar_one_or_none()
    if not registry:
        raise HTTPException(status_code=404, detail="Registry not found")

    executor = get_node_executor()
    if not getattr(executor, "use_mock", False):
        await executor.run_command(
            ["/usr/bin/docker", "logout", registry.url], timeout=60
        )

    await db.delete(registry)
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="docker:write",
        action="docker_registry_delete",
        target_resource=f"docker-registry:{registry.url}",
    )
    await db.commit()
    return {"ok": True, "deleted": True}


# --- The settings of the module --------------------------------------------

DOCKER_SETTING_KEYS = (
    "docker_default_registry",
    "docker_registry_mirror",
    "docker_log_max_size",
    "docker_log_max_file",
    "docker_default_restart_policy",
)


async def _docker_settings(db: AsyncSession) -> dict[str, str]:
    """The settings of the Docker module."""
    from app.db.models import PanelSetting

    rows = (
        await db.execute(
            select(PanelSetting).where(PanelSetting.key.in_(DOCKER_SETTING_KEYS))
        )
    ).scalars().all()
    values = {row.key: row.value for row in rows}
    values.setdefault("docker_default_registry", "")
    values.setdefault("docker_registry_mirror", "")
    values.setdefault("docker_log_max_size", "10m")
    values.setdefault("docker_log_max_file", "3")
    values.setdefault("docker_default_restart_policy", "unless-stopped")
    return values


@router.get("/settings")
async def get_docker_settings(
    _: User = Depends(require_permission("docker:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """The settings of the Docker module."""
    return await _docker_settings(db)


@router.put("/settings")
async def update_docker_settings(
    body: DockerSettingsRequest,
    request: Request,
    actor: User = Depends(require_permission("docker:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Change the settings of the Docker module."""
    from app.db.models import PanelSetting

    values = {
        "docker_default_registry": body.default_registry.strip(),
        "docker_registry_mirror": body.registry_mirror.strip(),
        "docker_log_max_size": body.log_max_size.strip(),
        "docker_log_max_file": body.log_max_file.strip(),
        "docker_default_restart_policy": body.default_restart_policy.strip(),
    }
    if values["docker_log_max_size"] and not re.match(r"^\d+[bkmgBKMG]$", values["docker_log_max_size"]):
        raise HTTPException(status_code=400, detail="Invalid size of the log file")
    if values["docker_log_max_file"] and not re.match(r"^\d+$", values["docker_log_max_file"]):
        raise HTTPException(status_code=400, detail="Invalid number of log files")
    if values["docker_default_restart_policy"] not in docker_manager.RESTART_POLICIES:
        raise HTTPException(status_code=400, detail="Invalid restart rule")

    for key, value in values.items():
        row = (
            await db.execute(select(PanelSetting).where(PanelSetting.key == key))
        ).scalar_one_or_none()
        if row:
            row.value = value
        else:
            db.add(PanelSetting(key=key, value=value))

    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="docker:write",
        action="docker_settings_update",
        target_resource="docker:settings",
        after_state=values,
    )
    await db.commit()
    return values


@router.get("/logs")
async def get_docker_logs(
    lines: int = Query(default=200, ge=10, le=2000),
    _: User = Depends(require_permission("docker:read")),
) -> dict[str, Any]:
    """The log of the Docker daemon of the host."""
    executor = get_node_executor()
    if getattr(executor, "use_mock", False):
        return {"logs": "", "ok": True}
    res = await executor.run_command(
        ["/usr/bin/journalctl", "-u", "docker", "-n", str(lines), "--no-pager"],
        timeout=30,
    )
    return {
        "logs": res.stdout + ("\n" + res.stderr if res.stderr else ""),
        "ok": res.ok,
    }

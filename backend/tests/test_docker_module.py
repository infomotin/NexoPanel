"""Tests for the Docker module of the panel.

The module owns the containers, the images, the networks and the volumes of
the host, the one-click applications and the cloud images of the page.  The
tests cover the policy (the parsing and the argument vectors) and the API
that drives it.
"""
from __future__ import annotations

import json
import os
import shutil
import uuid
from pathlib import Path

import pytest
from httpx import AsyncClient

from app.api.v1 import docker as docker_module
from app.services import docker_manager
from app.services.executor import ExecutionResult


def _may_write(directory: Path) -> bool:
    """Whether the test suite may write in *directory*."""
    return os.access(directory, os.W_OK)


class _FakeExecutor:
    """An executor that answers like a host with two containers."""

    use_mock = False

    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.containers: list[dict] = [
            {
                "ID": "abc123456789",
                "Names": "web",
                "Image": "nginx:alpine",
                "Command": "nginx -g daemon",
                "State": "running",
                "Status": "Up 3 hours",
                "CreatedAt": "2026-12-12 09:44:49 +0000 UTC",
                "RunningFor": "3 hours ago",
                "Ports": "0.0.0.0:8088->80/tcp",
                "Networks": "bridge 172.17.0.2",
                "Labels": "nexopanel.note=the web server",
                "Mounts": "data",
            },
            {
                "ID": "def987654321",
                "Names": "db",
                "Image": "postgres:16-alpine",
                "Command": "postgres",
                "State": "exited",
                "Status": "Exited (0) 1 hour ago",
                "CreatedAt": "2026-12-11 09:44:49 +0000 UTC",
                "RunningFor": "2 days ago",
                "Ports": "",
                "Networks": "",
                "Labels": "",
                "Mounts": "",
            },
        ]
        self.inspection: list[dict] = [
            {
                "Id": "abc123456789",
                "Config": {"Labels": {"nexopanel.note": "the web server"}},
                "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}, "Privileged": False},
                "NetworkSettings": {
                    "Networks": {
                        "bridge": {
                            "IPAddress": "172.17.0.2",
                            "GlobalIPv6Address": "2001:db8::2",
                        }
                    }
                },
            }
        ]
        self.images: list[dict] = [
            {
                "ID": "sha256:111111111111",
                "Repository": "nginx",
                "Tag": "alpine",
                "Size": "23.5MB",
                "CreatedAt": "3 weeks ago",
                "Containers": "1",
            }
        ]
        self.networks: list[dict] = [
            {
                "ID": "net111111111",
                "Name": "bridge",
                "Driver": "bridge",
                "Scope": "local",
                "IPv4": "172.17.0.0/16",
                "Gateway": "172.17.0.1",
                "IPv6": "",
                "IPv6Gateway": "",
                "Created": "2 days ago",
            }
        ]
        self.volumes: list[dict] = [
            {
                "Driver": "local",
                "Name": "data",
                "Mountpoint": "/var/lib/docker/volumes/data/_data",
                "Scope": "local",
                "CreatedAt": "2 days ago",
                "Labels": "",
            }
        ]

    async def run_command(self, args: list[str], timeout: int = 120, **kwargs):
        self.commands.append(list(args))
        if args[:2] == ["/usr/bin/docker", "ps"]:
            payload = "\n".join(json.dumps(item) for item in self.containers)
            return ExecutionResult(returncode=0, stdout=payload, stderr="")
        if args[:2] == ["/usr/bin/docker", "inspect"]:
            if "-f" in args and "{{.LogPath}}" in args:
                return ExecutionResult(
                    returncode=0,
                    stdout="/var/lib/docker/containers/abc123456789-json.log\n",
                    stderr="",
                )
            payload = json.dumps(self.inspection)
            return ExecutionResult(returncode=0, stdout=payload, stderr="")
        if args[:3] == ["/usr/bin/docker", "network", "inspect"]:
            payload = json.dumps(
                [
                    {
                        "Name": "bridge",
                        "IPAM": {
                            "Config": [
                                {"Subnet": "172.17.0.0/16", "Gateway": "172.17.0.1"},
                                {
                                    "Subnet": "2001:db8::/64",
                                    "Gateway": "2001:db8::1",
                                },
                            ]
                        },
                    }
                ]
            )
            return ExecutionResult(returncode=0, stdout=payload, stderr="")
        if args[:2] == ["/usr/bin/docker", "images"]:
            payload = "\n".join(json.dumps(item) for item in self.images)
            return ExecutionResult(returncode=0, stdout=payload, stderr="")
        if args[:3] == ["/usr/bin/docker", "network", "ls"]:
            payload = "\n".join(json.dumps(item) for item in self.networks)
            return ExecutionResult(returncode=0, stdout=payload, stderr="")
        if args[:3] == ["/usr/bin/docker", "volume", "ls"]:
            payload = "\n".join(json.dumps(item) for item in self.volumes)
            return ExecutionResult(returncode=0, stdout=payload, stderr="")
        if args[:4] == ["/usr/bin/docker", "system", "df", "--format"]:
            payload = "\n".join(
                json.dumps(row)
                for row in (
                    {"Type": "Images", "Size": 1024},
                    {"Type": "Containers", "Size": 2048},
                    {"Type": "Local Volumes", "Size": 4096},
                    {"Type": "Build Cache", "Size": 512},
                )
            )
            return ExecutionResult(returncode=0, stdout=payload, stderr="")
        return ExecutionResult(returncode=0, stdout="", stderr="")

    async def truncate_container_log(self, path: str) -> ExecutionResult:
        self.commands.append(["truncate", path])
        return ExecutionResult(returncode=0, stdout="cleared", stderr="")

    async def docker_build(
        self,
        context_path: str,
        dockerfile: str,
        tag: str,
        build_args: dict[str, str] | None = None,
    ) -> ExecutionResult:
        self.commands.append(["build", context_path, dockerfile, tag])
        return ExecutionResult(returncode=0, stdout=f"Successfully built {tag}", stderr="")

    async def docker_load(self, archive_path: str) -> ExecutionResult:
        self.commands.append(["load", archive_path])
        return ExecutionResult(returncode=0, stdout="Loaded image", stderr="")


# --- The policy ------------------------------------------------------------


def test_a_port_mapping_is_read():
    port = docker_manager.parse_port_spec("8088:80")
    assert port.host_port == 8088
    assert port.container_port == 80
    assert port.protocol == "tcp"
    assert port.spec == "8088:80"
    assert port.label == "8088 -> 80/tcp"

    udp = docker_manager.parse_port_spec("53:53/udp")
    assert udp.protocol == "udp"
    assert udp.spec == "53:53/udp"

    with pytest.raises(docker_manager.DockerError):
        docker_manager.parse_port_spec("not-a-port")


def test_the_name_and_the_image_are_validated():
    assert docker_manager.validate_name("web-1") == "web-1"
    assert docker_manager.validate_image("nginx:alpine") == "nginx:alpine"
    for name in ("", "a", "web server", "-web"):
        with pytest.raises(docker_manager.DockerError):
            docker_manager.validate_name(name)
    for image in ("", "nginx alpine", "nginx;rm"):
        with pytest.raises(docker_manager.DockerError):
            docker_manager.validate_image(image)


def test_the_argument_vector_of_a_container_is_built():
    spec = docker_manager.ContainerSpec(
        name="web",
        image="nginx:alpine",
        command="nginx -g 'daemon off;'",
        ports=[docker_manager.parse_port_spec("8088:80")],
        env={"TZ": "UTC"},
        volumes=["data:/usr/share/nginx/html"],
        network="bridge",
        restart_policy="always",
        note="the web server",
        memory_limit="512m",
        cpus="1.5",
        log_driver="json-file",
        log_max_size="10m",
        log_max_file="3",
    )
    args = docker_manager.build_run_args(spec)
    assert args[0:3] == ["docker", "run", "-d"]
    assert "--name" in args and "web" in args
    assert args[args.index("--restart") + 1] == "always"
    assert args[args.index("-p") + 1] == "8088:80"
    assert args[args.index("-e") + 1] == "TZ=UTC"
    assert args[args.index("-v") + 1] == "data:/usr/share/nginx/html"
    assert args[args.index("--memory") + 1] == "512m"
    assert args[args.index("--cpus") + 1] == "1.5"
    assert args[args.index("--log-opt") + 1] == "max-size=10m"
    # The note belongs to the container, so it travels as a label.
    assert "nexopanel.note=the web server" in args
    # The image is the last argument before the command.
    assert args.index("nginx:alpine") < args.index("nginx")


def test_an_invalid_specification_is_refused():
    spec = docker_manager.ContainerSpec(image="nginx:alpine", restart_policy="sometimes")
    with pytest.raises(docker_manager.DockerError):
        docker_manager.build_run_args(spec)

    spec = docker_manager.ContainerSpec(image="nginx:alpine", env={"BAD KEY": "x"})
    with pytest.raises(docker_manager.DockerError):
        docker_manager.build_run_args(spec)

    spec = docker_manager.ContainerSpec(image="nginx:alpine", volumes=["relative"])
    with pytest.raises(docker_manager.DockerError):
        docker_manager.build_run_args(spec)


def test_the_containers_are_parsed():
    rows = [
        {
            "ID": "abc123456789",
            "Names": "web",
            "Image": "nginx:alpine",
            "State": "running",
            "Status": "Up 3 hours",
            "CreatedAt": "2026-12-12 09:44:49 +0000 UTC",
            "Ports": "0.0.0.0:8088->80/tcp, 443/tcp",
            "Networks": "bridge 172.17.0.2",
            "Labels": "nexopanel.note=the web server",
        }
    ]
    containers = docker_manager.parse_container_rows(rows)
    assert len(containers) == 1
    container = containers[0]
    assert container["id"] == "abc123456789"
    assert container["name"] == "web"
    assert container["state"] == "running"
    assert container["ip"] == "172.17.0.2"
    assert container["note"] == "the web server"
    assert len(container["ports"]) == 2
    assert container["ports"][0]["host_port"] == "8088"
    assert container["ports"][0]["container_port"] == "80"


def test_a_port_published_on_two_addresses_is_shown_once():
    # The daemon prints a published port once per address family.
    ports = docker_manager.parse_container_ports(
        "0.0.0.0:18099->80/tcp, [::]:18099->80/tcp"
    )
    assert len(ports) == 1
    assert ports[0]["host_port"] == "18099"
    assert ports[0]["container_port"] == "80"


def test_the_inspection_adds_the_addresses():
    rows = [
        {
            "ID": "abc123456789",
            "Names": "web",
            "Image": "nginx:alpine",
            "State": "running",
            "Networks": "bridge 172.17.0.2",
            "Labels": "",
        }
    ]
    containers = docker_manager.parse_container_rows(rows)
    inspected = [
        {
            "Id": "abc123456789",
            "Config": {"Labels": {"nexopanel.note": "from the label"}},
            "HostConfig": {"RestartPolicy": {"Name": "always"}},
            "NetworkSettings": {
                "Networks": {
                    "bridge": {
                        "IPAddress": "172.17.0.2",
                        "GlobalIPv6Address": "2001:db8::2",
                    }
                }
            },
        }
    ]
    merged = docker_manager.apply_inspection(containers, inspected)
    assert merged[0]["ipv6"] == "2001:db8::2"
    assert merged[0]["note"] == "from the label"
    assert merged[0]["restart_policy"] == "always"


def test_the_images_the_networks_and_the_volumes_are_parsed():
    images = docker_manager.parse_image_rows(
        [
            {
                "ID": "sha256:111111111111",
                "Repository": "nginx",
                "Tag": "alpine",
                "Size": "23.5MB",
                "CreatedAt": "3 weeks ago",
                "Containers": "1",
            }
        ]
    )
    assert images[0]["id"] == "111111111111"
    assert images[0]["name"] == "nginx:alpine"
    assert images[0]["containers"] == "1"

    networks = docker_manager.parse_network_rows(
        [
            {
                "ID": "net111111111",
                "Name": "bridge",
                "Driver": "bridge",
                "Scope": "local",
                "IPv4": "true",
                "Gateway": "",
                "Created": "2 days ago",
            }
        ]
    )
    # The list of the daemon knows the driver and the scope, but not the
    # addresses of a network - they come from the inspection of the network.
    assert networks[0]["driver"] == "bridge"
    assert networks[0]["scope"] == "local"
    assert networks[0]["ipv4"] == ""
    assert networks[0]["ipv4_gateway"] == ""

    volumes = docker_manager.parse_volume_rows(
        [{"Name": "data", "Driver": "local", "Mountpoint": "/var/lib/docker/volumes/data"}]
    )
    assert volumes[0]["name"] == "data"
    assert volumes[0]["driver"] == "local"


def test_the_catalogues_of_the_page():
    assert len(docker_manager.ONE_CLICK_APPS) >= 8
    names = {app["name"] for app in docker_manager.ONE_CLICK_APPS}
    assert {"WordPress", "MySQL", "NextCloud", "DeepSeek-R1"} <= names
    assert len(docker_manager.CLOUD_IMAGES) >= 10
    assert {image["name"] for image in docker_manager.CLOUD_IMAGES} >= {
        "nginx",
        "mysql",
        "redis",
    }


def test_the_search_of_the_one_click_applications_is_fuzzy():
    # The name of the application.
    assert [app["slug"] for app in docker_manager.search_one_click("wordpress")] == [
        "wordpress"
    ]
    # A word of the description.
    found = docker_manager.search_one_click("relational database")
    assert any(app["slug"] == "mysql" for app in found)
    # The category of the application.
    found = docker_manager.search_one_click("", "AI")
    assert {app["slug"] for app in found} == {"aingdesk", "deepseek-r1"}
    # Everything.
    assert len(docker_manager.search_one_click("")) == len(docker_manager.ONE_CLICK_APPS)


def test_the_search_of_the_cloud_images():
    assert [image["name"] for image in docker_manager.search_cloud_images("ngin")] == [
        "nginx"
    ]
    assert len(docker_manager.search_cloud_images("")) == len(docker_manager.CLOUD_IMAGES)


# --- The API ---------------------------------------------------------------


async def test_the_overview_reports_the_objects_of_the_host(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)

    response = await client.get("/api/v1/docker/overview", headers=admin_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["containers"] == 2
    assert body["containers_running"] == 1
    assert body["images"] == 1
    assert body["networks"] == 1
    assert body["volumes"] == 1
    assert body["space"]["images"] == 1024
    assert body["space_text"]["volumes"] == "4.0KB"


async def test_the_container_list_carries_the_addresses_and_the_notes(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)

    response = await client.get("/api/v1/docker/containers/list", headers=admin_headers)
    assert response.status_code == 200
    containers = response.json()["containers"]
    assert len(containers) == 2
    web = containers[0]
    assert web["name"] == "web"
    assert web["ip"] == "172.17.0.2"
    assert web["ipv6"] == "2001:db8::2"
    assert web["note"] == "the web server"
    assert web["ports"][0]["host_port"] == "8088"


async def test_a_container_is_created_from_the_specification(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)

    response = await client.post(
        "/api/v1/docker/containers",
        headers=admin_headers,
        json={
            "name": "web",
            "image": "nginx:alpine",
            "ports": ["8088:80"],
            "env": {"TZ": "UTC"},
            "volumes": ["data:/usr/share/nginx/html"],
            "restart_policy": "always",
            "note": "the web server",
        },
    )
    assert response.status_code == 201
    run = next(command for command in executor.commands if command[1:3] == ["run", "-d"])
    assert "--name" in run and "web" in run
    assert "8088:80" in run
    assert "nexopanel.note=the web server" in run


async def test_an_invalid_container_is_refused(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)

    response = await client.post(
        "/api/v1/docker/containers",
        headers=admin_headers,
        json={"name": "web server", "image": "nginx:alpine"},
    )
    assert response.status_code == 400


async def test_the_note_of_a_container_is_stored(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)

    response = await client.put(
        "/api/v1/docker/containers/abc123456789/note",
        headers=admin_headers,
        json={"note": "the web server"},
    )
    assert response.status_code == 200
    assert response.json()["note"] == "the web server"

    listing = await client.get("/api/v1/docker/containers/list", headers=admin_headers)
    web = next(
        item for item in listing.json()["containers"] if item["name"] == "web"
    )
    assert web["note"] == "the web server"


async def test_the_registries_are_stored_without_their_password(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)

    response = await client.post(
        "/api/v1/docker/registries",
        headers=admin_headers,
        json={
            "name": "Docker Hub",
            "url": "registry-1.docker.io",
            "username": "motin",
            "password": "SuperSecret123!",
        },
    )
    assert response.status_code == 201
    body = response.json()
    assert body["has_password"] is True
    assert "password" not in body
    assert body["username"] == "motin"

    listing = await client.get("/api/v1/docker/registries", headers=admin_headers)
    assert len(listing.json()) == 1
    assert listing.json()[0]["has_password"] is True
    assert "password" not in listing.json()[0]


async def test_a_registry_is_removed(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)

    created = await client.post(
        "/api/v1/docker/registries",
        headers=admin_headers,
        json={"name": "Docker Hub", "url": "registry-1.docker.io", "username": "motin"},
    )
    registry_id = created.json()["id"]

    deleted = await client.delete(
        f"/api/v1/docker/registries/{registry_id}", headers=admin_headers
    )
    assert deleted.status_code == 200
    listing = await client.get("/api/v1/docker/registries", headers=admin_headers)
    assert listing.json() == []


async def test_the_settings_of_the_module_are_stored(
    client: AsyncClient,
    admin_headers: dict[str, str],
):
    response = await client.put(
        "/api/v1/docker/settings",
        headers=admin_headers,
        json={
            "default_registry": "registry-1.docker.io",
            "registry_mirror": "",
            "log_max_size": "20m",
            "log_max_file": "5",
            "default_restart_policy": "always",
        },
    )
    assert response.status_code == 200
    assert response.json()["docker_log_max_size"] == "20m"

    settings = await client.get("/api/v1/docker/settings", headers=admin_headers)
    assert settings.json()["docker_default_restart_policy"] == "always"


async def test_an_invalid_setting_is_refused(
    client: AsyncClient,
    admin_headers: dict[str, str],
):
    response = await client.put(
        "/api/v1/docker/settings",
        headers=admin_headers,
        json={
            "default_registry": "",
            "registry_mirror": "",
            "log_max_size": "huge",
            "log_max_file": "5",
            "default_restart_policy": "always",
        },
    )
    assert response.status_code == 400


async def test_the_catalogues_of_the_page_are_served(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)

    one_click = await client.get("/api/v1/docker/one-click", headers=admin_headers)
    assert one_click.status_code == 200
    body = one_click.json()
    assert len(body["apps"]) == len(docker_manager.ONE_CLICK_APPS)
    assert "BuildWebsite" in body["categories"]

    cloud = await client.get("/api/v1/docker/cloud-images", headers=admin_headers)
    assert cloud.status_code == 200
    assert len(cloud.json()["images"]) == len(docker_manager.CLOUD_IMAGES)


async def test_the_compose_projects_are_read_from_the_labels(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    executor.containers = [
        {
            "ID": "abc123456789",
            "Names": "sample_stack-web-1",
            "Image": "nginx:alpine",
            "State": "running",
            "Labels": "com.docker.compose.project=sample_stack,com.docker.compose.service=web",
        }
    ]
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)

    response = await client.get("/api/v1/docker/compose", headers=admin_headers)
    assert response.status_code == 200
    projects = response.json()["projects"]
    assert len(projects) == 1
    assert projects[0]["name"] == "sample_stack"
    assert projects[0]["services"][0]["name"] == "web"


async def test_an_application_of_the_store_is_installed(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)

    response = await client.post(
        "/api/v1/docker/one-click/install",
        headers=admin_headers,
        json={"slug": "wordpress", "name": "blog", "ports": ["8088:80"]},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["ok"] is True

    run = next(command for command in executor.commands if command[1:3] == ["run", "-d"])
    assert "wordpress:latest" in run
    assert "blog" in run
    assert "8088:80" in run
    # The named volume of the application is created before the container.
    assert any(command[1:3] == ["volume", "create"] for command in executor.commands)


async def test_an_unknown_application_of_the_store_is_refused(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)

    response = await client.post(
        "/api/v1/docker/one-click/install",
        headers=admin_headers,
        json={"slug": "does-not-exist"},
    )
    assert response.status_code == 404


async def test_a_batch_of_containers_is_removed(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)

    response = await client.post(
        "/api/v1/docker/containers/batch-delete",
        headers=admin_headers,
        json={"container_ids": ["abc123456789", "def987654321"], "force": True},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert sorted(body["removed"]) == ["abc123456789", "def987654321"]
    removals = [command for command in executor.commands if command[1:2] == ["rm"]]
    assert len(removals) == 2
    assert "-f" in removals[0]


async def test_a_batch_without_a_container_is_refused(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)

    response = await client.post(
        "/api/v1/docker/containers/batch-delete",
        headers=admin_headers,
        json={"container_ids": []},
    )
    assert response.status_code == 400


async def test_a_batch_of_images_is_removed(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)

    response = await client.post(
        "/api/v1/docker/images/batch-delete",
        headers=admin_headers,
        json={"image_ids": ["nginx:alpine"], "force": True},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["removed"] == ["nginx:alpine"]
    removals = [command for command in executor.commands if command[1:2] == ["rmi"]]
    assert removals and removals[0][-1] == "nginx:alpine"


async def test_an_image_is_built_from_a_context_of_the_panel(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
    tmp_path,
):
    context = Path("/var/www") / f"nexopanel-build-test-{uuid.uuid4().hex[:8]}"
    if not _may_write(context.parent):
        pytest.skip("The tests may not write in /var/www")
    context.mkdir(parents=True)
    (context / "Dockerfile").write_text("FROM alpine:3\n")
    executor = _FakeExecutor()
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)
    try:
        response = await client.post(
            "/api/v1/docker/images/build",
            headers=admin_headers,
            json={
                "context_path": str(context),
                "dockerfile": "Dockerfile",
                "tag": "nexopanel-test:latest",
            },
        )
        assert response.status_code == 200
        assert response.json()["ok"] is True
        assert any(command[0] == "build" for command in executor.commands)
    finally:
        shutil.rmtree(context, ignore_errors=True)


async def test_a_context_outside_the_roots_of_the_panel_is_refused(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)

    response = await client.post(
        "/api/v1/docker/images/build",
        headers=admin_headers,
        json={
            "context_path": "/etc",
            "dockerfile": "Dockerfile",
            "tag": "nexopanel-test:latest",
        },
    )
    assert response.status_code == 400
    assert "context" in response.json()["detail"].lower()


async def test_an_image_is_imported_from_an_archive_of_the_panel(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    archive = Path("/var/www") / f"nexopanel-image-test-{uuid.uuid4().hex[:8]}.tar"
    if not _may_write(archive.parent):
        pytest.skip("The tests may not write in /var/www")
    archive.write_bytes(b"")
    executor = _FakeExecutor()
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)
    try:
        response = await client.post(
            "/api/v1/docker/images/import",
            headers=admin_headers,
            json={"archive_path": str(archive), "repository": "nexopanel-test", "tag": "latest"},
        )
        assert response.status_code == 200
        assert response.json()["ok"] is True
        assert any(command[0] == "load" for command in executor.commands)
    finally:
        archive.unlink(missing_ok=True)


async def test_an_archive_outside_the_roots_of_the_panel_is_refused(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)

    response = await client.post(
        "/api/v1/docker/images/import",
        headers=admin_headers,
        json={"archive_path": "/etc/passwd", "repository": "nexopanel-test"},
    )
    assert response.status_code == 400
    assert "archive" in response.json()["detail"].lower()


async def test_the_log_of_a_container_is_cleared(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)

    response = await client.post(
        "/api/v1/docker/containers/abc123456789/clear-logs",
        headers=admin_headers,
    )
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert any(command[0] == "truncate" for command in executor.commands)


async def test_the_addresses_of_the_networks_come_from_the_inspection(
    client: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch,
):
    executor = _FakeExecutor()
    monkeypatch.setattr(docker_module, "get_node_executor", lambda: executor)

    response = await client.get("/api/v1/docker/networks", headers=admin_headers)
    assert response.status_code == 200
    network = response.json()["networks"][0]
    assert network["name"] == "bridge"
    assert network["ipv4"] == "172.17.0.0/16"
    assert network["ipv4_gateway"] == "172.17.0.1"
    assert network["ipv6"] == "2001:db8::/64"
    assert network["ipv6_gateway"] == "2001:db8::1"

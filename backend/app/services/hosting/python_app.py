"""Python applications: virtual environment, environment file and systemd unit.

An application lives in its own root (``/srv/apps/<slug>``), runs under its
own Linux account and is served through a Unix socket in its own runtime
directory.  The systemd unit is a template unit (``panel-py@<slug>``), so the
per-application configuration lives in the environment file of the
application instead of in the unit itself.

The socket permissions are the delicate part: nginx runs as ``www-data`` and
must be able to connect to the socket of the application.  The panel solves
this by adding ``www-data`` to the group of the application, by creating the
runtime directory with mode ``0750`` and by letting the application create
the socket with the umask ``007`` - so the socket is reachable by the web
server and by the application, but by nobody else.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.services.executor import NodeExecutor
from app.services.hosting.spec import HostingError, PythonSpec
from app.services.hosting.templates import read_static, render, validate_slug

#: The server modes the panel can run a Python application with.
SERVER_MODES: tuple[str, ...] = ("gunicorn_wsgi", "gunicorn_asgi", "uvicorn_asgi")

#: ``module:attribute`` - the entry point of the application.
ENTRY_POINT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_.]*$")

#: The Python versions the panel may provision.
SUPPORTED_VERSIONS: tuple[str, ...] = tuple(settings.HOSTING_PYTHON_VERSIONS)
VERSION_RE = re.compile(r"^\d{1,2}\.\d{1,2}$")

#: The keys of the environment file.  The application may not use the ``APP_``
#: prefix, because the panel reserves it for its own runtime configuration.
ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
RESERVED_ENV_PREFIX = "APP_"

MAX_ENV_VALUE_BYTES = 4096

#: The unit template of the Python applications.
SERVICE_UNIT_PATH = "/etc/systemd/system/panel-py@.service"
SOCKET_UNIT_PATH = "/etc/systemd/system/panel-py@.socket"

#: The web server account that has to reach the socket of an application.
WEB_USER = "www-data"


def validate_server_mode(value: str) -> str:
    mode = (value or "").strip()
    if mode not in SERVER_MODES:
        raise HostingError(f"'{value}' is not a supported Python server mode")
    return mode


def validate_entry_point(value: str) -> str:
    entry = (value or "").strip()
    if not ENTRY_POINT_RE.match(entry):
        raise HostingError(
            "The entry point must look like 'module:attribute', for example 'app:application'"
        )
    return entry


def validate_python_version(value: str) -> str:
    version = (value or "").strip()
    if not VERSION_RE.match(version):
        raise HostingError(f"'{value}' is not a valid Python version")
    if version not in SUPPORTED_VERSIONS:
        raise HostingError(f"Python {version} is not supported by this panel")
    return version


def app_root(slug: str) -> Path:
    """The root directory of an application."""
    return Path(settings.HOSTING_APP_ROOT) / validate_slug(slug)


def venv_path(slug: str) -> Path:
    """The virtual environment of an application."""
    return app_root(slug) / "venv"


def socket_path(slug: str) -> str:
    """The Unix socket of an application."""
    return str(Path(settings.HOSTING_RUNTIME_ROOT) / validate_slug(slug) / "app.sock")


def unit_name(slug: str) -> str:
    """The systemd unit of an application."""
    return f"panel-py@{validate_slug(slug)}.service"


def socket_unit_name(slug: str) -> str:
    """The systemd socket unit of an application."""
    return f"panel-py@{validate_slug(slug)}.socket"


def dropin_directory(slug: str) -> str:
    """The systemd drop-in directory of an application."""
    return f"/etc/systemd/system/panel-py@{validate_slug(slug)}.service.d"


#: The maximum length of a Linux account name the host accepts.
MAX_ACCOUNT_LENGTH = 31


def account_name(slug: str) -> str:
    """The Linux account and group name of an application.

    The name is derived from the slug, but it is shortened with a digest when
    the slug is too long: two applications must never share an account.
    """
    base = validate_slug(slug)
    candidate = f"panel-{base}"
    if len(candidate) <= MAX_ACCOUNT_LENGTH:
        return candidate
    digest = hashlib.sha256(base.encode("utf-8")).hexdigest()[:5]
    return f"panel-{base[: MAX_ACCOUNT_LENGTH - 12]}-{digest}"


def app_user(slug: str) -> str:
    """The Linux account of an application."""
    return account_name(slug)


def app_group(slug: str) -> str:
    """The Linux group of an application."""
    return account_name(slug)


def python_binary(version: str) -> str:
    """The interpreter of a Python version."""
    return f"/usr/bin/python{validate_python_version(version)}"


def interpreter_installed(version: str) -> bool:
    """Whether the interpreter of a version is installed on the host.

    The panel only offers a version whose interpreter exists, because the
    virtual environment of an application is built with it.
    """
    try:
        return Path(python_binary(version)).is_file()
    except HostingError:
        return False


def quote_env_value(value: str) -> str:
    """Quote a value so a systemd environment file reads it back unchanged."""
    if re.fullmatch(r"[A-Za-z0-9_./+:@=-]+", value or ""):
        return value
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
    )
    return f'"{escaped}"'


def validate_env_vars(
    env_vars: dict[str, Any] | None = None, *, allow_reserved: bool = False
) -> dict[str, str]:
    """Validate the environment variables of an application.

    The prefix ``APP_`` is reserved for the parameters of the Python runtime
    of the panel.  A PHP application may use it, because the framework of the
    application - Laravel, for example - expects its own variables with that
    name.
    """
    validated: dict[str, str] = {}
    for key, value in (env_vars or {}).items():
        name = str(key).strip()
        if not ENV_KEY_RE.match(name):
            raise HostingError(f"'{key}' is not a valid environment variable name")
        if not allow_reserved and name.startswith(RESERVED_ENV_PREFIX):
            raise HostingError(
                f"'{name}' may not be used, the prefix '{RESERVED_ENV_PREFIX}' is reserved"
            )
        text = "" if value is None else str(value)
        if "\n" in text or "\r" in text or "\x00" in text:
            raise HostingError(f"The value of '{name}' contains a forbidden character")
        if len(text.encode("utf-8")) > MAX_ENV_VALUE_BYTES:
            raise HostingError(f"The value of '{name}' is too long")
        validated[name] = text
    return validated


def render_env_file(
    spec: PythonSpec,
    env_vars: dict[str, Any] | None = None,
    *,
    requirements: str = "requirements.txt",
    pyproject: bool = False,
) -> str:
    """Render the environment file of an application."""
    values = validate_env_vars(env_vars)
    lines = [
        "# Managed by NexoPanel - application " + spec.slug,
        f"APP_SLUG={spec.slug}",
        f"APP_MODE={spec.server_mode}",
        f"APP_ENTRY={spec.entry_point}",
        f"APP_SOCKET={spec.app_socket}",
        f"APP_VENV={venv_path(spec.slug)}",
        f"APP_WORKERS={spec.workers}",
        f"APP_ROOT={app_root(spec.slug)}",
        f"APP_RUNTIME_VERSION={spec.runtime_version}",
        f"APP_REQUIREMENTS={requirements}",
        f"APP_PYPROJECT={'1' if pyproject else '0'}",
        f"ROOT_PATH={spec.mount_path}",
    ]
    for key in sorted(values):
        lines.append(f"{key}={quote_env_value(values[key])}")
    return "\n".join(lines) + "\n"


def render_service_unit() -> str:
    """Render the systemd template unit of the Python applications."""
    return render("panel_py.service.j2", runner_path=settings.HOSTING_RUNNER_PATH)


def render_socket_unit() -> str:
    """Render the systemd socket unit of the Python applications."""
    return render("panel_py.socket.j2")


def render_service_dropin(spec: PythonSpec) -> str:
    """Render the per-application drop-in of the systemd template unit.

    The template unit is shared by every application, so everything that
    differs - the account, the directories and the environment file - lives in
    a drop-in next to the instance.
    """
    root = app_root(spec.slug)
    lines = [
        "[Service]",
        f"User={spec.app_user}",
        f"Group={spec.app_group}",
        f"SupplementaryGroups={WEB_USER}",
        f"WorkingDirectory={root}",
        f"EnvironmentFile=-{root}/.env",
        f"Environment=HOME={root}",
        f"ReadWritePaths={root} /run/apps/{spec.slug}",
    ]
    if spec.socket_activated:
        # The socket unit owns the runtime directory.  A service that manages
        # the directory itself would remove the socket of the application
        # every time it is restarted.
        lines.append("RuntimeDirectory=")
    return "\n".join(lines) + "\n"


def render_socket_dropin(spec: PythonSpec) -> str:
    """Render the per-application drop-in of the systemd socket unit.

    The listening socket is defined by the template unit, so the drop-in only
    carries the ownership of the socket.  A second ``ListenStream`` would
    make systemd pass two sockets to the application.
    """
    return (
        "[Socket]\n"
        f"SocketUser={spec.app_user}\n"
        f"SocketGroup={spec.app_group}\n"
        "SocketMode=0660\n"
    )


@dataclass
class StepResult:
    """The result of one provisioning step."""

    ok: bool
    message: str = ""
    stdout: str = ""
    stderr: str = ""


async def install_shared_files(executor: NodeExecutor) -> StepResult:
    """Install the runner script and the systemd template units.

    The files are owned by root and are never writable by an application.
    """
    runner = read_static("panel_py_runner.py")
    result = await executor.write_privileged_file(
        settings.HOSTING_RUNNER_PATH, runner, mode=0o755, owner="root", group="root"
    )
    if not result.ok:
        return StepResult(
            False, "The application runner could not be installed", result.stdout, result.stderr
        )

    result = await executor.write_privileged_file(
        SERVICE_UNIT_PATH, render_service_unit(), mode=0o644, owner="root", group="root"
    )
    if not result.ok:
        return StepResult(
            False, "The application unit could not be installed", result.stdout, result.stderr
        )

    result = await executor.write_privileged_file(
        SOCKET_UNIT_PATH, render_socket_unit(), mode=0o644, owner="root", group="root"
    )
    if not result.ok:
        return StepResult(
            False, "The application socket unit could not be installed", result.stdout, result.stderr
        )

    reload_result = await executor.run_command(["/bin/systemctl", "daemon-reload"], timeout=60)
    if not reload_result.ok:
        return StepResult(
            False,
            "systemd could not reload the unit files",
            reload_result.stdout,
            reload_result.stderr,
        )
    return StepResult(True, "The application units are installed")


async def ensure_account(executor: NodeExecutor, slug: str) -> StepResult:
    """Create the Linux account of an application.

    The web server account is added to the group of the application, so the
    Unix socket of the application is reachable by nginx without granting
    world permissions on the runtime directory.
    """
    result = await executor.ensure_app_user(
        app_user(slug),
        group=app_group(slug),
        home=str(app_root(slug)),
        member_groups=[WEB_USER],
    )
    if not result.ok:
        return StepResult(
            False,
            "The account of the application could not be created",
            result.stdout,
            result.stderr,
        )
    return StepResult(True, f"The account {app_user(slug)} is available")


async def ensure_directories(
    executor: NodeExecutor,
    slug: str,
    *,
    document_root: str,
    static_root: str,
) -> StepResult:
    """Create the directory layout of an application."""
    user = app_user(slug)
    group = app_group(slug)
    for path, mode in (
        (str(app_root(slug)), 0o750),
        (document_root, 0o750),
        (static_root, 0o750),
        (str(Path(settings.HOSTING_LOG_ROOT) / validate_slug(slug)), 0o750),
    ):
        result = await executor.ensure_directory(path, owner=user, group=group, mode=mode)
        if not result.ok:
            return StepResult(
                False, f"The directory {path} could not be created", result.stdout, result.stderr
            )
    return StepResult(True, "The directories of the application are available")


async def write_application_environment(
    executor: NodeExecutor,
    slug: str,
    env_vars: dict[str, Any] | None = None,
) -> StepResult:
    """Write the environment file of an application.

    The file carries the database credentials, so it is readable by the
    account of the application and by its group only.  It is the place where
    a PHP application finds the connection parameters of its database.
    """
    values = validate_env_vars(env_vars, allow_reserved=True)
    lines = ["# Managed by NexoPanel - application " + validate_slug(slug)]
    for key in sorted(values):
        lines.append(f"{key}={quote_env_value(values[key])}")
    content = "\n".join(lines) + "\n"
    result = await executor.write_privileged_file(
        str(app_root(slug) / ".env"),
        content,
        mode=0o640,
        owner=app_user(slug),
        group=app_group(slug),
    )
    if not result.ok:
        return StepResult(
            False, "The environment file could not be written", result.stdout, result.stderr
        )
    return StepResult(True, "The environment file was written")


async def write_environment(
    executor: NodeExecutor,
    spec: PythonSpec,
    env_vars: dict[str, Any] | None = None,
    *,
    requirements: str = "requirements.txt",
    pyproject: bool = False,
) -> StepResult:
    """Write the environment file of an application.

    The file carries the database credentials, so it is readable by the
    account of the application and by its group only.
    """
    content = render_env_file(
        spec, env_vars, requirements=requirements, pyproject=pyproject
    )
    result = await executor.write_privileged_file(
        str(app_root(spec.slug) / ".env"),
        content,
        mode=0o640,
        owner=spec.app_user,
        group=spec.app_group,
    )
    if not result.ok:
        return StepResult(
            False, "The environment file could not be written", result.stdout, result.stderr
        )
    return StepResult(True, "The environment file was written")


async def write_units(executor: NodeExecutor, spec: PythonSpec) -> StepResult:
    """Write the systemd drop-ins of an application."""
    dropin = dropin_directory(spec.slug)
    result = await executor.ensure_directory(dropin, owner="root", group="root", mode=0o755)
    if not result.ok:
        return StepResult(
            False, "The unit directory could not be created", result.stdout, result.stderr
        )
    result = await executor.write_privileged_file(
        f"{dropin}/10-application.conf",
        render_service_dropin(spec),
        mode=0o644,
        owner="root",
        group="root",
    )
    if not result.ok:
        return StepResult(
            False, "The unit configuration could not be written", result.stdout, result.stderr
        )
    if spec.socket_activated:
        socket_dropin = f"/etc/systemd/system/panel-py@{spec.slug}.socket.d"
        result = await executor.ensure_directory(
            socket_dropin, owner="root", group="root", mode=0o755
        )
        if not result.ok:
            return StepResult(
                False,
                "The socket unit directory could not be created",
                result.stdout,
                result.stderr,
            )
        result = await executor.write_privileged_file(
            f"{socket_dropin}/10-application.conf",
            render_socket_dropin(spec),
            mode=0o644,
            owner="root",
            group="root",
        )
        if not result.ok:
            return StepResult(
                False,
                "The socket unit configuration could not be written",
                result.stdout,
                result.stderr,
            )
    reload_result = await executor.run_command(["/bin/systemctl", "daemon-reload"], timeout=60)
    if not reload_result.ok:
        return StepResult(
            False,
            "systemd could not reload the unit files",
            reload_result.stdout,
            reload_result.stderr,
        )
    return StepResult(True, "The unit configuration of the application was written")


async def start_application(
    executor: NodeExecutor, slug: str, *, socket_activated: bool = False
) -> StepResult:
    """Start (or restart) the application."""
    if socket_activated:
        # The socket unit owns the socket of the application.  systemd
        # refuses to start the socket unit while its service is running, so
        # the service is stopped before the socket is recreated.
        enable_result = await executor.run_command(
            ["/bin/systemctl", "enable", socket_unit_name(slug)], timeout=120
        )
        if not enable_result.ok:
            return StepResult(
                False,
                "The application socket could not be enabled",
                enable_result.stdout,
                enable_result.stderr,
            )
        await executor.run_command(["/bin/systemctl", "stop", unit_name(slug)], timeout=120)
        socket_result = await executor.run_command(
            ["/bin/systemctl", "restart", socket_unit_name(slug)], timeout=120
        )
        if not socket_result.ok:
            return StepResult(
                False,
                "The application socket could not be started",
                socket_result.stdout,
                socket_result.stderr,
            )
    result = await executor.run_command(
        ["/bin/systemctl", "restart", unit_name(slug)], timeout=120
    )
    if not result.ok:
        return StepResult(
            False, "The application could not be started", result.stdout, result.stderr
        )
    return StepResult(True, "The application is running")


async def stop_application(
    executor: NodeExecutor, slug: str, *, socket_activated: bool = False) -> StepResult:
    """Stop the application."""
    if socket_activated:
        # The socket is closed first, so no new request reaches the
        # application while it is stopping.
        await executor.run_command(
            ["/bin/systemctl", "disable", socket_unit_name(slug)], timeout=120
        )
        await executor.run_command(
            ["/bin/systemctl", "stop", socket_unit_name(slug)], timeout=120
        )
    result = await executor.run_command(
        ["/bin/systemctl", "stop", unit_name(slug)], timeout=120
    )
    if not result.ok:
        return StepResult(False, "The application could not be stopped", result.stdout, result.stderr)
    return StepResult(True, "The application is stopped")


async def remove_application(
    executor: NodeExecutor, slug: str, *, socket_activated: bool = False
) -> StepResult:
    """Stop the application and remove its systemd instances."""
    await stop_application(executor, slug, socket_activated=socket_activated)
    if socket_activated:
        await executor.run_command(
            ["/bin/systemctl", "reset-failed", socket_unit_name(slug)], timeout=60
        )
    await executor.run_command(
        ["/bin/systemctl", "reset-failed", unit_name(slug)], timeout=60
    )
    return StepResult(True, "The application was stopped and removed from systemd")


async def service_state(executor: NodeExecutor, slug: str) -> dict[str, Any]:
    """Read the state of the systemd unit of an application."""
    result = await executor.run_command(
        ["/bin/systemctl", "is-active", unit_name(slug)], timeout=30
    )
    state = (result.stdout or "").strip().splitlines()
    active = bool(result.ok and state and state[0] == "active")
    return {
        "unit": unit_name(slug),
        "active": active,
        "state": state[0] if state else "unknown",
    }


async def create_virtualenv(
    executor: NodeExecutor,
    slug: str,
    version: str,
) -> StepResult:
    """Create the virtual environment of an application.

    The command runs under the account of the application: the interpreter
    never runs with the privileges of the panel.
    """
    result = await executor.run_as_app_user(
        [
            python_binary(version),
            "-m",
            "venv",
            "--clear",
            str(venv_path(slug)),
        ],
        user=app_user(slug),
        cwd=str(app_root(slug)),
        timeout=300,
    )
    if not result.ok:
        return StepResult(
            False,
            "The virtual environment could not be created",
            result.stdout,
            result.stderr,
        )
    return StepResult(True, f"The virtual environment uses Python {version}")


async def install_dependencies(
    executor: NodeExecutor,
    slug: str,
    version: str,
    *,
    requirements: str = "requirements.txt",
    pyproject: bool = False,
) -> StepResult:
    """Install the dependencies of an application.

    The installation runs under the account of the application, never as root:
    a dependency may execute arbitrary code while it is installed.
    """
    if requirements:
        target = str(app_root(slug) / requirements)
        command = [
            python_binary(version),
            "-m",
            "pip",
            "install",
            "--no-cache-dir",
            "--disable-pip-version-check",
            "--requirement",
            target,
        ]
    elif pyproject:
        command = [
            python_binary(version),
            "-m",
            "pip",
            "install",
            "--no-cache-dir",
            "--disable-pip-version-check",
            "--editable",
            ".",
        ]
    else:
        return StepResult(True, "The application does not declare any dependencies")

    result = await executor.run_as_app_user(
        command,
        user=app_user(slug),
        cwd=str(app_root(slug)),
        timeout=1800,
    )
    if not result.ok:
        return StepResult(
            False,
            "The dependencies of the application could not be installed",
            result.stdout,
            result.stderr,
        )
    return StepResult(True, "The dependencies of the application are installed")

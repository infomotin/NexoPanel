#!/usr/bin/python3
"""Runner for the NexoPanel Python application units (``panel-py@<slug>``).

The unit is parameterised by the instance name, which is the slug of the
application.  Everything that belongs to the individual application (entry
point, server mode, worker count, environment) is read from the application's
own environment file, which the panel generates and validates.

The runner never uses a shell: it resolves the interpreter, the entry point
and every argument itself and replaces itself with the final process.

Two modes exist:

``prepare``
    Creates the virtual environment of the application and installs its
    dependencies.  It runs as the account of the application, so a dependency
    can never be installed as root.

``run``
    Starts the WSGI/ASGI server of the application.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys

INSTANCE_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
MAX_ENV_FILE_BYTES = 256 * 1024
MAX_WORKERS = 64


def fail(message: str) -> "NoReturn":  # type: ignore[valid-type]
    sys.stderr.write(f"panel-py-runner: {message}\n")
    raise SystemExit(1)


def read_env_file(path: str) -> dict[str, str]:
    """Read a KEY=VALUE environment file without invoking a shell."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return {}
    if size > MAX_ENV_FILE_BYTES:
        fail(f"the environment file {path} is too large")
    values: dict[str, str] = {}
    try:
        with open(path, "r", encoding="utf-8", errors="strict") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export ") :].strip()
                key, separator, value = line.partition("=")
                if not separator:
                    continue
                key = key.strip()
                if not ENV_KEY_RE.match(key):
                    continue
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                    value = value[1:-1]
                values[key] = value
    except OSError as exc:
        fail(f"the environment file {path} cannot be read: {exc.strerror}")
    except UnicodeDecodeError:
        fail(f"the environment file {path} is not valid UTF-8")
    return values


def run(command: list[str], *, cwd: str) -> None:
    """Run a command without a shell and fail when it does not succeed."""
    try:
        result = subprocess.run(command, cwd=cwd, check=False)
    except OSError as exc:
        fail(f"{command[0]} cannot be executed: {exc.strerror}")
    if result.returncode != 0:
        fail(f"{command[0]} failed with exit code {result.returncode}")


def interpreter_for(version: str) -> str:
    """The interpreter of the requested Python version."""
    candidates = []
    if re.fullmatch(r"\d{1,2}\.\d{1,2}", version or ""):
        candidates.append(f"/usr/bin/python{version}")
    candidates.append("/usr/bin/python3")
    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    fail("no usable Python interpreter was found")


def prepare(app_root: str, config: dict[str, str]) -> None:
    """Create the virtual environment and install the dependencies."""
    venv = config.get("APP_VENV", os.path.join(app_root, "venv"))
    python = os.path.join(venv, "bin", "python")
    if not os.path.isfile(python):
        run([interpreter_for(config.get("APP_RUNTIME_VERSION", "")), "-m", "venv", venv], cwd=app_root)

    requirements = config.get("APP_REQUIREMENTS", "requirements.txt")
    pyproject = config.get("APP_PYPROJECT", "0") == "1"
    marker = os.path.join(app_root, ".nexopanel-dependencies")
    digest = hashlib.sha256()

    sources: list[str] = []
    if requirements:
        candidate = os.path.join(app_root, requirements)
        if os.path.isfile(candidate):
            sources.append(candidate)
            with open(candidate, "rb") as handle:
                digest.update(handle.read())
    if pyproject and os.path.isfile(os.path.join(app_root, "pyproject.toml")):
        sources.append(os.path.join(app_root, "pyproject.toml"))
        with open(os.path.join(app_root, "pyproject.toml"), "rb") as handle:
            digest.update(handle.read())

    if not sources:
        return

    fingerprint = digest.hexdigest()
    previous = ""
    if os.path.isfile(marker):
        try:
            with open(marker, "r", encoding="utf-8") as handle:
                previous = handle.read().strip()
        except OSError:
            previous = ""
    if previous == fingerprint:
        return

    for source in sources:
        if source.endswith(".toml"):
            command = [python, "-m", "pip", "install", "--no-cache-dir",
                       "--disable-pip-version-check", "."]
        else:
            command = [python, "-m", "pip", "install", "--no-cache-dir",
                       "--disable-pip-version-check", "--requirement", source]
        run(command, cwd=app_root)

    try:
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write(fingerprint + "\n")
    except OSError as exc:
        fail(f"the dependency marker cannot be written: {exc.strerror}")


def socket_activation_fd() -> int | None:
    """The file descriptor of a socket that systemd passed to the process.

    A socket activated unit receives the listening socket as the first file
    descriptor.  The application server then uses that socket instead of
    creating one itself, so systemd owns the socket and its permissions.
    """
    if os.environ.get("LISTEN_PID") != str(os.getpid()):
        return None
    if os.environ.get("LISTEN_FDS") != "1":
        return None
    return 3


def build_command(app_root: str, config: dict[str, str]) -> list[str]:
    """Build the command line of the application server."""
    mode = config.get("APP_MODE", "gunicorn_wsgi")
    entry = config.get("APP_ENTRY", "")
    socket_path = config.get("APP_SOCKET", f"/run/apps/{os.path.basename(app_root)}/app.sock")
    workers = config.get("APP_WORKERS", "2")
    venv = config.get("APP_VENV", os.path.join(app_root, "venv"))

    if not entry:
        fail("the application does not define an entry point")
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_.]*$", entry):
        fail(f"invalid entry point: {entry!r}")
    if not socket_path.startswith("/run/apps/") or ".." in socket_path:
        fail(f"invalid socket path: {socket_path!r}")
    if not workers.isdigit() or not (1 <= int(workers) <= MAX_WORKERS):
        fail(f"invalid worker count: {workers!r}")

    if mode == "gunicorn_wsgi":
        return [
            os.path.join(venv, "bin", "gunicorn"),
            "--umask",
            "007",
            "--bind",
            f"unix:{socket_path}",
            "--workers",
            workers,
            "--chdir",
            app_root,
            "--access-logfile",
            "-",
            "--error-logfile",
            "-",
            entry,
        ]
    if mode == "gunicorn_asgi":
        return [
            os.path.join(venv, "bin", "gunicorn"),
            "-k",
            "uvicorn.workers.UvicornWorker",
            "--umask",
            "007",
            "--bind",
            f"unix:{socket_path}",
            "--workers",
            workers,
            "--chdir",
            app_root,
            "--access-logfile",
            "-",
            "--error-logfile",
            "-",
            entry,
        ]
    if mode == "uvicorn_asgi":
        uvicorn = os.path.join(venv, "bin", "uvicorn")
        inherited = socket_activation_fd()
        if inherited is not None:
            # The socket belongs to systemd: the server uses the descriptor
            # instead of binding the path itself.
            return [
                uvicorn,
                "--fd",
                str(inherited),
                "--workers",
                workers,
                "--app-dir",
                app_root,
                entry,
            ]
        return [
            uvicorn,
            "--uds",
            socket_path,
            "--workers",
            workers,
            "--app-dir",
            app_root,
            entry,
        ]
    fail(f"unsupported server mode: {mode!r}")


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[1] not in ("prepare", "run"):
        fail("usage: panel-py-runner <prepare|run> <instance>")
    mode = argv[1]
    instance = argv[2]
    if not INSTANCE_RE.match(instance):
        fail(f"invalid instance name: {instance!r}")

    app_base = os.environ.get("NEXOPANEL_APP_ROOT", "/srv/apps").rstrip("/")
    app_root = f"{app_base}/{instance}"
    if not os.path.isdir(app_root):
        fail(f"the application root {app_root} does not exist")

    config = read_env_file(os.path.join(app_root, ".env"))

    if mode == "prepare":
        prepare(app_root, config)
        return 0

    command = build_command(app_root, config)
    binary = command[0]
    if not os.path.isfile(binary) or not os.access(binary, os.X_OK):
        fail(f"the application interpreter {binary} is missing")

    environment = dict(os.environ)
    environment.update(config)
    environment["PYTHONPATH"] = app_root + os.pathsep + environment.get("PYTHONPATH", "")
    environment["PYTHONUNBUFFERED"] = "1"
    environment["ROOT_PATH"] = config.get("ROOT_PATH", environment.get("ROOT_PATH", ""))

    # The socket is created with the permissions of the application group, so
    # the web server can reach it without world permissions.
    os.umask(0o007)
    os.chdir(app_root)
    os.execve(binary, command, environment)
    return 1  # pragma: no cover - execve does not return


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

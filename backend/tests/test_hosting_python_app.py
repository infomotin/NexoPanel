"""Tests for the Python application hosting."""
from __future__ import annotations

import os

import pytest

from app.services.executor import ExecutionResult
from app.services.hosting.python_app import (
    MAX_ACCOUNT_LENGTH,
    SERVER_MODES,
    app_group,
    app_root,
    app_user,
    render_env_file,
    render_service_dropin,
    render_service_unit,
    render_socket_dropin,
    render_socket_unit,
    socket_path,
    unit_name,
    validate_entry_point,
    validate_env_vars,
    validate_python_version,
    validate_server_mode,
)
from app.services.hosting.spec import HostingError, PythonSpec


def python_spec(**overrides) -> PythonSpec:
    values = {
        "slug": "pyapp",
        "app_user": "panel-pyapp",
        "app_group": "panel-pyapp",
        "primary_domain": "api.example.com",
        "document_root": "/srv/apps/pyapp/public",
        "static_root": "/srv/apps/pyapp/public",
        "app_socket": "/run/apps/pyapp/app.sock",
        "runtime_version": "3.12",
        "server_mode": "gunicorn_wsgi",
        "entry_point": "app:application",
        "access_log": "/var/log/panel/pyapp/access.log",
        "error_log": "/var/log/panel/pyapp/error.log",
    }
    values.update(overrides)
    return PythonSpec(**values)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("entry", ["app:application", "main:app", "project.wsgi:application"])
def test_valid_entry_points_are_accepted(entry: str):
    assert validate_entry_point(entry) == entry


@pytest.mark.parametrize(
    "entry",
    [
        "",
        "application",
        "app:",
        ":application",
        "app:application; rm -rf /",
        "app:application\nroot:x",
        "$(id):application",
        "app:application application",
    ],
)
def test_invalid_entry_points_are_rejected(entry: str):
    with pytest.raises(HostingError):
        validate_entry_point(entry)


def test_server_modes_are_restricted():
    assert validate_server_mode("gunicorn_wsgi") == "gunicorn_wsgi"
    with pytest.raises(HostingError):
        validate_server_mode("uwsgi")


def test_python_versions_are_validated():
    assert validate_python_version("3.12") == "3.12"
    with pytest.raises(HostingError):
        validate_python_version("3.7")
    with pytest.raises(HostingError):
        validate_python_version("3.12; id")


def test_environment_variables_are_validated():
    assert validate_env_vars({"SECRET_KEY": "value"}) == {"SECRET_KEY": "value"}
    with pytest.raises(HostingError):
        validate_env_vars({"APP_SLUG": "evil"})
    with pytest.raises(HostingError):
        validate_env_vars({"lower_case": "value"})
    with pytest.raises(HostingError):
        validate_env_vars({"KEY": "value\nOTHER=1"})


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
def test_paths_of_an_application():
    assert str(app_root("pyapp")) == "/srv/apps/pyapp"
    assert socket_path("pyapp") == "/run/apps/pyapp/app.sock"
    assert unit_name("pyapp") == "panel-py@pyapp.service"


def test_the_account_name_is_short_and_unique():
    assert app_user("pyapp") == "panel-pyapp"
    assert app_group("pyapp") == "panel-pyapp"
    long_slug = "a-very-long-application-slug-that-does-not-fit-into-an-account"
    assert len(app_user(long_slug)) <= MAX_ACCOUNT_LENGTH
    assert app_user(long_slug) != app_user(long_slug + "b")


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
def test_the_service_unit_protects_the_runtime_directory():
    unit = render_service_unit()
    assert "RuntimeDirectory=apps/%i" in unit
    assert "RuntimeDirectoryMode=0750" in unit
    assert "UMask=0007" in unit
    assert "ExecStart=/usr/lib/nexopanel/panel-py-runner run %i" in unit
    assert "ExecStartPre=/usr/lib/nexopanel/panel-py-runner prepare %i" in unit
    assert "NoNewPrivileges=yes" in unit
    assert "ProtectSystem=strict" in unit


def test_the_socket_unit_uses_the_runtime_directory():
    unit = render_socket_unit()
    assert "ListenStream=/run/apps/%i/app.sock" in unit
    assert "SocketMode=0660" in unit
    assert "RuntimeDirectoryMode=0750" in unit
    # The socket is created by systemd, so its permissions follow the umask
    # of the unit and never become world readable.
    assert "UMask=0007" in unit


def test_the_socket_dropin_does_not_add_a_second_socket():
    dropin = render_socket_dropin(python_spec())
    assert "SocketUser=panel-pyapp" in dropin
    assert "SocketGroup=panel-pyapp" in dropin
    assert "SocketMode=0660" in dropin
    # A second listening socket would make systemd pass two sockets to the
    # application.
    assert "ListenStream" not in dropin


def test_a_socket_activated_application_does_not_manage_the_runtime_directory():
    dropin = render_service_dropin(python_spec(socket_activated=True))
    # The socket unit owns the runtime directory.  A service that manages the
    # directory itself would remove the socket on every restart.
    assert "RuntimeDirectory=\n" in dropin


def test_an_application_with_its_own_socket_keeps_the_runtime_directory():
    dropin = render_service_dropin(python_spec())
    assert "RuntimeDirectory=" not in dropin


def test_the_runner_uses_the_socket_of_systemd():
    """A socket activated application uses the socket of systemd."""
    from app.services.hosting.templates import read_static

    runner = read_static("panel_py_runner.py")
    assert "def socket_activation_fd()" in runner
    assert '"--fd"' in runner
    assert "LISTEN_FDS" in runner
    assert "LISTEN_PID" in runner


def _load_runner():
    """Import the runner of the Python applications as a module."""
    import importlib.util

    from app.services.hosting.templates import read_static

    source = read_static("panel_py_runner.py")
    spec = importlib.util.spec_from_loader("panel_py_runner_under_test", loader=None)
    assert spec
    module = importlib.util.module_from_spec(spec)
    exec(compile(source, "panel_py_runner.py", "exec"), module.__dict__)  # noqa: S102
    return module


def _runner_config() -> dict[str, str]:
    return {
        "APP_MODE": "uvicorn_asgi",
        "APP_ENTRY": "app:app",
        "APP_SOCKET": "/run/apps/pyapp/app.sock",
        "APP_VENV": "/srv/apps/pyapp/venv",
        "APP_WORKERS": "2",
    }


def test_the_runner_binds_the_socket_of_the_application(monkeypatch):
    runner = _load_runner()
    monkeypatch.delenv("LISTEN_PID", raising=False)
    monkeypatch.delenv("LISTEN_FDS", raising=False)
    command = runner.build_command("/srv/apps/pyapp", _runner_config())
    assert "--uds" in command
    assert "/run/apps/pyapp/app.sock" in command


def test_the_runner_uses_the_socket_that_systemd_passed(monkeypatch):
    runner = _load_runner()
    monkeypatch.setenv("LISTEN_PID", str(os.getpid()))
    monkeypatch.setenv("LISTEN_FDS", "1")
    command = runner.build_command("/srv/apps/pyapp", _runner_config())
    assert "--fd" in command
    assert command[command.index("--fd") + 1] == "3"
    assert "--uds" not in command


def test_the_runner_ignores_a_socket_of_another_process(monkeypatch):
    runner = _load_runner()
    monkeypatch.setenv("LISTEN_PID", str(os.getpid() + 1))
    monkeypatch.setenv("LISTEN_FDS", "1")
    command = runner.build_command("/srv/apps/pyapp", _runner_config())
    assert "--uds" in command


def test_the_runner_refuses_an_invalid_socket_path(monkeypatch):
    runner = _load_runner()
    monkeypatch.delenv("LISTEN_PID", raising=False)
    monkeypatch.delenv("LISTEN_FDS", raising=False)
    config = _runner_config()
    config["APP_SOCKET"] = "/etc/passwd"
    with pytest.raises(SystemExit):
        runner.build_command("/srv/apps/pyapp", config)


def test_the_dropin_binds_the_application_to_its_own_account():
    dropin = render_service_dropin(python_spec())
    assert "User=panel-pyapp" in dropin
    assert "Group=panel-pyapp" in dropin
    # The web server account is a member of the group of the application, so
    # nginx can connect to the socket of the application.
    assert "SupplementaryGroups=www-data" in dropin
    assert "WorkingDirectory=/srv/apps/pyapp" in dropin
    assert "EnvironmentFile=-/srv/apps/pyapp/.env" in dropin


def test_the_environment_file_carries_the_runtime_configuration():
    content = render_env_file(python_spec(), {"SECRET_KEY": "value"})
    assert "APP_SLUG=pyapp" in content
    assert "APP_MODE=gunicorn_wsgi" in content
    assert "APP_ENTRY=app:application" in content
    assert "APP_SOCKET=/run/apps/pyapp/app.sock" in content
    assert "APP_VENV=/srv/apps/pyapp/venv" in content
    assert "ROOT_PATH=/" in content
    assert "SECRET_KEY=value" in content


def test_the_environment_file_quotes_a_value_with_spaces():
    content = render_env_file(python_spec(), {"GREETING": "hello world"})
    assert 'GREETING="hello world"' in content


def test_the_environment_file_rejects_an_injection():
    with pytest.raises(HostingError):
        render_env_file(python_spec(), {"GREETING": "hello\nEVIL=1"})


# ---------------------------------------------------------------------------
# The service state
# ---------------------------------------------------------------------------
async def test_the_service_state_is_read_from_systemd():
    class Executor:
        use_mock = True

        async def run_command(self, args, timeout=120, stdin=None, *, cwd=None, env=None):
            return ExecutionResult(returncode=0, stdout="active\n", stderr="")

    from app.services.hosting.python_app import service_state

    state = await service_state(Executor(), "pyapp")
    assert state["active"] is True
    assert state["unit"] == "panel-py@pyapp.service"


def test_the_server_modes_are_documented():
    assert set(SERVER_MODES) == {"gunicorn_wsgi", "gunicorn_asgi", "uvicorn_asgi"}

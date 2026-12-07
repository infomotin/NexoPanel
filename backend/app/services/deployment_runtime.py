"""Rootless Docker/Compose runtime used by automated application deployments.

The regular Docker Manager in NexoPanel intentionally remains a separate,
rootful administrator feature.  Automated deployments use this service, which:

* refuses the system-wide ``/var/run/docker.sock``;
* talks only to a Unix-socket rootless engine owned by the panel worker;
* executes Docker with an argument array (never a shell);
* streams stdout/stderr while retaining bounded output; and
* tears down the complete child process group on timeout.

The API worker remains unprivileged.  Privileged host integration (Nginx,
Certbot and managed database commands) is delegated separately through the
existing :mod:`app.services.executor` boundary.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import stat
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from app.core.config import settings

OutputCallback = Callable[[str, str], Awaitable[None]]

# A single log line is truncated to this many bytes before it is handed to
# the log sink. Without the bound a hostile build could emit a single
# multi-gigabyte line and exhaust the worker's memory.
_MAX_LINE_BYTES = 64 * 1024


class DeploymentRuntimeError(RuntimeError):
    """A safe, user-facing deployment runtime failure."""


#: The message the Docker CLI prints when the engine behind the socket does
#: not answer.  The socket of a stopped engine stays on the disk, so the
#: panel has to name the service that has to be started.
_ENGINE_DOWN_MARKERS = (
    "cannot connect to the docker daemon",
    "is the docker daemon running",
    "error during connect",
)


def _describe_engine_failure(detail: str) -> str:
    """Turn the output of the Docker CLI into an actionable message."""
    text = (detail or "").strip()
    lowered = text.lower()
    if any(marker in lowered for marker in _ENGINE_DOWN_MARKERS):
        return (
            "The rootless Docker engine of the panel does not answer. "
            "Start it for the panel account and run the deployment again: "
            "systemctl --user start docker.service (as the nexopanel user)"
        )
    return text or "Unable to query the Docker engine"


@dataclass
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0


@dataclass
class RuntimeCommand:
    args: list[str]
    cwd: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    timeout: int = 300


class DeploymentRuntime:
    """Interface implemented by the rootless and test runtimes."""

    async def preflight(self) -> list[str]:
        raise NotImplementedError

    async def run(
        self,
        args: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout: int = 300,
        on_output: OutputCallback | None = None,
    ) -> CommandResult:
        raise NotImplementedError

    async def compose(
        self,
        compose_file: str,
        arguments: Sequence[str],
        *,
        project_name: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout: int | None = None,
        on_output: OutputCallback | None = None,
    ) -> CommandResult:
        raise NotImplementedError


class RootlessDockerRuntime(DeploymentRuntime):
    """Execute Docker CLI commands against a rootless Unix-socket engine."""

    _ROOTFUL_SOCKETS = {"/var/run/docker.sock", "/run/docker.sock"}

    def __init__(self, binary: str | None = None) -> None:
        self.binary = binary or settings.DEPLOYMENT_DOCKER_BINARY
        self._host = self._resolve_host()

    @staticmethod
    def _resolve_host() -> str:
        configured = settings.DEPLOYMENT_DOCKER_HOST.strip()
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
        if configured:
            host = configured
        else:
            if not runtime_dir:
                raise DeploymentRuntimeError(
                    "Rootless Docker is not configured. Set NEXOPANEL_DEPLOYMENT_DOCKER_HOST "
                    "or XDG_RUNTIME_DIR for the panel user."
                )
            host = f"unix://{runtime_dir.rstrip('/')}/docker.sock"
        if not host.startswith("unix://"):
            raise DeploymentRuntimeError("Only a Unix-socket rootless Docker endpoint is permitted")
        raw_path = host.removeprefix("unix://")
        if not raw_path or ".." in Path(raw_path).parts or not Path(raw_path).is_absolute():
            raise DeploymentRuntimeError("Invalid rootless Docker socket path")
        try:
            resolved_path = Path(raw_path).resolve(strict=False)
        except OSError as exc:
            raise DeploymentRuntimeError("Invalid rootless Docker socket path") from exc
        rootful_paths = {
            Path(path).resolve(strict=False)
            for path in RootlessDockerRuntime._ROOTFUL_SOCKETS
        }
        if resolved_path in rootful_paths:
            raise DeploymentRuntimeError("Refusing to use the rootful Docker socket for deployments")
        if not configured and runtime_dir:
            try:
                resolved_path.relative_to(Path(runtime_dir).resolve(strict=False))
            except ValueError as exc:
                raise DeploymentRuntimeError(
                    "The discovered Docker socket is outside the panel user's runtime directory"
                ) from exc
        return f"unix://{resolved_path}"

    async def preflight(self) -> list[str]:
        socket_path = Path(self._host.removeprefix("unix://"))
        if not socket_path.exists():
            raise DeploymentRuntimeError(
                f"Rootless Docker socket does not exist: {socket_path}. "
                "Install and start the rootless engine for the panel user."
            )
        try:
            stat_result = socket_path.stat()
            if not stat.S_ISSOCK(stat_result.st_mode):
                raise DeploymentRuntimeError(
                    "The configured rootless Docker endpoint is not a Unix socket"
                )
            if stat_result.st_uid != os.getuid():
                raise DeploymentRuntimeError(
                    "The rootless Docker socket is not owned by the panel worker user"
                )
        except OSError as exc:
            raise DeploymentRuntimeError(f"Unable to inspect the rootless Docker socket: {exc}") from exc

        result = await self.run(
            ["info", "--format", "{{json .SecurityOptions}}"],
            timeout=30,
        )
        if not result.ok:
            # The socket of a stopped engine stays on the disk, so the
            # deployment starts the engine of the panel account and tries
            # again before it gives up.
            await self._recover_engine()
            result = await self.run(
                ["info", "--format", "{{json .SecurityOptions}}"],
                timeout=30,
            )
        if not result.ok:
            raise DeploymentRuntimeError(
                _describe_engine_failure(result.stderr or result.stdout or "")
            )
        try:
            options = json.loads(result.stdout.strip() or "[]")
        except json.JSONDecodeError:
            options = []
        if settings.DEPLOYMENT_REQUIRE_ROOTLESS_DOCKER and not any(
            "rootless" in str(option).lower() for option in options
        ):
            raise DeploymentRuntimeError(
                "The configured Docker engine is not running in rootless mode"
            )
        return [str(item) for item in options]

    async def _recover_engine(self) -> None:
        """Start the rootless engine of the panel account.

        The engine is a user service of the panel account.  The privileged
        daemon starts it, because the worker of the panel cannot reach the
        session manager of the account in every installation.
        """
        from app.services.executor import get_node_executor

        try:
            result = await get_node_executor().ensure_rootless_docker()
        except Exception as exc:  # noqa: BLE001 - the preflight reports it
            raise DeploymentRuntimeError(
                f"The rootless Docker engine could not be started: {exc}"
            ) from exc
        if not result.ok:
            detail = (result.stderr or result.stdout or "").strip()[:200]
            raise DeploymentRuntimeError(
                "The rootless Docker engine could not be started"
                + (f": {detail}" if detail else "")
            )
        # The engine needs a moment before its socket answers.
        for _ in range(20):
            await asyncio.sleep(0.5)
            probe = await self.run(
                ["info", "--format", "{{json .SecurityOptions}}"],
                timeout=15,
            )
            if probe.ok:
                return

    async def run(
        self,
        args: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout: int = 300,
        on_output: OutputCallback | None = None,
    ) -> CommandResult:
        argv = [self.binary, *[str(arg) for arg in args]]
        if not Path(self.binary).is_file():
            raise DeploymentRuntimeError(f"Docker CLI is not installed: {self.binary}")
        return await self._execute(
            argv,
            cwd=cwd,
            env=env,
            timeout=timeout,
            on_output=on_output,
        )

    async def compose(
        self,
        compose_file: str,
        arguments: Sequence[str],
        *,
        project_name: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout: int | None = None,
        on_output: OutputCallback | None = None,
    ) -> CommandResult:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,62}", project_name):
            raise DeploymentRuntimeError("Invalid Docker Compose project name")
        resolved_compose = Path(compose_file).resolve()
        if not resolved_compose.is_file():
            raise DeploymentRuntimeError("Docker Compose file is missing")
        compose_args = [
            "compose",
            "--project-name",
            project_name,
            "--file",
            str(resolved_compose),
            *[str(arg) for arg in arguments],
        ]
        return await self.run(
            compose_args,
            cwd=cwd,
            env=env,
            timeout=timeout or settings.DEPLOYMENT_COMPOSE_TIMEOUT_SECONDS,
            on_output=on_output,
        )

    async def _execute(
        self,
        argv: list[str],
        *,
        cwd: str | None,
        env: dict[str, str] | None,
        timeout: int,
        on_output: OutputCallback | None,
    ) -> CommandResult:
        # Docker/Buildx otherwise fall back to ``~/.docker/config.json`` when
        # DOCKER_CONFIG is unset. That file can select a different context or
        # install a registry credential helper, so every command receives a
        # private empty configuration directory for its complete lifetime.
        with tempfile.TemporaryDirectory(prefix="nexopanel-docker-config-") as config_dir:
            return await self._execute_with_config(
                argv,
                cwd=cwd,
                env=env,
                timeout=timeout,
                on_output=on_output,
                config_dir=config_dir,
            )

    async def _execute_with_config(
        self,
        argv: list[str],
        *,
        cwd: str | None,
        env: dict[str, str] | None,
        timeout: int,
        on_output: OutputCallback | None,
        config_dir: str,
    ) -> CommandResult:
        proc_env = os.environ.copy()
        proc_env["DOCKER_HOST"] = self._host
        proc_env["DOCKER_BUILDKIT"] = "1"
        proc_env["COMPOSE_DOCKER_CLI_BUILD"] = "1"
        # Do not inherit an administrator's Docker CLI context or credential
        # helpers. The selected Unix socket is the complete trust boundary.
        proc_env["DOCKER_CONFIG"] = config_dir
        proc_env["BUILDX_CONFIG"] = str(Path(config_dir) / "buildx")
        proc_env.pop("DOCKER_CONTEXT", None)
        # A TLS-oriented environment would make the CLI ignore the pinned Unix
        # socket (or fail outright). The rootless endpoint is the only
        # permitted transport, so inherited TLS material is discarded.
        proc_env.pop("DOCKER_TLS_VERIFY", None)
        proc_env.pop("DOCKER_CERT_PATH", None)
        if env:
            for key, value in env.items():
                if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", key):
                    raise DeploymentRuntimeError(f"Invalid environment variable name: {key}")
                if "\x00" in value or "\n" in value or "\r" in value:
                    raise DeploymentRuntimeError(f"Invalid environment value for {key}")
                proc_env[key] = value

        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=cwd,
                env=proc_env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except (FileNotFoundError, PermissionError) as exc:
            raise DeploymentRuntimeError(f"Unable to start Docker: {exc}") from exc

        stdout_parts: list[str] = []
        stderr_parts: list[str] = []

        async def emit_line(
            target: list[str],
            stream_name: str,
            raw: bytes,
            *,
            truncated: bool = False,
        ) -> None:
            text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if truncated:
                text = text[:_MAX_LINE_BYTES] + " [line truncated]"
            target.append(text)
            # Keep an in-memory tail bounded even if a build emits a very
            # large log. The callback still receives every line.
            if len(target) > 2_000:
                del target[:1_000]
            if on_output is not None:
                await on_output(stream_name, text)

        async def consume(stream: asyncio.StreamReader, target: list[str], stream_name: str) -> None:
            # A build can emit an arbitrarily long line without a newline.
            # Reading with ``readline`` would buffer the complete line in
            # memory, so the reader works on bounded chunks and truncates
            # oversized lines instead.
            pending = bytearray()
            truncating = False
            while True:
                chunk = await stream.read(65_536)
                if not chunk:
                    break
                pending.extend(chunk)
                while True:
                    newline = pending.find(b"\n")
                    if newline < 0:
                        if len(pending) > _MAX_LINE_BYTES:
                            if not truncating:
                                truncating = True
                                await emit_line(
                                    target,
                                    stream_name,
                                    bytes(pending[:_MAX_LINE_BYTES]),
                                    truncated=True,
                                )
                            pending.clear()
                        break
                    line = bytes(pending[:newline])
                    del pending[: newline + 1]
                    if truncating:
                        truncating = False
                        continue
                    await emit_line(target, stream_name, line)
            if pending and not truncating:
                await emit_line(target, stream_name, bytes(pending))

        try:
            await asyncio.wait_for(
                asyncio.gather(
                    consume(proc.stdout, stdout_parts, "stdout"),
                    consume(proc.stderr, stderr_parts, "stderr"),
                ),
                timeout=timeout,
            )
            returncode = await asyncio.wait_for(proc.wait(), timeout=10)
        except TimeoutError as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
            raise DeploymentRuntimeError(f"Docker command timed out after {timeout} seconds") from exc
        except asyncio.CancelledError:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=5)
            except TimeoutError:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await proc.wait()
            raise
        except BaseException:
            # Any other failure (including an exception raised by the output
            # callback) must not leave the Docker process group running.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                await proc.wait()
            except ProcessLookupError:
                pass
            raise

        return CommandResult(
            returncode=returncode,
            stdout="\n".join(stdout_parts),
            stderr="\n".join(stderr_parts),
        )


class MockDeploymentRuntime(DeploymentRuntime):
    """Deterministic runtime used by the isolated backend test suite."""

    async def preflight(self) -> list[str]:
        return ["mock-rootless", "seccomp"]

    async def run(
        self,
        args: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout: int = 300,
        on_output: OutputCallback | None = None,
    ) -> CommandResult:
        if on_output is not None:
            await on_output("stdout", f"[mock-docker] {' '.join(str(arg) for arg in args)}")
        return CommandResult(returncode=0, stdout="[mock-docker] ok", stderr="")

    async def compose(
        self,
        compose_file: str,
        arguments: Sequence[str],
        *,
        project_name: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout: int | None = None,
        on_output: OutputCallback | None = None,
    ) -> CommandResult:
        if on_output is not None:
            await on_output("stdout", f"[mock-docker] compose {' '.join(arguments)}")
        return CommandResult(returncode=0, stdout="[mock-docker] compose ok", stderr="")


def get_deployment_runtime() -> DeploymentRuntime:
    """Return the deployment runtime without ever selecting rootful Docker."""
    from app.services.executor import get_node_executor

    executor = get_node_executor()
    if getattr(executor, "use_mock", False):
        return MockDeploymentRuntime()
    return RootlessDockerRuntime()

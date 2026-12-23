"""NodeExecutor abstraction & privilege-separated Unix socket client."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import pwd
import grp
import shutil
import stat
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.config import settings


def _account_permission_bits(info: os.stat_result, uid: int, gids: set[int]) -> int:
    """The permission bits an account has on a file."""
    if info.st_uid == uid:
        return (info.st_mode >> 6) & 0o7
    if info.st_gid in gids:
        return (info.st_mode >> 3) & 0o7
    return info.st_mode & 0o7


def _local_socket_access_report(path: str, user_name: str) -> dict[str, Any]:
    """Check whether an account may connect to a Unix socket of this host.

    This is the fallback for a development installation without the
    privileged daemon: the panel and the daemon run on the same host, so the
    accounts of the host are known here as well.
    """
    try:
        account = pwd.getpwnam(user_name)
    except KeyError:
        return {"ok": False, "detail": f"The account {user_name} does not exist"}
    gids = {account.pw_gid, *os.getgrouplist(account.pw_name, account.pw_gid)}
    target = Path(path)
    try:
        info = target.lstat()
    except OSError:
        return {"ok": False, "detail": f"The socket {path} does not exist"}
    if stat.S_ISLNK(info.st_mode):
        return {"ok": False, "detail": f"{path} is a symbolic link"}
    if not stat.S_ISSOCK(info.st_mode):
        return {"ok": False, "detail": f"{path} is not a socket"}
    for parent in target.parents:
        if parent == parent.parent:
            break
        try:
            parent_info = parent.lstat()
        except OSError:
            return {"ok": False, "detail": f"{parent} cannot be read"}
        if not stat.S_ISDIR(parent_info.st_mode):
            return {"ok": False, "detail": f"{parent} is not a directory"}
        if not _account_permission_bits(parent_info, account.pw_uid, gids) & 0o1:
            return {"ok": False, "detail": f"The account {user_name} may not enter {parent}"}
    if not _account_permission_bits(info, account.pw_uid, gids) & 0o2:
        return {
            "ok": False,
            "detail": f"The account {user_name} may not connect to {path}",
            "mode": oct(info.st_mode & 0o7777),
        }
    return {
        "ok": True,
        "detail": f"The account {user_name} may connect to {path}",
        "mode": oct(info.st_mode & 0o7777),
    }


def _copy_regular_files(source: Path, destination: Path) -> int:
    """Copy the regular files of *source* into *destination*.

    Development fallback for the privileged publish step of a source build.
    Symlinks and special files are never copied and never followed, so a
    staged tree cannot smuggle an arbitrary file into the destination.
    """
    copied = 0
    destination.mkdir(parents=True, exist_ok=True)
    for current, _dirs, files in os.walk(source, followlinks=False):
        current_path = Path(current)
        relative = current_path.relative_to(source)
        target_dir = destination / relative
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in files:
            entry = current_path / name
            if entry.is_symlink() or not entry.is_file():
                continue
            target = target_dir / name
            shutil.copyfile(entry, target, follow_symlinks=False)
            os.chmod(target, (entry.stat().st_mode & 0o777) & 0o755)
            copied += 1
    return copied


@dataclass
class ExecutionResult:
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


class NodeExecutor(ABC):
    """Node-scoped execution interface (LocalNodeExecutor now, RemoteNodeExecutor in future)."""

    def __init__(self, node_id: str = settings.LOCAL_NODE_ID) -> None:
        self.node_id = node_id

    @abstractmethod
    async def run_command(
        self,
        args: list[str],
        timeout: int = 120,
        stdin: str | None = None,
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecutionResult: ...

    @abstractmethod
    async def write_privileged_file(
        self,
        path: str,
        content: str,
        mode: int = 0o644,
        *,
        owner: str | None = None,
        group: str | None = None,
    ) -> ExecutionResult: ...

    async def run_script(
        self,
        path: str,
        script_type: str = "bash",
        user: str = "nexopanel",
        timeout: int = 300,
    ) -> ExecutionResult:
        """Execute a stored task script under *user*.

        Only the privileged daemon can change the execution account, so the
        default implementation refuses to run the script at all.
        """
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr="Running a task script under another account requires the privileged daemon",
        )

    @abstractmethod
    async def read_mail_config_file(self, path: str) -> bytes: ...

    @abstractmethod
    async def create_symlink(self, target: str, link_path: str) -> ExecutionResult: ...

    @abstractmethod
    async def remove_file(self, path: str) -> ExecutionResult: ...

    @abstractmethod
    async def remove_app_tree(self, path: str) -> ExecutionResult: ...

    @abstractmethod
    async def ensure_directory(self, path: str, owner: str = "www-data", group: str = "www-data", mode: int = 0o755) -> ExecutionResult: ...

    # --- File manager helpers (the API worker is unprivileged) -------------
    @abstractmethod
    async def write_bytes(
        self,
        path: str,
        data: bytes,
        mode: int = 0o644,
        *,
        append: bool = False,
        owner: str | None = None,
        group: str | None = None,
    ) -> ExecutionResult: ...

    @abstractmethod
    async def read_bytes(self, path: str, max_bytes: int = 32 * 1024 * 1024) -> bytes: ...

    @abstractmethod
    async def move_item(self, source: str, destination: str, *, owner: str | None = None, group: str | None = None) -> ExecutionResult: ...

    @abstractmethod
    async def copy_item(self, source: str, destination: str, *, owner: str | None = None, group: str | None = None) -> ExecutionResult: ...

    @abstractmethod
    async def chmod_item(self, path: str, mode: int) -> ExecutionResult: ...

    @abstractmethod
    async def remove_item(self, path: str) -> ExecutionResult: ...

    @abstractmethod
    async def install_file(
        self, source: str, destination: str, mode: int = 0o644, *, owner: str | None = None, group: str | None = None
    ) -> ExecutionResult: ...

    @abstractmethod
    async def install_tree(self, source: str, destination: str, *, owner: str | None = None, group: str | None = None) -> ExecutionResult: ...

    async def install_app_tree(
        self, source: str, destination: str, *, owner: str | None = None, group: str | None = None
    ) -> ExecutionResult:
        """Publish the prepared source of a hosted application.

        The tree was prepared by the unprivileged worker in a staging
        directory; only the privileged daemon may copy it into the root of an
        application.
        """
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr="Publishing an application source requires the privileged daemon",
        )

    async def grant_agent_source_access(self, path: str) -> ExecutionResult:
        """Grant the coding agent access to one managed application source.

        The privileged daemon applies a POSIX ACL for the panel account. The
        regular worker cannot change the ownership of an application tree.
        """
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr="Granting coding-agent source access requires the privileged daemon",
        )

    async def ensure_rootless_docker(self) -> ExecutionResult:
        """Start the rootless Docker engine of the panel account.

        The deployments of the panel run on a rootless engine that belongs to
        the panel account.  The engine is a user service, so only the
        privileged daemon may start it.
        """
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr="Starting the rootless engine requires the privileged daemon",
        )

    async def write_agent_env(
        self, values: dict[str, str], remove: list[str] | None = None
    ) -> ExecutionResult:
        """Update the environment file of the OpenCode agent.

        The API key of a connected provider never lands in the agent
        configuration; it is written into the agent's environment file.
        """
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr="Updating the agent environment requires the privileged daemon",
        )

    async def ensure_app_user(
        self,
        username: str,
        *,
        group: str = "",
        home: str = "",
        member_groups: list[str] | None = None,
    ) -> ExecutionResult:
        """Create the Linux account of a hosted application.

        The accounts in ``member_groups`` become members of the group of the
        application, so the web server may use the Unix socket of the
        application without world permissions.

        Only the privileged daemon may create an account; the worker itself
        runs unprivileged.
        """
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr="Creating an application account requires the privileged daemon",
        )

    async def run_as_app_user(
        self,
        args: list[str],
        *,
        user: str,
        cwd: str = "",
        timeout: int = 600,
        env: dict[str, str] | None = None,
    ) -> ExecutionResult:
        """Run an allowlisted command as the account of a hosted application.

        The command runs with the privileges of the application, never with
        the privileges of the panel.
        """
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr="Running a command as an application requires the privileged daemon",
        )

    async def read_hosting_file(self, path: str) -> bytes | None:
        """Read a file of the hosting configuration roots.

        Returns ``None`` when the file does not exist or cannot be read.
        """
        return None

    async def path_exists(self, path: str) -> bool:
        """Does a file of the hosting configuration roots exist?"""
        return False

    async def stat_path(self, path: str) -> dict[str, Any] | None:
        """The metadata of a file of the hosting configuration roots."""
        return None

    async def check_socket_access(
        self,
        path: str,
        *,
        user: str = "www-data",
    ) -> dict[str, Any] | None:
        """Whether an account of the host may connect to a Unix socket.

        The report contains the verdict (``ok``) and a human readable
        ``detail``.  ``None`` means that the host could not answer.
        """
        return None

    async def ensure_ftp_user(
        self,
        username: str,
        password: str,
        home: str,
        *,
        active: bool = True,
    ) -> ExecutionResult:
        """Create the Unix account of an FTP account.

        pure-ftpd authenticates the accounts through PAM, so an FTP account
        needs a real account with a password.  Only the privileged daemon may
        create it; the worker itself runs unprivileged.
        """
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr="Creating an FTP account requires the privileged daemon",
        )

    async def remove_ftp_user(
        self,
        username: str,
        *,
        remove_home: bool = False,
    ) -> ExecutionResult:
        """Remove the Unix account of an FTP account."""
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr="Removing an FTP account requires the privileged daemon",
        )

    async def ftp_accounts_state(self, usernames: list[str]) -> ExecutionResult:
        """The state of the Unix accounts of the FTP accounts."""
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr="Reading the FTP accounts requires the privileged daemon",
        )

    async def write_ftp_config(
        self,
        *,
        passive_min: int = 0,
        passive_max: int = 0,
        no_anonymous: bool = True,
        write_passive: bool = True,
        write_anonymous: bool = True,
    ) -> ExecutionResult:
        """Write the options of pure-ftpd that the panel manages."""
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr="Configuring the FTP daemon requires the privileged daemon",
        )

    async def ftp_config_state(self) -> ExecutionResult:
        """The options of pure-ftpd that the panel manages."""
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr="Reading the FTP configuration requires the privileged daemon",
        )

    async def ensure_ftp_tls(self) -> ExecutionResult:
        """Enable explicit TLS (FTPS) on pure-ftpd."""
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr="Enabling TLS for the FTP daemon requires the privileged daemon",
        )

    async def truncate_container_log(self, path: str) -> ExecutionResult:
        """Empty the log file of a container."""
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr="Clearing the log of a container requires the privileged daemon",
        )

    async def docker_build(
        self,
        context_path: str,
        dockerfile: str,
        tag: str,
        build_args: dict[str, str] | None = None,
    ) -> ExecutionResult:
        """Build an image from a Dockerfile of the host."""
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr="Building an image requires the privileged daemon",
        )

    async def docker_load(self, archive_path: str) -> ExecutionResult:
        """Load an image from a tar archive of the host."""
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr="Importing an image requires the privileged daemon",
        )

    async def ftp_port_redirect(self, port: int, *, previous: int = 0) -> ExecutionResult:
        """Point the port the panel advertises to the FTP daemon."""
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr="Redirecting the FTP port requires the privileged daemon",
        )

    async def write_acme_credentials(
        self, provider: str, credentials: dict[str, str]
    ) -> ExecutionResult:
        """Store the DNS provider credentials used by the ACME hook."""
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr="Storing the DNS credentials requires the privileged daemon",
        )

    async def install_source_tree(self, source: str, destination: str) -> ExecutionResult:
        """Publish a staged source build into the allowed install prefix.

        The build itself ran unprivileged; only the daemon may copy the
        staged tree into the live filesystem.
        """
        return ExecutionResult(
            returncode=126,
            stdout="",
            stderr="Publishing a source build requires the privileged daemon",
        )

    @abstractmethod
    async def list_maildir_files(self, path: str) -> list[dict[str, Any]]: ...

    @abstractmethod
    async def read_maildir_file(self, path: str, max_bytes: int = 5 * 1024 * 1024) -> bytes: ...

    @abstractmethod
    async def move_maildir_file(self, source: str, destination: str) -> ExecutionResult: ...

    @abstractmethod
    async def delete_maildir_file(self, path: str) -> ExecutionResult: ...

    @abstractmethod
    async def read_log_file(self, path: str, lines: int = 100, filter_text: str | None = None) -> ExecutionResult: ...

    @abstractmethod
    async def clear_log_file(self, path: str) -> ExecutionResult: ...

    @abstractmethod
    async def drop_caches(self) -> ExecutionResult: ...


class LocalNodeExecutor(NodeExecutor):
    """Executes privileged operations via root daemon Unix socket, or direct exec in dev/test."""

    def __init__(
        self,
        node_id: str = settings.LOCAL_NODE_ID,
        socket_path: Path | None = None,
        use_mock: bool | None = None,
    ) -> None:
        super().__init__(node_id=node_id)
        self.socket_path = socket_path or settings.DAEMON_SOCKET_PATH
        self.use_mock = settings.DAEMON_USE_MOCK_EXECUTOR if use_mock is None else use_mock

    async def _send_daemon_request(self, payload: dict[str, Any], timeout: int = 120) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="[mock-executor] ok", stderr="")

        if self.socket_path.exists():
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(self.socket_path)),
                timeout=5,
            )
            try:
                writer.write((json.dumps(payload) + "\n").encode("utf-8"))
                await writer.drain()
                raw = await asyncio.wait_for(reader.readline(), timeout=timeout)
                resp = json.loads(raw.decode("utf-8"))
                return ExecutionResult(
                    returncode=int(resp.get("returncode", 1)),
                    stdout=resp.get("stdout", ""),
                    stderr=resp.get("stderr", ""),
                )
            finally:
                writer.close()
                await writer.wait_closed()

        # Fallback to direct non-shell subprocess if running in single-user dev mode
        if payload.get("op") == "exec":
            args: list[str] = payload["args"]
            stdin_data = payload.get("stdin")
            proc_env = os.environ.copy()
            for key, value in (payload.get("env") or {}).items():
                proc_env[str(key)] = str(value)
            try:
                proc = await asyncio.create_subprocess_exec(
                    *args,
                    stdin=asyncio.subprocess.PIPE if stdin_data is not None else None,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=payload.get("cwd"),
                    env=proc_env,
                )
                out_b, err_b = await asyncio.wait_for(
                    proc.communicate(input=stdin_data.encode("utf-8") if stdin_data is not None else None),
                    timeout=timeout,
                )
                return ExecutionResult(
                    returncode=proc.returncode or 0,
                    stdout=out_b.decode("utf-8", errors="replace"),
                    stderr=err_b.decode("utf-8", errors="replace"),
                )
            except FileNotFoundError:
                return ExecutionResult(
                    returncode=127,
                    stdout="",
                    stderr=f"Executable not found: {args[0]}",
                )
            except Exception as exc:
                return ExecutionResult(
                    returncode=1,
                    stdout="",
                    stderr=str(exc),
                )
        return ExecutionResult(returncode=1, stdout="", stderr="Privileged daemon socket unavailable")

    async def run_command(
        self,
        args: list[str],
        timeout: int = 120,
        stdin: str | None = None,
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecutionResult:
        payload: dict[str, Any] = {"op": "exec", "args": args, "timeout": timeout}
        if stdin is not None:
            payload["stdin"] = stdin
        if cwd is not None:
            payload["cwd"] = cwd
        if env is not None:
            payload["env"] = env
        return await self._send_daemon_request(payload, timeout=timeout)

    async def run_script(
        self,
        path: str,
        script_type: str = "bash",
        user: str = "nexopanel",
        timeout: int = 300,
    ) -> ExecutionResult:
        """Execute a stored task script under *user* via the root daemon.

        The daemon owns the privilege drop (root / www-data / nexopanel). When
        the daemon socket is unavailable the script is executed directly by
        the current process instead - which keeps single-user development
        installs working, at the cost of the requested account being ignored.
        """
        payload: dict[str, Any] = {
            "op": "run_script",
            "path": path,
            "script_type": script_type,
            "user": user,
            "timeout": timeout,
        }
        if not self.use_mock and not self.socket_path.exists():
            return await self._run_script_locally(path, script_type, timeout)
        return await self._send_daemon_request(payload, timeout=timeout + 10)

    async def _run_script_locally(
        self,
        path: str,
        script_type: str,
        timeout: int,
    ) -> ExecutionResult:
        """Fallback execution path used when the privileged daemon is absent."""
        interpreter = "/usr/bin/python3" if script_type == "python" else "/bin/bash"
        proc_env = os.environ.copy()
        proc_env.setdefault("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
        try:
            proc = await asyncio.create_subprocess_exec(
                interpreter,
                path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=proc_env,
            )
        except FileNotFoundError:
            return ExecutionResult(
                returncode=127,
                stdout="",
                stderr=f"Interpreter not found: {interpreter}",
            )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return ExecutionResult(returncode=124, stdout="", stderr="Script timed out")
        return ExecutionResult(
            returncode=proc.returncode or 0,
            stdout=out_b.decode("utf-8", errors="replace"),
            stderr=err_b.decode("utf-8", errors="replace"),
        )

    async def write_privileged_file(
        self,
        path: str,
        content: str,
        mode: int = 0o644,
        *,
        owner: str | None = None,
        group: str | None = None,
    ) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="", stderr="")
        if not self.socket_path.exists():
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            target.chmod(mode)
            if owner or group:
                try:
                    uid = pwd.getpwnam(owner).pw_uid if owner else -1
                    gid = grp.getgrnam(group).gr_gid if group else -1
                    target.chown(uid, gid)
                except (KeyError, OSError):
                    pass
            return ExecutionResult(returncode=0, stdout="", stderr="")
        return await self._send_daemon_request(
            {
                "op": "write_file",
                "path": path,
                "content": content,
                "mode": mode,
                "owner": owner,
                "group": group,
            }
        )

    async def read_mail_config_file(self, path: str) -> bytes:
        """Read a narrowly allowlisted mail configuration file as root.

        The general file-manager read operation intentionally excludes system
        configuration. This dedicated contract is limited by the daemon to
        Postfix's main configuration file so the unprivileged mail worker can
        preserve administrator-owned settings when updating its managed block.
        """
        if self.use_mock:
            return b""
        if not self.socket_path.exists():
            return Path(path).read_bytes()
        res = await self._send_daemon_request({"op": "read_mail_config", "path": path})
        if not res.ok:
            raise RuntimeError(res.stderr or "privileged mail configuration read failed")
        try:
            return base64.b64decode(res.stdout.encode("ascii"), validate=True)
        except Exception as exc:  # pragma: no cover - defensive
            raise RuntimeError("invalid privileged mail configuration payload") from exc

    async def read_ssh_config(self, path: str) -> ExecutionResult:
        """Read an SSH daemon configuration file through the privileged daemon.

        The daemon restricts this to /etc/ssh/sshd_config and the
        sshd_config.d drop-in directory, so it cannot be used to exfiltrate
        private host keys or authorized_keys.
        """
        return await self._send_daemon_request({"op": "read_ssh_config", "path": path})

    async def write_ssh_config(self, path: str, content: str, mode: int = 0o600) -> ExecutionResult:
        """Write an SSH daemon configuration file through the privileged daemon."""
        return await self._send_daemon_request(
            {"op": "write_ssh_config", "path": path, "content": content, "mode": mode}
        )

    async def read_ufw_rules(self, path: str) -> ExecutionResult:
        """Read one of ufw's raw rule files through the privileged daemon.

        The daemon restricts this to /etc/ufw/before.rules and
        /etc/ufw/before6.rules.
        """
        return await self._send_daemon_request({"op": "read_ufw_rules", "path": path})

    async def write_ufw_rules(self, path: str, content: str, mode: int = 0o640) -> ExecutionResult:
        """Write one of ufw's raw rule files through the privileged daemon."""
        return await self._send_daemon_request(
            {"op": "write_ufw_rules", "path": path, "content": content, "mode": mode}
        )

    async def set_llm_model(self, model_path: str, alias: str) -> ExecutionResult:
        """Switch the model of the local inference engine.

        The daemon rewrites ``/etc/nexopanel/llm.env`` and keeps the shared
        secret intact. It only accepts a model that really exists inside the
        engine's model directory.
        """
        return await self._send_daemon_request(
            {"op": "set_llm_model", "model_path": model_path, "alias": alias}
        )

    async def create_symlink(self, target: str, link_path: str) -> ExecutionResult:
        return await self._send_daemon_request({"op": "symlink", "target": target, "link_path": link_path})

    async def remove_file(self, path: str) -> ExecutionResult:
        return await self._send_daemon_request({"op": "remove_file", "path": path})

    async def remove_app_tree(self, path: str) -> ExecutionResult:
        """Remove the root of an application and everything in it."""
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="", stderr="")
        if not self.socket_path.exists():
            target = Path(path)
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists() or target.is_symlink():
                target.unlink(missing_ok=True)
            return ExecutionResult(returncode=0, stdout="", stderr="")
        return await self._send_daemon_request({"op": "remove_app_tree", "path": path})

    async def ensure_directory(
        self,
        path: str,
        owner: str = "www-data",
        group: str = "www-data",
        mode: int = 0o755,
        scope: str | None = None,
    ) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="", stderr="")
        if not self.socket_path.exists():
            Path(path).mkdir(parents=True, exist_ok=True)
            return ExecutionResult(returncode=0, stdout="", stderr="")
        payload: dict[str, Any] = {
            "op": "ensure_dir",
            "path": path,
            "owner": owner,
            "group": group,
            "mode": mode,
        }
        if scope:
            payload["scope"] = scope
        return await self._send_daemon_request(payload)

    # --- File manager helpers --------------------------------------------

    async def write_bytes(
        self,
        path: str,
        data: bytes,
        mode: int = 0o644,
        *,
        append: bool = False,
        owner: str | None = None,
        group: str | None = None,
    ) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="written", stderr="")
        if not self.socket_path.exists():
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("ab" if append else "wb") as fh:
                fh.write(data)
            return ExecutionResult(returncode=0, stdout="written", stderr="")
        return await self._send_daemon_request(
            {
                "op": "write_bytes",
                "path": path,
                "content_b64": base64.b64encode(data).decode("ascii"),
                "mode": mode,
                "append": append,
                "owner": owner,
                "group": group,
            }
        )

    async def read_bytes(self, path: str, max_bytes: int = 32 * 1024 * 1024) -> bytes:
        if self.use_mock:
            return b""
        if not self.socket_path.exists():
            return Path(path).read_bytes()
        res = await self._send_daemon_request({"op": "read_file", "path": path})
        if not res.ok:
            raise RuntimeError(res.stderr or "privileged read failed")
        try:
            data = base64.b64decode(res.stdout.encode("ascii"), validate=True)
        except Exception as exc:  # pragma: no cover - defensive
            raise RuntimeError("invalid privileged read payload") from exc
        if len(data) > max_bytes:
            raise RuntimeError("file too large")
        return data

    async def move_item(self, source: str, destination: str, *, owner: str | None = None, group: str | None = None) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="moved", stderr="")
        if not self.socket_path.exists():
            shutil.move(source, destination)
            return ExecutionResult(returncode=0, stdout="moved", stderr="")
        return await self._send_daemon_request(
            {"op": "move_item", "source": source, "destination": destination, "owner": owner, "group": group}
        )

    async def copy_item(self, source: str, destination: str, *, owner: str | None = None, group: str | None = None) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="copied", stderr="")
        if not self.socket_path.exists():
            src, dst = Path(source), Path(destination)
            if src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True, symlinks=False)
            else:
                shutil.copy2(src, dst)
            return ExecutionResult(returncode=0, stdout="copied", stderr="")
        return await self._send_daemon_request(
            {"op": "copy_item", "source": source, "destination": destination, "owner": owner, "group": group}
        )

    async def chmod_item(self, path: str, mode: int) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="chmod", stderr="")
        if not self.socket_path.exists():
            os.chmod(path, mode)
            return ExecutionResult(returncode=0, stdout="chmod", stderr="")
        return await self._send_daemon_request({"op": "chmod_item", "path": path, "mode": mode})

    async def remove_item(self, path: str) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="removed", stderr="")
        if not self.socket_path.exists():
            target = Path(path)
            if target.is_symlink() or target.is_file():
                target.unlink()
            elif target.is_dir():
                shutil.rmtree(target)
            return ExecutionResult(returncode=0, stdout="removed", stderr="")
        return await self._send_daemon_request({"op": "remove_item", "path": path})

    async def install_file(
        self, source: str, destination: str, mode: int = 0o644, *, owner: str | None = None, group: str | None = None
    ) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="installed", stderr="")
        if not self.socket_path.exists():
            shutil.copyfile(source, destination)
            os.chmod(destination, mode)
            return ExecutionResult(returncode=0, stdout="installed", stderr="")
        return await self._send_daemon_request(
            {
                "op": "install_file",
                "source": source,
                "destination": destination,
                "mode": mode,
                "owner": owner,
                "group": group,
            }
        )

    async def install_tree(self, source: str, destination: str, *, owner: str | None = None, group: str | None = None) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="installed", stderr="")
        if not self.socket_path.exists():
            shutil.copytree(source, destination, dirs_exist_ok=True, symlinks=False)
            return ExecutionResult(returncode=0, stdout="installed", stderr="")
        return await self._send_daemon_request(
            {"op": "install_tree", "source": source, "destination": destination, "owner": owner, "group": group}
        )

    async def install_app_tree(
        self, source: str, destination: str, *, owner: str | None = None, group: str | None = None
    ) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="installed", stderr="")
        if not self.socket_path.exists():
            # Development fallback: the panel process runs with its own
            # privileges, so the staged tree is copied directly. Only regular
            # files are copied - a symlink is never followed.
            copied = _copy_regular_files(Path(source), Path(destination))
            return ExecutionResult(
                returncode=0,
                stdout=f"installed {copied} files into {destination}",
                stderr="",
            )
        return await self._send_daemon_request(
            {
                "op": "install_app_tree",
                "source": source,
                "destination": destination,
                "owner": owner,
                "group": group,
            },
            timeout=600,
        )

    async def install_source_tree(self, source: str, destination: str) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="installed", stderr="")
        if not self.socket_path.exists():
            # Development fallback: the panel process runs with its own
            # privileges, so the staged tree is copied directly. Only regular
            # files are copied - a symlink is never followed.
            copied = _copy_regular_files(Path(source), Path(destination))
            return ExecutionResult(
                returncode=0,
                stdout=f"installed {copied} files into {destination}",
                stderr="",
            )
        return await self._send_daemon_request(
            {"op": "install_source_tree", "source": source, "destination": destination}
        )

    async def grant_agent_source_access(self, path: str) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="granted", stderr="")
        return await self._send_daemon_request(
            {"op": "grant_agent_source_access", "path": path},
            timeout=120,
        )

    async def ensure_rootless_docker(self) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="started", stderr="")
        return await self._send_daemon_request(
            {"op": "ensure_rootless_docker"},
            timeout=180,
        )

    async def write_agent_env(
        self, values: dict[str, str], remove: list[str] | None = None
    ) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="written", stderr="")
        payload: dict[str, object] = {"op": "write_agent_env", "values": values}
        if remove:
            payload["remove"] = list(remove)
        return await self._send_daemon_request(payload, timeout=60)

    async def ensure_app_user(
        self,
        username: str,
        *,
        group: str = "",
        home: str = "",
        member_groups: list[str] | None = None,
    ) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="created", stderr="")
        return await self._send_daemon_request(
            {
                "op": "ensure_app_user",
                "username": username,
                "group": group,
                "home": home,
                "member_groups": list(member_groups or []),
            },
            timeout=120,
        )

    async def run_as_app_user(
        self,
        args: list[str],
        *,
        user: str,
        cwd: str = "",
        timeout: int = 600,
        env: dict[str, str] | None = None,
    ) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="[mock-executor] ok", stderr="")
        payload: dict[str, object] = {
            "op": "run_as_app_user",
            "args": list(args),
            "user": user,
            "cwd": cwd,
            "timeout": timeout,
        }
        if env:
            payload["env"] = dict(env)
        return await self._send_daemon_request(payload, timeout=timeout + 30)

    async def read_hosting_file(self, path: str) -> bytes | None:
        if self.use_mock:
            return None
        if not self.socket_path.exists():
            try:
                return Path(path).read_bytes()
            except OSError:
                return None
        res = await self._send_daemon_request({"op": "read_hosting_file", "path": path})
        if not res.ok:
            return None
        try:
            return base64.b64decode(res.stdout.encode("ascii"), validate=True)
        except Exception:
            return None

    async def path_exists(self, path: str) -> bool:
        if self.use_mock:
            return False
        if not self.socket_path.exists():
            return Path(path).exists() or Path(path).is_symlink()
        res = await self._send_daemon_request({"op": "stat_path", "path": path})
        return res.ok and bool(res.stdout)

    async def stat_path(self, path: str) -> dict[str, Any] | None:
        if self.use_mock:
            return None
        if not self.socket_path.exists():
            try:
                info = Path(path).stat()
            except OSError:
                return None
            return {
                "type": "socket" if stat.S_ISSOCK(info.st_mode) else "file",
                "mode": oct(info.st_mode & 0o7777),
                "uid": info.st_uid,
                "gid": info.st_gid,
                "size": info.st_size,
            }
        res = await self._send_daemon_request({"op": "stat_path", "path": path})
        if not res.ok or not res.stdout:
            return None
        try:
            payload = json.loads(res.stdout)
        except (json.JSONDecodeError, TypeError):
            return None
        return payload if isinstance(payload, dict) else None

    async def check_socket_access(
        self,
        path: str,
        *,
        user: str = "www-data",
    ) -> dict[str, Any] | None:
        if self.use_mock:
            return None
        if not self.socket_path.exists():
            return _local_socket_access_report(path, user)
        res = await self._send_daemon_request(
            {"op": "check_socket_access", "path": path, "user": user},
            timeout=30,
        )
        if not res.stdout:
            return None
        try:
            payload = json.loads(res.stdout)
        except (json.JSONDecodeError, TypeError):
            return None
        return payload if isinstance(payload, dict) else None

    async def ensure_ftp_user(
        self,
        username: str,
        password: str,
        home: str,
        *,
        active: bool = True,
    ) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="created", stderr="")
        return await self._send_daemon_request(
            {
                "op": "ensure_ftp_user",
                "username": username,
                "password": password,
                "home": home,
                "active": active,
            },
            timeout=120,
        )

    async def remove_ftp_user(
        self,
        username: str,
        *,
        remove_home: bool = False,
    ) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="removed", stderr="")
        return await self._send_daemon_request(
            {
                "op": "remove_ftp_user",
                "username": username,
                "remove_home": remove_home,
            },
            timeout=120,
        )

    async def ftp_accounts_state(self, usernames: list[str]) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="[]", stderr="")
        return await self._send_daemon_request(
            {"op": "ftp_accounts_state", "usernames": list(usernames)},
            timeout=60,
        )

    async def write_ftp_config(
        self,
        *,
        passive_min: int = 0,
        passive_max: int = 0,
        no_anonymous: bool = True,
        write_passive: bool = True,
        write_anonymous: bool = True,
    ) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="written", stderr="")
        return await self._send_daemon_request(
            {
                "op": "write_ftp_config",
                "passive_min": passive_min,
                "passive_max": passive_max,
                "no_anonymous": no_anonymous,
                "write_passive": write_passive,
                "write_anonymous": write_anonymous,
            },
            timeout=60,
        )

    async def ftp_config_state(self) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="{}", stderr="")
        return await self._send_daemon_request({"op": "ftp_config_state"}, timeout=30)

    async def ensure_ftp_tls(self) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(
                returncode=0,
                stdout=json.dumps(
                    {
                        "tls": True,
                        "value": 1,
                        "cert_created": False,
                        "changed": False,
                        "restarted": False,
                    }
                ),
                stderr="",
            )
        return await self._send_daemon_request({"op": "ensure_ftp_tls"}, timeout=120)

    async def truncate_container_log(self, path: str) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="cleared", stderr="")
        return await self._send_daemon_request(
            {"op": "truncate_container_log", "path": path}, timeout=30
        )

    async def docker_build(
        self,
        context_path: str,
        dockerfile: str,
        tag: str,
        build_args: dict[str, str] | None = None,
    ) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout=f"Successfully built {tag}", stderr="")
        return await self._send_daemon_request(
            {
                "op": "docker_build",
                "context_path": context_path,
                "dockerfile": dockerfile,
                "tag": tag,
                "build_args": build_args or {},
            },
            timeout=1800,
        )

    async def docker_load(self, archive_path: str) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="Loaded image", stderr="")
        return await self._send_daemon_request(
            {"op": "docker_load", "archive_path": archive_path}, timeout=900
        )

    async def ftp_port_redirect(self, port: int, *, previous: int = 0) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="created", stderr="")
        return await self._send_daemon_request(
            {"op": "ftp_port_redirect", "port": port, "previous": previous},
            timeout=60,
        )

    async def write_acme_credentials(
        self, provider: str, credentials: dict[str, str]
    ) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="written", stderr="")
        return await self._send_daemon_request(
            {
                "op": "write_acme_credentials",
                "provider": provider,
                "credentials": dict(credentials),
            },
            timeout=60,
        )

    async def list_maildir_files(self, path: str) -> list[dict[str, Any]]:
        """List the messages in a Maildir bucket.

        Mailbox contents live under a root-owned tree, so the listing is
        performed by the privileged daemon and returned as plain metadata.
        """
        if self.use_mock:
            return []
        if not self.socket_path.exists():
            return []
        res = await self._send_daemon_request({"op": "list_maildir", "path": path})
        if not res.ok:
            return []
        try:
            entries = json.loads(res.stdout or "[]")
        except (json.JSONDecodeError, TypeError):
            return []
        return entries if isinstance(entries, list) else []

    async def read_maildir_file(self, path: str, max_bytes: int = 5 * 1024 * 1024) -> bytes:
        """Read one Maildir message, capped at *max_bytes*."""
        if self.use_mock:
            return b""
        if not self.socket_path.exists():
            raise FileNotFoundError(path)
        res = await self._send_daemon_request(
            {"op": "read_maildir", "path": path, "max_bytes": max_bytes}
        )
        if not res.ok:
            raise FileNotFoundError(path)
        try:
            return base64.b64decode(res.stdout or "", validate=True)
        except Exception:
            return b""

    async def move_maildir_file(self, source: str, destination: str) -> ExecutionResult:
        """Move a Maildir message between folders (e.g. to Trash)."""
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="moved", stderr="")
        if not self.socket_path.exists():
            return ExecutionResult(returncode=1, stdout="", stderr="Privileged daemon socket unavailable")
        return await self._send_daemon_request(
            {"op": "move_maildir", "source": source, "destination": destination}
        )

    async def delete_maildir_file(self, path: str) -> ExecutionResult:
        """Delete a Maildir message."""
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="removed", stderr="")
        if not self.socket_path.exists():
            return ExecutionResult(returncode=1, stdout="", stderr="Privileged daemon socket unavailable")
        return await self._send_daemon_request({"op": "remove_maildir", "path": path})

    async def read_log_file(self, path: str, lines: int = 100, filter_text: str | None = None) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="[system] log mock entry 1\n[system] log mock entry 2", stderr="")
        if self.socket_path.exists():
            return await self._send_daemon_request({"op": "read_log_file", "path": path, "lines": lines, "filter": filter_text})
        p = Path(path)
        if not p.exists():
            return ExecutionResult(returncode=1, stdout="", stderr="Log file not found")
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                all_lines = [l.rstrip("\r\n") for l in f]
                if filter_text:
                    q = filter_text.lower()
                    all_lines = [l for l in all_lines if q in l.lower()]
                res = all_lines[-lines:] if len(all_lines) > lines else all_lines
                return ExecutionResult(returncode=0, stdout="\n".join(res), stderr="")
        except OSError as exc:
            return ExecutionResult(returncode=1, stdout="", stderr=str(exc))

    async def clear_log_file(self, path: str) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="cleared", stderr="")
        if self.socket_path.exists():
            return await self._send_daemon_request({"op": "clear_log_file", "path": path})
        p = Path(path)
        if not p.exists():
            return ExecutionResult(returncode=1, stdout="", stderr="Log file not found")
        try:
            p.write_text("", encoding="utf-8")
            return ExecutionResult(returncode=0, stdout="cleared", stderr="")
        except OSError as exc:
            return ExecutionResult(returncode=1, stdout="", stderr=str(exc))

    async def drop_caches(self) -> ExecutionResult:
        if self.use_mock:
            return ExecutionResult(returncode=0, stdout="caches dropped", stderr="")
        if self.socket_path.exists():
            return await self._send_daemon_request({"op": "drop_caches"})
        return ExecutionResult(returncode=0, stdout="caches dropped", stderr="")


def get_node_executor(node_id: str = settings.LOCAL_NODE_ID) -> NodeExecutor:
    """Factory returning LocalNodeExecutor (or future RemoteNodeExecutor by node_id)."""
    return LocalNodeExecutor(node_id=node_id)

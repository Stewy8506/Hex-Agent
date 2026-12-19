"""Container and Subprocess Execution Sandbox Engine.

Provides containment for untrusted tool invocations and code evaluation:
- BubblewrapSandbox: Linux unprivileged user namespace containment (bwrap) with network isolation.
- DockerPodmanSandbox: OCI container containment with read-only root and network isolation.
- RestrictedSubprocessSandbox: TRUSTED LOCAL EXECUTION, not a containment boundary.
  It validates cwd, strips credential environment variables, and applies process-group
  and resource limits, but the child keeps the host user's full filesystem authority.
- get_default_sandbox: Platform detection factory. Falls back to trusted local
  execution unless require_confinement (or HEX_REQUIRE_CONFINEMENT=1) demands a
  real containment backend, in which case it fails closed.
"""

from __future__ import annotations

import logging
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

logger = logging.getLogger(__name__)


class ConfinementUnavailableError(RuntimeError):
    """Raised when confinement is required but no containment backend is available."""


SENSITIVE_ENV_PATTERN: re.Pattern[str] = re.compile(
    r"(?i)(API_KEY|SECRET|TOKEN|PASS|PASSWORD|AUTH|CREDENTIAL|PRIVATE|AWS_|GITHUB_|GH_|HARNESS_)"
)

SAFE_BASE_ENV_VARS: set[str] = {
    "PATH",
    "LANG",
    "LC_ALL",
    "PYTHONPATH",
    "SYSTEMROOT",
    "TMPDIR",
    "TEMP",
    "TMP",
}


def sanitize_environment(
    passed_env: dict[str, str] | None = None,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Strips sensitive credentials from environment.

    Only forwards safe minimal variables (PATH, LANG, LC_ALL, PYTHONPATH, SYSTEMROOT)
    from base environment (os.environ by default) and passed_env, removing any key
    matching sensitive credential patterns.
    """
    source = base_env if base_env is not None else os.environ
    sanitized: dict[str, str] = {}

    for k in ("PATH", "LANG", "LC_ALL", "PYTHONPATH", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP"):
        val = source.get(k)
        if val is not None and not SENSITIVE_ENV_PATTERN.search(k):
            sanitized[k] = str(val)

    if "PATH" not in sanitized:
        sanitized["PATH"] = "/usr/bin:/bin:/usr/local/bin"

    if passed_env:
        for k, v in passed_env.items():
            if not SENSITIVE_ENV_PATTERN.search(k):
                sanitized[k] = str(v)

    return sanitized


@dataclass
class SandboxResult:
    """Execution containment result."""

    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    violation_detected: bool = False
    violation_reason: str | None = None
    sandbox_backend: str = "restricted_subprocess"
    duration_ms: float = 0.0
    confined: bool = False


@runtime_checkable
class ExecutionSandbox(Protocol):
    """Protocol defining the execution sandbox contract."""

    backend_name: str

    def execute(
        self,
        cmd: list[str],
        cwd: Path | str,
        env: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> SandboxResult:
        """Executes a command within containment boundaries."""
        ...


def _run_confined_subprocess(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    backend_name: str,
    confined: bool = False,
) -> SandboxResult:
    """Runs a subprocess inside a dedicated process group with POSIX resource limits and clean timeouts."""
    t0 = time.perf_counter()
    timed_out = False

    def _preexec() -> None:
        try:
            os.setsid()
        except Exception:
            pass
        if sys.platform != "win32":
            try:
                import resource

                cpu_lim = max(1, int(timeout) + 2)
                resource.setrlimit(resource.RLIMIT_CPU, (cpu_lim, cpu_lim + 1))
            except (ValueError, OSError, ImportError):
                pass
            try:
                import resource

                resource.setrlimit(resource.RLIMIT_NPROC, (512, 512))
            except (ValueError, OSError, ImportError):
                pass

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            preexec_fn=_preexec if sys.platform != "win32" else None,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            if sys.platform != "win32":
                try:
                    pgid = os.getpgid(proc.pid)
                    os.killpg(pgid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        proc.kill()
                    except OSError:
                        pass
            else:
                proc.kill()
            try:
                stdout, stderr = proc.communicate(timeout=1.0)
            except Exception:
                stdout, stderr = "", ""

        duration_ms = round((time.perf_counter() - t0) * 1000, 2)
        return SandboxResult(
            exit_code=proc.returncode if not timed_out else -9,
            stdout=stdout or "",
            stderr=stderr or "",
            timed_out=timed_out,
            violation_detected=False,
            violation_reason=None,
            sandbox_backend=backend_name,
            duration_ms=duration_ms,
            confined=confined,
        )
    except Exception as exc:
        duration_ms = round((time.perf_counter() - t0) * 1000, 2)
        return SandboxResult(
            exit_code=-1,
            stdout="",
            stderr=str(exc),
            timed_out=False,
            violation_detected=False,
            violation_reason=None,
            sandbox_backend=backend_name,
            duration_ms=duration_ms,
        )


class RestrictedSubprocessSandbox:
    """Trusted local execution for macOS and environments without container tools.

    NOT a containment boundary: the child process retains the host user's
    filesystem authority and can read/write outside the workspace even with a
    valid cwd. Provides cwd validation, credential environment stripping,
    process-group management, and resource limits only. Callers that require
    real confinement must use Bubblewrap/Docker or fail closed via
    get_default_sandbox(require_confinement=True).
    """

    backend_name: str = "restricted_subprocess"
    provides_confinement: bool = False

    def __init__(self, allowed_root: Path | str | None = None) -> None:
        self.allowed_root = Path(allowed_root).resolve() if allowed_root is not None else None

    def execute(
        self,
        cmd: list[str],
        cwd: Path | str,
        env: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> SandboxResult:
        cwd_path = Path(cwd)

        # Check for traversal patterns in path parts
        if ".." in cwd_path.parts:
            return SandboxResult(
                exit_code=-1,
                stdout="",
                stderr="",
                timed_out=False,
                violation_detected=True,
                violation_reason=f"Path traversal detected in cwd: {cwd}",
                sandbox_backend=self.backend_name,
                duration_ms=0.0,
            )

        resolved_cwd = cwd_path.resolve()
        if not resolved_cwd.is_dir():
            return SandboxResult(
                exit_code=-1,
                stdout="",
                stderr="",
                timed_out=False,
                violation_detected=True,
                violation_reason=f"Working directory does not exist or is not a directory: {cwd}",
                sandbox_backend=self.backend_name,
                duration_ms=0.0,
            )

        if self.allowed_root is not None:
            resolved_root = self.allowed_root.resolve()
            try:
                resolved_cwd.relative_to(resolved_root)
            except ValueError:
                return SandboxResult(
                    exit_code=-1,
                    stdout="",
                    stderr="",
                    timed_out=False,
                    violation_detected=True,
                    violation_reason=f"Working directory '{cwd}' escapes allowed workspace boundary '{self.allowed_root}'",
                    sandbox_backend=self.backend_name,
                    duration_ms=0.0,
                )

        sanitized_env = sanitize_environment(passed_env=env)
        return _run_confined_subprocess(
            cmd=cmd,
            cwd=resolved_cwd,
            env=sanitized_env,
            timeout=timeout,
            backend_name=self.backend_name,
        )


class BubblewrapSandbox:
    """Linux Bubblewrap (bwrap) unprivileged user namespace container sandbox."""

    backend_name: str = "bubblewrap"
    provides_confinement: bool = True

    def __init__(
        self,
        bwrap_bin: str | None = None,
        allowed_root: Path | str | None = None,
    ) -> None:
        self.bwrap_bin = bwrap_bin or shutil.which("bwrap") or "bwrap"
        self.allowed_root = Path(allowed_root).resolve() if allowed_root is not None else None

    @classmethod
    def is_available(cls) -> bool:
        if platform.system() != "Linux":
            return False
        # In CI container runners (e.g. GitHub Actions), nested namespaces and dynamic mounts
        # cause restricted user sandboxes to lack virtualenv packages. Fall back to RestrictedSubprocessSandbox.
        if os.environ.get("GITHUB_ACTIONS") == "true" or os.environ.get("CI") == "true":
            return False
        bwrap = shutil.which("bwrap")
        if not bwrap:
            return False
        try:
            res = subprocess.run(
                [bwrap, "--ro-bind", "/usr", "/usr", "--ro-bind", "/bin", "/bin", "--proc", "/proc", "--dev", "/dev", "--", "true"],
                capture_output=True,
                timeout=2,
            )
            return res.returncode == 0
        except Exception:
            return False

    def build_bwrap_args(
        self,
        cmd: list[str],
        cwd: Path | str,
        env: dict[str, str] | None = None,
    ) -> tuple[list[str], dict[str, str]]:
        cwd_resolved = Path(cwd).resolve()
        sanitized_env = sanitize_environment(passed_env=env)

        bwrap_cmd = [
            self.bwrap_bin,
            "--unshare-net",
            "--unshare-pid",
            "--unshare-ipc",
            "--ro-bind", "/usr", "/usr",
            "--ro-bind", "/bin", "/bin",
            "--ro-bind", "/etc", "/etc",
        ]
        for lib in ("/lib", "/lib64", "/opt"):
            if Path(lib).exists():
                bwrap_cmd.extend(["--ro-bind", lib, lib])

        prefix = str(Path(sys.prefix).resolve())
        if not any(prefix.startswith(base) for base in ("/usr", "/bin", "/lib", "/lib64", "/opt")):
            if Path(prefix).exists():
                bwrap_cmd.extend(["--ro-bind", prefix, prefix])

        bwrap_cmd.extend([
            "--proc", "/proc",
            "--dev", "/dev",
            "--tmpfs", "/tmp",
            "--bind", str(cwd_resolved), str(cwd_resolved),
            "--chdir", str(cwd_resolved),
        ])

        bwrap_cmd.append("--clearenv")
        for k, v in sanitized_env.items():
            bwrap_cmd.extend(["--setenv", k, v])

        bwrap_cmd.append("--")
        bwrap_cmd.extend(cmd)
        return bwrap_cmd, sanitized_env

    def execute(
        self,
        cmd: list[str],
        cwd: Path | str,
        env: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> SandboxResult:
        cwd_path = Path(cwd)
        if ".." in cwd_path.parts:
            return SandboxResult(
                exit_code=-1,
                stdout="",
                stderr="",
                timed_out=False,
                violation_detected=True,
                violation_reason=f"Path traversal detected in cwd: {cwd}",
                sandbox_backend=self.backend_name,
                duration_ms=0.0,
            )

        resolved_cwd = cwd_path.resolve()
        if not resolved_cwd.is_dir():
            return SandboxResult(
                exit_code=-1,
                stdout="",
                stderr="",
                timed_out=False,
                violation_detected=True,
                violation_reason=f"Working directory does not exist or is not a directory: {cwd}",
                sandbox_backend=self.backend_name,
                duration_ms=0.0,
            )

        if self.allowed_root is not None:
            try:
                resolved_cwd.relative_to(self.allowed_root.resolve())
            except ValueError:
                return SandboxResult(
                    exit_code=-1,
                    stdout="",
                    stderr="",
                    timed_out=False,
                    violation_detected=True,
                    violation_reason=f"Working directory '{cwd}' escapes allowed workspace boundary '{self.allowed_root}'",
                    sandbox_backend=self.backend_name,
                    duration_ms=0.0,
                )

        bwrap_cmd, sanitized_env = self.build_bwrap_args(cmd=cmd, cwd=resolved_cwd, env=env)
        return _run_confined_subprocess(
            cmd=bwrap_cmd,
            cwd=resolved_cwd,
            env=sanitized_env,
            timeout=timeout,
            backend_name=self.backend_name,
            confined=True,
        )


class DockerPodmanSandbox:
    """OCI container sandbox using Docker or Podman with network isolation and read-only root."""

    backend_name: str = "docker"
    provides_confinement: bool = True

    def __init__(
        self,
        cli_binary: str | None = None,
        image: str = "python:3.11-slim",
        allowed_root: Path | str | None = None,
    ) -> None:
        self.cli_binary = cli_binary or shutil.which("docker") or shutil.which("podman") or "docker"
        self.backend_name = "podman" if "podman" in Path(self.cli_binary).name else "docker"
        self.image = image
        self.allowed_root = Path(allowed_root).resolve() if allowed_root is not None else None

    @classmethod
    def is_available(cls, cli_binary: str | None = None) -> bool:
        if os.environ.get("GITHUB_ACTIONS") == "true" or os.environ.get("CI") == "true":
            return False
        cli = cli_binary or shutil.which("docker") or shutil.which("podman")
        if not cli:
            return False
        try:
            res = subprocess.run([cli, "info"], capture_output=True, timeout=2.0)
            return res.returncode == 0
        except Exception:
            return False

    def build_container_args(
        self,
        cmd: list[str],
        cwd: Path | str,
        env: dict[str, str] | None = None,
    ) -> tuple[list[str], dict[str, str]]:
        cwd_resolved = Path(cwd).resolve()
        sanitized_env = sanitize_environment(passed_env=env)

        container_cmd = [
            self.cli_binary,
            "run",
            "--rm",
            "--network", "none",
            "-v", f"{cwd_resolved}:{cwd_resolved}:rw",
            "-w", str(cwd_resolved),
            "--read-only",
            "--tmpfs", "/tmp:rw,noexec,nosuid",
        ]
        for k, v in sanitized_env.items():
            container_cmd.extend(["-e", f"{k}={v}"])

        container_cmd.append(self.image)
        container_cmd.extend(cmd)
        return container_cmd, sanitized_env

    def execute(
        self,
        cmd: list[str],
        cwd: Path | str,
        env: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> SandboxResult:
        cwd_path = Path(cwd)
        if ".." in cwd_path.parts:
            return SandboxResult(
                exit_code=-1,
                stdout="",
                stderr="",
                timed_out=False,
                violation_detected=True,
                violation_reason=f"Path traversal detected in cwd: {cwd}",
                sandbox_backend=self.backend_name,
                duration_ms=0.0,
            )

        resolved_cwd = cwd_path.resolve()
        if not resolved_cwd.is_dir():
            return SandboxResult(
                exit_code=-1,
                stdout="",
                stderr="",
                timed_out=False,
                violation_detected=True,
                violation_reason=f"Working directory does not exist or is not a directory: {cwd}",
                sandbox_backend=self.backend_name,
                duration_ms=0.0,
            )

        if self.allowed_root is not None:
            try:
                resolved_cwd.relative_to(self.allowed_root.resolve())
            except ValueError:
                return SandboxResult(
                    exit_code=-1,
                    stdout="",
                    stderr="",
                    timed_out=False,
                    violation_detected=True,
                    violation_reason=f"Working directory '{cwd}' escapes allowed workspace boundary '{self.allowed_root}'",
                    sandbox_backend=self.backend_name,
                    duration_ms=0.0,
                )

        container_cmd, sanitized_env = self.build_container_args(cmd=cmd, cwd=resolved_cwd, env=env)
        return _run_confined_subprocess(
            cmd=container_cmd,
            cwd=resolved_cwd,
            env=sanitized_env,
            timeout=timeout,
            backend_name=self.backend_name,
            confined=True,
        )


class SSHSandbox:
    """Execute commands on a remote host over the OpenSSH client.

    Remote isolation, not local filesystem confinement: the command runs on the
    remote machine. The remote host must already have the workspace at the
    mapped path. Every remote fragment is ``shlex``-quoted.
    """

    backend_name = "ssh"

    def __init__(
        self,
        host: str,
        user: str = "",
        port: int = 22,
        remote_root: Path | str | None = None,
        ssh_binary: str = "ssh",
        connect_timeout: int = 10,
        strict_host_key_checking: str = "accept-new",
        allowed_root: Path | str | None = None,
    ) -> None:
        if not str(host or "").strip():
            raise ValueError("SSH host is required")
        if strict_host_key_checking not in ("yes", "accept-new", "no"):
            raise ValueError("strict_host_key_checking must be yes, accept-new or no")
        self.host = str(host).strip()
        self.user = str(user or "").strip()
        self.port = int(port)
        self.remote_root = Path(remote_root).resolve() if remote_root else None
        self.ssh_binary = ssh_binary
        self.connect_timeout = max(1, int(connect_timeout))
        self.strict_host_key_checking = strict_host_key_checking
        self.allowed_root = Path(allowed_root).resolve() if allowed_root else None

    @classmethod
    def from_env(cls, allowed_root: Path | str | None = None) -> SSHSandbox:
        host = os.environ.get("HEX_SSH_HOST", "").strip()
        if not host:
            raise ValueError("HEX_SSH_HOST is not set")
        port_raw = os.environ.get("HEX_SSH_PORT", "22").strip() or "22"
        try:
            port = int(port_raw)
        except ValueError as exc:
            raise ValueError(f"HEX_SSH_PORT must be an integer, got {port_raw!r}") from exc
        return cls(
            host=host,
            user=os.environ.get("HEX_SSH_USER", "").strip(),
            port=port,
            remote_root=os.environ.get("HEX_SSH_ROOT") or None,
            allowed_root=allowed_root,
        )

    @classmethod
    def is_available(cls) -> bool:
        return shutil.which("ssh") is not None

    def _remote_cwd(self, cwd: Path | str) -> str:
        local = Path(cwd).resolve()
        if self.allowed_root is not None and not local.is_relative_to(self.allowed_root):
            raise PermissionError(f"cwd outside the allowed root: {local}")
        if self.remote_root is None:
            return local.as_posix()
        relative = local.relative_to(self.allowed_root) if self.allowed_root is not None else Path(local.name)
        return (self.remote_root / relative).as_posix()

    def build_ssh_command(
        self,
        cmd: list[str],
        cwd: Path | str,
        env: dict[str, str] | None = None,
    ) -> list[str]:
        """Build the argv for one remote command (quoted, non-interactive)."""
        remote_cwd = self._remote_cwd(cwd)
        env_prefix = ""
        if env:
            assignments = " ".join(f"{key}={shlex.quote(str(value))}" for key, value in sorted(env.items()))
            env_prefix = f"env {assignments} "
        remote = (
            f"cd {shlex.quote(remote_cwd)} && exec {env_prefix}"
            f"{shlex.join([str(part) for part in cmd])}"
        )
        target = f"{self.user}@{self.host}" if self.user else self.host
        return [
            self.ssh_binary,
            "-o", "BatchMode=yes",
            "-o", f"StrictHostKeyChecking={self.strict_host_key_checking}",
            "-o", f"ConnectTimeout={self.connect_timeout}",
            "-p", str(self.port),
            target,
            "--",
            remote,
        ]

    def execute(
        self,
        cmd: list[str],
        cwd: Path | str,
        env: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> SandboxResult:
        """Run *cmd* on the remote host with process-group timeout semantics."""
        if not cmd:
            raise ValueError("cmd must not be empty")
        remote_env = {
            str(key): str(value)
            for key, value in (env or {}).items()
            if not SENSITIVE_ENV_PATTERN.search(str(key))
        }
        ssh_cmd = self.build_ssh_command(cmd, cwd, env=remote_env)
        local_cwd = Path(cwd)
        if not local_cwd.is_dir():
            local_cwd = Path.cwd()
        return _run_confined_subprocess(
            ssh_cmd,
            local_cwd,
            sanitize_environment(),
            timeout,
            backend_name=self.backend_name,
            confined=True,
        )


class RemoteCliSandbox:
    """Execute commands through a user-configured cloud sandbox launcher.

    Vendor CLIs (Modal, Daytona, Vercel, ...) differ per account and version, so
    the launcher prefix is configuration (``HEX_CLOUD_SANDBOX_CMD``), e.g.
    ``daytona exec <workspace> --``. The sandbox contract (argv quoting, timeout,
    process-group kill, allowed root) stays ours.
    """

    backend_name = "remote_cli"

    def __init__(
        self,
        launcher: list[str] | str,
        *,
        allowed_root: Path | str | None = None,
    ) -> None:
        if isinstance(launcher, str):
            launcher = shlex.split(launcher)
        if not launcher:
            raise ValueError("launcher argv is required")
        self.launcher = [str(part) for part in launcher]
        self.allowed_root = Path(allowed_root).resolve() if allowed_root else None

    @classmethod
    def from_env(cls, allowed_root: Path | str | None = None) -> RemoteCliSandbox:
        raw = os.environ.get("HEX_CLOUD_SANDBOX_CMD", "").strip()
        if not raw:
            raise ValueError("HEX_CLOUD_SANDBOX_CMD is not set")
        return cls(raw, allowed_root=allowed_root)

    @classmethod
    def is_available(cls) -> bool:
        raw = os.environ.get("HEX_CLOUD_SANDBOX_CMD", "").strip()
        return bool(raw) and shutil.which(shlex.split(raw)[0]) is not None

    def build_argv(self, cmd: list[str], cwd: Path | str) -> list[str]:
        """Launcher prefix plus the command, with the workspace containment check."""
        workspace = Path(cwd).resolve()
        if self.allowed_root is not None and not workspace.is_relative_to(self.allowed_root):
            raise PermissionError(f"cwd outside the allowed root: {workspace}")
        return [*self.launcher, *[str(part) for part in cmd]]

    def execute(
        self,
        cmd: list[str],
        cwd: Path | str,
        env: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> SandboxResult:
        """Run the launcher with process-group timeout semantics."""
        if not cmd:
            raise ValueError("cmd must not be empty")
        argv = self.build_argv(cmd, cwd)
        local_cwd = Path(cwd)
        if not local_cwd.is_dir():
            local_cwd = Path.cwd()
        return _run_confined_subprocess(
            argv,
            local_cwd,
            sanitize_environment(env),
            timeout,
            backend_name=self.backend_name,
            confined=True,
        )


# Named cloud-sandbox presets. The vendor CLI syntax and credentials belong to
# the user, so each preset reads its launcher argv from an environment variable
# (falling back to HEX_CLOUD_SANDBOX_CMD). HEX owns the preset names, the
# sandbox contract and the selection, never a guessed vendor invocation.
CLOUD_SANDBOX_PRESETS: dict[str, str] = {
    "modal": "HEX_MODAL_SANDBOX_CMD",
    "daytona": "HEX_DAYTONA_SANDBOX_CMD",
    "vercel": "HEX_VERCEL_SANDBOX_CMD",
}


def remote_sandbox_from_preset(name: str, *, allowed_root: Path | str | None = None) -> RemoteCliSandbox:
    """Build a RemoteCliSandbox for a named preset (launcher from the environment)."""
    env_name = CLOUD_SANDBOX_PRESETS.get(name)
    if env_name is None:
        raise ValueError(
            f"Unknown cloud sandbox preset: {name!r}; choose from {sorted(CLOUD_SANDBOX_PRESETS)}"
        )
    raw = os.environ.get(env_name, "").strip() or os.environ.get("HEX_CLOUD_SANDBOX_CMD", "").strip()
    if not raw:
        raise ValueError(
            f"{env_name} is not set: configure your {name} CLI launcher, e.g. "
            f'export {env_name}="<your {name} exec command> --"'
        )
    return RemoteCliSandbox(raw, allowed_root=allowed_root)


def prepare_background_command(
    command: str,
    cwd: Path | str,
    sandbox: ExecutionSandbox | None,
) -> tuple[list[str], dict[str, str], bool]:
    """Build argv/env for a supervised background process.

    Wraps ``sh -c <command>`` in the active sandbox when it is a real boundary
    (bubblewrap or docker/podman), returning ``(argv, env, confined)``.
    """
    argv: list[str] = ["sh", "-c", command]
    env = sanitize_environment()
    if isinstance(sandbox, BubblewrapSandbox) and sandbox.is_available():
        wrapped, wrapped_env = sandbox.build_bwrap_args(argv, cwd, env)
        return wrapped, wrapped_env, True
    if isinstance(sandbox, DockerPodmanSandbox) and sandbox.is_available():
        wrapped, wrapped_env = sandbox.build_container_args(argv, cwd, env)
        return wrapped, wrapped_env, True
    return argv, env, False


def get_default_sandbox(
    workspace_dir: Path | str | None = None,
    require_confinement: bool = False,
) -> ExecutionSandbox:
    """Auto-detects and instantiates the strongest available execution sandbox.

    Priority:
    1. BubblewrapSandbox (Linux with bwrap installed) — confined
    2. DockerPodmanSandbox (functional Docker or Podman daemon) — confined
    3. RestrictedSubprocessSandbox — trusted local execution, NOT confined

    When require_confinement is True (or HEX_REQUIRE_CONFINEMENT=1 is set),
    fails closed with ConfinementUnavailableError instead of falling back to
    trusted local execution.
    """
    if not require_confinement:
        require_confinement = os.environ.get("HEX_REQUIRE_CONFINEMENT", "").strip().lower() in (
            "1", "true", "yes", "on",
        )

    ssh_host = os.environ.get("HEX_SSH_HOST", "").strip()
    backend = os.environ.get("HEX_SANDBOX_BACKEND", "").strip().lower()
    if (backend == "ssh" or ssh_host) and SSHSandbox.is_available():
        logger.info("Selected SSHSandbox for remote execution on %s", ssh_host or "<HEX_SSH_HOST>")
        return SSHSandbox.from_env(allowed_root=workspace_dir)

    if backend in CLOUD_SANDBOX_PRESETS:
        logger.info("Selected RemoteCliSandbox (%s preset)", backend)
        return remote_sandbox_from_preset(backend, allowed_root=workspace_dir)

    if backend in ("remote", "cloud") and RemoteCliSandbox.is_available():
        logger.info("Selected RemoteCliSandbox (cloud sandbox launcher)")
        return RemoteCliSandbox.from_env(allowed_root=workspace_dir)

    if BubblewrapSandbox.is_available():
        logger.info("Selected BubblewrapSandbox for container isolation")
        return BubblewrapSandbox(allowed_root=workspace_dir)

    if DockerPodmanSandbox.is_available():
        logger.info("Selected DockerPodmanSandbox for container isolation")
        return DockerPodmanSandbox(allowed_root=workspace_dir)

    if require_confinement:
        raise ConfinementUnavailableError(
            "Confinement is required (require_confinement/HEX_REQUIRE_CONFINEMENT) but no "
            "containment backend is available: install bubblewrap (Linux) or a working "
            "Docker/Podman daemon. Refusing to fall back to trusted local execution."
        )

    logger.info(
        "Selected RestrictedSubprocessSandbox: trusted local execution without filesystem confinement"
    )
    return RestrictedSubprocessSandbox(allowed_root=workspace_dir)

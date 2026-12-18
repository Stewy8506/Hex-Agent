"""PTY Process Supervisor & Circular Stream Registry.

Matches Hermes Agent background process architecture:
- Thread-safe background process lifecycle management (spawn, poll, read_output, wait, kill, list)
- POSIX pseudo-terminal (PTY) allocation with transparent pipe fallback
- Rolling 200 KB circular ring buffer (CircularOutputBuffer) with non-blocking background reader threads
- Monotonic timestamps and comprehensive process states (RUNNING, COMPLETED, FAILED, KILLED)
- atexit cleanup hook to prevent orphan or zombie processes on the host
"""

from __future__ import annotations

import atexit
import codecs
import enum
import json
import logging
import os
import re
import select
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harness_core.runtime.windows_job import close_windows_job, close_windows_process, spawn_windows_process
from harness_core.storage.sandbox import sanitize_environment

logger = logging.getLogger(__name__)

ANSI_REGEX = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def strip_ansi(text: str) -> str:
    """Strip ANSI escape sequences from terminal output."""
    return ANSI_REGEX.sub("", text)


class ProcessStatus(str, enum.Enum):
    """Execution status for background supervised processes."""

    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    KILLED = "killed"


def _pid_alive(pid: Any) -> bool:
    """Best-effort liveness probe that never signals the target on POSIX."""
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    try:
        os.kill(pid_int, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class CircularOutputBuffer:
    """Thread-safe circular ring buffer capping memory at max_chars (default 200 KB)."""

    def __init__(self, max_chars: int = 200_000) -> None:
        self.max_chars = max(1, max_chars)
        self._buffer: str = ""
        self._total_chars: int = 0
        self._lock = threading.Lock()

    @property
    def total_chars(self) -> int:
        with self._lock:
            return self._total_chars

    def append(self, text: str) -> None:
        if not text:
            return
        with self._lock:
            self._buffer += text
            self._total_chars += len(text)
            if len(self._buffer) > self.max_chars:
                self._buffer = self._buffer[-self.max_chars:]

    def read(self, offset: int = 0, limit: int = 2000) -> tuple[str, int, bool]:
        """Read a slice of output.

        Args:
            offset: Cumulative stream character offset. If offset is earlier than
                the start of the retained ring buffer, reads from buffer start.
            limit: Maximum characters to return.

        Returns:
            tuple[str, int, bool]: (slice_text, total_chars, has_more)
        """
        offset = max(0, int(offset))
        limit = max(0, int(limit))

        with self._lock:
            buf_len = len(self._buffer)
            total = self._total_chars
            buffer_start = max(0, total - buf_len)

            if offset < buffer_start:
                start_in_buf = 0
            else:
                start_in_buf = offset - buffer_start

            if start_in_buf >= buf_len:
                return ("", total, False)

            end_in_buf = min(buf_len, start_in_buf + limit)
            slice_text = self._buffer[start_in_buf:end_in_buf]
            has_more = end_in_buf < buf_len
            return (slice_text, total, has_more)

    def get_tail(
        self,
        n: int = 2000,
        strip_ansi: bool = False,
        strip_ansi_codes: bool = False,
    ) -> str:
        """Get the last n characters of the buffer."""
        should_strip = strip_ansi or strip_ansi_codes
        with self._lock:
            tail = self._buffer[-n:] if n > 0 else ""
        if should_strip:
            return ANSI_REGEX.sub("", tail)
        return tail

    def clear(self) -> None:
        """Reset the buffer and counters."""
        with self._lock:
            self._buffer = ""
            self._total_chars = 0


@dataclass
class ProcessSession:
    """Supervised process session tracking execution metadata and stream output."""

    id: str
    command: str
    cwd: str
    pid: int | None = None
    status: ProcessStatus = ProcessStatus.RUNNING
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    exit_code: int | None = None
    pty_enabled: bool = False
    buffer: CircularOutputBuffer = field(default_factory=CircularOutputBuffer)
    pty_master_fd: int | None = None
    process: Any = None
    _reader_thread: threading.Thread | None = field(default=None, repr=False)
    _stop_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def to_dict(self) -> dict[str, Any]:
        """Return serializable dictionary representation."""
        now = time.time()
        uptime = (self.finished_at or now) - self.started_at if self.started_at else 0.0
        return {
            "id": self.id,
            "command": self.command,
            "cwd": self.cwd,
            "pid": self.pid,
            "status": self.status.value if isinstance(self.status, ProcessStatus) else str(self.status),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "uptime": round(uptime, 2),
            "exit_code": self.exit_code,
            "pty_enabled": self.pty_enabled,
            "total_output_chars": self.buffer.total_chars,
        }

    def mark_finished(self, exit_code: int, status: ProcessStatus | None = None) -> None:
        """Mark session as finished, setting exit code and termination status."""
        if self.finished_at is None:
            self.finished_at = time.time()
        self.exit_code = exit_code
        if status is not None:
            self.status = status
        else:
            self.status = ProcessStatus.COMPLETED if exit_code == 0 else ProcessStatus.FAILED
        self._stop_event.set()


class ProcessRegistry:
    """Thread-safe background process supervisor with PTY and ring buffer stream management."""

    MAX_RETAINED_SESSIONS = 64
    CHECKPOINT_VERSION = 1

    def __init__(self, checkpoint_path: Path | str | None = None) -> None:
        self._processes: dict[str, ProcessSession] = {}
        self._lock = threading.RLock()
        self._checkpoint_path = Path(checkpoint_path) if checkpoint_path else None
        self._atexit_hook = atexit.register(self.cleanup_all)

    def _evict_finished_locked(self) -> int:
        """Drop the oldest finished sessions above the retention cap (lock held)."""
        excess = len(self._processes) - self.MAX_RETAINED_SESSIONS + 1
        if excess <= 0:
            return 0
        finished = sorted(
            (session for session in self._processes.values() if session.status != ProcessStatus.RUNNING),
            key=lambda session: session.finished_at or session.started_at,
        )
        for session in finished[:excess]:
            self._processes.pop(session.id, None)
        return min(excess, len(finished))

    def prune_finished(self) -> int:
        """Remove every finished session; returns how many were dropped."""
        with self._lock:
            finished = [session for session in self._processes.values() if session.status != ProcessStatus.RUNNING]
            for session in finished:
                self._processes.pop(session.id, None)
        if finished:
            self._checkpoint()
        return len(finished)

    def stats(self) -> dict[str, int]:
        """Count tracked sessions by status (for doctor/diagnostics)."""
        with self._lock:
            sessions = list(self._processes.values())
        counts: dict[str, int] = {"total": len(sessions), "running": 0, "completed": 0, "failed": 0, "killed": 0}
        for session in sessions:
            key = session.status.value if isinstance(session.status, ProcessStatus) else str(session.status)
            counts[key] = counts.get(key, 0) + 1
        return counts

    def _write_checkpoint(self, sessions: list[dict[str, Any]]) -> None:
        if self._checkpoint_path is None:
            return
        payload = {"version": self.CHECKPOINT_VERSION, "updated_at": time.time(), "sessions": sessions}
        try:
            self._checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._checkpoint_path.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(temporary, self._checkpoint_path)
        except OSError as exc:
            logger.debug("Could not write the process checkpoint: %s", exc)

    def _checkpoint(self) -> None:
        """Persist a small metadata snapshot of tracked sessions."""
        if self._checkpoint_path is None:
            return
        with self._lock:
            sessions = [
                {
                    "id": session.id,
                    "command": session.command,
                    "cwd": session.cwd,
                    "pid": session.pid,
                    "status": (
                        session.status.value
                        if isinstance(session.status, ProcessStatus)
                        else str(session.status)
                    ),
                    "started_at": session.started_at,
                    "finished_at": session.finished_at,
                }
                for session in self._processes.values()
            ]
        self._write_checkpoint(sessions)

    def recover_checkpoint(self) -> list[dict[str, Any]]:
        """Reconcile the persisted checkpoint at startup.

        Entries whose pid is gone are marked failed. Live pids are reported but
        never adopted into the writable registry: this process does not own
        their handles and must not signal them.
        """
        if self._checkpoint_path is None or not self._checkpoint_path.is_file():
            return []
        try:
            payload = json.loads(self._checkpoint_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Ignoring unreadable process checkpoint %s: %s", self._checkpoint_path, exc)
            return []
        raw_sessions = payload.get("sessions", []) if isinstance(payload, dict) else []
        reconciled: list[dict[str, Any]] = []
        for entry in raw_sessions:
            if not isinstance(entry, dict):
                continue
            alive = _pid_alive(entry.get("pid"))
            entry = {**entry, "alive": alive}
            if not alive and entry.get("status") == "running":
                entry["status"] = "failed"
                logger.warning(
                    "Process %s (pid %s) from a previous run is gone; marked failed",
                    entry.get("id"),
                    entry.get("pid"),
                )
            reconciled.append(entry)
        self._write_checkpoint(reconciled)
        return reconciled

    def spawn(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        use_pty: bool = True,
        argv: list[str] | None = None,
    ) -> ProcessSession:
        """Spawn a background process using PTY or pipe fallback.

        Args:
            command: Shell command string to execute (display only when argv is given).
            cwd: Working directory (defaults to current working directory).
            env: Optional environment variables dictionary (sanitized).
            use_pty: True to request pseudo-terminal allocation on POSIX systems.
            argv: Explicit argv to execute without a shell. Use this for confined
                or otherwise pre-built command lines.

        Returns:
            ProcessSession: The initialized and tracked process session.
        """
        if not command or not command.strip():
            raise ValueError("Command cannot be empty")

        working_dir = os.path.abspath(cwd or os.getcwd())
        if not os.path.isdir(working_dir):
            raise NotADirectoryError(f"Working directory does not exist: {working_dir}")

        proc_id = f"proc_{uuid.uuid4().hex[:12]}"

        spawn_env = sanitize_environment(env)
        spawn_env.setdefault("TERM", "xterm-256color")
        spawn_env.setdefault("PAGER", "cat")
        spawn_env.setdefault("GIT_PAGER", "cat")
        target: str | list[str] = list(argv) if argv is not None else command
        use_shell = argv is None

        master_fd: int | None = None
        slave_fd: int | None = None
        pty_enabled = False
        proc: subprocess.Popen | None = None

        if use_pty and os.name != "nt":
            try:
                import pty
                master_fd, slave_fd = pty.openpty()
                pty_enabled = True
            except (ImportError, OSError, AttributeError) as exc:
                logger.warning("PTY allocation unavailable (%s); falling back to standard pipe", exc)
                master_fd = None
                slave_fd = None
                pty_enabled = False

        if pty_enabled and slave_fd is not None:
            try:
                popen_kwargs: dict[str, Any] = {
                    "close_fds": True,
                }
                popen_kwargs["start_new_session"] = True

                proc = subprocess.Popen(
                    target,
                    shell=use_shell,
                    stdin=slave_fd,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    cwd=working_dir,
                    env=spawn_env,
                    **popen_kwargs,
                )
                # Parent must close the slave file descriptor immediately
                os.close(slave_fd)
                slave_fd = None
            except Exception as exc:
                logger.warning("PTY subprocess launch failed (%s); falling back to pipe mode", exc)
                if slave_fd is not None:
                    try:
                        os.close(slave_fd)
                    except OSError:
                        pass
                    slave_fd = None
                if master_fd is not None:
                    try:
                        os.close(master_fd)
                    except OSError:
                        pass
                    master_fd = None
                pty_enabled = False

        if not pty_enabled:
            popen_kwargs = {"close_fds": True}
            if os.name != "nt":
                popen_kwargs["start_new_session"] = True

            spawn_process = spawn_windows_process if os.name == "nt" else subprocess.Popen
            proc = spawn_process(
                target,
                shell=use_shell,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=working_dir,
                env=spawn_env,
                text=False,
                **popen_kwargs,
            )

        session = ProcessSession(
            id=proc_id,
            command=command,
            cwd=working_dir,
            pid=proc.pid if proc else None,
            status=ProcessStatus.RUNNING,
            started_at=time.time(),
            pty_enabled=pty_enabled,
            pty_master_fd=master_fd,
            process=proc,
        )

        with self._lock:
            self._evict_finished_locked()
            self._processes[session.id] = session
        self._checkpoint()

        reader_thread = threading.Thread(
            target=self._reader_loop,
            args=(session,),
            name=f"proc-reader-{session.id}",
            daemon=True,
        )
        session._reader_thread = reader_thread
        reader_thread.start()

        return session

    def _reader_loop(self, session: ProcessSession) -> None:
        """Background daemon reader thread streaming child output into the circular buffer."""
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

        if session.pty_enabled and session.pty_master_fd is not None:
            fd = session.pty_master_fd
        elif session.process and session.process.stdout:
            fd = session.process.stdout.fileno()
        else:
            return

        try:
            while os.name == "nt" or not session._stop_event.is_set():
                if os.name == "nt":
                    chunk = session.process.stdout.read1(4096)
                    if not chunk:
                        break
                    session.buffer.append(decoder.decode(chunk, final=False))
                    continue
                try:
                    rlist, _, _ = select.select([fd], [], [], 0.1)
                except (ValueError, OSError):
                    break

                if rlist:
                    try:
                        chunk = os.read(fd, 4096)
                        if not chunk:
                            # EOF reached
                            break
                        text = decoder.decode(chunk, final=False)
                        session.buffer.append(text)
                    except OSError:
                        # EIO on Linux PTY or closed fd
                        break
                else:
                    # Timeout check: if child process exited, drain and break
                    if session.process and session.process.poll() is not None:
                        break

            # Final drain of any remaining buffered bytes
            try:
                for _ in range(50 if os.name != "nt" else 0):
                    rlist, _, _ = select.select([fd], [], [], 0.02)
                    if not rlist:
                        break
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        break
                    text = decoder.decode(chunk, final=False)
                    session.buffer.append(text)
            except (ValueError, OSError):
                pass

            final_text = decoder.decode(b"", final=True)
            if final_text:
                session.buffer.append(final_text)

        except Exception as exc:
            logger.error("Error in process reader loop for %s: %s", session.id, exc)
        finally:
            # Reap exit code
            exit_code = 0
            if session.process:
                try:
                    exit_code = session.process.wait()
                except Exception:
                    exit_code = session.process.poll() or 0

            if os.name == "nt" and session.process is not None:
                close_windows_process(session.process)

            # Close master file descriptor
            if session.pty_master_fd is not None:
                try:
                    os.close(session.pty_master_fd)
                except OSError:
                    pass
                session.pty_master_fd = None

            # Close stdout in pipe mode
            if session.process and session.process.stdout:
                try:
                    session.process.stdout.close()
                except Exception:
                    pass

            # Update final status
            if session.status == ProcessStatus.RUNNING:
                status = ProcessStatus.COMPLETED if exit_code == 0 else ProcessStatus.FAILED
                session.mark_finished(exit_code, status)
            else:
                session.mark_finished(exit_code, session.status)
            self._checkpoint()

    def get(self, process_id: str) -> ProcessSession:
        """Retrieve process session by ID, or raise KeyError."""
        with self._lock:
            session = self._processes.get(process_id)
            if session is None:
                raise KeyError(f"Process not found: {process_id}")
            return session

    def poll(self, process_id: str) -> dict[str, Any]:
        """Check if process has terminated, update status, and return session dict."""
        session = self.get(process_id)
        if session.status == ProcessStatus.RUNNING and session.process is not None:
            ret = session.process.poll()
            if ret is not None:
                if session._reader_thread and session._reader_thread.is_alive():
                    # Let the reader drain the remaining output before the
                    # caller sees the terminal status (bounded, not a hang).
                    session._reader_thread.join(timeout=2.0)
                if session.status == ProcessStatus.RUNNING:
                    status = ProcessStatus.COMPLETED if ret == 0 else ProcessStatus.FAILED
                    session.mark_finished(ret, status)
                self._checkpoint()
        return session.to_dict()

    def read_output(
        self,
        process_id: str,
        offset: int = 0,
        limit: int = 2000,
    ) -> dict[str, Any]:
        """Read a slice of output from the circular buffer.

        Returns:
            dict containing process_id, status, output, offset, limit, total_chars, has_more, exit_code.
        """
        session = self.get(process_id)
        if session.status == ProcessStatus.RUNNING:
            self.poll(process_id)
        slice_text, total_chars, has_more = session.buffer.read(offset=offset, limit=limit)
        return {
            "process_id": session.id,
            "status": session.status.value if isinstance(session.status, ProcessStatus) else str(session.status),
            "output": slice_text,
            "offset": offset,
            "limit": limit,
            "total_chars": total_chars,
            "has_more": has_more,
            "exit_code": session.exit_code,
        }

    def get_tail_output(
        self,
        process_id: str,
        n: int = 2000,
        strip_ansi_codes: bool = False,
    ) -> str:
        """Get the last n characters of output for the specified process."""
        session = self.get(process_id)
        return session.buffer.get_tail(n=n, strip_ansi=strip_ansi_codes)

    def wait(self, process_id: str, timeout: float | None = None) -> dict[str, Any]:
        """Block until process finishes or timeout expires; return session dict."""
        session = self.get(process_id)
        if session.status != ProcessStatus.RUNNING:
            return session.to_dict()

        signaled = session._stop_event.wait(timeout=timeout)
        if signaled and session._reader_thread and session._reader_thread.is_alive():
            session._reader_thread.join(timeout=0.5)

        self.poll(process_id)
        return session.to_dict()

    def kill(self, process_id: str, force: bool = False) -> dict[str, Any]:
        """Terminate a background process and its entire process group."""
        session = self.get(process_id)
        if session.status != ProcessStatus.RUNNING:
            return session.to_dict()

        pid = session.pid
        if os.name == "nt" and session.process is not None:
            session.status = ProcessStatus.KILLED
            close_windows_job(session.process)
            session.process.wait(timeout=3.0)
        elif pid is not None and session.process is not None:
            sig = signal.SIGKILL if force else signal.SIGTERM
            try:
                if hasattr(os, "killpg") and hasattr(os, "getpgid"):
                    try:
                        pgid = os.getpgid(pid)
                        os.killpg(pgid, sig)
                    except (ProcessLookupError, OSError):
                        try:
                            os.kill(pid, sig)
                        except (ProcessLookupError, OSError):
                            pass
                else:
                    os.kill(pid, sig)
            except (ProcessLookupError, OSError):
                pass

            # Wait briefly for graceful exit
            try:
                session.process.wait(timeout=1.0 if not force else 0.3)
            except (subprocess.TimeoutExpired, Exception):
                if not force:
                    try:
                        if hasattr(os, "killpg") and hasattr(os, "getpgid"):
                            try:
                                pgid = os.getpgid(pid)
                                os.killpg(pgid, signal.SIGKILL)
                            except (ProcessLookupError, OSError):
                                os.kill(pid, signal.SIGKILL)
                        else:
                            os.kill(pid, signal.SIGKILL)
                        session.process.wait(timeout=0.5)
                    except Exception:
                        pass

        session.status = ProcessStatus.KILLED
        exit_code = session.process.poll() if session.process else -9
        if exit_code is None:
            exit_code = -9
        session.mark_finished(exit_code, ProcessStatus.KILLED)
        self._checkpoint()

        # Signal stop event and join reader thread
        session._stop_event.set()
        if session._reader_thread and session._reader_thread.is_alive():
            session._reader_thread.join(timeout=0.5)

        if session.pty_master_fd is not None:
            try:
                os.close(session.pty_master_fd)
            except OSError:
                pass
            session.pty_master_fd = None

        return session.to_dict()

    def list_processes(self, status_filter: str | None = None) -> list[dict[str, Any]]:
        """List tracked processes sorted by start time, optionally filtered by status."""
        with self._lock:
            sessions = list(self._processes.values())

        for s in sessions:
            if s.status == ProcessStatus.RUNNING:
                self.poll(s.id)

        if status_filter:
            filter_val = status_filter.lower().strip()
            sessions = [
                s for s in sessions
                if (s.status.value if isinstance(s.status, ProcessStatus) else str(s.status)).lower() == filter_val
            ]

        sessions.sort(key=lambda s: s.started_at)
        return [s.to_dict() for s in sessions]

    def cleanup_all(self) -> None:
        """Terminate all running background processes and release system resources."""
        with self._lock:
            sessions = list(self._processes.values())

        for session in sessions:
            if session.status == ProcessStatus.RUNNING and session.process is not None:
                try:
                    self.kill(session.id, force=True)
                except Exception as exc:
                    logger.debug("Error killing process %s during cleanup: %s", session.id, exc)

            if os.name == "nt" and session.process is not None:
                close_windows_process(session.process)
            if session.pty_master_fd is not None:
                try:
                    os.close(session.pty_master_fd)
                except OSError:
                    pass
                session.pty_master_fd = None

            if session._reader_thread and session._reader_thread.is_alive():
                session._stop_event.set()
                session._reader_thread.join(timeout=0.5)

    def close(self) -> None:
        """Unregister atexit hook and clean up all processes."""
        try:
            atexit.unregister(self.cleanup_all)
        except Exception:
            pass
        self.cleanup_all()


_GLOBAL_REGISTRY: ProcessRegistry | None = None
_GLOBAL_REGISTRY_LOCK = threading.Lock()


def _default_process_checkpoint_path() -> Path:
    home = os.getenv("HEX_HOME") or str(Path.home() / ".hex")
    return Path(home) / "processes.json"


def get_process_registry() -> ProcessRegistry:
    """Retrieve the singleton ProcessRegistry instance."""
    global _GLOBAL_REGISTRY
    if _GLOBAL_REGISTRY is None:
        with _GLOBAL_REGISTRY_LOCK:
            if _GLOBAL_REGISTRY is None:
                registry = ProcessRegistry(checkpoint_path=_default_process_checkpoint_path())
                registry.recover_checkpoint()
                _GLOBAL_REGISTRY = registry
    return _GLOBAL_REGISTRY


def reset_process_registry() -> None:
    """Reset and clean up the singleton ProcessRegistry (used in testing)."""
    global _GLOBAL_REGISTRY
    with _GLOBAL_REGISTRY_LOCK:
        if _GLOBAL_REGISTRY is not None:
            _GLOBAL_REGISTRY.close()
            _GLOBAL_REGISTRY = None

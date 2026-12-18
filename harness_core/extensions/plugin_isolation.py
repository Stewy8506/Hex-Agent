"""Host side of subprocess plugin isolation.

An isolated plugin runs in a child process (see ``plugin_runner``): metadata
registrations arrive as JSON lines, and callable contributions are proxied over
a request/response protocol with bounded timeouts. The child is terminated when
the plugin is unloaded.
"""

from __future__ import annotations

import contextlib
import json
import logging
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from .plugin_api import PluginError

logger = logging.getLogger(__name__)


class IsolatedPluginProcess:
    """A plugin running in a child process, driven over JSON lines."""

    def __init__(self, plugin_id: str, root: Path, *, timeout: float = 30.0) -> None:
        self.plugin_id = plugin_id
        self.root = Path(root)
        self.timeout = float(timeout)
        self._process: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._pending: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        self._sequence = 0
        self._registrations: list[dict[str, Any]] = []
        self._ready = threading.Event()
        self._error = ""
        self._reader: threading.Thread | None = None
        self._closed = False

    def start(self) -> list[dict[str, Any]]:
        """Spawn the runner and return its registrations once it is ready."""
        self._process = subprocess.Popen(
            [sys.executable, "-m", "harness_core.extensions.plugin_runner", str(self.root)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._reader = threading.Thread(
            target=self._read_loop, name=f"plugin-runner-{self.plugin_id}", daemon=True
        )
        self._reader.start()
        if not self._ready.wait(self.timeout):
            self.close()
            raise PluginError(f"plugin {self.plugin_id!r} did not register within {self.timeout}s")
        if self._error:
            self.close()
            raise PluginError(self._error)
        return list(self._registrations)

    def _read_loop(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        try:
            for raw in process.stdout:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    message = json.loads(raw)
                except json.JSONDecodeError:
                    logger.warning("plugin runner %s emitted non-JSON output", self.plugin_id)
                    continue
                if not isinstance(message, dict):
                    continue
                kind = message.get("type")
                if kind == "register":
                    self._registrations.append(message)
                elif kind == "ready":
                    self._ready.set()
                elif kind == "error":
                    self._error = str(message.get("error") or "plugin registration failed")
                    self._ready.set()
                elif kind == "result":
                    request_id = str(message.get("requestId") or "")
                    with self._lock:
                        entry = self._pending.pop(request_id, None)
                    if entry is not None:
                        event, box = entry
                        box.update(message)
                        event.set()
        except (OSError, ValueError) as exc:
            logger.warning("plugin runner %s reader stopped: %s", self.plugin_id, exc)
        finally:
            self._ready.set()
            with self._lock:
                pending = list(self._pending.values())
                self._pending.clear()
            for event, box in pending:
                box["ok"] = False
                box["error"] = "plugin process exited"
                event.set()

    def _send(self, payload: dict[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None:
            raise PluginError(f"plugin process {self.plugin_id!r} is not running")
        with self._write_lock:
            process.stdin.write(json.dumps(payload) + "\n")
            process.stdin.flush()

    def invoke(
        self,
        key: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> Any:
        """Call a registered handler in the child and return its value."""
        with self._lock:
            self._sequence += 1
            request_id = f"req-{self._sequence}"
            event = threading.Event()
            box: dict[str, Any] = {}
            self._pending[request_id] = (event, box)
        try:
            self._send(
                {
                    "type": "invoke",
                    "id": key,
                    "requestId": request_id,
                    "args": list(args),
                    "kwargs": kwargs,
                }
            )
            wait = self.timeout if timeout is None else float(timeout)
            if not event.wait(wait):
                raise TimeoutError(f"plugin {self.plugin_id!r} did not answer within {wait}s")
        finally:
            with self._lock:
                self._pending.pop(request_id, None)
        if not box.get("ok"):
            raise PluginError(str(box.get("error") or "plugin invocation failed"))
        return box.get("value")

    def close(self) -> None:
        """Shut the child down, killing it if it does not exit promptly."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        process = self._process
        if process is not None:
            with contextlib.suppress(PluginError, OSError, ValueError):
                self._send({"type": "shutdown"})
            with contextlib.suppress(OSError, ValueError):
                if process.stdin is not None:
                    process.stdin.close()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        if self._reader is not None:
            self._reader.join(timeout=2)

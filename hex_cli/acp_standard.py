"""Standard Agent Client Protocol (ACP) compatibility helpers.

HEX answers its own ACP dialect by default. A client that sends the standard
initialize parameters (an integer ``protocolVersion`` plus
``clientCapabilities``, instead of HEX's ``hexContractVersion``) switches the
server into standard mode: the initialize result gains the standard fields and
every ``session/update`` gains a standard ``update`` object alongside HEX's
private fields, so both kinds of client can consume the same stream.
"""

from __future__ import annotations

from typing import Any

STANDARD_PROTOCOL_VERSION = 1


class ACPClientError(RuntimeError):
    """A request to the ACP client failed or used an unadvertised capability."""


class ACPClientTimeout(ACPClientError, TimeoutError):
    """The ACP client did not answer a server-initiated request in time."""


class ACPStandardClientMixin:
    """Standard ACP client capabilities (``fs/*`` and ``terminal/*``).

    These call back into the client with :meth:`client_request` (implemented by
    the server) and fail with a clear error when the client did not advertise
    the capability during ``initialize``.
    """

    def _client_capabilities(self) -> dict[str, Any]:
        capabilities = getattr(self, "_acp_client_capabilities", None)
        return capabilities if isinstance(capabilities, dict) else {}

    def _require_client_capability(self, *path: str) -> None:
        node: Any = self._client_capabilities()
        for key in path:
            if not isinstance(node, dict) or not node.get(key):
                raise ACPClientError(f"client did not advertise {'/'.join(path)}")
            node = node[key]

    def client_read_text_file(
        self,
        session_id: str,
        path: str,
        *,
        line: int | None = None,
        limit: int | None = None,
        timeout: float = 30.0,
    ) -> str:
        """Ask the client to read a text file (``fs/read_text_file``)."""
        self._require_client_capability("fs", "readTextFile")
        params: dict[str, Any] = {"sessionId": session_id, "path": path}
        if line is not None:
            params["line"] = int(line)
            params["limit"] = int(limit or 200)
        result = self.client_request("fs/read_text_file", params, timeout=timeout)
        return str(result.get("content", ""))

    def client_write_text_file(
        self, session_id: str, path: str, content: str, *, timeout: float = 30.0
    ) -> None:
        """Ask the client to write a text file (``fs/write_text_file``)."""
        self._require_client_capability("fs", "writeTextFile")
        self.client_request(
            "fs/write_text_file",
            {"sessionId": session_id, "path": path, "content": str(content)},
            timeout=timeout,
        )

    def client_terminal_create(
        self,
        session_id: str,
        command: str,
        *,
        args: list[str] | None = None,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        output_byte_limit: int | None = None,
        timeout: float = 30.0,
    ) -> str:
        """Ask the client to create a terminal (``terminal/create``)."""
        self._require_client_capability("terminal")
        params: dict[str, Any] = {"sessionId": session_id, "command": command, "args": list(args or [])}
        if env:
            params["env"] = {str(key): str(value) for key, value in env.items()}
        if cwd:
            params["cwd"] = cwd
        if output_byte_limit is not None:
            params["outputByteLimit"] = int(output_byte_limit)
        result = self.client_request("terminal/create", params, timeout=timeout)
        return str(result.get("terminalId", ""))

    def client_terminal_output(self, session_id: str, terminal_id: str, *, timeout: float = 30.0) -> dict[str, Any]:
        """Ask the client for terminal output (``terminal/output``)."""
        self._require_client_capability("terminal")
        return self.client_request(
            "terminal/output", {"sessionId": session_id, "terminalId": terminal_id}, timeout=timeout
        )

    def client_terminal_wait(
        self, session_id: str, terminal_id: str, *, timeout: float = 30.0
    ) -> dict[str, Any]:
        """Ask the client to wait for terminal exit (``terminal/wait_for_exit``)."""
        self._require_client_capability("terminal")
        return self.client_request(
            "terminal/wait_for_exit", {"sessionId": session_id, "terminalId": terminal_id}, timeout=timeout
        )

    def client_terminal_kill(self, session_id: str, terminal_id: str, *, timeout: float = 30.0) -> dict[str, Any]:
        """Ask the client to kill a terminal (``terminal/kill``)."""
        self._require_client_capability("terminal")
        return self.client_request(
            "terminal/kill", {"sessionId": session_id, "terminalId": terminal_id}, timeout=timeout
        )

    def client_terminal_release(self, session_id: str, terminal_id: str, *, timeout: float = 30.0) -> dict[str, Any]:
        """Ask the client to release a terminal (``terminal/release``)."""
        self._require_client_capability("terminal")
        return self.client_request(
            "terminal/release", {"sessionId": session_id, "terminalId": terminal_id}, timeout=timeout
        )


def is_standard_initialize(params: dict[str, Any]) -> bool:
    """True when the client speaks standard ACP rather than HEX's dialect."""
    if not isinstance(params, dict) or params.get("hexContractVersion") is not None:
        return False
    version = params.get("protocolVersion")
    return isinstance(version, int) and not isinstance(version, bool)


def standard_initialize_fields(agent_version: str) -> dict[str, Any]:
    """The standard ACP initialize result fields."""
    return {
        "protocolVersion": STANDARD_PROTOCOL_VERSION,
        "agentCapabilities": {
            "loadSession": True,
            "promptCapabilities": {
                "image": True,
                "audio": False,
                "embeddedContext": True,
            },
        },
        "authMethods": [],
        "agentInfo": {"name": "HEX", "version": agent_version},
    }


def standard_update(params: dict[str, Any]) -> dict[str, Any] | None:
    """Map a HEX ``session/update`` payload onto the standard ACP update shape."""
    update_type = params.get("updateType")
    if update_type in ("agent_response", "agent_thought"):
        text = str(params.get("delta") or "")
        if not text:
            return None
        return {
            "sessionUpdate": (
                "agent_message_chunk" if update_type == "agent_response" else "agent_thought_chunk"
            ),
            "content": {"type": "text", "text": text},
        }
    if update_type == "tool":
        tool = params.get("tool") if isinstance(params.get("tool"), dict) else {}
        call_id = str(tool.get("callId") or tool.get("toolId") or "tool")
        event_type = tool.get("eventType")
        if event_type == "start":
            return {
                "sessionUpdate": "tool_call",
                "toolCallId": call_id,
                "title": str(tool.get("toolId") or "tool"),
                "status": "in_progress",
            }
        return {
            "sessionUpdate": "tool_call_update",
            "toolCallId": call_id,
            "status": "failed" if event_type == "error" else "completed",
        }
    if update_type == "mode":
        return {
            "sessionUpdate": "current_mode_update",
            "currentModeId": str(params.get("mode") or "agent"),
        }
    if update_type == "plan":
        plan = params.get("plan") if isinstance(params.get("plan"), dict) else {}
        markdown = str(plan.get("markdown") or "")
        entries: list[dict[str, str]] = []
        for line in markdown.splitlines():
            stripped = line.strip()
            if not stripped.startswith(("- ", "* ")):
                continue
            content = stripped[2:].strip()
            status = "pending"
            lowered = content.lower()
            if lowered.startswith("[x]"):
                status, content = "completed", content[3:].strip()
            elif lowered.startswith("[ ]") or lowered.startswith("[~]"):
                status, content = "in_progress", content[3:].strip()
            if content:
                entries.append({"content": content, "priority": "medium", "status": status})
        return {"sessionUpdate": "plan", "entries": entries} if entries else None
    return None

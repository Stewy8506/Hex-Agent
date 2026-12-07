"""HEX private ACP-style JSON-RPC 2.0 stdio server.

This is HEX's *internal* Agent Client Protocol dialect, spoken by HEX's own Rust
desktop/TUI clients. It is NOT a certified implementation of the standard Agent
Client Protocol: it uses an MCP-style ``protocolVersion`` string, custom
approval/update payloads, and does not expose the standard
authenticate/permission/fs/terminal/mode surfaces. Compatibility with standard
ACP editors (Zed, VSCode, Neovim, Cursor) is unverified — the matching HEX Rust
client is not proof of third-party editor interop. The ``initialize`` result
advertises ``protocolDialect`` so a client can detect this explicitly.

Dispatched methods:
- initialize, ping
- session/new, session/load, session/list, session/models
- session/prompt, session/cancel, session/command
- session/history, session/historyContent, session/toolResult, session/subagents
- session/approvalDecision
- session/clarifyResponse
- tools/list, tools/call, tools/policy/get, tools/policy/set
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from harness_core import __version__
from harness_core.config_loader import (
    ConfigParseError,
    parse_config_yaml_text,
    parse_env_file_text,
    update_env_file_atomic,
    write_config_yaml_atomic,
)
from harness_core.core.reasoning_effort import EFFORT_LADDER
from harness_core.extensions.errors import ExtensionRevisionConflict
from harness_core.tool_policy import (
    ToolPolicy,
    normalize_tool_policy_mode,
    tool_policy_overrides,
    validate_tool_policy_name,
)

logger = logging.getLogger(__name__)


_SECRET_TEXT_NAMES = (
    "key", "api_key", "apikey", "api-key", "token", "access_token",
    "auth_token", "refresh_token", "id_token", "secret", "client_secret",
    "password", "passwd", "authorization", "x-api-key", "x-auth-token",
)


def _redact_sensitive_text(text: object) -> str:
    """Mask credentials embedded in arbitrary text before it reaches a client.

    Provider discovery errors can echo the request URL (e.g. Gemini's
    ``?key=...``) or an Authorization header; returning that raw would leak the
    configured API key/token to any ACP client consuming ``session/models``.
    """
    s = str(text)
    names = "|".join(re.escape(n) for n in _SECRET_TEXT_NAMES)
    s = re.sub(
        rf"([?&](?:{names})=)[^&\s\"'<>]+",
        r"\1[REDACTED]",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(
        r"(Bearer\s+)[A-Za-z0-9._\-+/=]+",
        r"\1[REDACTED]",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(
        rf"\b((?:{names})\s*[=:]\s*)[\"']?[^\s\"',;}}\[\]]+",
        r"\1[REDACTED]",
        s,
        flags=re.IGNORECASE,
    )
    return s


def _sanitize_provider_endpoint(value: object) -> str:
    text = str(value or "").strip().rstrip("/")
    try:
        parsed = urlsplit(text)
        if parsed.username or parsed.password or "@" in parsed.netloc:
            text = urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", ""))
        else:
            text = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
        parsed.port
    except ValueError:
        return "[invalid endpoint]"
    return text or "[not set]"


def _validate_provider_endpoint(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("baseUrl must be a string")
    text = value.strip().rstrip("/")
    if not text:
        return ""
    if len(text) > CONFIG_TEXT_MAX_LENGTH:
        raise ValueError(f"baseUrl must be at most {CONFIG_TEXT_MAX_LENGTH} characters")
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError("baseUrl must not contain whitespace or control characters")
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("baseUrl must be a valid HTTP(S) URL") from exc
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("baseUrl must be an absolute HTTP(S) URL")
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("baseUrl port must be between 1 and 65535")
    if parsed.username or parsed.password or "@" in parsed.netloc:
        raise ValueError("baseUrl must not include user information")
    if parsed.query or parsed.fragment:
        raise ValueError("baseUrl must not include a query string or fragment")
    return text


def _bounded_tool_preview(payload: Any, *, error: bool = False) -> str:
    """Display-only JSON preview; never traverse or serialize the full result."""
    limit = 4000 if error else 300
    max_string = 1024 if error else 256
    nodes_left = 128
    priority = ("exit_code", "stderr", "error")
    hidden_keys = {"_replayed", "_replayed_from_call_id", "_call_id", "_duration_ms", "_result_sha256"}

    def quoted(value: str, budget: int, cap: int = max_string) -> tuple[str, bool]:
        prefix = value[:min(cap, budget)]
        truncated = len(prefix) < len(value)
        text = json.dumps(prefix + ("..." if truncated else ""))
        if len(text) <= budget:
            return text, truncated
        # Only bounded prefixes are encoded, even for multi-megabyte strings.
        low, high = 0, len(prefix)
        while low < high:
            mid = (low + high + 1) // 2
            if len(json.dumps(prefix[:mid] + "...")) <= budget:
                low = mid
            else:
                high = mid - 1
        return json.dumps(prefix[:low] + "..."), True

    def visit(value: Any, budget: int, depth: int) -> tuple[str, bool]:
        nonlocal nodes_left
        nodes_left -= 1
        if depth >= 6 or nodes_left <= 0:
            return '"..."', True
        if isinstance(value, str):
            return quoted(value, budget)
        if value is None or isinstance(value, (bool, float, int)):
            if isinstance(value, int) and value.bit_length() > 256:
                return '"..."', True
            try:
                text = json.dumps(value, allow_nan=False)
            except ValueError:
                return "null", True
            return (text, False) if len(text) <= budget else ('"..."', True)
        if isinstance(value, (dict, list, tuple)):
            if budget < 32:
                return '"..."', True
            is_dict = isinstance(value, dict)
            parts: list[str] = []
            used = 2
            truncated = False
            marker = '"_truncated": true' if is_dict else '"..."'

            def entries() -> Any:
                if is_dict:
                    for key in priority:
                        if key in value and key not in hidden_keys:
                            yield key, value[key]
                    for key, child in value.items():
                        if key not in priority and key not in hidden_keys:
                            yield key, child
                else:
                    yield from enumerate(value)

            total_entries = (
                sum(1 for key in value if key not in hidden_keys)
                if is_dict
                else len(value)
            )
            count = 0
            for key, child in entries():
                # Reserve closing delimiters and an explicit truncation marker.
                remaining = budget - used - len(marker) - 4
                if nodes_left <= 1 or remaining < 24:
                    truncated = True
                    break
                label = ""
                if is_dict:
                    key_text, key_cut = quoted(key if isinstance(key, str) else "<key>", remaining - 8, 64)
                    label = key_text + ": "
                    truncated |= key_cut
                child_budget = remaining - len(label) - (2 if parts else 0)
                if child_budget < 8:
                    truncated = True
                    break
                # A large stderr must not crowd out the error or exit code.
                if is_dict and key in priority:
                    child_budget = min(child_budget, max(8, budget // 3))
                text, child_cut = visit(child, child_budget, depth + 1)
                parts.append(label + text)
                used += len(label) + len(text) + (2 if len(parts) > 1 else 0)
                truncated |= child_cut
                count += 1
            truncated |= count < total_entries
            if truncated:
                parts.append(marker)
            opening, closing = ("{", "}") if is_dict else ("[", "]")
            return opening + ", ".join(parts) + closing, truncated
        # Avoid arbitrary __str__/__repr__ implementations with unbounded output.
        return quoted("<" + type(value).__name__[:64] + ">", budget)

    if error and not isinstance(payload, dict):
        payload = {"error": payload}
    if isinstance(payload, str):
        # Preserve plain success chips while bounding their UTF-8 wire size.
        return payload[:limit].encode("utf-8", errors="replace")[:limit].decode("utf-8", errors="ignore")
    return visit(payload, limit, 0)[0]


_TOOL_DIFF_MAX_CHARS = 16_000


def _extract_tool_diff(payload: Any) -> str | None:
    """Pull the display diff out of a tool result so it survives separately.

    File-edit tools attach a bounded unified diff under ``result["diff"]``;
    removing it from the payload first keeps the tiny JSON preview budget for
    the fields that actually summarize the call.
    """
    if not isinstance(payload, dict):
        return None
    diff = payload.pop("diff", None)
    if not isinstance(diff, str) or not diff.strip():
        return None
    if len(diff) <= _TOOL_DIFF_MAX_CHARS:
        return diff
    return diff[:_TOOL_DIFF_MAX_CHARS] + "\n[...diff truncated]"


_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"


class _ThinkSplitter:
    """Routes ``<think>`` blocks to thought deltas, the rest to answer deltas.

    Tags may split across chunk boundaries, so a short tail always stays
    buffered until a full tag is seen; an unterminated thought flushes as
    thought text when the stream ends. Models without think tags stream
    entirely as answer text and no thought deltas are ever emitted.
    """

    def __init__(self) -> None:
        self._buf = ""
        self.in_thought = False

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        self._buf += chunk
        while self._buf:
            open_tag, close_tag = (
                (_THINK_CLOSE, _THINK_OPEN) if self.in_thought else (_THINK_OPEN, _THINK_CLOSE)
            )
            idx = self._buf.find(open_tag)
            if idx == -1:
                # Defer only a suffix that could still be a partial tag.
                tail = ""
                for size in range(min(len(self._buf), len(open_tag) - 1), 0, -1):
                    if self._buf.endswith(open_tag[:size]):
                        tail = self._buf[-size:]
                        break
                keep_len = len(self._buf) - len(tail)
                if keep_len:
                    out.append(("thought" if self.in_thought else "answer", self._buf[:keep_len]))
                    self._buf = tail
                break
            kind = "thought" if self.in_thought else "answer"
            if idx:
                out.append((kind, self._buf[:idx]))
            self._buf = self._buf[idx + len(open_tag):]
            self.in_thought = not self.in_thought
        return out

    def flush(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        if self._buf:
            out.append(("thought" if self.in_thought else "answer", self._buf))
            self._buf = ""
        return out


_MAX_ATTACHMENTS = 10
_MAX_ATTACHMENT_BYTES = 65_536
_MAX_ATTACHMENT_TOTAL_BYTES = 262_144


def _render_attachments(attachments: Any) -> str:
    """Render client-picked files as bounded fenced blocks appended to the prompt.

    Paths come from the operator's own machine via the desktop file picker —
    the same trust domain that chose them — but each file is size-bounded and
    the total budget is enforced before anything reaches the model.
    """
    if attachments is None:
        return ""
    if not isinstance(attachments, list) or any(
        not isinstance(item, str) for item in attachments
    ):
        raise ValueError("attachments must be a list of file paths")
    if len(attachments) > _MAX_ATTACHMENTS:
        raise ValueError(f"Too many attachments; max is {_MAX_ATTACHMENTS} files")
    blocks: list[str] = []
    total = 0
    for raw in attachments:
        path = Path(raw).expanduser()
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise ValueError(f"Attachment unreadable: {raw} ({exc})") from None
        total += len(data)
        if total > _MAX_ATTACHMENT_TOTAL_BYTES:
            raise ValueError("Attachments exceed the total size budget (256 KiB)")
        text = data[:_MAX_ATTACHMENT_BYTES].decode("utf-8", errors="replace")
        blocks.append(f"[Attached file: {path}]\n```text\n{text}\n```")
    if not blocks:
        return ""
    return "\n\n" + "\n\n".join(blocks)


def build_conversation_history(
    records: Sequence[dict[str, Any]], limit: int = 10
) -> list[dict[str, Any]]:
    """Rebuild model context from durable turns without dropping tool work (B41).

    Previously only prompt/response text survived, so tool results and reasoning
    vanished from follow-up turns. Structured rows keep each turn's tool calls
    paired with their outcomes.
    """
    history: list[dict[str, Any]] = []
    for turn in list(records)[-limit:]:
        if not isinstance(turn, dict):
            continue
        if turn.get("prompt"):
            history.append({"role": "user", "content": str(turn["prompt"])})
        for event in (turn.get("tool_calls") or [])[-20:]:
            if not isinstance(event, dict):
                continue
            payload = event.get("payload", "")
            if isinstance(payload, str):
                content = payload[:1500]
            else:
                content = json.dumps(payload, default=str)[:1500]
            history.append({
                "role": "tool",
                "tool": str(event.get("tool") or event.get("toolId") or "tool"),
                "status": str(event.get("event") or event.get("eventType") or "complete"),
                "content": content,
            })
        if turn.get("reasoning"):
            history.append({"role": "reasoning", "content": str(turn["reasoning"])[:1200]})
        if turn.get("response"):
            history.append({"role": "assistant", "content": str(turn["response"])})
    return history


class SQLiteHistory(Sequence[dict[str, Any]]):
    """Append-only transcript handle. No connections or records are retained."""

    def __init__(self, path: Path, session_id: str) -> None:
        self.path = path
        self.session_id = session_id

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=30)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS history (
                    session_id TEXT NOT NULL,
                    turn_index INTEGER NOT NULL,
                    record_json TEXT NOT NULL,
                    task_id TEXT,
                    metadata_json TEXT NOT NULL,
                    prompt TEXT,
                    response TEXT,
                    prompt_chars INTEGER NOT NULL,
                    response_chars INTEGER NOT NULL,
                    PRIMARY KEY (session_id, turn_index)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS history_tasks ON history(session_id, task_id)")

    def _insert(self, conn: sqlite3.Connection, index: int, record: dict[str, Any]) -> None:
        prompt = record.get("prompt")
        response = record.get("response")
        prompt = prompt if isinstance(prompt, str) else None
        response = response if isinstance(response, str) else None
        metadata = dict(record)
        for name, text in (("prompt", prompt), ("response", response)):
            if text is not None:
                metadata[name] = ""
        task_id = record.get("task_id")
        conn.execute("""
            INSERT INTO history VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id, turn_index) DO NOTHING
        """, (
            self.session_id, index, json.dumps(record, ensure_ascii=False),
            str(task_id) if task_id is not None else None,
            json.dumps(metadata, ensure_ascii=False), prompt, response,
            len(prompt) if prompt is not None else 0,
            len(response) if response is not None else 0,
        ))

    def migrate(self, records: Sequence[dict[str, Any]]) -> None:
        self.initialize()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for index, record in enumerate(records):
                self._insert(conn, index, record)

    def append(self, record: dict[str, Any]) -> None:
        with self._connect() as conn:
            # Allocate ordinals inside the write transaction, including across threads.
            conn.execute("BEGIN IMMEDIATE")
            index = conn.execute(
                "SELECT COALESCE(MAX(turn_index) + 1, 0) FROM history WHERE session_id = ?",
                (self.session_id,),
            ).fetchone()[0]
            self._insert(conn, index, record)

    def delete_all(self) -> None:
        """Remove every transcript row for this session (session/delete)."""
        self.initialize()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM history WHERE session_id = ?", (self.session_id,))

    def __len__(self) -> int:
        with self._connect() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM history WHERE session_id = ?", (self.session_id,)
            ).fetchone()[0]

    def __getitem__(self, index: int | slice) -> Any:
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(len(self)))]
        if not isinstance(index, int):
            raise TypeError("History indices must be integers or slices")
        if index < 0:
            index += len(self)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT record_json FROM history WHERE session_id = ? AND turn_index = ?",
                (self.session_id, index),
            ).fetchone()
        if row is None:
            raise IndexError("History index out of range")
        return json.loads(row[0])

    def __iter__(self) -> Iterator[dict[str, Any]]:
        for index in range(len(self)):
            yield self[index]

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, Sequence):
            return NotImplemented
        return len(self) == len(other) and all(a == b for a, b in zip(self, other))

    def has_task(self, task_id: str) -> bool:
        with self._connect() as conn:
            return conn.execute(
                "SELECT 1 FROM history WHERE session_id = ? AND task_id = ? LIMIT 1",
                (self.session_id, task_id),
            ).fetchone() is not None

    def task_ids(self) -> set[str]:
        with self._connect() as conn:
            return {row[0] for row in conn.execute(
                "SELECT DISTINCT task_id FROM history WHERE session_id = ? AND task_id IS NOT NULL AND task_id != ''",
                (self.session_id,),
            )}

    @staticmethod
    def _clip_prefix(text: str, budget: int) -> str:
        # Budget for default JSON escaping too, which is at least as large as the
        # server's ensure_ascii=False UTF-8 encoding (notably for astral Unicode).
        if len(json.dumps(text)) - 2 <= budget:
            return text
        low, high = 0, len(text)
        while low < high:
            mid = (low + high + 1) // 2
            if len(json.dumps(text[:mid])) - 2 <= budget:
                low = mid
            else:
                high = mid - 1
        return text[:low]

    def page(self, before: int, limit: int, base: dict[str, Any] | None = None) -> dict[str, Any]:
        result = dict(base or {})
        with self._connect() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM history WHERE session_id = ?", (self.session_id,)
            ).fetchone()[0]
            if before > count:
                raise ValueError("before exceeds historyCount")
            start = max(0, before - limit)
            # Reject impossible metadata pages without allocating their full JSON.
            metadata_bytes = conn.execute("""
                SELECT COALESCE(SUM(length(CAST(metadata_json AS BLOB))), 0)
                FROM history WHERE session_id = ? AND turn_index >= ? AND turn_index < ?
            """, (self.session_id, start, before)).fetchone()[0]
            if metadata_bytes > 64 * 1024:
                raise ValueError("History page metadata exceeds 64 KiB")
            records = []
            text_fields = []
            for index, metadata, pc, rc, pt, rt in conn.execute("""
                SELECT turn_index, metadata_json, prompt_chars, response_chars,
                       prompt IS NOT NULL, response IS NOT NULL
                FROM history WHERE session_id = ? AND turn_index >= ? AND turn_index < ?
                ORDER BY turn_index
            """, (self.session_id, start, before)):
                record = json.loads(metadata)
                record.update(turnIndex=index, promptChars=pc, responseChars=rc)
                records.append(record)
                for name, is_text in (("prompt", pt), ("response", rt)):
                    if is_text:
                        text_fields.append((record, index, name))
            result.update(history=records, historyCount=count)
            if start > 0 and records:
                result["nextBefore"] = records[0]["turnIndex"]
            remaining = 64 * 1024 - len(json.dumps(result).encode("utf-8"))
            if remaining < 0:
                raise ValueError("History page metadata exceeds 64 KiB")
            budget = remaining // max(1, len(text_fields))
            for record, index, name in text_fields:
                cap = min(4096, budget)
                # BLOB slicing also preserves embedded NULs. At most four UTF-8
                # bytes per Unicode character; never select the original JSON.
                raw = conn.execute(
                    f"SELECT substr(CAST({name} AS BLOB), 1, ?) FROM history WHERE session_id = ? AND turn_index = ?",
                    (cap * 4, self.session_id, index),
                ).fetchone()[0]
                prefix = raw.decode("utf-8", errors="ignore")[:cap]
                record[name] = self._clip_prefix(prefix, budget)
        return result

    def content(self, index: int, name: str, offset: int, limit: int) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                f"""SELECT {name}_chars, {name} IS NOT NULL,
                           length({name}) = {name}_chars, substr({name}, ?, ?)
                    FROM history WHERE session_id = ? AND turn_index = ?""",
                (offset + 1, limit, self.session_id, index),
            ).fetchone()
            if row is None:
                raise ValueError("turnIndex is out of range")
            total, is_text, no_nul, content = row
            if not is_text:
                raise ValueError("History field has no text content")
            if offset > total:
                raise ValueError("offset exceeds totalChars")
            if not no_nul:
                # SQLite TEXT substr/length stops at NUL. Only this exceptional
                # case needs bounded BLOB scanning to locate Unicode offsets.
                byte_offset = 1
                chars_left = offset
                pieces = []
                wanted = min(limit, total - offset)
                while chars_left or wanted:
                    raw = conn.execute(
                        f"SELECT substr(CAST({name} AS BLOB), ?, 16384) FROM history WHERE session_id = ? AND turn_index = ?",
                        (byte_offset, self.session_id, index),
                    ).fetchone()[0]
                    text = raw.decode("utf-8", errors="ignore")
                    if not text:
                        raise ValueError("Invalid stored history text")
                    byte_offset += len(text.encode("utf-8"))
                    skip = min(chars_left, len(text))
                    chars_left -= skip
                    if not chars_left:
                        part = text[skip:skip + wanted]
                        pieces.append(part)
                        wanted -= len(part)
                content = "".join(pieces)
        result = {"content": content, "totalChars": total}
        if offset + len(content) < total:
            result["nextOffset"] = offset + len(content)
        return result


_SESSION_MODES = ("plan", "agent", "code", "chat")


def _normalize_session_mode(raw: Any) -> str:
    """Validate and normalize a session execution mode ('plan' | 'agent' | 'code' | 'chat')."""
    if not isinstance(raw, str):
        raise ValueError("Invalid mode: expected one of plan, agent, code, chat")
    cleaned = raw.strip().lower()
    if cleaned == "ask":
        cleaned = "plan"
    if cleaned not in _SESSION_MODES:
        raise ValueError(f"Invalid mode {raw!r}: expected one of plan, agent, code, chat")
    return cleaned


@dataclass
class ACPSession:
    """Active ACP editor session."""

    session_id: str
    workspace_root: Path
    model: str = "default"
    mode: str = "agent"
    history: list[dict[str, Any]] | SQLiteHistory = field(default_factory=list)
    cancelled: bool = False
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    last_task_id: str | None = None
    running: bool = False
    cancel_ack: threading.Event = field(default_factory=threading.Event)
    # Operator-facing metadata; empty title means "never renamed".
    title: str = ""
    archived: bool = False
    pinned: bool = False
    projectless: bool = False
    storage_dir: Path | None = None

    def __post_init__(self) -> None:
        self.cancel_ack.set()

    def has_task(self, task_id: str) -> bool:
        if isinstance(self.history, SQLiteHistory):
            return self.history.has_task(task_id)
        return any(turn.get("task_id") == task_id for turn in self.history)

    def task_ids(self) -> set[str]:
        if isinstance(self.history, SQLiteHistory):
            return self.history.task_ids()
        return {str(turn["task_id"]) for turn in self.history if turn.get("task_id")}


_SUPPORTED_METHODS = (
    "initialize", "ping",
    "session/new", "session/load", "session/list", "session/models",
    "session/prompt", "session/cancel", "session/command",
    "session/history", "session/historyContent", "session/toolResult",
    "session/subagents", "session/approvalDecision", "session/clarifyResponse",
    "session/rename", "session/delete", "session/archive", "session/pin",
    "project/list", "project/add", "project/switch", "project/remove",
    "tools/list", "tools/call", "tools/policy/get", "tools/policy/set",
    "skills/list",
    "extensions/list", "extensions/get", "extensions/setEnabled",
    "extensions/install", "extensions/uninstall", "extensions/health",
    "extensions/search", "extensions/update", "extensions/updates/check",
    "extensions/sources/list", "extensions/sources/add", "extensions/sources/remove",
    "extensions/lock", "extensions/lock/read", "extensions/lock/sync",
    "extensions/credentials/set", "extensions/credentials/delete",
    "mcp/servers/list", "mcp/servers/save", "mcp/servers/remove",
    "config/get", "config/set",
    "providers/list", "providers/credentials/set", "providers/credentials/delete",
    "providers/endpoint/set",
    "cloud/auth/status", "cloud/auth/register", "cloud/auth/login",
    "cloud/auth/logout", "cloud/devices/list", "cloud/devices/revoke",
    "cloud/update/check", "cloud/config/evaluate",
    "cloud/signal/start", "cloud/signal/stop", "cloud/signal/status",
    "cloud/sync/status", "cloud/sync/run",
    "cloud/telemetry/status", "cloud/telemetry/record", "cloud/telemetry/latency",
    "cloud/support/create", "cloud/support/list",
    "cloud/notifications/set",
    "cloud/tasks/list", "cloud/tasks/submit", "cloud/tasks/cancel",
    "cloud/vault/push", "cloud/vault/pull", "cloud/vault/status", "cloud/vault/activate",
    "team/status", "team/start", "team/stop", "team/connect", "team/handoff",
    "team/disconnect", "team/flush", "team/activity/status",
    "team/scope/claim", "team/scope/release", "team/scope/renew",
    "team/blackboard/note", "team/contract/change", "team/peer/query",
    "team/approval/status", "team/approval/respond",
    "team/task/offer", "team/task/claim", "team/task/list",
    "team/conflict/report", "team/replication/doctor", "team/replication/prune",
)

HEX_CONTRACT_VERSION = 1
HEX_CONTRACT_FEATURES = (
    "settings.read",
    "settings.write",
    "providers.list",
    "providers.credentials.write",
    "providers.endpoint.write",
    "tools.list",
    "tools.policy.read",
    "tools.policy.write",
    "skills.list",
    "extensions.list",
    "extensions.read",
    "extensions.write",
    "extensions.discovery",
    "extensions.credentials.write",
    "extensions.health",
    "mcp.servers.read",
    "mcp.servers.write",
    "cloud.tasks.read",
    "cloud.tasks.write",
)

CONFIG_SCHEMA_VERSION = 1
CONFIG_TEXT_MAX_LENGTH = 500
CONFIG_REVISION_CONFLICT = -32001
PROVIDER_CREDENTIAL_MAX_LENGTH = 8192
EXTENSION_CREDENTIAL_MAX_LENGTH = 8192
EXTENSION_REVISION_CONFLICT = -32002
# Standalone MCP servers may not use ':' so ids never collide with the
# extension-owned `ext:<extension-id>:<name>` namespace.
MCP_SERVER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
# Header keys for HTTP servers legally contain hyphens (e.g. X-Api-Key),
# so both separators are accepted.
MCP_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,127}$")
MCP_MAX_ENTRIES = 32
MCP_MAX_COMMAND_PARTS = 32
MCP_TEXT_MAX_LENGTH = 8192


class ConfigRevisionConflict(Exception):
    def __init__(self, expected_revision: str, actual_revision: str) -> None:
        super().__init__("Config changed since it was loaded; reload settings and try again.")
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision


# DX3 settings surface: the only config.yaml sections/keys a client may read
# through config/get or write through config/set. Values always live in the
# config file; secrets (API keys, tokens) stay in credentials.env and are
# rejected here by name. Vocabulary notes:
#   - reasoning_effort: canonical ladder from harness_core.core.reasoning_effort
#   - profile: router.py execution profiles (local / offline / hybrid /
#     antigravity_hybrid; "cloud" = never pinned local)
#   - local_model_id: router.py local tier model, exported as HEX_LOCAL_MODEL_ID
#   - compressor_mode: router.py FR-045a modes
#   - web_search.provider: capabilities/web_search.py supported providers
#   - learning.auto_reflect: get_auto_reflect_policy() vocabulary
#   - retention.*: load_retention_config()/GarbageCollector vocabulary; TTL
#     values must parse via storage.gc.parse_ttl_seconds
#   - notifications.*: capabilities/webhooks.py delivery categories consumed
#     by notification_categories()/WebhookNotifier
CONFIG_SCHEMA: dict[str, dict[str, dict[str, Any]]] = {
    "model": {
        "cloud_provider": {"kind": "text", "required": True},
        "cloud_model_id": {"kind": "text", "required": True},
        "local_model_id": {"kind": "text", "required": False},
        "reasoning_effort": {"kind": "choice", "options": list(EFFORT_LADDER)},
        "profile": {
            "kind": "choice",
            "options": ["cloud", "local", "offline", "hybrid", "antigravity_hybrid"],
        },
        "compressor_mode": {"kind": "choice", "options": ["deterministic", "cloud", "local", "off"]},
        "cloud_base_url": {"kind": "text", "required": False},
    },
    "runtime": {
        "max_turns": {"kind": "int", "min": 1, "max": 1000},
    },
    "web_search": {
        "provider": {"kind": "choice", "options": ["auto", "duckduckgo", "tavily", "brave"]},
    },
    "cloud": {
        "base_url": {"kind": "text", "required": False},
    },
    "learning": {
        "auto_reflect": {"kind": "choice", "options": ["cloud_only", "idle", "off"]},
    },
    "retention": {
        "workspace_ttl": {
            "kind": "choice",
            "options": ["24h", "72h", "7d", "14d", "30d"],
        },
        "cas_ttl": {
            "kind": "choice",
            "options": ["24h", "7d", "14d", "30d", "90d"],
        },
        "auto_vacuum": {"kind": "bool"},
    },
    "notifications": {
        "approvals": {"kind": "bool"},
        "alerts": {"kind": "bool"},
    },
}


def _team_text(
    params: Mapping[str, Any], key: str, *, allow_empty: bool = False
) -> str:
    value = params.get(key)
    if (
        not isinstance(value, str)
        or (not allow_empty and not value.strip())
        or "\x00" in value
    ):
        raise ValueError(f"{key} must be a valid non-empty string.")
    return value


def _team_optional_text(params: Mapping[str, Any], key: str) -> str | None:
    value = params.get(key)
    return None if value is None else _team_text(params, key)


def _team_text_list(params: Mapping[str, Any], key: str) -> list[str] | None:
    value = params.get(key)
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError(f"{key} must be a list of strings.")
    return [_team_text({"value": item}, "value") for item in value]


class ACPServer:
    """HEX private ACP-style JSON-RPC 2.0 stdio server (not certified standard ACP)."""

    def __init__(
        self,
        orchestrator: Any | None = None,
        workspace_root: Path | str | None = None,
        config_dir: Path | str | None = None,
    ) -> None:
        self.workspace_root = (
            Path(workspace_root).resolve() if workspace_root else Path.cwd().resolve()
        )
        self.config_dir = (
            Path(config_dir).expanduser().resolve()
            if config_dir
            else (Path.home() / ".hex")
        )
        self._orchestrator = orchestrator
        self.sessions: dict[str, ACPSession] = {}
        self.pending_approvals: dict[str, Any] = {}
        self.approval_bridge: Any | None = None
        self.clarify_bridge: Any | None = None
        self._lock = threading.Lock()
        self._config_lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._persist_lock = threading.RLock()
        self._tools_call_task_id: str | None = None
        self._tools_call_seq = 0
        self._turn_threads: list[threading.Thread] = []
        self._shutting_down = False
        self._cloud_account: Any | None = None
        self._signal_link: Any | None = None
        self._transport_broker: Any | None = None
        self._signal_lock = threading.RLock()
        self._team_runtimes: dict[str, Any] = {}
        self._team_lock = threading.RLock()
        self._model_catalog_cache: dict[tuple[str, str, str, str, str], tuple[float, dict[str, Any]]] = {}
        self._model_catalog_cache_ttl: float = 60.0
        self._model_catalog_lock = threading.Lock()

    def _invalidate_model_catalog_cache(self) -> None:
        with self._model_catalog_lock:
            self._model_catalog_cache.clear()

    @property
    def cloud_account(self) -> Any:
        if self._cloud_account is None:
            from cloud.session import CloudAccountManager

            self._cloud_account = CloudAccountManager()
        return self._cloud_account

    def _emit_cloud_event(self, kind: str, **fields: Any) -> None:
        self._emit({
            "jsonrpc": "2.0",
            "method": "cloud/event",
            "params": {"kind": kind, **fields},
        })

    def _default_relay_uri(self) -> str:
        parsed = urlsplit(self.cloud_account.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("HEX cloud base URL must use HTTP or HTTPS.")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("HEX cloud base URL cannot contain credentials.")
        scheme = "wss" if parsed.scheme == "https" else "ws"
        return urlunsplit((scheme, parsed.netloc, "/hex/relay/v1", "", ""))

    async def _serve_peer_sync(self, session: Any, _peer: Any) -> dict[str, Any]:
        with self._sync_control({}) as control:
            return await control.sync_with(session)

    async def _serve_team(self, project_session_id: str, session: Any, peer: Any) -> dict[str, Any]:
        with self._team_lock:
            runtime = self._team_runtimes.get(project_session_id)
        if runtime is None:
            raise ValueError("The requested team session is not running.")
        return await runtime.serve_session(session, peer)

    async def _serve_peer(self, session: Any, peer: Any) -> dict[str, Any]:
        from cloud.peer_dispatch import dispatch_peer_session

        return await dispatch_peer_session(
            session, peer, self._serve_peer_sync, self._serve_team, self._serve_key_vault
        )

    async def _serve_key_vault(self, session: Any, peer: Any, hello: Mapping[str, Any]) -> dict[str, Any]:
        """Serve an authenticated provider-key vault push or pull request."""
        from cloud.key_vault import (
            KeyVaultError,
            decode_frame,
            encode_frame,
            export_vault_payload,
            get_provider_key,
            import_vault_payload,
        )

        purpose = str(hello.get("purpose") or "")
        if purpose == "push":
            await session.receive()  # dispatcher replays the consumed hello; drop it
            payload = decode_frame(await asyncio.wait_for(session.receive(), timeout=30))
            try:
                result = import_vault_payload(payload, from_device=peer.device_id)
            except KeyVaultError as exc:
                await session.send(encode_frame({"ok": False, "error": str(exc)}))
                raise
            await session.send(encode_frame({"ok": True, **result}))
            self._emit_cloud_event(
                "vault_keys_imported",
                peer_device_record_id=peer.device_id,
                providers=result["imported"],
            )
            return {"accepted": True, **result}
        if purpose == "pull":
            stored = [
                provider_id
                for provider_id in hello.get("providers") or []
                if get_provider_key(provider_id) is not None
            ]
            if not stored:
                raise KeyVaultError("No requested provider keys are stored on this device.")
            payload = export_vault_payload(self.cloud_account.device_record_id(), stored)
            await session.send(encode_frame(payload))
            return {"served": sorted(payload["keys"])}
        raise KeyVaultError("Unsupported key vault purpose.")

    def _vault_peer_and_providers(self, params: dict[str, Any]) -> tuple[Any, list[str]]:
        from cloud.key_vault import validate_provider_list
        from cloud.p2p_transport import PeerAddress

        peer_id = params.get("peer_device_id")
        peer_key = params.get("peer_signing_public_key")
        if not all(isinstance(value, str) and value for value in (peer_id, peer_key)):
            raise ValueError("peer_device_id and peer_signing_public_key are required.")
        return PeerAddress(peer_id, peer_key), validate_provider_list(params.get("providers"))

    def _vault_push(self, params: dict[str, Any]) -> dict[str, Any]:
        from cloud.key_vault import (
            KeyVaultError,
            build_key_vault_hello,
            decode_frame,
            encode_frame,
            export_vault_payload,
        )

        peer, providers = self._vault_peer_and_providers(params)
        self._signal_start()
        broker = self._ensure_transport_broker()
        device_id = self.cloud_account.device_record_id()
        hello = build_key_vault_hello(device_id, "push", providers)
        payload = export_vault_payload(device_id, providers)
        if not payload["keys"]:
            raise KeyVaultError("No stored provider keys match the requested providers.")

        async def operation(session: Any) -> dict[str, Any]:
            await session.send(encode_frame(hello))
            await session.send(encode_frame(payload))
            ack = decode_frame(await asyncio.wait_for(session.receive(), timeout=30))
            if ack.get("ok") is not True:
                raise KeyVaultError(str(ack.get("error") or "Peer rejected the provider keys."))
            return {
                "pushed": sorted(payload["keys"]),
                "peer_device_record_id": peer.device_id,
                "imported": ack.get("imported") or [],
            }

        return broker.run_with_peer(peer, operation, timeout=60.0)

    def _vault_pull(self, params: dict[str, Any]) -> dict[str, Any]:
        import asyncio
        from cloud.key_vault import build_key_vault_hello, decode_frame, encode_frame, import_vault_payload

        peer, providers = self._vault_peer_and_providers(params)
        self._signal_start()
        broker = self._ensure_transport_broker()
        hello = build_key_vault_hello(self.cloud_account.device_record_id(), "pull", providers)

        async def operation(session: Any) -> dict[str, Any]:
            await session.send(encode_frame(hello))
            payload = decode_frame(await asyncio.wait_for(session.receive(), timeout=30))
            result = import_vault_payload(payload, from_device=peer.device_id)
            return {**result, "peer_device_record_id": peer.device_id}

        return broker.run_with_peer(peer, operation, timeout=60.0)

    def _vault_status(self, _params: dict[str, Any]) -> dict[str, Any]:
        from cloud.key_vault import stored_provider_ids
        from harness_core.storage.vault_keychain import is_keychain_available

        return {
            "providers": stored_provider_ids(),
            "keychain_available": is_keychain_available(),
        }

    def _vault_activate(self, params: dict[str, Any]) -> dict[str, Any]:
        """Copy one vaulted provider key into the local credentials store."""
        from cloud.key_vault import KeyVaultError, get_provider_key

        spec = self._provider_from_params(params)
        env_var = self._provider_credential_env_var(spec)
        if env_var is None:
            raise ValueError("this provider does not support API key or token credentials")
        provider_id = str(params.get("provider") or "").strip()
        secret = get_provider_key(provider_id)
        if secret is None:
            raise KeyVaultError("No vaulted key exists for this provider.")
        with self._config_lock:
            previous = self._read_credentials_file()
            updated = update_env_file_atomic(
                self.config_dir / "credentials.env", {env_var: secret}
            )
            os.environ[env_var] = secret
            provider = self._provider_status(spec, updated, self._provider_config_snapshot())
        return {"provider": provider, "activated": True}

    def _new_transport_broker(self, link: Any) -> Any:
        from cloud.transport_broker import TransportBroker

        return TransportBroker(
            link.signaling,
            link.send_p2p_signal,
            self.cloud_account.peer_identity(),
            relay_uri=self._default_relay_uri(),
            session_handler=self._serve_peer,
            negotiation_timeout=30.0,
        )

    def _team_status(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = params.get("project_session_id")
        with self._team_lock:
            runtimes = dict(self._team_runtimes)
        if session_id is not None:
            runtime = runtimes.get(str(session_id))
            return runtime.status() if runtime is not None else {
                "running": False, "project_session_id": session_id
            }
        return {
            "running": any(runtime.status().get("running") for runtime in runtimes.values()),
            "sessions": [runtime.status() for runtime in runtimes.values()],
        }

    def _team_start(self, params: dict[str, Any]) -> dict[str, Any]:
        from cloud.team_runtime import TeamRuntime

        team_id = params.get("team_id")
        session_id = params.get("project_session_id")
        if not all(isinstance(value, str) and value for value in (team_id, session_id)):
            raise ValueError("team_id and project_session_id are required.")
        self._signal_start()
        broker = self._ensure_transport_broker()
        workspace = Path(str(params.get("workspace") or self.workspace_root)).resolve()
        ledger = getattr(self._orchestrator, "ledger", None) if workspace == self.workspace_root else None
        if ledger is None:
            raise ValueError("A running team session requires the workspace ledger.")
        with self._team_lock:
            existing = self._team_runtimes.get(session_id)
        if existing is not None:
            if (
                getattr(existing, "team_id", team_id) != team_id
                or existing.workspace_root != workspace
            ):
                raise ValueError("The team session is already bound to a different team or workspace.")
            if not existing.status().get("running"):
                broker.submit(existing.start).result(timeout=60)
            return existing.status()

        def on_event(event: dict[str, Any]) -> None:
            self._emit_cloud_event(str(event.get("kind") or "team_event"),
                                   project_session_id=session_id, **{
                                       key: value for key, value in event.items()
                                       if key not in {"kind", "project_session_id"}
                                   })

        runtime = broker.submit(lambda: TeamRuntime.create(
            account=self.cloud_account,
            team_id=team_id,
            project_session_id=session_id,
            workspace_root=workspace,
            data_dir=workspace / ".hex" / "data",
            ledger=ledger,
            global_home=self.config_dir,
            broker=broker,
            on_event=on_event,
        )).result(timeout=60)
        try:
            broker.submit(runtime.start).result(timeout=60)
        except BaseException:
            broker.submit(runtime.stop).result(timeout=30)
            raise
        with self._team_lock:
            self._team_runtimes[session_id] = runtime
        self._select_team_hook()
        return runtime.status()

    def _select_team_hook(self) -> None:
        if self._orchestrator is None or not hasattr(self._orchestrator, "team_turn_hook"):
            return
        with self._team_lock:
            runtimes = dict(self._team_runtimes)
        running = any(runtime.status().get("running") for runtime in runtimes.values())
        self._orchestrator.team_turn_hook = self._dispatch_team_turn if running else None
        if hasattr(self._orchestrator, "team_presence_hook"):
            self._orchestrator.team_presence_hook = self._dispatch_team_presence if running else None
        gateway = getattr(self._orchestrator, "gateway", None)
        if gateway is not None:
            gateway.peer_activity_advisor = self._team_peer_advisor if running else None
            gateway.team_ask_peer_provider = self._dispatch_team_ask_peer if running else None

    def _runtime_for_task(self, task_id: str) -> Any | None:
        ledger = getattr(self._orchestrator, "ledger", None)
        task = ledger.get_task(task_id) if ledger is not None and task_id else None
        constraints = task.get("constraints") if isinstance(task, Mapping) else None
        session_id = (
            constraints.get("team_project_session_id")
            if isinstance(constraints, Mapping)
            else None
        )
        with self._team_lock:
            runtimes = dict(self._team_runtimes)
        if isinstance(session_id, str) and session_id:
            return runtimes.get(session_id)
        if len(runtimes) == 1:
            return next(iter(runtimes.values()))
        return None

    def _dispatch_team_presence(self, task_id: str, task_state: str) -> None:
        from cloud.team_presence import peer_state_for_task_state

        peer_state = peer_state_for_task_state(task_state)
        if peer_state is None:
            return
        runtime = self._runtime_for_task(task_id)
        if runtime is None or not runtime.status().get("running"):
            return
        broker = self._transport_broker
        if broker is None:
            return
        broker.submit(lambda: runtime.peer_state(peer_state)).result(timeout=15)

    def _dispatch_team_ask_peer(
        self, peer_device_id: str, question: str, task_id: str
    ) -> dict[str, Any]:
        runtime = self._runtime_for_task(task_id)
        if runtime is None or not runtime.status().get("running"):
            raise ValueError("The task's team session is not running.")
        broker = self._transport_broker
        if broker is None:
            raise ValueError("No authenticated team transport is running.")
        return broker.submit(
            lambda: runtime.ask_peer(peer_device_id, question, task_id)
        ).result(timeout=max(runtime.peer_query_timeout + 15, 60))

    def _team_peer_advisor(
        self,
        tool_id: str,
        args: dict[str, Any],
        *,
        workspace_dir: Any = None,
    ) -> dict[str, Any] | None:
        if workspace_dir is None:
            return None
        target = Path(str(workspace_dir)).resolve()
        with self._team_lock:
            runtimes = list(self._team_runtimes.values())
        runtime = next(
            (item for item in runtimes if Path(item.workspace_root) == target),
            None,
        )
        if runtime is None or not runtime.status().get("running"):
            return None
        graphify = getattr(self._orchestrator, "graphify", None)
        return runtime.peer_activity_advisor(graphify=graphify).advise(tool_id, args)

    def _dispatch_team_turn(self, turn: Any) -> dict[str, Any]:
        ledger = getattr(self._orchestrator, "ledger", None)
        task = ledger.get_task(turn.task_id) if ledger is not None else None
        constraints = task.get("constraints") if isinstance(task, Mapping) else None
        constraints = constraints if isinstance(constraints, Mapping) else {}
        session_id = constraints.get("team_project_session_id")
        workspace = constraints.get("workspace_root")
        with self._team_lock:
            runtimes = dict(self._team_runtimes)
        if session_id is not None:
            if not isinstance(session_id, str):
                raise ValueError("The team project session id is invalid.")
            runtime = runtimes.get(session_id)
            if runtime is None:
                raise ValueError("The task's team session is not running.")
        elif len(runtimes) == 1:
            runtime = next(iter(runtimes.values()))
        else:
            raise ValueError("A team project session id is required for this task.")
        if (
            workspace is not None
            and Path(str(workspace)).resolve() != runtime.workspace_root
        ):
            raise ValueError("The task workspace does not match its team session.")
        return runtime(turn)

    def _team_prompt_session(
        self, params: Mapping[str, Any], workspace: Path
    ) -> str | None:
        session_id = params.get("project_session_id")
        if session_id is None:
            return None
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("project_session_id must be a non-empty string.")
        runtime = self._team_runtime(session_id)
        if not runtime.status().get("running"):
            raise ValueError("The team session is not running.")
        if runtime.workspace_root != workspace.resolve():
            raise ValueError("The team session belongs to a different workspace.")
        return session_id

    def _team_stop(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = str(params.get("project_session_id") or "")
        with self._team_lock:
            runtimes = [self._team_runtimes[session_id]] if session_id else list(self._team_runtimes.values())
            for runtime in runtimes:
                self._team_runtimes.pop(runtime.project_session_id, None)
        broker = self._transport_broker
        if broker is None:
            return {"stopped": len(runtimes)}
        for runtime in runtimes:
            broker.submit(runtime.stop).result(timeout=30)
        self._select_team_hook()
        return {"stopped": len(runtimes)}

    def _team_connect(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(str(params.get("project_session_id") or ""))
        return runtime.connect(str(params.get("device_record_id") or ""),
                               transport=str(params.get("transport") or "auto"))

    def _team_handoff(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        target = _team_text(params, "target_device_id")
        return self._run_team_operation(lambda: runtime.handoff(target), timeout=60.0)

    def _team_disconnect(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(str(params.get("project_session_id") or ""))
        device_id = str(params.get("device_record_id") or "")
        broker = self._ensure_transport_broker()

        async def disconnect() -> dict[str, Any]:
            return await runtime.disconnect(device_id)

        return broker.submit(disconnect).result(timeout=30)

    def _team_flush(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(str(params.get("project_session_id") or ""))
        broker = self._ensure_transport_broker()
        return broker.submit(runtime.flush).result(timeout=120)

    def _team_activity_status(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        limit = params.get("limit", 50)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Team activity limit must be an integer between 1 and 100.")
        return runtime.activity_status(limit=limit)

    def _team_scope_claim(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        task_id = _team_text(params, "task_id")
        ttl = params.get("ttl_seconds", 120)
        if type(ttl) is not int or not 1 <= ttl <= 300:
            raise ValueError("Team scope TTL must be an integer between 1 and 300.")
        paths = _team_text_list(params, "paths")
        symbols = _team_text_list(params, "symbols")
        claim_id = _team_optional_text(params, "claim_id")
        summary = _team_optional_text(params, "summary")
        return self._run_team_operation(lambda: runtime.claim_scope(
            task_id,
            paths=paths,
            symbols=symbols,
            ttl_seconds=ttl,
            claim_id=claim_id,
            summary=summary,
        ))

    def _team_scope_release(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        task_id = _team_text(params, "task_id")
        claim_id = _team_text(params, "claim_id")
        paths = _team_text_list(params, "paths")
        symbols = _team_text_list(params, "symbols")
        return self._run_team_operation(lambda: runtime.release_scope(
            task_id, claim_id, paths=paths, symbols=symbols,
        ))

    def _team_scope_renew(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        ttl = params.get("ttl_seconds", 120)
        if type(ttl) is not int or not 1 <= ttl <= 300:
            raise ValueError("Team scope TTL must be an integer between 1 and 300.")
        task_id = _team_text(params, "task_id")
        claim_id = _team_text(params, "claim_id")
        summary = _team_optional_text(params, "summary")
        return self._run_team_operation(lambda: runtime.renew_scope(
            task_id, claim_id, ttl_seconds=ttl, summary=summary,
        ))

    def _team_blackboard_note(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        pinned = params.get("pinned", False)
        if type(pinned) is not bool:
            raise ValueError("Team blackboard pinned must be a boolean.")
        body = _team_text(params, "body")
        task_id = _team_optional_text(params, "task_id")
        return self._run_team_operation(lambda: runtime.blackboard_note(
            body, task_id=task_id, pinned=pinned,
        ))

    def _team_contract_change(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        task_id = _team_text(params, "task_id")
        path = _team_text(params, "path")
        symbol = _team_text(params, "symbol")
        before = _team_text(params, "before", allow_empty=True)
        after = _team_text(params, "after", allow_empty=True)
        return self._run_team_operation(lambda: runtime.contract_change(
            task_id, path=path, symbol=symbol, before=before, after=after,
        ))

    def _team_peer_query(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        device_id = _team_text(params, "device_record_id")
        question = _team_text(params, "question")
        task_id = _team_text(params, "task_id")
        timeout = max(30.0, float(getattr(runtime, "peer_query_timeout", 15.0)) + 5.0)
        return self._run_team_operation(
            lambda: runtime.ask_peer(device_id, question, task_id), timeout=timeout
        )

    def _team_task_offer(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        task_id = _team_text(params, "task_id")
        goal = _team_text(params, "goal")
        if len(goal) > 1024:
            raise ValueError("Task-queue goals are bounded to 1024 characters.")
        paths = _team_text_list(params, "paths")
        symbols = _team_text_list(params, "symbols")
        return self._run_team_operation(
            lambda: runtime.offer_task(task_id, goal, paths=paths, symbols=symbols)
        )

    def _team_task_claim(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        paths = _team_text_list(params, "paths")
        symbols = _team_text_list(params, "symbols")
        task_id = _team_optional_text(params, "task_id")
        if task_id:
            return self._run_team_operation(
                lambda: runtime.claim_task(task_id, paths=paths, symbols=symbols)
            )
        return self._run_team_operation(
            lambda: runtime.claim_next_task(paths=paths, symbols=symbols)
        )

    def _team_task_list(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        limit = params.get("limit", 50)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Task-queue limit must be an integer between 1 and 100.")
        return {"offers": runtime.offered_tasks(limit=limit)}

    def _team_conflict_report(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        return self._run_team_operation(runtime.check_and_report_conflicts, timeout=60.0)

    def _team_replication_doctor(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        return runtime.replication.doctor_report(deep=bool(params.get("deep")))

    def _team_replication_prune(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        max_turns = params.get("max_turns")
        if max_turns is not None and (type(max_turns) is not int or max_turns < 1):
            raise ValueError("max_turns must be a positive integer or omitted.")
        return runtime.replication.retention_prune(max_turns=max_turns)

    def _team_approval_status(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        return runtime.approval_status()

    def _team_approval_respond(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        request_id = _team_text(params, "request_id")
        decision = _team_text(params, "decision")
        if decision not in {"APPROVE", "DENY"}:
            raise ValueError("Team approval decision must be APPROVE or DENY.")
        return self._run_team_operation(
            lambda: runtime.respond_approval(request_id, decision), timeout=30.0
        )

    def _run_team_operation(
        self, factory: Callable[[], Awaitable[Any]], *, timeout: float = 30.0
    ) -> Any:
        return self._ensure_transport_broker().submit(factory).result(timeout=timeout)

    def _team_runtime(self, session_id: str) -> Any:
        with self._team_lock:
            runtime = self._team_runtimes.get(session_id)
        if runtime is None:
            raise ValueError("The requested team session is not running.")
        return runtime

    def _stop_team_runtimes(self) -> None:
        with self._team_lock:
            runtimes = list(self._team_runtimes.values())
            self._team_runtimes.clear()
        broker = self._transport_broker
        if broker is not None:
            for runtime in runtimes:
                try:
                    broker.submit(runtime.stop).result(timeout=30)
                except Exception as exc:
                    logger.debug("ACP team runtime shutdown failed: %s", exc)
        self._select_team_hook()

    def _notification_push(self, notification: dict[str, Any]) -> None:
        self._emit_cloud_event("notification", notification=notification)

    def _signal_start(self) -> dict[str, Any]:
        from cloud.signaling import P2PSignalingClient, SignalLink

        with self._signal_lock:
            account = self.cloud_account
            device_id = account.device_record_id()
            if not device_id:
                raise ValueError("Device not enrolled; sign in to HEX cloud first.")
            if self._signal_link is None:
                self._signal_link = SignalLink(
                    account.base_url,
                    P2PSignalingClient(device_id),
                    token_provider=account.access_token,
                    device_id_provider=account.device_record_id,
                    ack_signer=account.peer_identity(),
                )
                self._signal_link.signaling.on_notification(self._notification_push)
            if self._transport_broker is None:
                self._transport_broker = self._new_transport_broker(self._signal_link)
            self._signal_link.start()
            self._transport_broker.start()
            return self._signal_status()

    def _signal_stop(self) -> dict[str, Any]:
        with self._signal_lock:
            link = self._signal_link
            broker = self._transport_broker
            self._signal_link = None
            self._transport_broker = None
        status = link.status() if link is not None else {
            "running": False,
            "connected": False,
            "attempts": 0,
            "last_error": None,
            "base_url": self.cloud_account.base_url,
        }
        self._stop_team_runtimes()
        if broker is not None:
            broker.stop()
        if link is not None:
            link.stop()
        status["running"] = False
        status["connected"] = False
        status["transport_broker"] = broker.status() if broker is not None else {
            "running": False, "local_device_id": None, "active_tunnels": []
        }
        return status

    def _signal_status(self) -> dict[str, Any]:
        with self._signal_lock:
            link = self._signal_link
            broker = self._transport_broker
        if link is not None:
            status = link.status()
        else:
            status = {
                "running": False,
                "connected": False,
                "attempts": 0,
                "last_error": None,
                "base_url": self.cloud_account.base_url,
            }
        status["transport_broker"] = broker.status() if broker is not None else {
            "running": False, "local_device_id": None, "active_tunnels": []
        }
        return status

    def _telemetry_client(self, enabled: bool = False) -> Any:
        from cloud.telemetry import TelemetryClient

        return TelemetryClient(
            self.cloud_account.base_url,
            enabled=enabled,
            access_token_provider=self.cloud_account.access_token,
        )

    def _cloud_telemetry_status(self) -> dict[str, Any]:
        import os

        enabled = os.getenv("HEX_TELEMETRY_ENABLED", "").lower() in {"1", "true", "yes", "on"}
        return {"enabled": enabled, "base_url": self.cloud_account.base_url}

    def _cloud_telemetry_record(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("telemetry params must be an object.")
        event: dict[str, Any] = {
            "kind": str(params.get("kind") or ""),
            "metrics": params.get("metrics") if isinstance(params.get("metrics"), dict) else {},
        }
        for field in ("component", "version", "os"):
            if params.get(field) is not None:
                event[field] = str(params[field])
        return self._telemetry_client(enabled=bool(params.get("enabled"))).record(event)

    def _cloud_telemetry_latency(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("telemetry params must be an object.")
        return self._telemetry_client().latency(str(params.get("kind") or "model_latency"))

    def _cloud_support_create(self, params: dict[str, Any]) -> dict[str, Any]:
        from cloud.support_client import SupportClient

        if not isinstance(params, dict):
            raise ValueError("support params must be an object.")
        client = SupportClient(
            self.cloud_account.base_url,
            access_token_provider=self.cloud_account.access_token,
        )
        return client.create_ticket(
            str(params.get("category") or "bug"),
            str(params.get("subject") or ""),
            str(params.get("description") or ""),
            diagnostic_bundle_ref=params.get("diagnostic_bundle_ref"),
            incident_id=params.get("incident_id"),
        )

    def _cloud_support_list(self) -> dict[str, Any]:
        from cloud.support_client import SupportClient

        client = SupportClient(
            self.cloud_account.base_url,
            access_token_provider=self.cloud_account.access_token,
        )
        return {"tickets": client.list_tickets()}

    # -- Cloud task queue ---------------------------------------------------

    def _cloud_task_client(self) -> Any:
        from cloud.cloud_tasks import CloudTaskClient

        return CloudTaskClient(
            self.cloud_account.base_url,
            access_token_provider=self.cloud_account.access_token,
        )

    @staticmethod
    def _cloud_task_summary(task: dict[str, Any]) -> dict[str, Any]:
        def as_int(value: Any, default: int = 0) -> int:
            if isinstance(value, int) and not isinstance(value, bool):
                return value
            return default

        def as_text(value: Any, default: str = "") -> str:
            return value if isinstance(value, str) else default

        summary: dict[str, Any] = {
            "taskId": as_text(task.get("task_id")),
            "status": as_text(task.get("status"), "QUEUED"),
            "priority": as_text(task.get("priority_label"), "standard"),
            "attempts": max(0, as_int(task.get("attempts"))),
            "tokensUsed": max(0, as_int(task.get("tokens_used"))),
            "createdAt": max(0, as_int(task.get("created_at"))),
            "updatedAt": max(0, as_int(task.get("updated_at"))),
            "cancelRequested": bool(task.get("cancel_requested")),
            "encryptedPayloadRef": as_text(task.get("encrypted_payload_ref")),
            "maxWallSeconds": max(0, as_int(task.get("max_wall_seconds"))),
            "maxTokens": max(0, as_int(task.get("max_tokens"))),
            "allowNetwork": bool(task.get("allow_network")),
        }
        result_ref = task.get("encrypted_result_ref")
        if isinstance(result_ref, str) and result_ref:
            summary["encryptedResultRef"] = result_ref
        error_code = task.get("error_code")
        if isinstance(error_code, str) and error_code:
            summary["errorCode"] = error_code
        return summary

    def _handle_cloud_tasks_list(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("cloud/tasks/list params must be an object")
        tasks = self._cloud_task_client().list_tasks()
        return {"tasks": [self._cloud_task_summary(task) for task in tasks]}

    def _handle_cloud_task_submit(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("cloud/tasks/submit params must be an object")
        payload_ref = params.get("encryptedPayloadRef")
        if not isinstance(payload_ref, str) or not payload_ref.strip():
            raise ValueError("encryptedPayloadRef is required")
        priority = params.get("priority", "standard")
        if priority not in ("interactive", "standard", "batch"):
            raise ValueError("priority must be 'interactive', 'standard', or 'batch'")

        def bounded(name: str, default: int, minimum: int, maximum: int) -> int:
            value = params.get(name, default)
            if not isinstance(value, int) or isinstance(value, bool):
                raise ValueError(f"{name} must be an integer")
            if not minimum <= value <= maximum:
                raise ValueError(f"{name} must be between {minimum} and {maximum}")
            return value

        allow_network = params.get("allowNetwork", False)
        if not isinstance(allow_network, bool):
            raise ValueError("allowNetwork must be a boolean")
        task = self._cloud_task_client().submit_task(
            payload_ref.strip(),
            priority=priority,
            max_wall_seconds=bounded("maxWallSeconds", 900, 1, 3600),
            max_tokens=bounded("maxTokens", 200_000, 1, 10_000_000),
            max_retries=bounded("maxRetries", 2, 0, 10),
            result_ttl_seconds=bounded("resultTtlSeconds", 86_400, 60, 604_800),
            max_cpu_seconds=bounded("maxCpuSeconds", 3600, 1, 3600),
            max_memory_mb=bounded("maxMemoryMb", 4096, 64, 65_536),
            max_disk_mb=bounded("maxDiskMb", 4096, 64, 65_536),
            allow_network=allow_network,
        )
        return {"task": self._cloud_task_summary(task)}

    def _handle_cloud_task_cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("cloud/tasks/cancel params must be an object")
        task_id = params.get("taskId")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("taskId is required")
        task = self._cloud_task_client().cancel_task(task_id.strip())
        return {"task": self._cloud_task_summary(task)}


    def _cloud_notification_set(self, params: dict[str, Any]) -> dict[str, Any]:
        from cloud.notifications import NotificationClient

        if not isinstance(params, dict):
            raise ValueError("notification params must be an object.")
        client = NotificationClient(
            self.cloud_account.base_url,
            access_token_provider=self.cloud_account.access_token,
        )
        return client.set_preference(str(params.get("category") or ""), bool(params.get("enabled")))

    def _ensure_transport_broker(self) -> Any:
        with self._signal_lock:
            if self._signal_link is None or self._transport_broker is None:
                raise ValueError("Authenticated signaling is not started.")
            return self._transport_broker

    def _sync_control(self, params: dict[str, Any]) -> Any:
        from cloud.sync_control import SyncControl

        workspace = Path(str(params.get("workspace") or self.workspace_root)).resolve()
        data_dir = Path(str(
            params.get("data_dir") or workspace / ".hex" / "data"
        )).resolve()
        ledger = getattr(self._orchestrator, "ledger", None)
        if workspace != self.workspace_root:
            ledger = None
        timeout = params.get("timeout", 120.0)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError("timeout must be a finite positive number.")
        return SyncControl(
            workspace,
            data_dir=data_dir,
            global_home=self.config_dir,
            account=self.cloud_account,
            ledger=ledger,
            timeout=float(timeout),
        )

    def _sync_status(self, params: dict[str, Any]) -> dict[str, Any]:
        with self._sync_control(params) as control:
            return control.status()

    def _sync_run(self, params: dict[str, Any]) -> dict[str, Any]:
        import asyncio

        url = params.get("url")
        peer_id = params.get("peer_id")
        peer_key = params.get("peer_signing_public_key")
        if not all(isinstance(value, str) and value for value in (peer_id, peer_key)):
            raise ValueError("peer_id and peer_signing_public_key are required.")
        requested_transport = params.get("transport")
        signaled = requested_transport in ("auto", "webrtc", "relay", "signaled") or params.get("signaling") is True
        if signaled:
            if url:
                raise ValueError("Signaled sync cannot also specify a direct WebSocket URL.")
            self._signal_start()
            broker = self._ensure_transport_broker()
            transport = requested_transport if requested_transport in ("webrtc", "relay") else "auto"
            with self._sync_control(params) as control:
                result = control.run_signaled(broker, peer_id, peer_key, transport=transport)
        else:
            if not isinstance(url, str) or not url:
                raise ValueError("url is required for direct WebSocket sync.")
            with self._sync_control(params) as control:
                result = asyncio.run(control.run_websocket(url, peer_id, peer_key))
        self._emit_cloud_event("sync_completed", **result)
        return result

    def _emit(self, obj: dict[str, Any]) -> None:
        """Serialize one JSON-RPC message to stdout (thread-safe)."""
        data = json.dumps(obj, ensure_ascii=False) + "\n"
        with self._write_lock:
            sys.stdout.write(data)
            sys.stdout.flush()

    # ------------------------------------------------------------------
    # Durable session transcripts: sessions survive server restarts and
    # can be resumed via session/load from any new server process.
    # ------------------------------------------------------------------

    @property
    def _sessions_dir(self) -> Path:
        return self.workspace_root / ".hex" / "data" / "acp_sessions"

    def _session_path(self, session_id: str) -> Path | None:
        if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_\-]+", session_id):
            return None
        return self._sessions_dir / f"{session_id}.json"

    def _session_dir_for(self, sess: ACPSession) -> Path:
        if sess.storage_dir is not None:
            return sess.storage_dir
        if isinstance(sess.history, SQLiteHistory):
            return sess.history.path.parent
        return self._sessions_dir

    def _persist_session(self, sess: ACPSession) -> bool:
        if self._session_path(sess.session_id) is None:
            return False
        session_dir = self._session_dir_for(sess)
        path = session_dir / f"{sess.session_id}.json"
        with self._persist_lock:
            try:
                history = sess.history
                if not isinstance(history, SQLiteHistory):
                    durable = SQLiteHistory(session_dir / "history.db", sess.session_id)
                    # Commit all legacy records first. A failed metadata replace
                    # leaves both the source JSON and its in-memory list intact.
                    durable.migrate(history)
                else:
                    durable = history
                session_dir.mkdir(parents=True, exist_ok=True)
                payload = {
                    "session_id": sess.session_id,
                    "workspace_root": str(sess.workspace_root),
                    "model": sess.model,
                    "mode": sess.mode,
                    "projectless": sess.projectless,
                    "created_at": sess.created_at,
                    "updated_at": sess.updated_at,
                    "last_task_id": sess.last_task_id,
                    "history_store": "sqlite",
                    "title": sess.title,
                    "archived": sess.archived,
                    "pinned": sess.pinned,
                }
                tmp = path.with_suffix(f".{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(path)
                sess.history = durable
                return True
            except Exception as exc:
                logger.warning("Failed to persist ACP session %s: %s", sess.session_id, exc)
                return False

    def _load_session_from_disk(
        self, session_id: str, sessions_dir: Path | None = None
    ) -> ACPSession | None:
        if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_\-]+", session_id):
            return None
        target_dir = sessions_dir or self._sessions_dir
        path = target_dir / f"{session_id}.json"
        if not path.is_file() and sessions_dir is None:
            try:
                from harness_core.storage.project_registry import ProjectRegistry

                for proj in ProjectRegistry().list_projects():
                    candidate_dir = Path(proj.path) / ".hex" / "data" / "acp_sessions"
                    candidate_path = candidate_dir / f"{session_id}.json"
                    if candidate_path.is_file():
                        target_dir = candidate_dir
                        path = candidate_path
                        break
            except Exception:
                pass
        if not path.is_file():
            return None
        with self._persist_lock:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if data["session_id"] != session_id:
                    raise ValueError("Session metadata identity does not match its path")
                if data.get("history_store") == "sqlite":
                    db_path = target_dir / "history.db"
                    if not db_path.is_file():
                        raise FileNotFoundError("Session history storage is missing")
                    history = SQLiteHistory(db_path, session_id)
                else:
                    history = data.get("history") or []
                created_ts = float(data.get("created_at") or time.time())
                raw_updated = data.get("updated_at")
                if raw_updated is None:
                    try:
                        raw_updated = max(created_ts, float(path.stat().st_mtime))
                    except OSError:
                        raw_updated = created_ts
                fallback_root = target_dir.parent.parent.parent if sessions_dir is not None else self.workspace_root
                raw_mode = data.get("mode")
                try:
                    loaded_mode = _normalize_session_mode(raw_mode) if raw_mode is not None else "agent"
                except ValueError:
                    loaded_mode = "agent"
                sess = ACPSession(
                    session_id=session_id,
                    workspace_root=Path(data.get("workspace_root") or fallback_root),
                    model=data.get("model", "default"),
                    mode=loaded_mode,
                    history=history,
                    created_at=created_ts,
                    updated_at=float(raw_updated),
                    last_task_id=data.get("last_task_id"),
                    title=str(data.get("title") or ""),
                    archived=bool(data.get("archived")),
                    pinned=bool(data.get("pinned")),
                    projectless=bool(data.get("projectless", False)),
                    storage_dir=target_dir,
                )
                if not isinstance(history, SQLiteHistory) and target_dir == self._sessions_dir:
                    self._persist_session(sess)
                return sess
            except Exception as exc:
                logger.warning("Failed to load ACP session %s from disk: %s", session_id, exc)
                return None

    @property
    def orchestrator(self) -> Any:
        if self._orchestrator is None:
            from harness_core.core.orchestrator import HarnessOrchestrator
            data_dir = self.workspace_root / ".hex" / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            self._orchestrator = HarnessOrchestrator(
                data_dir=data_dir,
                default_workspace=self.workspace_root,
                config_dir=self.config_dir,
            )
        self._wire_approval_bridge(self._orchestrator)
        return self._orchestrator

    def _wire_approval_bridge(self, orchestrator: Any) -> None:
        """Route gateway interrupts to this server's ACP client."""
        gateway = getattr(orchestrator, "gateway", None)
        if gateway is None:
            return

        if getattr(gateway, "approval_bridge", None) is None:
            from harness_core.client.acp_approval import AcpApprovalBridge
            from harness_core.core.approval_lease import ApprovalLeaseManager
            from cloud.team_approval import TeamApprovalBridge

            if getattr(gateway, "approval_lease_manager", None) is None:
                gateway.approval_lease_manager = ApprovalLeaseManager(getattr(orchestrator, "ledger", None))
            local_bridge = AcpApprovalBridge(
                emit=self._emit,
                session_for_task=self._session_for_task,
                workspace_root=self.workspace_root,
                lease_manager=gateway.approval_lease_manager,
            )
            self.approval_bridge = TeamApprovalBridge(local_bridge, self._team_runtime_for_task)
            gateway.approval_bridge = self.approval_bridge

        if getattr(gateway, "clarify_bridge", None) is None:
            from harness_core.client.acp_clarify import AcpClarifyBridge

            self.clarify_bridge = AcpClarifyBridge(
                emit=self._emit,
                session_for_task=self._session_for_task,
            )
            gateway.clarify_bridge = self.clarify_bridge

    def _team_runtime_for_task(self, task_id: str | None) -> Any:
        ledger = getattr(self._orchestrator, "ledger", None)
        task = ledger.get_task(task_id) if ledger is not None and task_id else None
        constraints = task.get("constraints") if isinstance(task, Mapping) else None
        session_id = constraints.get("team_project_session_id") if isinstance(constraints, Mapping) else None
        if not isinstance(session_id, str):
            return None
        with self._team_lock:
            runtime = self._team_runtimes.get(session_id)
        if runtime is None or not runtime.status().get("running"):
            return None
        workspace = constraints.get("workspace_root")
        if workspace is not None and Path(str(workspace)).resolve() != runtime.workspace_root:
            return None
        return runtime

    def _session_for_task(self, task_id: str | None) -> str | None:
        if not task_id:
            return None
        with self._lock:
            for sess in self.sessions.values():
                if sess.last_task_id == task_id:
                    return sess.session_id
        return None

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any]:
        """Process incoming JSON-RPC 2.0 request and return structured response."""
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params", {})
        if method not in ("session/load", "session/history", "session/historyContent", "session/toolResult"):
            params = params or {}

        if not method:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Invalid Request: missing method"},
            }

        try:
            if method == "initialize":
                res = self._handle_initialize(params)
            elif method == "session/new":
                res = self._handle_session_new(params)
            elif method == "session/load":
                res = self._handle_session_load(params)
            elif method == "session/history":
                res = self._handle_session_history(params)
            elif method == "session/historyContent":
                res = self._handle_session_history_content(params)
            elif method == "session/prompt":
                res = self._handle_session_prompt(params)
            elif method == "session/cancel":
                res = self._handle_session_cancel(params)
            elif method == "session/list":
                res = self._handle_session_list(params)
            elif method == "session/models":
                res = self._handle_session_models(params)
            elif method == "session/rename":
                res = self._handle_session_rename(params)
            elif method == "session/delete":
                res = self._handle_session_delete(params)
            elif method == "session/archive":
                res = self._handle_session_archive(params)
            elif method == "session/pin":
                res = self._handle_session_pin(params)
            elif method == "project/list":
                res = self._handle_project_list(params)
            elif method == "project/add":
                res = self._handle_project_add(params)
            elif method == "project/switch":
                res = self._handle_project_switch(params)
            elif method == "project/remove":
                res = self._handle_project_remove(params)
            elif method == "config/get":
                res = self._handle_config_get(params)
            elif method == "config/set":
                res = self._handle_config_set(params)
            elif method == "providers/list":
                res = self._handle_providers_list(params)
            elif method == "providers/credentials/set":
                res = self._handle_provider_credential_set(params)
            elif method == "providers/credentials/delete":
                res = self._handle_provider_credential_delete(params)
            elif method == "providers/endpoint/set":
                res = self._handle_provider_endpoint_set(params)
            elif method == "tools/list":
                res = self._handle_tools_list(params)
            elif method == "tools/call":
                res = self._handle_tools_call(params)
            elif method == "tools/policy/get":
                res = self._handle_tools_policy_get(params)
            elif method == "tools/policy/set":
                res = self._handle_tools_policy_set(params)
            elif method == "skills/list":
                res = self._handle_skills_list(params)
            elif method == "extensions/list":
                res = self._handle_extensions_list(params)
            elif method == "extensions/get":
                res = self._handle_extensions_get(params)
            elif method == "extensions/setEnabled":
                res = self._handle_extensions_set_enabled(params)
            elif method == "extensions/install":
                res = self._handle_extensions_install(params)
            elif method == "extensions/search":
                res = self._handle_extensions_search(params)
            elif method == "extensions/update":
                res = self._handle_extensions_update(params)
            elif method == "extensions/updates/check":
                res = self._handle_extensions_updates_check(params)
            elif method == "extensions/sources/list":
                res = self._handle_extensions_sources_list(params)
            elif method == "extensions/sources/add":
                res = self._handle_extensions_sources_add(params)
            elif method == "extensions/sources/remove":
                res = self._handle_extensions_sources_remove(params)
            elif method == "extensions/lock":
                res = self._handle_extensions_lock(params)
            elif method == "extensions/lock/read":
                res = self._handle_extensions_lock_read(params)
            elif method == "extensions/lock/sync":
                res = self._handle_extensions_lock_sync(params)
            elif method == "extensions/uninstall":
                res = self._handle_extensions_uninstall(params)
            elif method == "extensions/health":
                res = self._handle_extensions_health(params)
            elif method == "extensions/credentials/set":
                res = self._handle_extension_credential_set(params)
            elif method == "extensions/credentials/delete":
                res = self._handle_extension_credential_delete(params)
            elif method == "mcp/servers/list":
                res = self._handle_mcp_servers_list(params)
            elif method == "mcp/servers/save":
                res = self._handle_mcp_servers_save(params)
            elif method == "mcp/servers/remove":
                res = self._handle_mcp_servers_remove(params)
            elif method == "maintenance/gcPreview":
                res = self._handle_gc_preview(params)
            elif method == "maintenance/gcRun":
                res = self._handle_gc_run(params)
            elif method == "maintenance/storageBreakdown":
                res = self._handle_storage_breakdown(params)
            elif method == "maintenance/cleanArtifacts":
                res = self._handle_clean_artifacts(params)
            elif method == "session/approvalDecision":
                res = self._handle_session_approval_decision(params)
            elif method == "session/clarifyResponse":
                res = self._handle_session_clarify_response(params)
            elif method == "session/command":
                res = self._handle_session_command(params)
            elif method == "session/subagents":
                res = self._handle_session_subagents(params)
            elif method == "session/toolResult":
                res = self._handle_session_tool_result(params)
            elif method == "ping":
                res = {"pong": True}
            elif method == "cloud/auth/status":
                res = self.cloud_account.status()
            elif method == "cloud/auth/register":
                res = self.cloud_account.register(
                    str(params.get("email") or ""), str(params.get("password") or "")
                )
                self._emit_cloud_event("account_registered", email=params.get("email"))
            elif method == "cloud/auth/login":
                res = self.cloud_account.login(
                    str(params.get("email") or ""), str(params.get("password") or "")
                )
                self._emit_cloud_event(
                    "account_logged_in",
                    email=res.get("email"),
                    device_record_id=res.get("device_record_id"),
                )
            elif method == "cloud/auth/logout":
                res = self.cloud_account.logout()
                self._signal_stop()
                self._emit_cloud_event("account_logged_out")
            elif method == "cloud/devices/list":
                res = {"devices": self.cloud_account.list_devices(
                    include_revoked=bool(params.get("include_revoked"))
                )}
            elif method == "cloud/devices/revoke":
                device_record_id = str(params.get("device_record_id") or "")
                if not device_record_id:
                    raise ValueError("device_record_id is required.")
                res = self.cloud_account.revoke_device(device_record_id)
                if device_record_id == self.cloud_account.device_record_id():
                    try:
                        self._signal_stop()
                    except Exception as exc:
                        logger.debug("Local revocation signal cleanup failed: %s", exc)
                self._emit_cloud_event(
                    "device_revoked", device_record_id=device_record_id
                )
            elif method == "cloud/update/check":
                installed = params.get("installed_versions")
                res = self.cloud_account.check_updates(
                    installed_versions=installed if isinstance(installed, dict) else None,
                    channel=params.get("channel") or None,
                    platform_name=params.get("platform") or None,
                )
            elif method == "cloud/config/evaluate":
                from cloud import flags as cloud_flags

                flags = self.cloud_account.evaluate_remote_config(
                    subscription_tier=params.get("subscription_tier") or None,
                    channel=params.get("channel") or None,
                    profile=params.get("profile") or None,
                    beta_opt_in=(
                        bool(params.get("beta_opt_in"))
                        if "beta_opt_in" in params
                        else None
                    ),
                )
                res = {
                    "flags": flags,
                    "kill_switches": cloud_flags.active_kill_switches(),
                }
            elif method == "cloud/signal/start":
                res = self._signal_start()
            elif method == "cloud/signal/stop":
                res = self._signal_stop()
            elif method == "cloud/signal/status":
                res = self._signal_status()
            elif method == "cloud/sync/status":
                res = self._sync_status(params)
            elif method == "cloud/sync/run":
                res = self._sync_run(params)
            elif method == "cloud/telemetry/status":
                res = self._cloud_telemetry_status()
            elif method == "cloud/telemetry/record":
                res = self._cloud_telemetry_record(params)
            elif method == "cloud/telemetry/latency":
                res = self._cloud_telemetry_latency(params)
            elif method == "cloud/support/create":
                res = self._cloud_support_create(params)
            elif method == "cloud/support/list":
                res = self._cloud_support_list()
            elif method == "cloud/notifications/set":
                res = self._cloud_notification_set(params)
            elif method == "cloud/tasks/list":
                res = self._handle_cloud_tasks_list(params)
            elif method == "cloud/tasks/submit":
                res = self._handle_cloud_task_submit(params)
            elif method == "cloud/tasks/cancel":
                res = self._handle_cloud_task_cancel(params)
            elif method == "cloud/vault/push":
                res = self._vault_push(params)
            elif method == "cloud/vault/pull":
                res = self._vault_pull(params)
            elif method == "cloud/vault/status":
                res = self._vault_status(params)
            elif method == "cloud/vault/activate":
                res = self._vault_activate(params)
            elif method == "team/status":
                res = self._team_status(params)
            elif method == "team/start":
                res = self._team_start(params)
            elif method == "team/stop":
                res = self._team_stop(params)
            elif method == "team/connect":
                res = self._team_connect(params)
            elif method == "team/handoff":
                res = self._team_handoff(params)
            elif method == "team/disconnect":
                res = self._team_disconnect(params)
            elif method == "team/flush":
                res = self._team_flush(params)
            elif method == "team/activity/status":
                res = self._team_activity_status(params)
            elif method == "team/scope/claim":
                res = self._team_scope_claim(params)
            elif method == "team/scope/release":
                res = self._team_scope_release(params)
            elif method == "team/scope/renew":
                res = self._team_scope_renew(params)
            elif method == "team/blackboard/note":
                res = self._team_blackboard_note(params)
            elif method == "team/contract/change":
                res = self._team_contract_change(params)
            elif method == "team/peer/query":
                res = self._team_peer_query(params)
            elif method == "team/task/offer":
                res = self._team_task_offer(params)
            elif method == "team/task/claim":
                res = self._team_task_claim(params)
            elif method == "team/task/list":
                res = self._team_task_list(params)
            elif method == "team/conflict/report":
                res = self._team_conflict_report(params)
            elif method == "team/replication/doctor":
                res = self._team_replication_doctor(params)
            elif method == "team/replication/prune":
                res = self._team_replication_prune(params)
            elif method == "team/approval/status":
                res = self._team_approval_status(params)
            elif method == "team/approval/respond":
                res = self._team_approval_respond(params)
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32601,
                        "message": (
                            f"Method not found: {method}. This is HEX's private "
                            "ACP dialect (hex-private-acp/1). Supported methods: "
                            + ", ".join(_SUPPORTED_METHODS)
                        ),
                    },
                }

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": res,
            }
        except ConfigRevisionConflict as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": CONFIG_REVISION_CONFLICT,
                    "message": str(exc),
                    "data": {
                        "reason": "config_revision_conflict",
                        "expectedRevision": exc.expected_revision,
                        "actualRevision": exc.actual_revision,
                    },
                },
            }
        except ExtensionRevisionConflict as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": EXTENSION_REVISION_CONFLICT,
                    "message": str(exc),
                    "data": {"reason": "extension_revision_conflict"},
                },
            }
        except Exception as exc:
            logger.exception("Error handling ACP method %s: %s", method, exc)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32602 if method in {
                        "initialize", "config/set", "providers/list",
                        "providers/credentials/set", "providers/credentials/delete",
                        "providers/endpoint/set", "tools/policy/set",
                        "skills/list", "extensions/list", "extensions/get",
                        "extensions/setEnabled", "extensions/install",
                        "extensions/search", "extensions/update", "extensions/updates/check",
                        "extensions/sources/list", "extensions/sources/add", "extensions/sources/remove",
                        "extensions/lock", "extensions/lock/read", "extensions/lock/sync",
                        "extensions/uninstall", "extensions/health",
                        "extensions/credentials/set", "extensions/credentials/delete",
                        "mcp/servers/list", "mcp/servers/save", "mcp/servers/remove",
                        "cloud/tasks/list", "cloud/tasks/submit", "cloud/tasks/cancel",
                        "maintenance/gcPreview", "maintenance/gcRun",
                        "maintenance/storageBreakdown", "maintenance/cleanArtifacts",
                        "session/toolResult", "session/load", "session/history",
                        "session/historyContent", "session/approvalDecision",
                        "project/list", "project/add", "project/switch", "project/remove",
                        "team/activity/status", "team/scope/claim",
                        "team/scope/release", "team/scope/renew",
                        "team/blackboard/note", "team/contract/change",
                        "team/peer/query", "team/handoff", "team/approval/status",
                        "team/approval/respond", "team/task/offer",
                        "team/task/claim", "team/task/list",
                        "team/conflict/report", "team/replication/doctor",
                        "team/replication/prune",
                    } and isinstance(exc, (ValueError, TypeError)) else -32000,
                    "message": str(exc),
                },
            }

    def _handle_initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("initialize params must be an object")
        requested_version = params.get("hexContractVersion")
        if requested_version is not None and (
            type(requested_version) is not int
            or requested_version < 1
            or requested_version > HEX_CONTRACT_VERSION
        ):
            raise ValueError(
                "hexContractVersion must be an integer between 1 and "
                f"{HEX_CONTRACT_VERSION}"
            )
        return {
            "protocolVersion": "2024-11-05",
            "protocolDialect": "hex-private-acp/1",
            "hexContractVersion": HEX_CONTRACT_VERSION,
            "capabilities": {
                "session": {
                    "streaming": True,
                    "cancel": True,
                    "history": True,
                    "loadSession": True,
                },
                "tools": {
                    "listChanged": False,
                },
                "prompts": {},
                "features": list(HEX_CONTRACT_FEATURES),
            },
            "serverInfo": {
                "name": "HEX",
                "version": __version__,
                "description": (
                    "HEX internal ACP-style dialect (hex-private-acp/1); not a "
                    "certified standard Agent Client Protocol implementation. "
                    "Zed/VSCode/Neovim/Cursor interop is unverified."
                ),
            },
        }

    def _handle_session_new(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_cwd = params.get("cwd") or params.get("rootUri")
        has_explicit_cwd = isinstance(raw_cwd, str) and bool(raw_cwd.strip())
        raw_mode = params.get("mode")
        mode = _normalize_session_mode(raw_mode) if raw_mode is not None else "agent"
        projectless = (not has_explicit_cwd) and mode == "chat"

        cwd_param = raw_cwd if has_explicit_cwd else str(self.workspace_root)
        if str(cwd_param).startswith("file://"):
            cwd_path = Path(str(cwd_param)[7:]).resolve()
        else:
            cwd_path = Path(cwd_param).resolve()

        session_id = f"acp_sess_{uuid.uuid4().hex[:12]}"
        model = params.get("model", "default")
        explicit_storage_dir: Path | None = None
        if not projectless and cwd_path != self.workspace_root and (cwd_path / ".hex").is_dir():
            explicit_storage_dir = cwd_path / ".hex" / "data" / "acp_sessions"
        sess = ACPSession(
            session_id=session_id,
            workspace_root=cwd_path,
            model=model,
            mode=mode,
            projectless=projectless,
            storage_dir=explicit_storage_dir,
        )

        with self._lock:
            self.sessions[session_id] = sess
        self._persist_session(sess)

        tools_count = len(self.orchestrator.gateway.tools) if hasattr(self.orchestrator, "gateway") else 26
        
        disk_skills_count = 0
        from harness_core.resources import bundled_skills_dir

        builtin_skills_dir = bundled_skills_dir()
        if builtin_skills_dir.is_dir():
            disk_skills_count = len(list(builtin_skills_dir.rglob("SKILL.md")))
        skills_count = disk_skills_count or 83

        cow_backend = getattr(self.orchestrator.cow, "backend_name", "apfs_clone") if hasattr(self.orchestrator, "cow") else "apfs_clone"

        router_model = getattr(getattr(self.orchestrator, "router", None), "cloud_model_id", None)
        active_model = model or router_model or ""

        from harness_core.client.tui import _resolve_provider_label, render_hex_splash
        provider_label = _resolve_provider_label(self.orchestrator, active_model)

        splash_text = render_hex_splash(
            self.orchestrator,
            model_id=active_model,
            workspace_root=cwd_path,
            session_id=session_id,
            enable_color=False,
        )

        return {
            "sessionId": session_id,
            "cwd": "" if projectless else str(cwd_path),
            "model": active_model,
            "mode": sess.mode,
            "provider": provider_label,
            "toolsCount": tools_count,
            "skillsCount": skills_count,
            "cowBackend": cow_backend,
            "splashText": splash_text,
        }

    def _validate_history_params(self, params: Any, allowed: set[str], *, identifier: str = "sessionId") -> None:
        if not isinstance(params, dict):
            raise ValueError("Session history params must be an object")
        if params.keys() - allowed:
            raise ValueError("Unknown session history parameter")
        sid = params.get(identifier)
        if not isinstance(sid, str) or len(sid) > 256 or self._session_path(sid) is None:
            raise ValueError(f"{identifier} must be a valid session identifier")

    @staticmethod
    def _history_integer(params: dict[str, Any], name: str, default: int, minimum: int, maximum: int) -> int:
        value = params.get(name, default)
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
        return value

    def _existing_session(self, sid: str) -> ACPSession:
        with self._lock:
            sess = self.sessions.get(sid)
        if sess is None:
            sess = self._load_session_from_disk(sid)
        if sess is None:
            raise KeyError(f"Session not found: {sid}")
        return sess

    def _durable_history(self, sess: ACPSession) -> SQLiteHistory:
        if not isinstance(sess.history, SQLiteHistory):
            if not self._persist_session(sess):
                raise OSError("Session history persistence unavailable; source retained")
        return sess.history

    def _session_id_for_task(self, task_id: str) -> str:
        matches: set[str] = set()
        scan_dirs: list[Path] = [self._sessions_dir]
        try:
            from harness_core.storage.project_registry import ProjectRegistry

            for proj in ProjectRegistry().list_projects():
                proj_sessions_dir = Path(proj.path) / ".hex" / "data" / "acp_sessions"
                if proj_sessions_dir not in scan_dirs:
                    scan_dirs.append(proj_sessions_dir)
        except Exception:
            pass
        for sdir in scan_dirs:
            db_path = sdir / "history.db"
            if db_path.is_file():
                # Read-only lookup cannot create storage when a resume entry is stale.
                conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
                try:
                    matches.update(row[0] for row in conn.execute(
                        "SELECT DISTINCT session_id FROM history WHERE task_id = ? LIMIT 2",
                        (task_id,),
                    ))
                finally:
                    conn.close()
        with self._lock:
            matches.update(sess.session_id for sess in self.sessions.values()
                           if not isinstance(sess.history, SQLiteHistory) and sess.has_task(task_id))
        if not matches:
            raise KeyError(f"Task not found in ACP session history: {task_id}")
        if len(matches) != 1:
            raise ValueError(f"Task maps to multiple ACP sessions: {task_id}")
        sid = matches.pop()
        self._validate_history_params({"sessionId": sid}, {"sessionId"})
        return sid

    def _emit_todo_update(self, sess: ACPSession, todos: Any) -> None:
        if not isinstance(todos, list):
            return
        wire_todos: list[dict[str, Any]] = []
        for item in todos[:200]:
            if not isinstance(item, dict):
                continue
            status = str(item.get("status") or "pending")
            if status not in ("pending", "in_progress", "completed", "cancelled"):
                continue
            wire_item: dict[str, Any] = {
                "id": str(item.get("id") or len(wire_todos) + 1),
                "content": str(item.get("content") or item.get("task") or "")[:4000],
                "status": status,
            }
            if item.get("parent") is not None:
                wire_item["parent"] = str(item["parent"])
            if item.get("updated_at") is not None:
                wire_item["updatedAt"] = str(item["updated_at"])
            wire_todos.append(wire_item)
        self._emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sess.session_id,
                "updateType": "todo",
                "todos": wire_todos,
            },
        })

    def _handle_session_load(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("Session history params must be an object")
        if ("sessionId" in params) == ("taskId" in params):
            raise ValueError("Exactly one of sessionId or taskId is required")
        identifier = "taskId" if "taskId" in params else "sessionId"
        self._validate_history_params(params, {"sessionId", "taskId", "paged"}, identifier=identifier)
        paged = params.get("paged", False)
        if type(paged) is not bool:
            raise ValueError("paged must be a boolean")
        sid = self._session_id_for_task(params["taskId"]) if identifier == "taskId" else params["sessionId"]
        sess = self._existing_session(sid)
        with self._lock:
            self.sessions[sess.session_id] = sess
        # B41: approvals live only in memory, so a reloaded session must not
        # leave the client waiting on a request no turn is listening for.
        withdrawn = 0
        bridge = getattr(self, "approval_bridge", None)
        if bridge is not None and hasattr(bridge, "cancel_pending"):
            try:
                withdrawn = bridge.cancel_pending(
                    session_id=sess.session_id,
                    reason="Session reloaded; pending approval withdrawn and denied.",
                )
            except Exception as exc:
                logger.warning(
                    "Could not withdraw pending approvals for %s: %s", sess.session_id, exc
                )
        clarify_bridge = getattr(self, "clarify_bridge", None)
        if clarify_bridge is not None:
            try:
                clarify_bridge.cancel_pending(
                    session_id=sess.session_id,
                    reason="Session reloaded; pending clarification withdrawn.",
                )
            except Exception as exc:
                logger.warning(
                    "Could not withdraw pending clarifications for %s: %s", sess.session_id, exc
                )
        if not sess.projectless:
            workspace = sess.workspace_root.resolve()
            try:
                todo_path = (workspace / ".hex" / "todo.json").resolve()
                todo_path.relative_to(workspace)
                stored_todos = json.loads(todo_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                pass
            except (OSError, ValueError, RuntimeError) as exc:
                logger.debug("Could not hydrate todos for %s: %s", sess.session_id, exc)
            else:
                if isinstance(stored_todos, list):
                    self._emit_todo_update(sess, stored_todos)
        result = {
            "sessionId": sess.session_id,
            "cwd": "" if sess.projectless else str(sess.workspace_root),
            "model": sess.model,
            "mode": sess.mode,
            "pendingApprovalsWithdrawn": withdrawn,
        }
        if paged:
            history = self._durable_history(sess)
            return history.page(len(history), 32, result)
        result.update(historyCount=len(sess.history), history=list(sess.history))
        return result

    def _handle_session_history(self, params: dict[str, Any]) -> dict[str, Any]:
        self._validate_history_params(params, {"sessionId", "before", "limit"})
        limit = self._history_integer(params, "limit", 32, 1, 32)
        # Validate even before looking up storage, without treating bool as int.
        before = self._history_integer(params, "before", 0, 0, 2**31 - 1)
        history = self._durable_history(self._existing_session(params["sessionId"]))
        return history.page(before if "before" in params else len(history), limit)

    def _handle_session_history_content(self, params: dict[str, Any]) -> dict[str, Any]:
        self._validate_history_params(params, {"sessionId", "turnIndex", "field", "offset", "limit"})
        if "turnIndex" not in params:
            raise ValueError("turnIndex is required")
        index = self._history_integer(params, "turnIndex", 0, 0, 2**31 - 1)
        name = params.get("field")
        if not isinstance(name, str) or name not in {"prompt", "response"}:
            raise ValueError("field must be prompt or response")
        offset = self._history_integer(params, "offset", 0, 0, 2**31 - 1)
        limit = self._history_integer(params, "limit", 4096, 1, 4096)
        history = self._durable_history(self._existing_session(params["sessionId"]))
        return history.content(index, name, offset, limit)

    def _append_history(self, sess: ACPSession, record: dict[str, Any]) -> None:
        with self._persist_lock:
            sess.history.append(record)
            sess.updated_at = time.time()
            self._persist_session(sess)

    def _handle_session_prompt(self, params: dict[str, Any]) -> dict[str, Any]:
        if type(params.get("pagedResponse", False)) is not bool:
            raise ValueError("pagedResponse must be a boolean")
        sid = params.get("sessionId")
        with self._lock:
            sess = self.sessions.get(sid)
        if sess is None and sid:
            sess = self._load_session_from_disk(sid)
            if sess is not None:
                with self._lock:
                    self.sessions[sid] = sess
        if sess is None:
            # Auto-create session if client provided prompt without explicit new
            sess = ACPSession(
                session_id=sid or f"acp_sess_{uuid.uuid4().hex[:12]}",
                workspace_root=self.workspace_root,
            )
            with self._lock:
                self.sessions[sess.session_id] = sess
            self._persist_session(sess)

        if sess.running:
            clarify_bridge = getattr(self, "clarify_bridge", None)
            if clarify_bridge is not None and hasattr(clarify_bridge, "cancel_pending"):
                clarify_bridge.cancel_pending(
                    task_id=sess.last_task_id,
                    session_id=sid,
                    reason="Superseded by a new prompt; clarification withdrawn.",
                )
            raise ValueError(
                "A turn is already running in this session; wait for completion or send session/cancel."
            )

        if "mode" in params and params.get("mode") is not None:
            previous_mode = sess.mode
            sess.mode = _normalize_session_mode(params.get("mode"))
            if sess.mode != previous_mode:
                self._emit({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sess.session_id,
                        "updateType": "mode",
                        "mode": sess.mode,
                    },
                })

        prompt_data = params.get("prompt")
        prompt_text = ""
        if isinstance(prompt_data, str):
            prompt_text = prompt_data
        elif isinstance(prompt_data, list):
            for part in prompt_data:
                if isinstance(part, dict) and part.get("type") == "text":
                    prompt_text += part.get("text", "")
        elif isinstance(prompt_data, dict):
            prompt_text = prompt_data.get("text", str(prompt_data))
        prompt_text += _render_attachments(params.get("attachments"))

        # Cancellation is per-turn: a cancelled turn does not poison the session.
        sess.cancelled = False
        sess.cancel_ack.set()
        sess.running = True
        try:
            return self._execute_prompt_turn(sess, params, prompt_text)
        finally:
            sess.running = False
            self._persist_session(sess)

    def _execute_prompt_turn(
        self, sess: ACPSession, params: dict[str, Any], prompt_text: str
    ) -> dict[str, Any]:
        start_t = time.time()
        if not isinstance(sess.history, SQLiteHistory):
            self._persist_session(sess)

        # Carry prior dialogue, including tool rows and reasoning (B41).
        conversation_history = build_conversation_history(sess.history)

        from harness_core.core.models import TaskSubmitRequest
        from harness_core.storage import compute_project_id

        exec_mode = str(params.get("execution_mode") or "react_loop")
        team_session_id = self._team_prompt_session(params, sess.workspace_root)
        constraints = {
            "surface": "acp",
            "conversation_id": sess.session_id,
            "conversation_history": conversation_history,
            "mode": sess.mode,
        }
        if team_session_id is not None:
            constraints["team_project_session_id"] = team_session_id
        task_req = TaskSubmitRequest(
            goal=prompt_text,
            project_id=compute_project_id(sess.workspace_root),
            execution_mode=exec_mode,
            mode=sess.mode,
            workspace_root=str(sess.workspace_root),
            constraints=constraints,
        )
        sub_res = self.orchestrator.submit_task(task_req)
        task_id = sub_res["task_id"]
        sess.last_task_id = task_id

        paged_response = params.get("pagedResponse", False)
        streamed = False
        splitter = _ThinkSplitter()

        def stream_cb(chunk: str) -> None:
            nonlocal streamed
            if not chunk or sess.cancelled:
                return
            # Iterate slices lazily; model callbacks may contain an entire answer.
            # <think> blocks route to agent_thought deltas, everything else to
            # agent_response, so the client can fold reasoning separately.
            for kind, text in splitter.feed(chunk):
                if not text or sess.cancelled:
                    return
                streamed = True
                update_type = "agent_thought" if kind == "thought" else "agent_response"
                step = 4096 if (paged_response and kind == "answer") else len(text)
                for offset in range(0, len(text), step):
                    if sess.cancelled:
                        return
                    self._emit({
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sess.session_id,
                            "updateType": update_type,
                            "delta": text[offset:offset + step],
                        },
                    })

        def flush_splitter() -> None:
            nonlocal streamed
            for kind, text in splitter.flush():
                if not text or sess.cancelled:
                    return
                streamed = True
                update_type = "agent_thought" if kind == "thought" else "agent_response"
                self._emit({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sess.session_id,
                        "updateType": update_type,
                        "delta": text,
                    },
                })

        active_tool_calls: dict[str, str] = {}
        turn_tool_events: list[dict[str, Any]] = []

        def tool_cb(event_type: str, tool_id: str, payload: Any, dur_ms: int = 0) -> None:
            if sess.cancelled:
                return
            if event_type == "start":
                call_id = f"{tool_id}_{int(time.time() * 1000)}"
                active_tool_calls[tool_id] = call_id
            else:
                call_id = active_tool_calls.pop(tool_id, f"{tool_id}_{int(time.time() * 1000)}")

            tool = {
                "eventType": event_type,
                "toolId": tool_id,
                "callId": call_id,
                "durationMs": dur_ms,
                "payload": _bounded_tool_preview(payload, error=event_type == "error"),
            }
            diff = _extract_tool_diff(payload) if event_type != "start" else None
            if diff:
                tool["diff"] = diff
            if event_type != "start":
                # Durable, bounded record of the call outcome for later turns (B41).
                turn_tool_events.append({
                    "tool": tool_id,
                    "event": event_type,
                    "payload": tool["payload"],
                    "durationMs": dur_ms,
                })
                del turn_tool_events[:-30]
                if isinstance(payload, dict) and tool_id == "todo" and isinstance(payload.get("todos"), list):
                    self._emit_todo_update(sess, payload["todos"])
                elif event_type == "complete" and isinstance(payload, dict) and isinstance(payload.get("plan"), dict):
                    plan = payload["plan"]
                    plan_path = str(plan.get("path") or "")
                    if plan_path.startswith(".hex/plans/") and plan_path.endswith(".md"):
                        self._emit({
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": sess.session_id,
                                "updateType": "plan",
                                "plan": {
                                    "path": plan_path,
                                    "title": str(plan.get("title") or "Implementation Plan")[:300],
                                    "markdown": str(plan.get("markdown") or ""),
                                },
                            },
                        })
            if event_type != "start":
                tool["taskId"] = task_id
                ledger_call_id = payload.get("_call_id") if isinstance(payload, dict) else None
                if not ledger_call_id and event_type == "error":
                    # The orchestrator invokes this callback inside its except
                    # block; no journal lookup or tool-name guessing is needed.
                    exc = sys.exc_info()[1]
                    if getattr(exc, "_hex_task_id", None) == task_id:
                        ledger_call_id = getattr(exc, "_hex_ledger_call_id", None)
                if isinstance(ledger_call_id, str) and ledger_call_id:
                    tool["ledgerCallId"] = ledger_call_id

            self._emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sess.session_id,
                    "updateType": "tool",
                    "tool": tool,
                },
            })

        def title_cb(new_title: str) -> None:
            cleaned = str(new_title or "").strip()[:120]
            if not cleaned:
                return
            sess.title = cleaned
            self._emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sess.session_id,
                    "updateType": "title",
                    "title": cleaned,
                },
            })

        import inspect
        exec_kwargs: dict[str, Any] = {
            "stream_callback": stream_cb,
            "tool_callback": tool_cb,
        }
        try:
            sig = inspect.signature(self.orchestrator.execute_task)
            if "title_callback" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in sig.parameters.values()
            ):
                exec_kwargs["title_callback"] = title_cb
        except Exception:
            pass

        exec_res = self.orchestrator.execute_task(task_id, **exec_kwargs)
        # Any buffered tail (split tags or an unterminated thought) must land
        # before the stream_end notification below.
        flush_splitter()

        raw_status = exec_res.get("status", "COMPLETED")
        status_str = "completed" if raw_status in ("SUCCEEDED", "COMPLETED") else raw_status.lower()
        if status_str == "canceled":
            status_str = "cancelled"
        if sess.cancelled:
            status_str = "cancelled"

        if status_str == "cancelled":
            # The cancel response must reach the client before this turn's
            # terminal events; run_stdio sets the ack after emitting it.
            sess.cancel_ack.wait(timeout=5.0)
            terminal_reason = "Session execution was cancelled."
            self._append_history(sess, {
                "task_id": task_id,
                "prompt": prompt_text,
                "status": status_str,
                "response": terminal_reason,
                "duration": time.time() - start_t,
                "tool_calls": list(turn_tool_events),
            })
            self._emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sess.session_id,
                    "updateType": "status",
                    "status": "Cancelled",
                },
            })
            return {
                "sessionId": sess.session_id,
                "status": "cancelled",
                "content": [{"type": "text", "text": terminal_reason}],
                "taskId": task_id,
            }

        if streamed:
            # Emit stream_end notification immediately matching Hermes _stream_delta(None)
            self._emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sess.session_id,
                    "updateType": "stream_end",
                    "status": "Ready",
                },
            })

        # Extract synthesized response or deliverable from task
        deliverable = (
            exec_res.get("payload", {}).get("result")
            or exec_res.get("deliverable")
            or exec_res.get("result")
        )
        if not deliverable and hasattr(self.orchestrator, "ledger"):
            try:
                db_task = self.orchestrator.ledger.get_task(task_id)
                if db_task:
                    deliverable = (
                        db_task.get("deliverable")
                        or (db_task.get("payload") or {}).get("result")
                        or db_task.get("result")
                    )
            except Exception:
                pass

        terminal_reason = (
            deliverable
            or exec_res.get("terminal_reason")
            or exec_res.get("model_response")
            or "Task completed."
        )

        self._append_history(sess, {
            "task_id": task_id,
            "prompt": prompt_text,
            "status": status_str,
            "response": terminal_reason,
            "duration": time.time() - start_t,
            "tool_calls": list(turn_tool_events),
        })

        terminal_text = str(terminal_reason)
        response_chars = len(terminal_text)
        turn_index = len(sess.history) - 1
        paged_final = paged_response and not streamed and response_chars > 4096
        if paged_final:
            # The complete original is committed before these synthetic deltas.
            stream_cb(terminal_text)

        # Never fall back to a huge Ready delta if cancellation suppressed slices.
        update_notif: dict[str, Any] = {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sess.session_id,
                "updateType": "status",
                "status": "Ready",
            },
        }
        if not streamed and not paged_final:
            update_notif["params"]["delta"] = terminal_text

        usage = self._last_turn_usage()
        if usage:
            update_notif["params"]["usage"] = usage
        self._emit(update_notif)

        response_metadata: dict[str, Any] = {}
        if paged_response and response_chars > 4096:
            response_metadata = {"responseChars": response_chars, "turnIndex": turn_index}
            terminal_text = terminal_text[:4096] + f"\n[Full response: /history-turn {turn_index} response]"

        return {
            "sessionId": sess.session_id,
            "status": status_str,
            "content": [
                {
                    "type": "text",
                    "text": terminal_text,
                }
            ],
            "taskId": task_id,
            **response_metadata,
        }

    def _last_turn_usage(self) -> dict[str, Any] | None:
        """CamelCase usage payload for the terminal session/update status.

        Reads the router's last_usage snapshot; returns None when the runtime
        has not recorded a routed call, so the desktop gauge stays empty
        instead of showing fabricated numbers.
        """
        router = getattr(getattr(self, "orchestrator", None), "router", None)
        last_usage = getattr(router, "last_usage", None)
        if not last_usage:
            return None
        usage: dict[str, Any] = {
            "inputTokens": int(last_usage.get("input_tokens") or 0),
            "outputTokens": int(last_usage.get("output_tokens") or 0),
        }
        model_id = last_usage.get("model_id")
        if model_id:
            usage["modelId"] = str(model_id)
            try:
                from harness_core.models.model_metadata import get_model_context_length

                context_limit = get_model_context_length(str(model_id), allow_network=False)
                if context_limit:
                    usage["contextLimit"] = int(context_limit)
            except Exception:
                pass
        return usage

    def _handle_session_cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        sid = params.get("sessionId")
        with self._lock:
            sess = self.sessions.get(sid)
        if sess is None:
            raise KeyError(f"Session not found: {sid}")
        sess.cancelled = True

        # B48: wake any blocking approval wait bound to this session/task so the
        # turn stops promptly instead of blocking until the approval timeout.
        bridge = getattr(self, "approval_bridge", None)
        if bridge is not None and hasattr(bridge, "cancel_pending"):
            try:
                bridge.cancel_pending(task_id=sess.last_task_id, session_id=sid)
            except Exception as exc:
                logger.debug("ACP cancel could not withdraw approvals for %s: %s", sid, exc)

        clarify_bridge = getattr(self, "clarify_bridge", None)
        if clarify_bridge is not None and hasattr(clarify_bridge, "cancel_pending"):
            try:
                clarify_bridge.cancel_pending(task_id=sess.last_task_id, session_id=sid)
            except Exception as exc:
                logger.debug("ACP cancel could not withdraw clarifications for %s: %s", sid, exc)

        # Reach the active execution: cooperative cancel flag + ledger
        # transition + CoW rollback of the uncommitted workspace layer.
        tid = sess.last_task_id
        if tid and sess.running and hasattr(self.orchestrator, "cancel_task"):
            sess.cancel_ack.clear()
            try:
                from harness_core.core.models import TaskState

                task = None
                ledger = getattr(self.orchestrator, "ledger", None)
                if ledger is not None:
                    task = ledger.get_task(tid)
                terminal = task is not None and TaskState(task["status"]).is_terminal
                if not terminal:
                    self.orchestrator.cancel_task(tid, actor="acp")
            except Exception as exc:
                logger.debug("ACP cancel could not reach task %s: %s", tid, exc)

        self._persist_session(sess)
        return {"sessionId": sid, "cancelled": True}

    def _handle_session_list(self, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            known = dict(self.sessions)

        def summary(sess: ACPSession) -> dict[str, Any]:
            item = {
                "sessionId": sess.session_id,
                "cwd": "" if sess.projectless else str(sess.workspace_root),
                "model": sess.model,
                "created_at": sess.created_at,
                "updated_at": sess.updated_at,
                "turns": len(sess.history),
                "title": sess.title,
                "archived": sess.archived,
                "pinned": sess.pinned,
            }
            if sess.mode != "agent":
                item["mode"] = sess.mode
            return item

        sess_list = [summary(sess) for sess in known.values()]
        seen_ids = set(known.keys())
        scan_dirs: list[Path] = [self._sessions_dir]
        try:
            from harness_core.storage.project_registry import ProjectRegistry

            for proj in ProjectRegistry().list_projects():
                proj_sessions_dir = Path(proj.path) / ".hex" / "data" / "acp_sessions"
                if proj_sessions_dir not in scan_dirs:
                    scan_dirs.append(proj_sessions_dir)
        except Exception:
            pass
        # Inactive sessions contribute only metadata, never retained transcripts.
        for sdir in scan_dirs:
            if sdir.is_dir():
                for path in sorted(sdir.glob("*.json")):
                    if path.stem not in seen_ids:
                        sess = self._load_session_from_disk(path.stem, sessions_dir=sdir)
                        if sess is not None:
                            seen_ids.add(path.stem)
                            sess_list.append(summary(sess))
                        del sess
        sess_list.sort(
            key=lambda item: (
                bool(item.get("pinned")),
                float(item.get("updated_at") or item.get("created_at") or 0.0),
            ),
            reverse=True,
        )
        return {"sessions": sess_list}

    def _session_for_meta_update(self, session_id: Any) -> ACPSession:
        if not isinstance(session_id, str) or self._session_path(session_id) is None:
            raise ValueError(f"sessionId must be a valid session identifier, got {session_id!r}")
        return self._existing_session(session_id)

    def _handle_session_rename(self, params: dict[str, Any]) -> dict[str, Any]:
        sess = self._session_for_meta_update(params.get("sessionId"))
        title = params.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("title must be a non-empty string")
        title = title.strip()[:200]
        with self._lock:
            sess.title = title
        if not self._persist_session(sess):
            raise OSError("Session persistence unavailable; rename retained in memory only")
        return {"sessionId": sess.session_id, "title": sess.title}

    def _handle_session_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        sess = self._session_for_meta_update(params.get("sessionId"))
        session_id = sess.session_id
        for bridge in (self.approval_bridge, self.clarify_bridge):
            if bridge is not None and hasattr(bridge, "cancel_pending"):
                bridge.cancel_pending(
                    task_id=sess.last_task_id,
                    session_id=session_id,
                    reason="Session deleted; pending interaction withdrawn.",
                )
        with self._lock:
            self.sessions.pop(session_id, None)
        path = (
            (sess.storage_dir / f"{session_id}.json")
            if sess.storage_dir is not None
            else self._session_path(session_id)
        )
        errors: list[str] = []
        if isinstance(sess.history, SQLiteHistory):
            try:
                sess.history.delete_all()
            except Exception as exc:
                errors.append(f"history: {exc}")
        if path is not None and path.is_file():
            try:
                path.unlink()
            except OSError as exc:
                errors.append(f"metadata: {exc}")
        if errors:
            raise OSError("Session delete partially failed: " + "; ".join(errors))
        return {"sessionId": session_id, "deleted": True}

    def _handle_session_archive(self, params: dict[str, Any]) -> dict[str, Any]:
        sess = self._session_for_meta_update(params.get("sessionId"))
        archived = bool(params.get("archived", True))
        with self._lock:
            sess.archived = archived
        if not self._persist_session(sess):
            raise OSError("Session persistence unavailable; archive retained in memory only")
        return {
            "sessionId": sess.session_id,
            "archived": sess.archived,
            "pinned": sess.pinned,
        }

    def _handle_session_pin(self, params: dict[str, Any]) -> dict[str, Any]:
        sess = self._session_for_meta_update(params.get("sessionId"))
        pinned = bool(params.get("pinned", True))
        with self._lock:
            sess.pinned = pinned
        if not self._persist_session(sess):
            raise OSError("Session persistence unavailable; pin retained in memory only")
        return {
            "sessionId": sess.session_id,
            "archived": sess.archived,
            "pinned": sess.pinned,
        }

    # --- Project registry & workspace switching -----------------------------

    def _switch_workspace(self, target_path: Path) -> None:
        resolved = target_path.resolve()
        with self._lock:
            if any(s.running for s in self.sessions.values()):
                raise ValueError("Cannot switch projects while a turn is running.")
            if resolved == self.workspace_root:
                return
            self.workspace_root = resolved
            self.sessions.clear()
            self.pending_approvals.clear()
            self.approval_bridge = None
            self._orchestrator = None
            self._tools_call_task_id = None
            self._tools_call_seq = 0

    @staticmethod
    def _project_initialized(path: Path) -> bool:
        return (path / ".hex" / "config.yaml").is_file()

    def _handle_project_list(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("project/list params must be an object")
        from harness_core.storage.project_registry import ProjectRegistry

        registry = ProjectRegistry()
        projects = registry.list_projects()
        return {
            "projects": [p.to_dict() for p in projects],
            "activeWorkspace": str(self.workspace_root),
            "initialized": self._project_initialized(self.workspace_root),
        }

    def _handle_project_add(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("project/add params must be an object")
        raw_path = params.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError("path must be a non-empty string")
        target = Path(raw_path).expanduser().resolve()
        if not target.exists() or not target.is_dir():
            raise ValueError(f"Project directory does not exist: {target}")
        raw_name = params.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
        switch = bool(params.get("switch", True))

        from harness_core.storage.project_registry import ProjectRegistry

        registry = ProjectRegistry()
        rec = registry.register_project(target, name=name)
        if switch:
            self._switch_workspace(Path(rec.path))
        return {
            "project": rec.to_dict(),
            "activeWorkspace": str(self.workspace_root),
            "initialized": self._project_initialized(self.workspace_root),
        }

    def _handle_project_switch(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("project/switch params must be an object")
        target = params.get("path") or params.get("id")
        if not isinstance(target, str) or not target.strip():
            raise ValueError("path or id must be a non-empty string")

        from harness_core.storage.project_registry import ProjectRegistry

        registry = ProjectRegistry()
        rec = registry.get_project(target.strip())
        if rec is None:
            candidate = Path(target).expanduser().resolve()
            if not candidate.exists() or not candidate.is_dir():
                raise ValueError(f"Project not found: {target}")
            rec = registry.register_project(candidate)
        else:
            candidate = Path(rec.path).resolve()
            if not candidate.exists() or not candidate.is_dir():
                raise ValueError(f"Project directory does not exist: {candidate}")
            registry.touch_active(candidate)
            rec = registry.get_project(str(candidate)) or rec

        self._switch_workspace(Path(rec.path))
        return {
            "project": rec.to_dict(),
            "activeWorkspace": str(self.workspace_root),
            "initialized": self._project_initialized(self.workspace_root),
        }

    def _handle_project_remove(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("project/remove params must be an object")
        target = params.get("path") or params.get("id")
        if not isinstance(target, str) or not target.strip():
            raise ValueError("path or id must be a non-empty string")

        from harness_core.storage.project_registry import ProjectRegistry

        registry = ProjectRegistry()
        removed = registry.remove_project(target.strip())
        projects = registry.list_projects()
        return {
            "removed": removed is not None,
            "projects": [p.to_dict() for p in projects],
            "activeWorkspace": str(self.workspace_root),
        }

    # --- DX3 settings surface (config/get + config/set) ---------------------

    @staticmethod
    def _camel(key: str) -> str:
        head, *rest = key.split("_")
        return head + "".join(word.capitalize() for word in rest)

    @staticmethod
    def _snake(key: str) -> str:
        return "".join(
            f"_{ch.lower()}" if ch.isupper() else ch for ch in key
        )

    @staticmethod
    def _read_config_snapshot(cfg_file: Path) -> tuple[dict[str, Any], str]:
        try:
            text = cfg_file.read_text(encoding="utf-8") if cfg_file.is_file() else ""
            data = parse_config_yaml_text(text, cfg_file)
        except ConfigParseError as exc:
            raise OSError(f"Config file unreadable; settings unavailable: {exc}") from exc
        revision = "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
        return data, revision

    @staticmethod
    def _settings_schema() -> dict[str, Any]:
        fields: dict[str, dict[str, Any]] = {}
        for section, keys in CONFIG_SCHEMA.items():
            for key, spec in keys.items():
                kind = spec["kind"]
                field: dict[str, Any] = {"kind": kind}
                if kind == "choice":
                    field["options"] = list(spec["options"])
                elif kind == "int":
                    field["min"] = spec["min"]
                    field["max"] = spec["max"]
                elif kind == "bool":
                    pass
                else:
                    field["required"] = bool(spec.get("required"))
                    field["maxLength"] = CONFIG_TEXT_MAX_LENGTH
                fields[f"{ACPServer._camel(section)}.{ACPServer._camel(key)}"] = field
        return {"version": CONFIG_SCHEMA_VERSION, "fields": fields}

    def _settings_view_from_snapshot(
        self, data: dict[str, Any], revision: str
    ) -> dict[str, Any]:
        """Sanitized settings view: whitelisted keys only, never secrets.

        Wire keys are camelCase (config.yaml stores snake_case; converted at
        this boundary like the DX1 usage payload). Sections with no whitelisted
        keys present in the file are omitted; the client renders those fields
        as "not set" rather than guessing defaults.
        """
        cfg_file = self.config_dir / "config.yaml"

        def jsonable(value: Any) -> Any:
            if isinstance(value, (str, int, float, bool)) or value is None:
                return value
            return str(value)

        view: dict[str, Any] = {}
        for section, keys in CONFIG_SCHEMA.items():
            sec_data = data.get(section)
            sec_data = sec_data if isinstance(sec_data, dict) else {}
            out: dict[str, Any] = {}
            for key, spec in keys.items():
                if key in sec_data:
                    out[self._camel(key)] = jsonable(sec_data[key])
            if out:
                view[self._camel(section)] = out

        options = {
            f"{section}.{self._camel(key)}": list(spec["options"])
            for section, keys in CONFIG_SCHEMA.items()
            for key, spec in keys.items()
            if spec["kind"] == "choice"
        }
        return {
            "path": str(cfg_file),
            "workspace": str(self.workspace_root),
            "dataDir": str(self.workspace_root / ".hex" / "data"),
            "config": view,
            "options": options,
            "schema": self._settings_schema(),
            "revision": revision,
        }

    def _settings_view(self) -> dict[str, Any]:
        with self._config_lock:
            data, revision = self._read_config_snapshot(self.config_dir / "config.yaml")
            return self._settings_view_from_snapshot(data, revision)

    @staticmethod
    def _provider_credential_env_var(spec: Any) -> str | None:
        for env_var in spec.env_vars:
            if env_var.endswith("_API_KEY") or env_var.endswith("_TOKEN"):
                return env_var
        return None

    def _read_credentials_file(self) -> dict[str, str]:
        path = self.config_dir / "credentials.env"
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        return parse_env_file_text(text)

    def _provider_config_snapshot(self) -> dict[str, Any]:
        try:
            data, _ = self._read_config_snapshot(self.config_dir / "config.yaml")
            return data
        except ConfigParseError:
            return {}

    @staticmethod
    def _active_provider_id(config: dict[str, Any]) -> str:
        from harness_core.providers.registry import get_provider_spec

        model = config.get("model") if isinstance(config, dict) else None
        configured = model.get("cloud_provider") if isinstance(model, dict) else None
        provider_id = str(configured or os.getenv("HEX_CLOUD_PROVIDER") or "").strip()
        spec = get_provider_spec(provider_id)
        return spec.id if spec else provider_id.lower()

    def _provider_endpoint_status(
        self,
        spec: Any,
        file_credentials: dict[str, str],
        config: dict[str, Any],
    ) -> dict[str, Any]:
        active = self._active_provider_id(config) == spec.id
        model = config.get("model") if isinstance(config, dict) else None
        model_url = str(model.get("cloud_base_url") or "").strip() if isinstance(model, dict) else ""
        global_url = os.environ.get("HEX_CLOUD_BASE_URL", "").strip()
        if active and model_url:
            return {
                "effectiveBaseUrl": _sanitize_provider_endpoint(model_url),
                "endpointSource": "model_config",
                "endpointEnvVar": None,
                "endpointWritable": False,
            }
        if active and global_url:
            return {
                "effectiveBaseUrl": _sanitize_provider_endpoint(global_url),
                "endpointSource": "provider_environment",
                "endpointEnvVar": "HEX_CLOUD_BASE_URL",
                "endpointWritable": False,
            }
        for env_var in spec.base_url_env_vars:
            file_value = file_credentials.get(env_var, "").strip()
            process_value = os.environ.get(env_var, "").strip()
            value = file_value or process_value
            if value:
                return {
                    "effectiveBaseUrl": _sanitize_provider_endpoint(value),
                    "endpointSource": "credentials_file" if file_value else "provider_environment",
                    "endpointEnvVar": env_var,
                    "endpointWritable": bool(spec.base_url_env_var),
                }
        return {
            "effectiveBaseUrl": _sanitize_provider_endpoint(spec.default_base_url),
            "endpointSource": "default",
            "endpointEnvVar": None,
            "endpointWritable": bool(spec.base_url_env_var),
        }

    def _apply_active_provider_endpoint(self, spec: Any, base_url: str | None = None) -> None:
        router = getattr(self._orchestrator, "router", None)
        provider = getattr(router, "cloud_provider", None)
        provider_id = str(getattr(provider, "provider_id", "") or "")
        if provider_id == "google_antigravity":
            provider_id = "antigravity"
        if provider_id != spec.id or not hasattr(provider, "base_url"):
            return
        resolved = base_url if base_url is not None else spec.resolve_base_url()
        provider.base_url = resolved.rstrip("/")

    def _provider_status(
        self,
        spec: Any,
        file_credentials: dict[str, str],
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        env_var = ACPServer._provider_credential_env_var(spec)
        process_value = os.environ.get(env_var, "").strip() if env_var else ""
        file_value = file_credentials.get(env_var, "").strip() if env_var else ""
        if not env_var:
            source = "not_supported"
        elif file_value and (not process_value or process_value == file_value):
            source = "credentials_file"
        elif process_value:
            source = "environment"
        elif file_value:
            source = "credentials_file"
        else:
            source = "none"
        return {
            "id": spec.id,
            "name": spec.name,
            "category": spec.category,
            "requiresApiKey": spec.requires_api_key,
            "credentialEnvVar": env_var,
            "credentialConfigured": bool(process_value or file_value),
            "credentialSource": source,
            "credentialWritable": env_var is not None,
            "baseUrlEnvVar": spec.base_url_env_var or None,
            "defaultBaseUrl": spec.default_base_url,
            **self._provider_endpoint_status(
                spec, file_credentials, config if config is not None else {}
            ),
            "signupUrl": spec.signup_url or None,
            "description": spec.description,
        }

    @staticmethod
    def _provider_from_params(params: Any) -> Any:
        from harness_core.providers.registry import get_provider_spec

        if not isinstance(params, dict):
            raise ValueError("provider params must be an object")
        provider_id = params.get("provider")
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise ValueError("provider must be a non-empty string")
        spec = get_provider_spec(provider_id)
        if spec is None:
            raise ValueError("unknown provider")
        return spec

    def _extension_runtime(self) -> Any:
        runtime = getattr(self.orchestrator, "extensions", None)
        if runtime is None:
            raise ValueError("The active runtime does not expose extension management.")
        if hasattr(runtime, "set_workspace_root"):
            runtime.set_workspace_root(self.workspace_root)
        return runtime

    @staticmethod
    def _extension_params(params: Any, *, require_id: bool = True) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("extension params must be an object")
        if require_id:
            extension_id = params.get("extensionId")
            if not isinstance(extension_id, str) or not extension_id.strip():
                raise ValueError("extensionId must be a non-empty string")
        expected_revision = params.get("expectedRevision")
        if expected_revision is not None and (
            not isinstance(expected_revision, str) or not expected_revision.strip()
        ):
            raise ValueError("expectedRevision must be a non-empty string")
        return params

    def _emit_extensions_changed(self) -> None:
        self._emit({
            "jsonrpc": "2.0",
            "method": "extensions/changed",
            "params": {"revision": self._extension_runtime().revision},
        })

    def _handle_skills_list(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("skills/list params must be an object")
        ledger = getattr(self.orchestrator, "ledger", None)
        if ledger is None or not hasattr(ledger, "list_skills"):
            raise ValueError("The active runtime does not expose registered skills.")
        runtime = self._extension_runtime()
        extension_id = params.get("extensionId")
        if extension_id is not None and (
            not isinstance(extension_id, str) or not extension_id.strip()
        ):
            raise ValueError("extensionId must be a non-empty string")
        status = params.get("status")
        if status is not None and (not isinstance(status, str) or not status.strip()):
            raise ValueError("status must be a non-empty string")
        extension_roots = {
            row["extension_id"]: runtime.store.extension_path(row["extension_id"]).resolve()
            for row in ledger.list_extensions()
        }
        skills = []
        seen_names: set[str] = set()
        seen_paths: set[Path] = set()
        for skill in ledger.list_skills():
            path = Path(str(skill.get("disk_path") or "")).resolve()
            seen_paths.add(path)
            name = str(skill.get("name") or skill.get("skill_id") or "")
            if name:
                seen_names.add(name.lower())
            if status is not None and skill.get("status") != status:
                continue
            owner = next(
                (item_name for item_name, root in extension_roots.items() if path.is_relative_to(root)),
                None,
            )
            if extension_id is not None and owner != extension_id:
                continue
            skills.append({
                "id": skill["skill_id"],
                "name": name,
                "description": skill.get("description", ""),
                "status": skill.get("status", "candidate"),
                "riskClass": skill.get("risk_class", "R1"),
                "bundleSha256": skill.get("bundle_sha256"),
                "extensionId": owner,
                "category": skill.get("category") or "Extensions",
                "iconSlug": self._skill_icon_slug(name, owner or ""),
                "verified": owner is None,
            })
        if extension_id is None and status in (None, "active"):
            try:
                from harness_core.resources import bundled_skills_dir
                from harness_core.cognition.skillspector import parse_skill_frontmatter

                builtin_dir = bundled_skills_dir()
                if builtin_dir.is_dir():
                    for skill_file in sorted(builtin_dir.rglob("SKILL.md")):
                        skill_root = skill_file.parent.resolve()
                        if skill_root in seen_paths or skill_file.resolve() in seen_paths:
                            continue
                        try:
                            text = skill_file.read_text(encoding="utf-8", errors="replace")
                            fm, _ = parse_skill_frontmatter(text)
                        except OSError:
                            fm = {}
                        name = str(fm.get("name") or skill_file.parent.name).strip()
                        if not name or name.lower() in seen_names:
                            continue
                        seen_names.add(name.lower())
                        desc = " ".join(str(fm.get("description") or "").split())
                        if len(desc) > 280:
                            desc = desc[:279].rstrip() + "…"
                        risk = str(fm.get("risk_class") or "R1").strip() or "R1"
                        rel_parts = skill_file.relative_to(builtin_dir).parts
                        raw_group = rel_parts[0] if len(rel_parts) > 1 else "software-development"
                        category = self._builtin_skill_category(raw_group)
                        skills.append({
                            "id": f"builtin:{name}",
                            "name": name,
                            "description": desc,
                            "status": "active",
                            "riskClass": risk,
                            "bundleSha256": None,
                            "extensionId": None,
                            "category": category,
                            "iconSlug": self._skill_icon_slug(name, raw_group),
                            "verified": True,
                        })
            except Exception:
                pass
        return {"skills": skills, "revision": runtime.revision}

    @staticmethod
    def _builtin_skill_category(folder: str) -> str:
        mapping = {
            "software-development": "Engineering",
            "repo_understanding": "Engineering",
            "github": "Version control",
            "research": "Research",
            "technical_research": "Research",
            "productivity": "Productivity",
            "note-taking": "Docs & Notes",
            "creative": "Creative & Media",
            "media": "Creative & Media",
            "mlops": "ML & Data",
            "apple": "Apple & macOS",
            "email": "Messaging",
            "social-media": "Messaging",
            "smart-home": "Automation",
            "autonomous-ai-agents": "Agents",
        }
        return mapping.get(folder.lower(), "Engineering")

    @staticmethod
    def _skill_icon_slug(name: str, group: str) -> str:
        text = f"{name} {group}".lower()
        if "github" in text or "git" in text or "pr" in text:
            return "github"
        if "debug" in text or "test" in text or "tdd" in text:
            return "testing"
        if "design" in text or "ui" in text or "frontend" in text or "css" in text:
            return "design"
        if "research" in text or "search" in text:
            return "docs"
        if "email" in text or "slack" in text or "social" in text:
            return "messaging"
        if "apple" in text or "mac" in text or "swift" in text:
            return "apple"
        if "ml" in text or "data" in text or "sql" in text:
            return "database"
        if "media" in text or "creative" in text or "video" in text or "image" in text:
            return "media"
        return "skill"

    @staticmethod
    def _extension_wire(extension: dict[str, Any]) -> dict[str, Any]:
        keys = {
            "id": "id",
            "name": "name",
            "description": "description",
            "version": "version",
            "category": "category",
            "author": "author",
            "homepage": "homepage",
            "license": "license",
            "permissions": "permissions",
            "enabled": "enabled",
            "status": "status",
            "source_kind": "sourceKind",
            "source_ref": "sourceRef",
            "manifest_sha256": "manifestSha256",
            "skill_count": "skillCount",
            "server_count": "serverCount",
            "secret_count": "secretCount",
            "installed_at": "installedAt",
            "updated_at": "updatedAt",
            "manifest": "manifest",
            "secrets": "secrets",
            "icon_url": "iconUrl",
            "icon_path": "iconPath",
            "icon_slug": "iconSlug",
            "verified": "verified",
        }
        result = {wire: extension[key] for key, wire in keys.items() if key in extension}
        if "skills" in extension:
            result["skills"] = [
                {
                    "id": skill["id"],
                    "name": skill["name"],
                    "description": skill.get("description", ""),
                    "status": skill.get("status", "candidate"),
                    "riskClass": skill.get("risk_class", "R1"),
                    "bundleSha256": skill.get("bundle_sha256"),
                    "scan": skill.get("scan"),
                }
                for skill in extension["skills"]
            ]
        if "servers" in extension:
            result["servers"] = extension["servers"]
        if "health" in extension:
            health = extension["health"]
            result["health"] = {
                "status": health["status"],
                "servers": health["servers"],
                "missingSecrets": health["missing_secrets"],
            }
        return result

    def _handle_extensions_list(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("extensions/list params must be an object")
        runtime = self._extension_runtime()
        return {
            "extensions": [self._extension_wire(item) for item in runtime.list()],
            "presentation": runtime.presentation(),
            "revision": runtime.revision,
        }

    def _handle_extensions_get(self, params: dict[str, Any]) -> dict[str, Any]:
        params = self._extension_params(params)
        runtime = self._extension_runtime()
        return {
            "extension": self._extension_wire(runtime.get(str(params["extensionId"]))),
            "revision": runtime.revision,
        }

    def _handle_extensions_set_enabled(self, params: dict[str, Any]) -> dict[str, Any]:
        params = self._extension_params(params)
        enabled = params.get("enabled")
        approve = params.get("approve", False)
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        if type(approve) is not bool:
            raise ValueError("approve must be a boolean")
        runtime = self._extension_runtime()
        extension = runtime.set_enabled(
            str(params["extensionId"]),
            enabled,
            approve=approve,
            expected_revision=params.get("expectedRevision"),
        )
        self._emit_extensions_changed()
        return {"extension": self._extension_wire(extension), "revision": runtime.revision}

    def _handle_extensions_install(self, params: dict[str, Any]) -> dict[str, Any]:
        params = self._extension_params(params, require_id=False)
        source = params.get("path")
        remote = params.get("source")
        enable = params.get("enable", False)
        if (source is None) == (remote is None):
            raise ValueError("install requires exactly one of path or source")
        if type(enable) is not bool:
            raise ValueError("enable must be a boolean")
        runtime = self._extension_runtime()
        if remote is not None:
            allowed = {"kind", "url", "ref", "path", "registryUrl", "serverName", "version"}
            if not isinstance(remote, dict) or set(remote) - allowed or len(json.dumps(remote)) > 16384:
                raise ValueError("source must be a bounded marketplace source object")
            if enable:
                raise ValueError("Remote extensions install disabled and require separate approval")
            extension = runtime.install_source(
                remote, enable=False, expected_revision=params.get("expectedRevision")
            )
        else:
            if not isinstance(source, str) or not source.strip() or len(source) > 4096:
                raise ValueError("path must be a non-empty local directory path")
            if "\x00" in source:
                raise ValueError("path must be valid")
            extension = runtime.install_local(
                source, enable=enable, expected_revision=params.get("expectedRevision")
            )
        self._emit_extensions_changed()
        return {"extension": self._extension_wire(extension), "revision": runtime.revision}

    def _handle_extensions_search(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("extensions/search params must be an object")
        query = params.get("query", "")
        cursor = params.get("cursor")
        limit = params.get("limit", 30)
        if not isinstance(query, str) or len(query) > 200:
            raise ValueError("query must be a string of at most 200 characters")
        if cursor is not None and (not isinstance(cursor, str) or not cursor or len(cursor) > 4096):
            raise ValueError("cursor must be a non-empty bounded string")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be an integer between 1 and 50")
        runtime = self._extension_runtime()
        return {**runtime.search(query, cursor=cursor, limit=limit), "revision": runtime.revision}

    def _handle_extensions_update(self, params: dict[str, Any]) -> dict[str, Any]:
        params = self._extension_params(params)
        runtime = self._extension_runtime()
        extension = runtime.update(
            str(params["extensionId"]), expected_revision=params.get("expectedRevision")
        )
        self._emit_extensions_changed()
        return {"extension": self._extension_wire(extension), "revision": runtime.revision}

    def _handle_extensions_updates_check(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("extensions/updates/check params must be an object")
        return self._extension_runtime().check_updates()

    def _handle_extensions_sources_list(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("extensions/sources/list params must be an object")
        return {"sources": self._extension_runtime().source_list()}

    def _handle_extensions_sources_add(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("extensions/sources/add params must be an object")
        source_id = params.get("id")
        name = params.get("name")
        url = params.get("url")
        ref = params.get("ref")
        if not isinstance(source_id, str) or not isinstance(name, str) or not isinstance(url, str):
            raise ValueError("id, name, and url must be strings")
        if ref is not None and not isinstance(ref, str):
            raise ValueError("ref must be a string")
        return {"sources": self._extension_runtime().source_add(source_id, name, url, ref)}

    def _handle_extensions_sources_remove(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("extensions/sources/remove params must be an object")
        source_id = params.get("id")
        if not isinstance(source_id, str) or not source_id:
            raise ValueError("id must be a non-empty string")
        return {"sources": self._extension_runtime().source_remove(source_id)}

    def _handle_extensions_lock(self, params: dict[str, Any]) -> dict[str, Any]:
        params = self._extension_params(params, require_id=False)
        return self._extension_runtime().write_lock(expected_revision=params.get("expectedRevision"))

    def _handle_extensions_lock_read(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("extensions/lock/read params must be an object")
        runtime = self._extension_runtime()
        return {**runtime.read_lock(), "path": str(runtime.lockfile_path)}

    def _handle_extensions_lock_sync(self, params: dict[str, Any]) -> dict[str, Any]:
        params = self._extension_params(params, require_id=False)
        runtime = self._extension_runtime()
        result = runtime.sync_lock(expected_revision=params.get("expectedRevision"))
        if result["installed"]:
            self._emit_extensions_changed()
        return result

    def _handle_extensions_uninstall(self, params: dict[str, Any]) -> dict[str, Any]:
        params = self._extension_params(params)
        runtime = self._extension_runtime()
        result = runtime.uninstall(
            str(params["extensionId"]),
            expected_revision=params.get("expectedRevision"),
        )
        self._emit_extensions_changed()
        return {**result, "revision": runtime.revision}

    def _handle_extensions_health(self, params: dict[str, Any]) -> dict[str, Any]:
        params = self._extension_params(params)
        runtime = self._extension_runtime()
        extension_id = str(params["extensionId"])
        health = runtime.health(extension_id)
        return {
            "extensionId": extension_id,
            "status": health["status"],
            "servers": health["servers"],
            "missingSecrets": health["missing_secrets"],
            "revision": runtime.revision,
        }

    def _handle_extension_credential_set(self, params: dict[str, Any]) -> dict[str, Any]:
        from harness_core.extensions.secrets import set_secret

        params = self._extension_params(params)
        extension_id = str(params["extensionId"])
        key = params.get("key")
        credential = params.get("credential")
        if not isinstance(key, str) or not key.strip():
            raise ValueError("key must be a non-empty string")
        if not isinstance(credential, str) or not credential:
            raise ValueError("credential must be a non-empty string")
        if len(credential) > EXTENSION_CREDENTIAL_MAX_LENGTH:
            raise ValueError(
                f"credential must be at most {EXTENSION_CREDENTIAL_MAX_LENGTH} characters"
            )
        if any(ord(char) < 32 or ord(char) == 127 for char in credential):
            raise ValueError("credential must not contain control characters")
        runtime = self._extension_runtime()
        detail = runtime.get(extension_id)
        set_secret(extension_id, key, credential, detail["manifest"])
        self._emit_extensions_changed()
        return {
            "extensionId": extension_id,
            "key": key,
            "configured": True,
            "revision": runtime.revision,
        }

    def _handle_extension_credential_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        from harness_core.extensions.secrets import delete_extension_secret

        params = self._extension_params(params)
        extension_id = str(params["extensionId"])
        key = params.get("key")
        if not isinstance(key, str) or not key.strip():
            raise ValueError("key must be a non-empty string")
        runtime = self._extension_runtime()
        detail = runtime.get(extension_id)
        if key not in {item["key"] for item in detail["manifest"].get("secrets", [])}:
            raise ValueError("key is not declared by this extension")
        changed = delete_extension_secret(extension_id, key)
        self._emit_extensions_changed()
        return {
            "extensionId": extension_id,
            "key": key,
            "configured": False,
            "changed": changed,
            "revision": runtime.revision,
        }

    def _handle_providers_list(self, params: dict[str, Any]) -> dict[str, Any]:
        from harness_core.providers.registry import list_providers

        if not isinstance(params, dict):
            raise ValueError("providers/list params must be an object")
        with self._config_lock:
            credentials = self._read_credentials_file()
            config = self._provider_config_snapshot()
            providers = [self._provider_status(spec, credentials, config) for spec in list_providers()]
        return {
            "storage": {
                "path": str(self.config_dir / "credentials.env"),
                "scope": "config_dir",
            },
            "providers": providers,
        }

    def _handle_provider_credential_set(self, params: dict[str, Any]) -> dict[str, Any]:
        spec = self._provider_from_params(params)
        credential = params.get("credential")
        env_var = self._provider_credential_env_var(spec)
        if env_var is None:
            raise ValueError("this provider does not support API key or token credentials")
        if not isinstance(credential, str) or not credential:
            raise ValueError("credential must be a non-empty string")
        if len(credential) > PROVIDER_CREDENTIAL_MAX_LENGTH:
            raise ValueError(
                f"credential must be at most {PROVIDER_CREDENTIAL_MAX_LENGTH} characters"
            )
        if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in credential):
            raise ValueError("credential must not contain whitespace or control characters")
        if credential[0] in ("'", '"') and credential[-1] == credential[0]:
            raise ValueError("credential must not include wrapping quotes")

        with self._config_lock:
            previous = self._read_credentials_file()
            updated = update_env_file_atomic(
                self.config_dir / "credentials.env", {env_var: credential}
            )
            os.environ[env_var] = credential
            router = getattr(self._orchestrator, "router", None)
            cp = getattr(router, "cloud_provider", None)
            if cp is not None and self._active_provider_id(self._provider_config_snapshot()) == spec.id:
                if hasattr(cp, "api_key"):
                    cp.api_key = credential
                if getattr(cp, "_antigravity_delegate", None) is not None:
                    cp._antigravity_delegate.access_token = credential
            provider = self._provider_status(spec, updated, self._provider_config_snapshot())
        self._invalidate_model_catalog_cache()
        return {"provider": provider, "changed": previous.get(env_var) != credential}

    def _handle_provider_credential_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        spec = self._provider_from_params(params)
        env_var = self._provider_credential_env_var(spec)
        if env_var is None:
            raise ValueError("this provider does not support API key or token credentials")

        with self._config_lock:
            previous = self._read_credentials_file()
            updated = update_env_file_atomic(
                self.config_dir / "credentials.env", {env_var: None}
            )
            if env_var in previous and os.environ.get(env_var) == previous[env_var]:
                os.environ.pop(env_var, None)
            provider = self._provider_status(spec, updated, self._provider_config_snapshot())
        self._invalidate_model_catalog_cache()
        return {"provider": provider, "changed": env_var in previous}

    def _handle_provider_endpoint_set(self, params: dict[str, Any]) -> dict[str, Any]:
        spec = self._provider_from_params(params)
        env_var = spec.base_url_env_var
        if not env_var:
            raise ValueError("this provider does not support endpoint overrides")
        base_url = _validate_provider_endpoint(params.get("baseUrl"))

        with self._config_lock:
            config = self._provider_config_snapshot()
            if self._active_provider_id(config) == spec.id:
                model = config.get("model") if isinstance(config, dict) else None
                model_url = str(model.get("cloud_base_url") or "").strip() if isinstance(model, dict) else ""
                if model_url:
                    raise ValueError("the active model endpoint is managed by model.cloudBaseUrl")
                if os.environ.get("HEX_CLOUD_BASE_URL", "").strip():
                    raise ValueError("the active model endpoint is managed by HEX_CLOUD_BASE_URL")
            previous = self._read_credentials_file()
            updated = update_env_file_atomic(
                self.config_dir / "credentials.env",
                {env_var: base_url or None},
            )
            if base_url:
                os.environ[env_var] = base_url
            elif env_var in previous and os.environ.get(env_var) == previous[env_var]:
                os.environ.pop(env_var, None)
            self._apply_active_provider_endpoint(spec)
            provider = self._provider_status(spec, updated, config)
        self._invalidate_model_catalog_cache()
        return {
            "provider": provider,
            "changed": previous.get(env_var) != base_url,
        }

    def _handle_config_get(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._settings_view()

    # --- MCP server management (mcp/servers/*) ------------------------------
    #
    # Standalone `mcp_servers` entries live in config.yaml (global seeds,
    # project overrides per server via deep merge). Extension-declared servers
    # use the `ext:<extension-id>:<name>` namespace and are managed through
    # extensions/setEnabled instead. Values are plaintext in config.yaml, so
    # this surface never echoes credentials back for extension-owned secrets.

    def _mcp_config_paths(self) -> tuple[Path, Path]:
        return (
            self.config_dir / "config.yaml",
            self.workspace_root / ".hex" / "config.yaml",
        )

    @staticmethod
    def _read_mcp_scope(cfg_file: Path) -> dict[str, Any]:
        if not cfg_file.is_file():
            return {}
        data = parse_config_yaml_text(cfg_file.read_text(encoding="utf-8"), cfg_file)
        section = data.get("mcp_servers")
        return dict(section) if isinstance(section, dict) else {}

    @staticmethod
    def _merge_mcp_entry(base: Any, override: Any) -> dict[str, Any]:
        merged: dict[str, Any] = dict(base) if isinstance(base, dict) else {}
        if isinstance(override, dict):
            for key, value in override.items():
                if isinstance(value, dict) and isinstance(merged.get(key), dict):
                    merged[key] = {**merged[key], **value}
                else:
                    merged[key] = value
        return merged

    def _mcp_effective_entry(self, server_id: str) -> dict[str, Any] | None:
        global_file, project_file = self._mcp_config_paths()
        try:
            global_entry = self._read_mcp_scope(global_file).get(server_id)
            project_entry = self._read_mcp_scope(project_file).get(server_id)
        except ConfigParseError:
            return None
        if global_entry is None and project_entry is None:
            return None
        return self._merge_mcp_entry(global_entry, project_entry)

    def _mcp_servers_view(self, errors: dict[str, str] | None = None) -> dict[str, Any]:
        global_file, project_file = self._mcp_config_paths()
        try:
            global_servers = self._read_mcp_scope(global_file)
            project_servers = self._read_mcp_scope(project_file)
            revision = "sha256:" + hashlib.sha256(
                (global_file.read_text(encoding="utf-8") if global_file.is_file() else "").encode(
                    "utf-8"
                )
            ).hexdigest()
        except ConfigParseError as exc:
            raise OSError(f"MCP server config unreadable: {exc}") from exc

        gateway = getattr(self._orchestrator, "gateway", None)
        live: dict[str, Any] = (
            gateway.mcp_servers
            if gateway is not None and isinstance(getattr(gateway, "mcp_servers", None), dict)
            else {}
        )
        servers: list[dict[str, Any]] = []
        for server_id in sorted(set(global_servers) | set(project_servers)):
            in_global = server_id in global_servers
            in_project = server_id in project_servers
            entry = self._merge_mcp_entry(
                global_servers.get(server_id), project_servers.get(server_id)
            )
            url = entry.get("url") or entry.get("endpoint_url") or ""
            command = entry.get("command")
            if isinstance(command, str):
                command = [command]
            elif isinstance(command, list):
                command = [str(part) for part in command]
            else:
                command = []
            env_key = "headers" if url else "env"
            raw_env = entry.get(env_key)
            env = (
                {str(key): str(value) for key, value in raw_env.items()}
                if isinstance(raw_env, dict)
                else {}
            )
            cwd = entry.get("cwd")
            live_entry = live.get(server_id)
            prefix = f"{server_id}__"
            tool_ids = []
            if isinstance(live_entry, dict):
                tool_ids = [
                    str(tool)
                    for tool in live_entry.get("tool_ids") or []
                    if isinstance(tool, str) and tool.startswith(prefix)
                ]
            error = (errors or {}).get(server_id)
            summary: dict[str, Any] = {
                "id": server_id,
                "transport": "http" if url else "stdio",
                "command": command,
                "url": str(url),
                "env": env,
                "scope": "both" if in_global and in_project else ("global" if in_global else "project"),
                "registered": isinstance(live_entry, dict),
                "toolCount": len(tool_ids),
                "tools": tool_ids,
            }
            if cwd:
                summary["cwd"] = str(cwd)
            if error:
                summary["error"] = str(error)
            servers.append(summary)
        return {
            "servers": servers,
            "revision": revision,
            "configPath": str(global_file),
            "projectConfigPath": str(project_file),
            "workspace": str(self.workspace_root),
        }

    def _handle_mcp_servers_list(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("mcp/servers/list params must be an object")
        return self._mcp_servers_view()

    @staticmethod
    def _validate_mcp_id(value: Any, field: str) -> str:
        if not isinstance(value, str) or not MCP_SERVER_ID_RE.match(value):
            raise ValueError(
                f"{field} must be 1-64 letters, digits, '-' or '_' and start with a letter or digit"
            )
        return value

    @staticmethod
    def _validate_mcp_env(value: Any) -> dict[str, str]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("env must be a mapping of KEY to value")
        if len(value) > MCP_MAX_ENTRIES:
            raise ValueError(f"env must contain at most {MCP_MAX_ENTRIES} entries")
        normalized: dict[str, str] = {}
        for key, item in value.items():
            if not isinstance(key, str) or not MCP_ENV_KEY_RE.match(key):
                raise ValueError(
                    "env keys must be 1-128 letters, digits, '_' or '-'"
                )
            if not isinstance(item, str):
                raise ValueError(f"env value for {key!r} must be a string")
            if MCP_TEXT_MAX_LENGTH < len(item):
                raise ValueError(
                    f"env value for {key!r} must be at most {MCP_TEXT_MAX_LENGTH} characters"
                )
            if "\x00" in item:
                raise ValueError(f"env value for {key!r} must not contain NUL")
            normalized[key] = item
        return normalized

    @staticmethod
    def _validate_mcp_url(value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("url must be a string")
        url = value.strip()
        if not url:
            raise ValueError("url must be a non-empty http(s) URL")
        if 2048 < len(url) or "\x00" in url:
            raise ValueError("url must be at most 2048 characters and contain no NUL")
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("url must be an absolute http(s) URL")
        if parts.username or parts.password:
            raise ValueError("url must not embed credentials; pass them as headers")
        return url

    def _handle_mcp_servers_save(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("mcp/servers/save params must be an object")
        server_id = self._validate_mcp_id(params.get("id"), "id")
        scope = str(params.get("scope") or "").strip().lower()
        if scope not in ("global", "project"):
            raise ValueError("scope must be 'global' or 'project'")
        transport = str(params.get("transport") or "").strip().lower()
        if transport not in ("stdio", "http"):
            raise ValueError("transport must be 'stdio' or 'http'")
        previous_id = params.get("previousId")
        if previous_id is not None and previous_id != server_id:
            previous_id = self._validate_mcp_id(previous_id, "previousId")
        else:
            previous_id = None
        env = self._validate_mcp_env(params.get("env"))

        entry: dict[str, Any] = {}
        if transport == "stdio":
            command = params.get("command")
            if isinstance(command, str):
                command = [command]
            if not isinstance(command, list) or not command:
                raise ValueError("command must be a non-empty list of strings for stdio servers")
            if len(command) > MCP_MAX_COMMAND_PARTS:
                raise ValueError(
                    f"command must contain at most {MCP_MAX_COMMAND_PARTS} parts"
                )
            parts: list[str] = []
            for part in command:
                if not isinstance(part, str) or not part.strip():
                    raise ValueError("command parts must be non-empty strings")
                if "\x00" in part or 2048 < len(part):
                    raise ValueError("command parts must be at most 2048 characters and contain no NUL")
                parts.append(part)
            entry["command"] = parts
            cwd = params.get("cwd")
            if cwd is not None and cwd != "":
                if not isinstance(cwd, str) or "\x00" in cwd or 1024 < len(cwd):
                    raise ValueError("cwd must be a string of at most 1024 characters")
                entry["cwd"] = cwd
            if env:
                entry["env"] = env
        else:
            entry["url"] = self._validate_mcp_url(params.get("url"))
            if env:
                entry["headers"] = env

        global_file, project_file = self._mcp_config_paths()
        target_file = global_file if scope == "global" else project_file
        with self._config_lock:
            try:
                data = parse_config_yaml_text(
                    target_file.read_text(encoding="utf-8") if target_file.is_file() else "",
                    target_file,
                )
            except ConfigParseError as exc:
                raise OSError(f"Config file unreadable; refusing to write: {exc}") from exc
            servers = data.get("mcp_servers")
            if servers is None:
                servers = {}
            if not isinstance(servers, dict):
                raise ValueError("existing mcp_servers section is not a mapping")
            updated = dict(servers)
            updated[server_id] = entry
            if previous_id:
                updated.pop(previous_id, None)
            data["mcp_servers"] = updated
            write_config_yaml_atomic(target_file, data)

        register_error = None
        gateway = getattr(self._orchestrator, "gateway", None)
        if gateway is not None and hasattr(gateway, "register_mcp_server"):
            if previous_id:
                self._unregister_mcp_server_quietly(gateway, previous_id)
            effective = self._mcp_effective_entry(server_id) or entry
            try:
                from harness_core.gateway import register_configured_mcp_servers

                result = register_configured_mcp_servers(gateway, {server_id: effective})
                register_error = (result.get("failed") or {}).get(server_id)
            except Exception as exc:
                register_error = f"Live registration failed: {exc}"
                logger.warning("MCP server '%s' live registration failed: %s", server_id, exc)
        return self._mcp_servers_view(
            errors={server_id: register_error} if register_error else None
        )

    def _handle_mcp_servers_remove(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("mcp/servers/remove params must be an object")
        server_id = self._validate_mcp_id(params.get("id"), "id")
        global_file, project_file = self._mcp_config_paths()
        with self._config_lock:
            for cfg_file in (global_file, project_file):
                if not cfg_file.is_file():
                    continue
                try:
                    data = parse_config_yaml_text(
                        cfg_file.read_text(encoding="utf-8"), cfg_file
                    )
                except ConfigParseError as exc:
                    raise OSError(
                        f"Config file unreadable; refusing to write: {exc}"
                    ) from exc
                servers = data.get("mcp_servers")
                if not isinstance(servers, dict) or server_id not in servers:
                    continue
                updated = dict(servers)
                updated.pop(server_id, None)
                if updated:
                    data["mcp_servers"] = updated
                else:
                    data.pop("mcp_servers", None)
                write_config_yaml_atomic(cfg_file, data)

        gateway = getattr(self._orchestrator, "gateway", None)
        if gateway is not None:
            self._unregister_mcp_server_quietly(gateway, server_id)
        return self._mcp_servers_view()

    @staticmethod
    def _unregister_mcp_server_quietly(gateway: Any, server_id: str) -> None:
        try:
            gateway.unregister_mcp_server(server_id)
        except Exception as exc:
            logger.warning("MCP server '%s' unregister failed: %s", server_id, exc)

    def _handle_config_get(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._settings_view()

    @staticmethod
    def _validate_setting_value(
        section: str, key: str, spec: dict[str, Any], value: Any
    ) -> Any:
        kind = spec["kind"]
        if kind == "choice":
            if not isinstance(value, str):
                raise ValueError(f"{section}.{key} must be one of: {', '.join(spec['options'])}")
            norm = value.strip().lower()
            if norm not in spec["options"]:
                raise ValueError(f"{section}.{key} must be one of: {', '.join(spec['options'])}")
            return norm
        if kind == "int":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(
                    f"{section}.{key} must be an integer between {spec['min']} and {spec['max']}"
                )
            iv = int(value)
            if iv != value or iv < spec["min"] or iv > spec["max"]:
                raise ValueError(
                    f"{section}.{key} must be an integer between {spec['min']} and {spec['max']}"
                )
            return iv
        if kind == "bool":
            if isinstance(value, bool):
                return value
            if isinstance(value, str) and value.strip().lower() in ("true", "false"):
                return value.strip().lower() == "true"
            raise ValueError(f"{section}.{key} must be true or false")
        # text
        if not isinstance(value, str):
            raise ValueError(f"{section}.{key} must be a string")
        text = value.strip()
        if spec.get("required") and not text:
            raise ValueError(f"{section}.{key} must be a non-empty string")
        if not spec.get("required") and not text:
            return None  # optional text cleared: remove the key from the file
        if len(text) > CONFIG_TEXT_MAX_LENGTH:
            raise ValueError(
                f"{section}.{key} must be at most {CONFIG_TEXT_MAX_LENGTH} characters"
            )
        if section == "model" and key in ("cloud_base_url", "cloudBaseUrl"):
            return _validate_provider_endpoint(text)
        return text

    def _handle_config_set(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("config/set params must be an object")
        updates = params.get("updates")
        if not isinstance(updates, dict) or not updates:
            raise ValueError("updates must be a non-empty mapping of section -> {key: value}")
        expected_revision = params.get("expectedRevision")
        if expected_revision is not None and (
            not isinstance(expected_revision, str) or not expected_revision.strip()
        ):
            raise ValueError("expectedRevision must be a non-empty string")

        normalized: dict[str, dict[str, Any]] = {}
        changed: list[str] = []
        for section, sec_updates in updates.items():
            canonical = self._snake(str(section))
            if canonical not in CONFIG_SCHEMA:
                allowed = ", ".join(sorted(CONFIG_SCHEMA))
                raise ValueError(f"Unknown settings section {section!r}; allowed: {allowed}")
            if not isinstance(sec_updates, dict) or not sec_updates:
                raise ValueError(f"Section {section!r} updates must be a non-empty mapping")
            # Accept camelCase wire keys (or their snake_case file spelling).
            keyed: dict[str, tuple[str, dict[str, Any]]] = {
                self._camel(key): (key, spec)
                for key, spec in CONFIG_SCHEMA[canonical].items()
            }
            for key, value in sec_updates.items():
                lowered = str(key).lower()
                if any(marker in lowered for marker in _SECRET_TEXT_NAMES):
                    raise ValueError(
                        f"{section}.{key} looks like a secret; credentials belong in "
                        "credentials.env, never config.yaml"
                    )
                entry = keyed.get(key) or keyed.get(self._snake(str(key)))
                if entry is None:
                    raise ValueError(f"Unknown settings key {section}.{key}")
                file_key, spec = entry
                normalized.setdefault(canonical, {})[file_key] = self._validate_setting_value(
                    section, str(key), spec, value
                )
                changed.append(f"{self._camel(canonical)}.{self._camel(file_key)}")

        cfg_file = self.config_dir / "config.yaml"

        def merge(base: dict[str, Any]) -> dict[str, Any]:
            for section, sec_updates in normalized.items():
                for key, value in sec_updates.items():
                    if value is None:
                        sec = base.get(section)
                        if isinstance(sec, dict):
                            sec.pop(key, None)
                    else:
                        base.setdefault(section, {})[key] = value
            return base

        with self._config_lock:
            merged, revision = self._read_config_snapshot(cfg_file)
            if expected_revision is not None and expected_revision != revision:
                raise ConfigRevisionConflict(expected_revision, revision)
            merge(merged)
            latest, latest_revision = self._read_config_snapshot(cfg_file)
            if latest_revision != revision:
                if expected_revision is not None:
                    raise ConfigRevisionConflict(expected_revision, latest_revision)
                merged = merge(latest)
            write_config_yaml_atomic(cfg_file, merged)
            model_updates = normalized.get("model", {})
            if "cloud_provider" in model_updates:
                prov_val = model_updates["cloud_provider"]
                if prov_val:
                    os.environ["HEX_CLOUD_PROVIDER"] = str(prov_val)
                else:
                    os.environ.pop("HEX_CLOUD_PROVIDER", None)
            if "cloud_model_id" in model_updates:
                mid_val = model_updates["cloud_model_id"]
                if mid_val:
                    os.environ["HEX_CLOUD_MODEL_ID"] = str(mid_val)
                else:
                    os.environ.pop("HEX_CLOUD_MODEL_ID", None)
            if "local_model_id" in model_updates:
                lid_val = model_updates["local_model_id"]
                if lid_val:
                    os.environ["HEX_LOCAL_MODEL_ID"] = str(lid_val)
                else:
                    os.environ.pop("HEX_LOCAL_MODEL_ID", None)
            if "reasoning_effort" in model_updates:
                eff_val = model_updates["reasoning_effort"]
                if eff_val:
                    os.environ["HEX_REASONING_EFFORT"] = str(eff_val)
                else:
                    os.environ.pop("HEX_REASONING_EFFORT", None)
            if "profile" in model_updates:
                prof_val = model_updates["profile"]
                if prof_val:
                    os.environ["HEX_MODEL_PROFILE"] = str(prof_val)
                else:
                    os.environ.pop("HEX_MODEL_PROFILE", None)
            if "compressor_mode" in model_updates:
                comp_val = model_updates["compressor_mode"]
                if comp_val:
                    os.environ["HEX_COMPRESSOR_MODE"] = str(comp_val)
                else:
                    os.environ.pop("HEX_COMPRESSOR_MODE", None)
            if "cloud_provider" in model_updates and "cloud_base_url" not in model_updates:
                os.environ.pop("HEX_CLOUD_BASE_URL", None)
                if isinstance(merged.get("model"), dict):
                    merged["model"].pop("cloud_base_url", None)
                    write_config_yaml_atomic(cfg_file, merged)
            if "cloud_base_url" in model_updates:
                endpoint = model_updates["cloud_base_url"]
                if endpoint:
                    os.environ["HEX_CLOUD_BASE_URL"] = endpoint
                else:
                    os.environ.pop("HEX_CLOUD_BASE_URL", None)
                from harness_core.providers.registry import get_provider_spec

                spec = get_provider_spec(self._active_provider_id(merged))
                if spec is not None:
                    self._apply_active_provider_endpoint(spec, endpoint)

            live_router = getattr(self._orchestrator, "router", None)
            if live_router is not None and model_updates:
                if "profile" in model_updates and model_updates["profile"]:
                    live_router.profile = str(model_updates["profile"])
                if "compressor_mode" in model_updates and model_updates["compressor_mode"]:
                    live_router.compressor_mode = str(model_updates["compressor_mode"])
                if "reasoning_effort" in model_updates:
                    live_router.reasoning_effort = model_updates["reasoning_effort"]
                    cp_obj = getattr(live_router, "cloud_provider", None)
                    if cp_obj is not None and hasattr(cp_obj, "reasoning_effort"):
                        cp_obj.reasoning_effort = model_updates["reasoning_effort"]
                if "cloud_provider" in model_updates or "cloud_base_url" in model_updates:
                    active_prov = self._active_provider_id(merged)
                    target_mid = model_updates.get("cloud_model_id") or getattr(
                        live_router, "cloud_model_id", None
                    )
                    target_url = model_updates.get("cloud_base_url")
                    if active_prov and hasattr(live_router, "switch_cloud_provider"):
                        try:
                            live_router.switch_cloud_provider(
                                active_prov,
                                model_id=str(target_mid) if target_mid else None,
                                base_url=target_url,
                            )
                        except Exception as exc:
                            logger.warning("Live provider switch failed: %s", exc)
                elif "cloud_model_id" in model_updates and model_updates["cloud_model_id"]:
                    live_router.set_active_model(str(model_updates["cloud_model_id"]))
            self._invalidate_model_catalog_cache()
            return {**self._settings_view(), "changed": sorted(changed)}

    def _handle_session_models(self, params: dict[str, Any]) -> dict[str, Any]:
        """B32: live model catalog from the configured providers, never a hardcoded list."""
        from harness_core.providers.cloud_provider import fetch_available_models

        sid = params.get("sessionId") or params.get("session_id", "default")
        with self._lock:
            sess = self.sessions.get(sid)
        router = getattr(self.orchestrator, "router", None)
        cp = getattr(router, "cloud_provider", None)

        provider_type = "antigravity"
        api_key: str | None = None
        if cp is not None:
            if getattr(cp, "provider_id", "") == "google_antigravity":
                api_key = getattr(cp, "access_token", None)
            elif hasattr(cp, "provider_type"):
                pt = cp.provider_type
                provider_type = str(getattr(pt, "value", pt)).lower()
                api_key = getattr(cp, "api_key", None)
        if not provider_type or provider_type == "custom":
            provider_type = (os.getenv("HEX_CLOUD_PROVIDER") or "antigravity").lower()
        provider_label = getattr(cp, "provider_id", None) or provider_type
        disc_base = getattr(cp, "base_url", None) if (cp is not None and provider_type != "antigravity") else None
        active = getattr(router, "cloud_model_id", None) or getattr(sess, "model", None) or ""
        force_refresh = bool(params.get("forceRefresh") or params.get("force_refresh"))
        key_hash = hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:16] if api_key else ""
        cache_key = (
            str(provider_label),
            str(provider_type),
            str(disc_base or ""),
            key_hash,
            str(getattr(router, "local_model_id", "") or ""),
        )
        if not force_refresh:
            now = time.monotonic()
            with self._model_catalog_lock:
                cached = self._model_catalog_cache.get(cache_key)
                if cached is not None and (now - cached[0]) < self._model_catalog_cache_ttl:
                    payload = cached[1]
                    return {
                        "sessionId": sid,
                        "activeModel": active,
                        "provider": payload["provider"],
                        "models": list(payload["models"]),
                    }

        models: list[dict[str, Any]] = []
        errors: list[str] = []
        try:
            disc_items = (
                fetch_available_models(provider_type, api_key=api_key, base_url=disc_base)
                if disc_base
                else fetch_available_models(provider_type, api_key=api_key)
            )
            for mid, disp in disc_items:
                models.append({
                    "id": mid, "displayName": disp,
                    "provider": provider_label, "isLocal": False,
                })
        except Exception as exc:
            errors.append(f"{provider_label}: {_redact_sensitive_text(exc)}")

        if getattr(router, "local_model_id", None):
            try:
                for mid, disp in fetch_available_models("local"):
                    models.append({
                        "id": mid, "displayName": disp,
                        "provider": "Local", "isLocal": True,
                    })
            except Exception as exc:
                errors.append(f"local: {_redact_sensitive_text(exc)}")

        if not models:
            detail = "; ".join(errors) or (
                "No cloud credentials and no local runtime models found "
                "(Ollama / LM Studio / HuggingFace cache)."
            )
            raise ValueError(f"No models discovered from the configured providers. {detail}")

        if not errors:
            with self._model_catalog_lock:
                self._model_catalog_cache[cache_key] = (
                    time.monotonic(),
                    {"provider": provider_label, "models": list(models)},
                )
        result: dict[str, Any] = {
            "sessionId": sid,
            "activeModel": active,
            "provider": provider_label,
            "models": models,
        }
        if errors:
            result["error"] = "; ".join(errors)
        return result

    def _handle_tools_list(self, params: dict[str, Any]) -> dict[str, Any]:
        # Advertise the live authorized registry (built-ins + dynamically
        # registered MCP tools), not the static built-in catalog (B57).
        defs = self.orchestrator.gateway.live_tool_definitions()
        return {"tools": defs}

    @staticmethod
    def _tool_policy_view(
        definitions: list[dict[str, Any]], policy: ToolPolicy, revision: str
    ) -> dict[str, Any]:
        tools: list[dict[str, Any]] = []
        for definition in definitions:
            name = str(definition["name"])
            risk = str(definition.get("risk_class") or "")
            tools.append({
                **definition,
                "policy_mode": policy.mode_for(name, risk),
                "policy_default": policy.is_default(name),
                "policy_writable": risk != "R4",
            })
        return {"tools": tools, "revision": revision}

    def _handle_tools_policy_get(self, params: dict[str, Any]) -> dict[str, Any]:
        gateway = self.orchestrator.gateway
        with self._config_lock:
            config, revision = self._read_config_snapshot(self.config_dir / "config.yaml")
            policy = ToolPolicy(tool_policy_overrides(config))
            gateway.tool_policy = policy
        definitions = gateway.live_tool_definitions()
        return self._tool_policy_view(definitions, policy, revision)

    def _handle_tools_policy_set(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("tools/policy/set params must be an object")
        updates = params.get("updates")
        if not isinstance(updates, dict) or not updates:
            raise ValueError("updates must be a non-empty mapping of tool name to mode")
        expected_revision = params.get("expectedRevision")
        if not isinstance(expected_revision, str) or not expected_revision.strip():
            raise ValueError("expectedRevision must be a non-empty string")

        gateway = self.orchestrator.gateway
        definitions = gateway.live_tool_definitions()
        known = {str(definition["name"]): str(definition.get("risk_class") or "") for definition in definitions}
        normalized: dict[str, str] = {}
        for raw_name, raw_mode in updates.items():
            name = validate_tool_policy_name(raw_name)
            if name not in known:
                raise ValueError(f"Unknown tool {name!r}")
            if known[name] == "R4":
                raise ValueError(f"Tool {name!r} is R4 and its deny policy cannot be changed")
            normalized[name] = normalize_tool_policy_mode(raw_mode)

        cfg_file = self.config_dir / "config.yaml"
        with self._config_lock:
            merged, revision = self._read_config_snapshot(cfg_file)
            if expected_revision != revision:
                raise ConfigRevisionConflict(expected_revision, revision)
            tools = merged.get("tools")
            if tools is None:
                tools = {}
            if not isinstance(tools, dict):
                raise ValueError("tools config must be a mapping")
            raw_policy = tools.get("policy")
            if raw_policy is None:
                raw_policy = {}
            if not isinstance(raw_policy, dict):
                raise ValueError("tools.policy must be a mapping of tool name to mode")
            policy = dict(raw_policy)
            changed: list[str] = []
            for name, mode in normalized.items():
                stored = None if mode == "default" else mode
                if raw_policy.get(name) != stored:
                    changed.append(name)
                if stored is None:
                    policy.pop(name, None)
                else:
                    policy[name] = stored
            if policy:
                tools["policy"] = policy
            else:
                tools.pop("policy", None)
            if tools:
                merged["tools"] = tools
            else:
                merged.pop("tools", None)

            latest, latest_revision = self._read_config_snapshot(cfg_file)
            if latest_revision != revision:
                raise ConfigRevisionConflict(expected_revision, latest_revision)
            if changed:
                write_config_yaml_atomic(cfg_file, merged)
                _, written_revision = self._read_config_snapshot(cfg_file)
            else:
                written_revision = revision
            effective = ToolPolicy(tool_policy_overrides(merged))
            gateway.tool_policy = effective

        return {
            **self._tool_policy_view(gateway.live_tool_definitions(), effective, written_revision),
            "changed": sorted(changed),
        }

    def _handle_gc_preview(self, params: dict[str, Any]) -> dict[str, Any]:
        """Read-only dry-run retention sweep: reports what a cleanup would
        reclaim. Never deletes, vacuums, or materializes a runtime."""
        if not isinstance(params, dict):
            raise ValueError("maintenance/gcPreview params must be an object")
        gc = self._resolve_gc()
        report = gc.run_sweep(dry_run=True)
        data = report.to_dict()
        return {
            "dryRun": True,
            "totalBytesReclaimed": int(data["total_bytes_reclaimed"]),
            "totalReclaimedHuman": str(data["total_reclaimed_human"]),
            "workspacesDeleted": int(data["workspaces_deleted"]),
            "workspacesBytes": int(data["workspaces_bytes"]),
            "snapshotsDeleted": int(data["snapshots_deleted"]),
            "snapshotsBytes": int(data["snapshots_bytes"]),
            "casBlobsDeleted": int(data["cas_blobs_deleted"]),
            "casBytes": int(data["cas_bytes"]),
            "vacuumMode": str(data["vacuum_mode"]),
            "durationMs": int(data["duration_ms"]),
            "errors": [str(error) for error in data["errors"]],
        }

    def _resolve_gc(self) -> Any:
        live = self._orchestrator
        gc = getattr(live, "gc", None) if live is not None else None
        if gc is None:
            from harness_core.storage.gc import GarbageCollector

            gc = GarbageCollector(
                self.workspace_root / ".hex" / "data",
                ledger=getattr(live, "ledger", None),
                workspace_root=self.workspace_root,
            )
        return gc

    def _handle_gc_run(self, params: dict[str, Any]) -> dict[str, Any]:
        """Execute retention garbage collection sweep when explicitly confirmed."""
        if not isinstance(params, dict):
            raise ValueError("maintenance/gcRun params must be an object")
        if params.get("confirm") is not True:
            raise ValueError("maintenance/gcRun requires confirm=true")
        gc = self._resolve_gc()
        full_vacuum = bool(params.get("fullVacuum", False))
        report = gc.run_sweep(dry_run=False, full_vacuum=full_vacuum)
        data = report.to_dict()
        return {
            "dryRun": False,
            "totalBytesReclaimed": int(data["total_bytes_reclaimed"]),
            "totalReclaimedHuman": str(data["total_reclaimed_human"]),
            "workspacesDeleted": int(data["workspaces_deleted"]),
            "workspacesBytes": int(data["workspaces_bytes"]),
            "snapshotsDeleted": int(data["snapshots_deleted"]),
            "snapshotsBytes": int(data["snapshots_bytes"]),
            "casBlobsDeleted": int(data["cas_blobs_deleted"]),
            "casBytes": int(data["cas_bytes"]),
            "vacuumMode": str(data["vacuum_mode"]),
            "durationMs": int(data["duration_ms"]),
            "errors": [str(error) for error in data["errors"]],
        }

    def _handle_storage_breakdown(self, params: dict[str, Any]) -> dict[str, Any]:
        """Return disk breakdown for `.hex/data` and active workspace build caches."""
        if not isinstance(params, dict):
            raise ValueError("maintenance/storageBreakdown params must be an object")
        from harness_core.storage.maintenance import inspect_storage_and_caches

        ws_raw = params.get("workspaceRoot") or params.get("workspace_root")
        ws = Path(str(ws_raw)).resolve() if ws_raw else self.workspace_root
        gc = self._resolve_gc()
        return inspect_storage_and_caches(gc.data_dir, ws)

    def _handle_clean_artifacts(self, params: dict[str, Any]) -> dict[str, Any]:
        """Preview or safely delete derived build caches inside the workspace."""
        if not isinstance(params, dict):
            raise ValueError("maintenance/cleanArtifacts params must be an object")
        dry_run = bool(params.get("dryRun", True))
        confirm = bool(params.get("confirm", False))
        if not dry_run and not confirm:
            raise ValueError("maintenance/cleanArtifacts requires confirm=true when dryRun=false")
        ws_raw = params.get("workspaceRoot") or params.get("workspace_root")
        ws = Path(str(ws_raw)).resolve() if ws_raw else self.workspace_root
        targets_raw = params.get("targets") or []
        if not isinstance(targets_raw, list):
            raise ValueError("maintenance/cleanArtifacts targets must be a list")
        force = bool(params.get("force", False))

        from harness_core.storage.maintenance import clean_build_artifacts

        return clean_build_artifacts(
            ws,
            targets=[str(t) for t in targets_raw if str(t).strip()] or None,
            dry_run=dry_run,
            force=force,
        )

    def _ensure_tools_call_task(self, *, force_refresh: bool = False) -> str:
        """Ledger task backing direct tools/call so gateway policy always applies."""
        ledger = self.orchestrator.ledger
        with self._lock:
            task_id = None if force_refresh else self._tools_call_task_id
            if task_id is not None:
                try:
                    if ledger.get_task(task_id) is None:
                        task_id = None
                except Exception:
                    task_id = None
            if task_id is None:
                record = ledger.submit_task({
                    "goal": "ACP direct tools/call",
                    "execution_mode": "standard",
                    "workspace_root": str(self.workspace_root),
                })
                task_id = record["task_id"]
                self._tools_call_task_id = task_id
                self._tools_call_seq = 0
            return task_id

    def _handle_tools_call(self, params: dict[str, Any]) -> dict[str, Any]:
        from harness_core.gateway import ApprovalRequiredInterrupt, PolicyBlockedError

        name = params.get("name")
        args = params.get("arguments") or {}
        if not name:
            raise ValueError("Tool call missing 'name' parameter")

        gateway = self.orchestrator.gateway
        if name not in gateway.tools:
            raise KeyError(f"Unknown tool: {name}")

        def _invoke_with_task(force_refresh: bool = False) -> dict[str, Any]:
            task_id = self._ensure_tools_call_task(force_refresh=force_refresh)
            with self._lock:
                self._tools_call_seq += 1
                seq = self._tools_call_seq
            return gateway.invoke(
                task_id=task_id,
                attempt_id="att_acp_tools",
                step_id="acp_tools_call",
                sequence_in_step=seq,
                tool_id=name,
                args=args,
                workspace_dir=self.workspace_root,
            )

        # Mandatory gateway boundary (B02): policy, approval, and journaling
        # run inside invoke(); handlers are never dispatched directly here.
        try:
            try:
                inv_res = _invoke_with_task()
            except KeyError as exc:
                if "Task not found:" not in str(exc):
                    raise
                inv_res = _invoke_with_task(force_refresh=True)
        except PolicyBlockedError as exc:
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {"ok": False, "error": f"Denied by gateway policy: {exc}"},
                            ensure_ascii=False,
                        ),
                    }
                ],
                "isError": True,
            }
        except ApprovalRequiredInterrupt as exc:
            approval_id = exc.approval_record.get("approval_id", "unknown")
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "ok": False,
                                "error": (
                                    f"Tool '{name}' requires owner approval before execution "
                                    f"(approval_id={approval_id}); no side effects were performed."
                                ),
                                "approvalId": approval_id,
                            },
                            ensure_ascii=False,
                        ),
                    }
                ],
                "isError": True,
            }

        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(inv_res, ensure_ascii=False, default=str),
                }
            ]
        }

    def _handle_session_approval_decision(self, params: dict[str, Any]) -> dict[str, Any]:
        approval_id = params.get("approvalId") or params.get("approval_id")
        decision = (params.get("decision") or "reject").lower()
        reason = params.get("reason", "")
        ttl = params.get("leaseTtlSeconds", params.get("lease_ttl_seconds"))
        if not approval_id:
            raise ValueError("approvalId is required")

        with self._lock:
            self.pending_approvals[approval_id] = {
                "decision": decision,
                "reason": reason,
                "timestamp": time.time(),
                "status": "decided",
            }

        if self.approval_bridge is not None:
            outcome = self.approval_bridge.resolve(approval_id, decision, reason or None, ttl)
        else:
            from harness_core.client.acp_approval import _APPROVE_ONCE, _APPROVE_SCOPE, _DENY

            if decision not in _APPROVE_ONCE | _APPROVE_SCOPE | _DENY:
                raise ValueError(f"Unknown approval decision: {decision!r}")
            outcome = {"applied": False, "outcome": None, "lease_id": None, "lease_ttl_seconds": None}

        # B35: distinguish a late decision against an already closed approval
        # (expired/canceled/resolved) from a genuinely unknown id ("acknowledged").
        if outcome["applied"]:
            status = "applied"
        else:
            status = outcome.get("closed_reason") or "acknowledged"

        return {
            "approvalId": approval_id,
            "decision": decision,
            "status": status,
            "applied": outcome["applied"],
            "outcome": outcome["outcome"],
            "leaseId": outcome["lease_id"],
            "leaseTtlSeconds": outcome["lease_ttl_seconds"],
        }

    def _handle_session_clarify_response(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("session/clarifyResponse params must be an object")
        if params.keys() - {"sessionId", "clarifyId", "answer", "selectedOption", "skipped"}:
            raise ValueError("Unknown session/clarifyResponse parameter")
        clarify_id = params.get("clarifyId")
        if not isinstance(clarify_id, str) or not re.fullmatch(r"clr_[A-Za-z0-9]+", clarify_id):
            raise ValueError("clarifyId must be a valid clarification identifier")
        answer = params.get("answer", "")
        selected_option = params.get("selectedOption")
        skipped = params.get("skipped", False)
        if not isinstance(answer, str) or "\x00" in answer:
            raise ValueError("answer must be a string")
        if selected_option is not None and not isinstance(selected_option, str):
            raise ValueError("selectedOption must be a string when provided")
        if type(skipped) is not bool:
            raise ValueError("skipped must be a boolean")
        sid = params.get("sessionId")
        if not isinstance(sid, str) or self._session_path(sid) is None:
            raise ValueError("sessionId must be a valid session identifier")
        sess = self._existing_session(sid)
        bridge = self.clarify_bridge
        if bridge is None:
            raise RuntimeError("Interactive clarification is unavailable")
        outcome = bridge.resolve(
            clarify_id,
            session_id=sess.session_id,
            answer=answer,
            selected_option=selected_option,
            skipped=skipped,
        )
        if outcome.get("error"):
            raise ValueError(str(outcome["error"]))
        return {
            "clarifyId": clarify_id,
            "status": "applied" if outcome.get("applied") else (
                outcome.get("closed_reason") or "acknowledged"
            ),
            "applied": bool(outcome.get("applied")),
        }

    def _handle_session_tool_result(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("session/toolResult params must be an object")
        if params.keys() - {"sessionId", "taskId", "callId", "offset", "limit"}:
            raise ValueError("Unknown session/toolResult parameter")
        for key in ("sessionId", "taskId", "callId"):
            value = params.get(key)
            if not isinstance(value, str) or not value.strip() or len(value) > 256:
                raise ValueError(f"{key} must be a nonempty string of at most 256 characters")
        sid, task_id, call_id = params["sessionId"], params["taskId"], params["callId"]
        with self._lock:
            sess = self.sessions.get(sid)
        if sess is None:
            sess = self._load_session_from_disk(sid)
        if sess is None:
            raise KeyError(f"Session not found: {sid}")
        if task_id != sess.last_task_id and not sess.has_task(task_id):
            raise KeyError("Task does not belong to this session")
        ledger = getattr(self.orchestrator, "ledger", None)
        if ledger is None:
            raise KeyError("Tool result storage unavailable")
        return ledger.get_tool_result_page(
            task_id, call_id, offset=params.get("offset", 0), limit=params.get("limit", 4096)
        )

    def _handle_session_subagents(self, params: dict[str, Any]) -> dict[str, Any]:
        """Structured subagent telemetry for this session's own tasks.

        The cockpit's agents rail and drill-down modal render from this, so it
        reports only what the SubagentManager recorded — never invented activity.
        """
        sid = params.get("sessionId") or params.get("session_id") or "default"
        with self._lock:
            sess = self.sessions.get(sid)
        if sess is None:
            sess = self._load_session_from_disk(sid)

        task_ids: set[str] = set()
        if sess is not None:
            if sess.last_task_id:
                task_ids.add(str(sess.last_task_id))
            task_ids.update(sess.task_ids())

        records: list[dict[str, Any]] = []
        mgr = getattr(self.orchestrator, "subagent_manager", None)
        if mgr is not None and task_ids:
            for rec in mgr.list_active_subagents():
                if rec.get("parent_task_id") not in task_ids:
                    continue
                try:
                    full = mgr.get_subagent_status(rec["subagent_id"])
                except Exception:
                    full = dict(rec)
                records.append(self._subagent_wire(full))
        return {"sessionId": sid, "subagents": records}

    @staticmethod
    def _subagent_wire(rec: dict[str, Any]) -> dict[str, Any]:
        wire: dict[str, Any] = {
            "subagentId": rec.get("subagent_id", ""),
            "parentTaskId": rec.get("parent_task_id", ""),
            "role": rec.get("role", "general"),
            "goal": rec.get("goal", ""),
            "depth": int(rec.get("depth") or 0),
            "status": rec.get("status", "pending"),
            "startedAt": float(rec.get("started_at") or 0.0),
            "endedAt": rec.get("ended_at"),
            "interrupted": bool(rec.get("interrupted")),
            "toolCallsCount": int(rec.get("tool_calls_count") or 0),
        }
        result = rec.get("result")
        if result:
            wire["result"] = {
                "status": result.get("status", wire["status"]),
                "summary": result.get("summary", ""),
                "findings": list(result.get("findings") or []),
                "diffSummary": result.get("diff_summary", ""),
                "artifacts": list(result.get("artifacts") or []),
                "durationSeconds": float(result.get("duration_seconds") or 0.0),
                "error": result.get("error"),
            }
        return wire

    def _handle_session_command(self, params: dict[str, Any]) -> dict[str, Any]:
        sid = params.get("sessionId") or params.get("session_id", "default")
        command_raw = (params.get("command") or "").strip()
        args = (params.get("args") or "").strip()

        if not command_raw:
            raise ValueError("command parameter is required")

        cmd = command_raw.split()[0].lower()
        if not args and len(command_raw.split()) > 1:
            args = command_raw[len(cmd):].strip()

        with self._lock:
            sess = self.sessions.get(sid)
        if sess is None:
            sess = ACPSession(session_id=sid, workspace_root=self.workspace_root)
            self.sessions[sid] = sess
            self._persist_session(sess)

        handlers = self._command_handlers()

        handler = handlers.get(cmd)
        if handler is None:
            from harness_core.client.command_catalog import load_catalog

            for spec in load_catalog():
                if spec.supported_on("acp") and cmd in spec.all_names():
                    handler = handlers.get(spec.name)
                    break
        if handler is None:
            return {
                "sessionId": sid,
                "command": cmd,
                "output": f"Unknown command: {cmd}. Type /help for available commands.",
                "isError": True,
            }

        metadata: dict[str, Any] = {}
        try:
            result = handler(sess, args)
            if isinstance(result, dict):
                output = result["output"]
                is_error = bool(result.get("isError", False))
                if not is_error:
                    metadata = {
                        key: result[key]
                        for key in ("model", "provider", "mode")
                        if result.get(key) is not None
                    }
            else:
                output = result
                is_error = False
        except Exception as exc:
            output = f"Command failed: {exc}"
            is_error = True

        return {
            "sessionId": sid,
            "command": cmd,
            "output": output,
            "isError": is_error,
            **metadata,
        }

    # ------------------------------------------------------------------
    # Slash-command implementations. Every handler performs the operation
    # it reports (or raises); none may emit a fabricated success message.
    # Availability is declared in the shared command_catalog.json (F06).
    # ------------------------------------------------------------------

    def _command_handlers(self) -> dict[str, Any]:
        return {
            "/help": self._cmd_help,
            "/mode": self._cmd_mode,
            "/m": self._cmd_mode,
            "/plan": self._cmd_plan,
            "/ask": self._cmd_plan,
            "/agent": self._cmd_agent,
            "/code": self._cmd_code,
            "/chat": self._cmd_chat,
            "/status": self._cmd_status,
            "/doctor": self._cmd_doctor,
            "/skills": self._cmd_skills,
            "/skill": self._cmd_skill,
            "/blast": self._cmd_blast,
            "/graph": self._cmd_blast,
            "/proof": self._cmd_proof,
            "/model": self._cmd_model,
            "/budget": self._cmd_budget,
            "/subagents": self._cmd_subagents,
            "/react": self._cmd_react,
            "/loop": self._cmd_react,
            "/diff": self._cmd_diff,
            "/sbs": self._cmd_sbs,
            "/scan": self._cmd_scan,
            "/scan-skill": self._cmd_scan,
            "/quota": self._cmd_quota,
            "/antigravity": self._cmd_quota,
            "/ag": self._cmd_quota,
            "/memory": self._cmd_memory,
            "/mem": self._cmd_memory,
            "/remember": self._cmd_remember,
            "/reflect": self._cmd_reflect,
            "/lessons": self._cmd_reflect,
            "/search": self._cmd_search,
            "/recipe": self._cmd_recipe,
            "/lsp": self._cmd_lsp,
            "/compiler": self._cmd_lsp,
            "/fork": self._cmd_fork,
            "/compressor": self._cmd_compressor,
            "/comp": self._cmd_compressor,
            "/rollback": self._cmd_rollback,
        }

    def _cmd_help(self, sess: ACPSession, args: str) -> str:
        from harness_core.client.command_catalog import render_help

        return render_help("acp")

    def _cmd_status(self, sess: ACPSession, args: str) -> str:
        lines = [
            f"Session ID: {sess.session_id}",
            f"Workspace: {sess.workspace_root}",
            f"Model: {sess.model}",
            f"Turns completed: {len(sess.history)}",
        ]
        if sess.last_task_id:
            lines.append(f"Last task: {sess.last_task_id}")
            ledger = getattr(self.orchestrator, "ledger", None)
            if ledger is not None:
                task = ledger.get_task(sess.last_task_id)
                if task:
                    lines.append(f"Last task status: {task.get('status')}")
        else:
            lines.append("Last task: none")
        return "\n".join(lines)

    def _cmd_doctor(self, sess: ACPSession, args: str) -> str:
        from harness_core.client.doctor import HexDoctor

        doc = HexDoctor(
            workspace_root=self.workspace_root,
            data_dir=getattr(self.orchestrator, "data_dir", None),
        )
        report = doc.run_diagnostics(fix="--fix" in args)
        return report.format_summary(color=False)

    def _cmd_skills(self, sess: ACPSession, args: str) -> str:
        ledger = getattr(self.orchestrator, "ledger", None)
        if ledger is None or not hasattr(ledger, "list_skills"):
            raise ValueError("Skill registry unavailable: orchestrator has no ledger.")
        skills = ledger.list_skills()
        if not skills:
            return "No skills registered in the ledger."
        lines = [f"Registered Skills ({len(skills)}):"]
        for s in skills[:20]:
            name = s.get("name") or s.get("skill_id")
            scan = s.get("scan") or {}
            gate = (
                s.get("gate_decision")
                or scan.get("gate_decision")
                or s.get("risk_gate")
                or "unknown"
            )
            status = s.get("status") or "unknown"
            lines.append(f"  • {name} (gate: {gate}, status: {status})")
        return "\n".join(lines)

    def _cmd_skill(self, sess: ACPSession, args: str) -> str:
        """/skill enable|disable <name>: flips the ledger lifecycle status that
        SkillSpector enforces at execution time (non-active skills are rejected
        with SKILLSPECTOR_BLOCK)."""
        ledger = getattr(self.orchestrator, "ledger", None)
        if ledger is None or not hasattr(ledger, "list_skills"):
            raise ValueError("Skill registry unavailable: orchestrator has no ledger.")
        parts = args.strip().split(maxsplit=1)
        if len(parts) != 2 or parts[0] not in ("enable", "disable"):
            raise ValueError("Usage: /skill enable <name>  |  /skill disable <name>")
        action, name = parts[0], parts[1].strip()
        skills = ledger.list_skills()
        match = next(
            (
                s
                for s in skills
                if (s.get("name") or s.get("skill_id") or "").lower() == name.lower()
                or s.get("skill_id") == name
            ),
            None,
        )
        if match is None:
            raise ValueError(f"Unknown skill: {name}")
        skill_id = match.get("skill_id") or match.get("name")
        status = (match.get("status") or "unknown").lower()
        skill_name = match.get("name") or skill_id

        if action == "disable":
            if status in ("disabled",):
                return f"Skill {skill_name} is already disabled."
            if status not in ("active", "pinned"):
                raise ValueError(
                    f"Skill {skill_name} cannot be disabled from status '{status}'."
                )
            ledger.set_skill_status(skill_id, "disabled")
            return f"Skill {skill_name} disabled. Running tasks with it will be rejected (SKILLSPECTOR_BLOCK)."

        # enable
        if status in ("active", "pinned"):
            return f"Skill {skill_name} is already enabled."
        if status == "quarantined":
            raise ValueError(
                f"Skill {skill_name} is quarantined by SkillSpector and cannot be "
                "enabled until a passing re-scan."
            )
        if status == "candidate":
            raise ValueError(
                f"Skill {skill_name} is a candidate and has not been approved yet."
            )
        if status != "disabled":
            raise ValueError(f"Skill {skill_name} has unknown status '{status}'.")
        ledger.set_skill_status(skill_id, "active")
        return f"Skill {skill_name} enabled."

    def _cmd_blast(self, sess: ACPSession, args: str) -> str:
        graphify = getattr(self.orchestrator, "graphify", None)
        if graphify is None:
            raise ValueError("Graphify adapter not initialized on this orchestrator.")
        target = args.strip()
        ws = sess.workspace_root
        if target in ("--html", "html"):
            out_path = ws / ".hex" / "architecture_tree.html"
            saved = graphify.export_interactive_html(out_path, workspace_dir=ws)
            return f"Interactive architecture tree exported to: {saved}"
        graphify.build_or_refresh(ws)
        if not target or target.endswith((".py", ".ts", ".tsx", ".js", ".go", ".rs")):
            files = [target] if target else list(graphify.symbols_by_file.keys())[:2]
            data = graphify.compute_blast_radius(ws, files).to_dict()
        else:
            q = graphify.query_symbol(target)
            data = {
                "modified_files": [f"{d['file']}:{d['qualified_name']}" for d in q.get("definitions", [])] or [target],
                "direct_callers": [c["qualified_name"] for c in q.get("hop1_callers", [])],
                "transitive_callers": [c["qualified_name"] for c in q.get("hop2_callers", [])],
            }
        lines = [f"Blast radius for {target or 'workspace sample'}:"]
        lines.append(f"  Modified: {', '.join(data.get('modified_files') or []) or 'none'}")
        lines.append(f"  Direct callers ({len(data.get('direct_callers') or [])}): {', '.join((data.get('direct_callers') or [])[:10]) or 'none'}")
        lines.append(f"  Transitive callers ({len(data.get('transitive_callers') or [])}): {', '.join((data.get('transitive_callers') or [])[:10]) or 'none'}")
        return "\n".join(lines)

    def _cmd_proof(self, sess: ACPSession, args: str) -> str:
        ledger = getattr(self.orchestrator, "ledger", None)
        if ledger is None:
            raise ValueError("Ledger unavailable: cannot inspect proof artifacts.")
        tid = args.strip() or sess.last_task_id
        if not tid:
            tasks = ledger.list_tasks(limit=1)
            tid = tasks[0]["task_id"] if tasks else None
        if not tid:
            return "No task available for proof inspection."
        proof = ledger.get_proof_bundle(tid)
        if not proof:
            return f"No Proof-Carrying Artifact bundle found for task {tid}."
        lines = [
            f"Proof bundle {proof['proof_id']} (task {proof['task_id']}):",
            f"  Workspace SHA:    {proof['workspace_tree_sha']}",
            f"  Git diff SHA:     {proof['git_diff_sha']}",
            f"  Ledger signature: {proof['ledger_signature']}",
        ]
        if hasattr(ledger, "verify_chain_integrity"):
            report = ledger.verify_chain_integrity(tid)
            state = "VALID" if report.valid else f"INVALID ({len(report.errors)} errors)"
            lines.append(f"  Event chain: {state} ({report.verified_events} events verified)")
        return "\n".join(lines)

    def _apply_session_mode(self, sess: ACPSession, target_mode: str, note: str = "") -> dict[str, Any]:
        mode = _normalize_session_mode(target_mode)
        sess.mode = mode
        sess.updated_at = time.time()
        self._persist_session(sess)
        msg = f"Active mode switched to: {mode}"
        if note:
            msg = f"{msg}. {note}"
        self._emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sess.session_id,
                "updateType": "mode",
                "mode": mode,
            },
        })
        return {
            "output": msg,
            "mode": mode,
        }

    def _cmd_mode(self, sess: ACPSession, args: str) -> dict[str, Any]:
        clean = args.strip()
        if not clean:
            return {
                "output": f"Active mode: {sess.mode} (available: plan, agent, code, chat)",
                "mode": sess.mode,
            }
        return self._apply_session_mode(sess, clean)

    def _cmd_plan(self, sess: ACPSession, args: str) -> dict[str, Any]:
        task_note = args.strip()
        note = f"Ready to plan: {task_note}" if task_note else "Read-only planning and specification enabled."
        return self._apply_session_mode(sess, "plan", note=note)

    def _cmd_agent(self, sess: ACPSession, args: str) -> dict[str, Any]:
        return self._apply_session_mode(sess, "agent", note="Autonomous execution enabled.")

    def _cmd_code(self, sess: ACPSession, args: str) -> dict[str, Any]:
        return self._apply_session_mode(sess, "code", note="Direct code synthesis enabled.")

    def _cmd_chat(self, sess: ACPSession, args: str) -> dict[str, Any]:
        return self._apply_session_mode(sess, "chat", note="General chat mode enabled.")

    def _cmd_model(self, sess: ACPSession, args: str) -> dict[str, Any]:
        if not args:
            router = getattr(self.orchestrator, "router", None)
            current = getattr(router, "cloud_model_id", None) or sess.model
            provider = getattr(getattr(router, "cloud_provider", None), "provider_id", None)
            return {
                "output": f"Active model: {current} (session profile: {sess.model})",
                "model": current,
                "provider": provider,
            }
        if not hasattr(self.orchestrator, "set_active_model"):
            raise ValueError("Model switching unavailable: orchestrator has no set_active_model.")
        prov, final_id, _saved = self.orchestrator.set_active_model(args, durable=False)
        sess.model = final_id
        return {
            "output": f"Active model switched to: {final_id} (provider: {prov}; session-only)",
            "model": final_id,
            "provider": prov,
        }

    def _cmd_budget(self, sess: ACPSession, args: str) -> str:
        router = getattr(self.orchestrator, "router", None)
        tracker = getattr(router, "budget_tracker", None)
        if tracker is None:
            tracker = getattr(getattr(router, "cloud_provider", None), "budget_tracker", None)
        if tracker is None:
            raise ValueError("Budget telemetry unavailable: no active provider budget tracker.")
        spent = getattr(tracker, "total_usd_spent", 0.0)
        lines = [f"Provider budget telemetry:", f"  Lifetime spend: ${spent:.4f} USD"]
        for attr, label in (("total_tokens_in", "Input tokens"), ("total_tokens_out", "Output tokens")):
            val = getattr(tracker, attr, None)
            if val is not None:
                lines.append(f"  {label}: {val:,}")
        return "\n".join(lines)

    def _cmd_subagents(self, sess: ACPSession, args: str) -> str:
        mgr = getattr(self.orchestrator, "subagent_manager", None)
        if mgr is None:
            raise ValueError("Subagent manager not initialized on this orchestrator.")
        active = mgr.list_active_subagents()
        if not active:
            return "No active or historical subagents found."
        lines = [f"Subagent registry ({len(active)}):"]
        for sa in active:
            lines.append(
                f"  • {sa['subagent_id']} role={sa['role']} depth={sa['depth']} "
                f"status={sa['status']} calls={sa['tool_calls_count']} goal={sa['goal'][:60]}"
            )
        return "\n".join(lines)

    def _cmd_react(self, sess: ACPSession, args: str) -> str:
        if not hasattr(self.orchestrator, "react_enabled"):
            raise ValueError("ReAct mode control unavailable on this orchestrator.")
        arg_lower = args.lower()
        if arg_lower == "off":
            self.orchestrator.react_enabled = False
        elif arg_lower == "on":
            self.orchestrator.react_enabled = True
        else:
            self.orchestrator.react_enabled = not self.orchestrator.react_enabled
        state = "ENABLED" if self.orchestrator.react_enabled else "DISABLED"
        return f"Autonomous ReAct loop: {state}"

    def _cmd_diff(self, sess: ACPSession, args: str) -> str:
        import subprocess

        git_diff = subprocess.check_output(
            ["git", "diff", "--stat"],
            cwd=sess.workspace_root,
            text=True,
            timeout=5,
        )
        return git_diff.strip() or "No uncommitted modifications in active workspace."

    def _cmd_sbs(self, sess: ACPSession, args: str) -> str:
        import subprocess

        target_file = args.strip()
        if not target_file:
            raise ValueError("Usage: /sbs <filepath>")
        path = sess.workspace_root / target_file
        if not path.is_file():
            raise FileNotFoundError(f"File not found: {target_file}")
        diff = subprocess.check_output(
            ["git", "diff", "--", target_file],
            cwd=sess.workspace_root,
            text=True,
            timeout=5,
        )
        return diff.strip() or f"No uncommitted changes for {target_file}."

    def _cmd_scan(self, sess: ACPSession, args: str) -> str:
        path_str = args.strip()
        if not path_str:
            raise ValueError("Usage: /scan <skill_bundle_directory>")
        scanner = getattr(self.orchestrator, "scanner", None)
        if scanner is None:
            raise ValueError("SkillSpector scanner unavailable on this orchestrator.")
        scan_dir = (sess.workspace_root / path_str).resolve()
        if not scan_dir.is_dir():
            raise FileNotFoundError(f"Skill bundle directory not found: {scan_dir}")
        res = scanner.scan_and_register_skill(scan_dir)
        scan = res.get("scan") or {}
        gate = scan.get("gate_decision", "UNKNOWN")
        score = scan.get("risk_score", 0)
        return (
            f"SkillSpector scan complete: {res.get('name')} ({res.get('skill_id')}) "
            f"→ gate: {gate} (risk score: {score}/100)"
        )

    def _cmd_quota(self, sess: ACPSession, args: str) -> str:
        from harness_core.providers.antigravity_provider import (
            AntigravityModelProvider,
            AntigravityOAuthManager,
        )

        mgr = AntigravityOAuthManager()
        cred = mgr.resolve_credential(auto_refresh=False)
        if not cred or not (cred.access_token or cred.refresh_token):
            return (
                "Antigravity status: unauthenticated.\n"
                "Run `hex auth antigravity --auth-url` or sign in to the Antigravity IDE."
            )
        lines = ["Antigravity status: authenticated", f"  Credential source: {cred.source}"]
        if cred.project_id:
            lines.append(f"  Project ID: {cred.project_id}")
        prov = getattr(getattr(self.orchestrator, "router", None), "cloud_provider", None)
        if not isinstance(prov, AntigravityModelProvider):
            prov = AntigravityModelProvider(oauth_manager=mgr)
        try:
            snap = prov.fetch_quota_status()
            lines.append(f"  Plan tier: {snap.plan_name}")
            if snap.available_prompt_credits is not None:
                lines.append(f"  Prompt credits: {snap.available_prompt_credits:,}")
            for m in snap.models or []:
                rem_pct = round(m.remaining_fraction * 100.0, 1)
                reset = f" (resets {m.reset_time})" if m.reset_time else ""
                lines.append(f"  • {m.model_id}: {rem_pct}% remaining{reset}")
        except Exception as exc:
            lines.append(f"  Live quota probe failed: {exc}")
        return "\n".join(lines)

    def _cmd_memory(self, sess: ACPSession, args: str) -> str:
        from harness_core.storage import compute_project_id

        memory = getattr(self.orchestrator, "memory", None)
        if memory is None:
            raise ValueError("Governed memory service unavailable on this orchestrator.")
        items = memory.retrieve_memories(
            project_id=compute_project_id(sess.workspace_root),
            query=args.strip(),
            workspace_dir=sess.workspace_root,
        )
        if not items:
            return f"No governed memories matched '{args.strip()}'." if args.strip() else "No governed memories recorded for this project."
        lines = [f"Governed memories ({len(items)}):"]
        for m in items[:20]:
            stale = " [stale]" if m.get("is_stale") else ""
            lines.append(f"  • {m.get('memory_id')} '{m.get('subject')}': {str(m.get('content'))[:120]}{stale}")
        return "\n".join(lines)

    def _cmd_remember(self, sess: ACPSession, args: str) -> str:
        from harness_core.storage import compute_project_id

        if ":" not in args:
            raise ValueError("Usage: /remember <subject>: <content>")
        memory = getattr(self.orchestrator, "memory", None)
        if memory is None:
            raise ValueError("Governed memory service unavailable on this orchestrator.")
        subject, content = args.split(":", 1)
        if not subject.strip() or not content.strip():
            raise ValueError("Usage: /remember <subject>: <content> (both parts required)")
        mem = memory.write_memory(
            scope="project",
            project_id=compute_project_id(sess.workspace_root),
            subject=subject.strip(),
            content=content.strip(),
            workspace_dir=sess.workspace_root,
        )
        return f"Stored governed project memory {mem['memory_id']} ('{mem['subject']}')."

    def _cmd_reflect(self, sess: ACPSession, args: str) -> str:
        graphify = getattr(self.orchestrator, "graphify", None)
        if graphify is None or not hasattr(graphify, "reflect_work_memory"):
            raise ValueError("Graphify work-memory reflection unavailable.")
        res = graphify.reflect_work_memory(sess.workspace_root)
        md = (res.get("lessons_markdown") or "").strip()
        header = f"Work-memory reflection ({res.get('lessons_path')}):"
        return f"{header}\n{md}" if md else f"{header}\nNo work-memory outcomes recorded yet."

    def _cmd_search(self, sess: ACPSession, args: str) -> str:
        query = args.strip()
        if not query:
            raise ValueError("Usage: /search <query>")
        ledger = getattr(self.orchestrator, "ledger", None)
        if ledger is None or not hasattr(ledger, "search_tasks"):
            raise ValueError("Task journal search unavailable: orchestrator has no FTS5 ledger.")
        results = ledger.search_tasks(query)
        if not results:
            return f"No tasks matched '{query}'."
        lines = [f"FTS5 search results ({len(results)}):"]
        for r in results:
            lines.append(f"  • [{r.get('task_id')}] ({r.get('status')}) score={r.get('score')}: {r.get('snippet')}")
        return "\n".join(lines)

    def _cmd_recipe(self, sess: ACPSession, args: str) -> str:
        from harness_core.capabilities.recipes import detect_recipe

        rcp = detect_recipe(sess.workspace_root)
        if not rcp:
            return f"No build/test recipe detected in {sess.workspace_root}."
        return (
            f"Detected recipe: {rcp.name} ({rcp.kind})\n"
            f"  Bootstrap: {rcp.bootstrap or 'None'}\n"
            f"  Build:     {rcp.build or 'None'}\n"
            f"  Test:      {rcp.test}\n"
            f"  Start:     {rcp.start or 'None'}"
        )

    def _cmd_lsp(self, sess: ACPSession, args: str) -> str:
        from harness_core.lsp.registry import LanguageServerRegistry

        tokens = args.strip().split()
        subaction = tokens[0].lower() if tokens else "status"
        reg = LanguageServerRegistry()
        if subaction in ("diag", "diagnostics"):
            mgr = getattr(self.orchestrator, "lsp_manager", None)
            if mgr is None:
                raise ValueError("LSP diagnostics unavailable: no LSP manager on this orchestrator.")
            target_file = tokens[1] if len(tokens) > 1 else None
            if target_file:
                f_path = (sess.workspace_root / target_file).resolve()
                if not f_path.is_file():
                    raise FileNotFoundError(f"File not found: {target_file}")
                mgr.sync_file(f_path)
                diags = mgr.get_diagnostics(file_path=f_path)
            else:
                diags = mgr.get_diagnostics()
            errors = [d for d in diags if d.severity == 1]
            warnings = [d for d in diags if d.severity == 2]
            lines = [f"LSP diagnostics: {len(errors)} errors, {len(warnings)} warnings, {len(diags)} total"]
            for d in diags[:30]:
                sev = "ERROR" if d.severity == 1 else "WARN"
                lines.append(f"  [{sev}] {d.file_path}:{d.line + 1}:{d.character + 1} {d.message}")
            return "\n".join(lines)
        specs = reg.get_all_specs()
        detected = {s.language_id for s in reg.detect_workspace_servers(sess.workspace_root)}
        lines = ["Language server status (* = detected in workspace):"]
        for spec in specs:
            installed = "installed" if spec.resolve_binary() else "not found"
            mark = "*" if spec.language_id in detected else " "
            lines.append(f"  {mark} {spec.language_id:<12} {spec.server_name:<26} [{installed}]")
        return "\n".join(lines)

    def _resolve_task_id(self, sess: ACPSession, args: str) -> str:
        tid = args.strip() or sess.last_task_id
        if not tid:
            raise ValueError("No task specified and no task has run in this session. Usage: pass a task_id.")
        return tid

    def _cmd_fork(self, sess: ACPSession, args: str) -> str:
        if not hasattr(self.orchestrator, "fork_speculative_branches"):
            raise ValueError("Speculative forking unavailable on this orchestrator.")
        tid = self._resolve_task_id(sess, args)
        res = self.orchestrator.fork_speculative_branches(
            tid,
            branch_strategies=[{"name": "speculative_branch_a"}, {"name": "speculative_branch_b"}],
        )
        winner = res.get("winner_branch_id") or res.get("winning_branch") or res.get("status") or "completed"
        return f"Speculative branches evaluated for {tid}. Promoted: {winner}"

    def _cmd_compressor(self, sess: ACPSession, args: str) -> str:
        router = getattr(self.orchestrator, "router", None)
        if router is None:
            raise ValueError("Compressor control unavailable: orchestrator has no router.")
        mode = args.strip().lower()
        valid = ("deterministic", "cloud", "local", "off", "disabled")
        if not mode:
            cur = getattr(router, "compressor_mode", "deterministic")
            return (
                f"Current log compressor mode: {cur} "
                f"(usage: /compressor <{'|'.join(valid)}>; governs verbose log compression, "
                "not the live context window)"
            )
        if mode not in valid:
            raise ValueError(f"Invalid compressor mode '{mode}'. Valid: {', '.join(valid)}")
        router.compressor_mode = "off" if mode == "disabled" else mode
        return (
            f"Log compressor mode set to: {router.compressor_mode} (session-only; governs verbose "
            "log compression, not the live context window)"
        )

    def _cmd_rollback(self, sess: ACPSession, args: str) -> str:
        if not hasattr(self.orchestrator, "cancel_task"):
            raise ValueError("Rollback unavailable: orchestrator has no cancel_task.")
        tid = self._resolve_task_id(sess, args)
        res = self.orchestrator.cancel_task(tid, actor="acp")
        sess.last_task_id = None
        status = res.get("status") if isinstance(res, dict) else "CANCELED"
        return f"Task {tid} canceled (status: {status}); uncommitted CoW workspace layer rolled back."

    def _shutdown_orderly(self, reason: str = "eof", join_timeout: float = 5.0) -> dict[str, Any]:
        """B49: orderly shutdown on EOF/interrupt instead of abandoning workers.

        Withdraws pending approvals so blocked turn threads wake, cancels each
        session's in-flight task (cooperative flag + CoW rollback), revokes
        active approval leases, and joins worker threads within a bounded
        timeout. Records an explicit interrupted state.
        """
        summary: dict[str, Any] = {
            "interrupted": True,
            "reason": reason,
            "canceled_tasks": [],
            "leases_revoked": 0,
        }
        if self._shutting_down:
            return summary
        self._shutting_down = True
        try:
            self._signal_stop()
        except Exception as exc:
            logger.debug("ACP shutdown signal cleanup failed: %s", exc)

        with self._lock:
            sessions = list(self.sessions.values())
        bridge = getattr(self, "approval_bridge", None)
        clarify_bridge = getattr(self, "clarify_bridge", None)
        orch = self._orchestrator

        for sess in sessions:
            sess.cancelled = True
            tid = sess.last_task_id
            for pending_bridge in (bridge, clarify_bridge):
                if pending_bridge is not None and hasattr(pending_bridge, "cancel_pending"):
                    try:
                        pending_bridge.cancel_pending(task_id=tid, session_id=sess.session_id)
                    except Exception as exc:
                        logger.debug("ACP shutdown interaction withdraw failed for %s: %s", sess.session_id, exc)
            if tid and orch is not None and hasattr(orch, "cancel_task"):
                try:
                    from harness_core.core.models import TaskState

                    ledger = getattr(orch, "ledger", None)
                    task = ledger.get_task(tid) if ledger is not None else None
                    terminal = task is not None and TaskState(task["status"]).is_terminal
                    if not terminal:
                        orch.cancel_task(tid, actor="acp-shutdown")
                        summary["canceled_tasks"].append(tid)
                except Exception as exc:
                    logger.debug("ACP shutdown could not cancel task %s: %s", tid, exc)
            try:
                self._persist_session(sess)
            except Exception:
                pass

        gateway = getattr(orch, "gateway", None)
        leases = getattr(gateway, "approval_lease_manager", None)
        if leases is not None and hasattr(leases, "list_active_leases"):
            try:
                for lease in leases.list_active_leases():
                    if leases.revoke_lease(lease.lease_id):
                        summary["leases_revoked"] += 1
            except Exception as exc:
                logger.debug("ACP shutdown lease cleanup failed: %s", exc)

        for t in list(self._turn_threads):
            try:
                t.join(timeout=join_timeout)
            except Exception:
                pass
        return summary

    def run_stdio(self) -> None:
        """Run stdio JSON-RPC loop reading lines or Content-Length framing.

        session/prompt executes on a worker thread so the loop keeps reading
        stdin while a turn runs — session/cancel and approval decisions can
        reach an in-flight execution instead of queueing behind it.
        """
        # Ensure logs strictly go to stderr so stdout is purely JSON-RPC
        logging.basicConfig(stream=sys.stderr, level=logging.INFO)

        def _respond_async(req: dict[str, Any]) -> None:
            try:
                resp = self.handle_request(req)
            except Exception as exc:
                resp = {
                    "jsonrpc": "2.0",
                    "id": req.get("id"),
                    "error": {"code": -32000, "message": str(exc)},
                }
            self._emit(resp)

        shutdown_reason = "eof"
        while True:
            try:
                line = sys.stdin.readline()
                if not line:
                    break  # EOF

                line_str = line.strip()
                if not line_str:
                    continue

                # Support Content-Length header or direct raw JSON line
                if line_str.lower().startswith("content-length:"):
                    length = int(line_str.split(":", 1)[1].strip())
                    # Consume empty header separator
                    sep = sys.stdin.readline()
                    raw_body = sys.stdin.read(length)
                    req = json.loads(raw_body)
                else:
                    req = json.loads(line_str)

                if req.get("method") == "session/prompt":
                    worker = threading.Thread(target=_respond_async, args=(req,), daemon=True)
                    self._turn_threads.append(worker)
                    worker.start()
                else:
                    resp = self.handle_request(req)
                    self._emit(resp)
                    if req.get("method") == "session/cancel":
                        with self._lock:
                            sess = self.sessions.get((req.get("params") or {}).get("sessionId"))
                        if sess is not None:
                            sess.cancel_ack.set()
            except (KeyboardInterrupt, BrokenPipeError):
                shutdown_reason = "interrupt"
                break
            except Exception as exc:
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                self._emit(err_resp)

        # B49: EOF or interrupt — quiesce workers, cancel/roll back in-flight
        # turns, withdraw approvals, and clean leases before exiting.
        self._shutdown_orderly(shutdown_reason)

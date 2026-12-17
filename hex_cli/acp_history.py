"""ACP transport helpers, SQLite durable transcript store, and session state."""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

CONFIG_TEXT_MAX_LENGTH = 500


def _sqlite3_module():
    """Resolve sqlite3 through hex_cli.acp when imported so test patches apply."""
    acp_mod = sys.modules.get("harness_core.client.acp") or sys.modules.get("hex_cli.acp")
    if acp_mod is not None and hasattr(acp_mod, "sqlite3"):
        return acp_mod.sqlite3
    return sqlite3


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
        _ = parsed.port  # raises ValueError on a malformed port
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
        conn = _sqlite3_module().connect(str(self.path), timeout=30)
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



"""Persistent skill usage telemetry.

A small SQLite store (stdlib only) recording how often and when each skill was
used, so the curator can make lifecycle decisions from evidence instead of
guesses. One row per skill plus a bounded event log.
"""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

MAX_EVENTS_PER_SKILL = 50

_SCHEMA = """
CREATE TABLE IF NOT EXISTS skill_usage (
    skill_id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    root TEXT NOT NULL DEFAULT '',
    use_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_used_at TEXT,
    last_event TEXT NOT NULL DEFAULT '',
    archived_at TEXT
);
CREATE TABLE IF NOT EXISTS skill_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id TEXT NOT NULL,
    event TEXT NOT NULL,
    at TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_skill_events_skill ON skill_events(skill_id, id DESC);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class SkillUsageStats:
    """One skill's aggregate usage counters."""

    skill_id: str
    name: str
    root: str
    use_count: int
    created_at: str
    last_used_at: str | None
    last_event: str
    archived_at: str | None

    @property
    def last_activity(self) -> str | None:
        return self.last_used_at or self.created_at


def _row_to_stats(row: sqlite3.Row) -> SkillUsageStats:
    return SkillUsageStats(
        skill_id=row["skill_id"],
        name=row["name"],
        root=row["root"],
        use_count=int(row["use_count"]),
        created_at=row["created_at"],
        last_used_at=row["last_used_at"],
        last_event=row["last_event"],
        archived_at=row["archived_at"],
    )


class SkillUsageStore:
    """Thread-safe SQLite-backed usage counters and event log."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.executescript(_SCHEMA)

    def record(
        self,
        skill_id: str,
        *,
        name: str = "",
        root: str = "",
        event: str = "used",
        detail: str = "",
    ) -> SkillUsageStats:
        """Record one usage event and return the updated aggregate."""
        if not str(skill_id).strip():
            raise ValueError("skill_id is required")
        at = _now()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT use_count FROM skill_usage WHERE skill_id = ?", (skill_id,)
            ).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO skill_usage(skill_id, name, root, use_count, created_at, last_used_at, last_event)"
                    " VALUES (?, ?, ?, 1, ?, ?, ?)",
                    (skill_id, name, root, at, at, event),
                )
            else:
                self._conn.execute(
                    "UPDATE skill_usage SET use_count = use_count + 1, last_used_at = ?, last_event = ?,"
                    " name = CASE WHEN ? != '' THEN ? ELSE name END,"
                    " root = CASE WHEN ? != '' THEN ? ELSE root END"
                    " WHERE skill_id = ?",
                    (at, event, name, name, root, root, skill_id),
                )
            self._conn.execute(
                "INSERT INTO skill_events(skill_id, event, at, detail) VALUES (?, ?, ?, ?)",
                (skill_id, event, at, detail),
            )
            self._conn.execute(
                "DELETE FROM skill_events WHERE skill_id = ? AND id NOT IN"
                " (SELECT id FROM skill_events WHERE skill_id = ? ORDER BY id DESC LIMIT ?)",
                (skill_id, skill_id, MAX_EVENTS_PER_SKILL),
            )
        stats = self.stats(skill_id)
        if stats is None:  # pragma: no cover - the row was just written
            raise RuntimeError(f"usage row for {skill_id!r} vanished")
        return stats

    def stats(self, skill_id: str) -> SkillUsageStats | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM skill_usage WHERE skill_id = ?", (skill_id,)
            ).fetchone()
        return _row_to_stats(row) if row is not None else None

    def all_stats(self) -> list[SkillUsageStats]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM skill_usage ORDER BY COALESCE(last_used_at, created_at) DESC"
            ).fetchall()
        return [_row_to_stats(row) for row in rows]

    def mark_archived(self, skill_id: str, archived: bool = True) -> None:
        """Flag (or clear) a skill's archived state, creating the row if needed."""
        value = _now() if archived else None
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO skill_usage(skill_id, name, root, use_count, created_at, last_used_at, last_event, archived_at)"
                " VALUES (?, '', '', 0, ?, NULL, 'archived', ?)"
                " ON CONFLICT(skill_id) DO UPDATE SET archived_at = excluded.archived_at",
                (skill_id, value or _now(), value),
            )

    def events(self, skill_id: str, limit: int = 20) -> list[dict[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT event, at, detail FROM skill_events WHERE skill_id = ? ORDER BY id DESC LIMIT ?",
                (skill_id, max(1, int(limit))),
            ).fetchall()
        return [{"event": row["event"], "at": row["at"], "detail": row["detail"]} for row in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> SkillUsageStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

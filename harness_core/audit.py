"""Append-only audit log for the control plane (SQLite).

Records who did what to which route and with what outcome. The log is local
state (``<data_dir>/audit.db``), thread-safe, and never stores credentials or
request bodies - only an actor label, the action, route, method and outcome.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    route TEXT NOT NULL DEFAULT '',
    method TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT 'ok',
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_entries_at ON audit_entries (id DESC);
"""

MAX_DETAIL_CHARS = 300


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class AuditLog:
    """Thread-safe append-only audit trail."""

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
        *,
        actor: str,
        action: str,
        route: str = "",
        method: str = "",
        outcome: str = "ok",
        detail: str = "",
    ) -> None:
        """Append one entry (bounded, credential-free detail)."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO audit_entries(at, actor, action, route, method, outcome, detail)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    _now(),
                    str(actor)[:120],
                    str(action)[:120],
                    str(route)[:300],
                    str(method)[:16],
                    str(outcome)[:32],
                    str(detail)[:MAX_DETAIL_CHARS],
                ),
            )

    def entries(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return the newest entries first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM audit_entries ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 1000)),),
            ).fetchall()
        return [dict(row) for row in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> AuditLog:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

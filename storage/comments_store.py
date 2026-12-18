"""LedgerStore mixin for diff-review comments on tasks.

Comments are user content: stored as bounded plain text, never rendered as
markup by the server (the dashboard escapes them), and addressable by id.
"""

from __future__ import annotations

import uuid
from typing import Any

from harness_core.core.models import utcnow_iso


class LedgerCommentsMixin:
    """Task comments attached to an optional file and line."""

    MAX_COMMENT_CHARS = 4000
    MAX_COMMENT_FILE_CHARS = 500

    def add_task_comment(
        self,
        task_id: str,
        *,
        body: str,
        file: str = "",
        line: int | None = None,
        author: str = "operator",
    ) -> dict[str, Any]:
        """Persist one comment and return its row."""
        clean = str(body or "").strip()
        if not clean:
            raise ValueError("comment body is required")
        if len(clean) > self.MAX_COMMENT_CHARS:
            raise ValueError(f"comment body exceeds {self.MAX_COMMENT_CHARS} characters")
        clean_file = str(file or "").strip()[: self.MAX_COMMENT_FILE_CHARS]
        if line is not None:
            if isinstance(line, bool) or not isinstance(line, int) or line < 0:
                raise ValueError("line must be a non-negative integer")
            line = int(line)
        if self.get_task(task_id) is None:
            raise KeyError(f"Task not found: {task_id}")

        comment_id = f"cmt_{uuid.uuid4().hex[:12]}"
        created_at = utcnow_iso()
        self.execute_sql(
            """
            INSERT INTO task_comments (comment_id, task_id, author, file, line, body, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (comment_id, task_id, str(author or "operator")[:120], clean_file, line, clean, created_at),
        )
        return {
            "comment_id": comment_id,
            "task_id": task_id,
            "author": str(author or "operator")[:120],
            "file": clean_file,
            "line": line,
            "body": clean,
            "created_at": created_at,
        }

    def list_task_comments(self, task_id: str) -> list[dict[str, Any]]:
        """Return a task's comments, oldest first."""
        return self.fetch_all_sql(
            "SELECT * FROM task_comments WHERE task_id = ? ORDER BY created_at ASC, comment_id ASC",
            (task_id,),
        )

    def delete_task_comment(self, comment_id: str) -> bool:
        """Delete one comment; returns True when it existed."""
        return self.execute_sql("DELETE FROM task_comments WHERE comment_id = ?", (comment_id,)) > 0

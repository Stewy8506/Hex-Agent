"""Native background cron scheduler and persistent task scheduling engine.

Provides zero-dependency 5-field cron parsing, atomic JSON schedule persistence,
due job execution via HarnessOrchestrator, and automated webhook alert dispatch.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from harness_core.capabilities.webhooks import WebhookNotifier
from harness_core.core.models import TaskSubmitRequest
from harness_core.core.orchestrator import HarnessOrchestrator

try:  # POSIX advisory lock
    import fcntl
except ImportError:  # pragma: no cover - platform dependent
    fcntl = None
try:  # Windows advisory lock
    import msvcrt
except ImportError:  # pragma: no cover - platform dependent
    msvcrt = None

logger = logging.getLogger(__name__)


@contextlib.contextmanager
def _tick_lock(lock_path: Path):
    """Exclusive, non-blocking inter-process scheduler tick lock (B38).

    Yields True when acquired, False when another tick already holds it. The
    lock is advisory and held on an open descriptor, so the OS releases it
    automatically if the process dies — a crash never leaves a stale lock that
    would block all future ticks. Callers skip the tick when it is not acquired,
    which gives non-overlap between concurrent scheduler processes.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    acquired = False
    try:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            elif msvcrt is not None:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                acquired = True
            else:  # pragma: no cover - no locking primitive on this platform
                acquired = True
        except OSError:
            acquired = False
        yield acquired
    finally:
        if acquired:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:  # pragma: no cover - best-effort release
                pass
        os.close(fd)


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_cron_field(
    field_str: str,
    min_val: int,
    max_val: int,
    is_dow: bool = False,
) -> set[int]:
    """Parses a single cron field with support for wildcards, steps, ranges, and lists."""
    values: set[int] = set()
    parts = field_str.split(",")
    for part in parts:
        part = part.strip()
        if not part:
            raise ValueError(f"Empty element in cron field '{field_str}'")
        if "/" in part:
            sub_parts = part.split("/")
            if len(sub_parts) != 2:
                raise ValueError(f"Invalid step format: '{part}'")
            range_part, step_str = sub_parts
            if not step_str.isdigit() or int(step_str) <= 0:
                raise ValueError(f"Step value must be a positive integer: '{step_str}'")
            step = int(step_str)

            if range_part == "*":
                start, end = min_val, max_val
            elif "-" in range_part:
                r_parts = range_part.split("-")
                if len(r_parts) != 2 or not r_parts[0].isdigit() or not r_parts[1].isdigit():
                    raise ValueError(f"Invalid range in step: '{range_part}'")
                start, end = int(r_parts[0]), int(r_parts[1])
            elif range_part.isdigit():
                start = int(range_part)
                end = max_val
            else:
                raise ValueError(f"Invalid range in step: '{range_part}'")

            if start < min_val or end > max_val or start > end:
                raise ValueError(f"Range [{start}, {end}] out of bounds [{min_val}, {max_val}]")
            for v in range(start, end + 1, step):
                values.add(v)
        elif "-" in part:
            r_parts = part.split("-")
            if len(r_parts) != 2 or not r_parts[0].isdigit() or not r_parts[1].isdigit():
                raise ValueError(f"Invalid range: '{part}'")
            start, end = int(r_parts[0]), int(r_parts[1])
            if start < min_val or end > max_val or start > end:
                raise ValueError(f"Range [{start}, {end}] out of bounds [{min_val}, {max_val}]")
            for v in range(start, end + 1):
                values.add(v)
        elif part == "*":
            for v in range(min_val, max_val + 1):
                values.add(v)
        elif part.isdigit():
            val = int(part)
            if val < min_val or val > max_val:
                raise ValueError(f"Value {val} out of bounds [{min_val}, {max_val}]")
            values.add(val)
        else:
            raise ValueError(f"Unrecognized cron part: '{part}'")

    if is_dow:
        # Standard cron: 0 and 7 both represent Sunday
        if 7 in values:
            values.remove(7)
            values.add(0)

    if not values:
        raise ValueError(f"No valid values produced for field '{field_str}'")
    return values


class CronParser:
    """Zero-dependency parser for standard 5-field cron expressions.

    Fields: minute (0-59), hour (0-23), day_of_month (1-31), month (1-12), day_of_week (0-7, 0 & 7=Sun).
    """

    def __init__(self, cron_expr: str) -> None:
        self.cron_expr = cron_expr.strip()
        self._is_valid: bool = False
        self._error: str | None = None
        self._minutes: set[int] = set()
        self._hours: set[int] = set()
        self._days: set[int] = set()
        self._months: set[int] = set()
        self._dows: set[int] = set()
        self._dom_restricted: bool = False
        self._dow_restricted: bool = False
        self._parse()

    def _parse(self) -> None:
        parts = self.cron_expr.split()
        if len(parts) != 5:
            self._is_valid = False
            self._error = f"Expected exactly 5 fields, got {len(parts)} in '{self.cron_expr}'"
            return

        try:
            self._minutes = _parse_cron_field(parts[0], 0, 59)
            self._hours = _parse_cron_field(parts[1], 0, 23)
            self._days = _parse_cron_field(parts[2], 1, 31)
            self._months = _parse_cron_field(parts[3], 1, 12)
            self._dows = _parse_cron_field(parts[4], 0, 7, is_dow=True)
            # Vixie semantics: a day field is "restricted" when it is not '*'.
            self._dom_restricted = parts[2].strip() != "*"
            self._dow_restricted = parts[4].strip() != "*"
            self._is_valid = True
        except Exception as exc:
            self._is_valid = False
            self._error = str(exc)

    def is_valid(self) -> bool:
        """Returns True if the expression is syntactically valid and fields are within bounds."""
        return self._is_valid

    def _day_matches(self, dt: datetime) -> bool:
        """Vixie day-of-month / day-of-week combination (B43).

        When both day fields are restricted (neither is '*'), the day matches if
        EITHER matches (OR). When at least one is '*', the restricted field
        controls (AND with a wildcard), the conventional crontab(5) behavior.
        """
        cron_dow = (dt.weekday() + 1) % 7
        dom_ok = dt.day in self._days
        dow_ok = cron_dow in self._dows
        if self._dom_restricted and self._dow_restricted:
            return dom_ok or dow_ok
        return dom_ok and dow_ok

    def matches(self, dt: datetime) -> bool:
        """Checks if a given datetime matches all 5 cron fields."""
        if not self._is_valid:
            return False
        return (
            dt.minute in self._minutes
            and dt.hour in self._hours
            and self._day_matches(dt)
            and dt.month in self._months
        )

    def next_run_after(self, base_dt: datetime) -> datetime:
        """Computes the earliest datetime strictly after `base_dt` that matches the cron expression."""
        if not self._is_valid:
            raise ValueError(f"Cannot compute next_run for invalid cron: '{self.cron_expr}' ({self._error})")

        tz = base_dt.tzinfo or timezone.utc
        curr = base_dt.astimezone(tz).replace(second=0, microsecond=0) + timedelta(minutes=1)

        max_steps = 100000
        for _ in range(max_steps):
            if curr.month not in self._months:
                if curr.month == 12:
                    curr = curr.replace(year=curr.year + 1, month=1, day=1, hour=0, minute=0)
                else:
                    curr = curr.replace(month=curr.month + 1, day=1, hour=0, minute=0)
                continue

            if not self._day_matches(curr):
                curr = (curr + timedelta(days=1)).replace(hour=0, minute=0)
                continue

            if curr.hour not in self._hours:
                next_hours = [h for h in self._hours if h > curr.hour]
                if next_hours:
                    curr = curr.replace(hour=min(next_hours), minute=0)
                else:
                    curr = (curr + timedelta(days=1)).replace(hour=0, minute=0)
                continue

            if curr.minute not in self._minutes:
                next_mins = [m for m in self._minutes if m > curr.minute]
                if next_mins:
                    curr = curr.replace(minute=min(next_mins))
                else:
                    curr = (curr + timedelta(hours=1)).replace(minute=0)
                continue

            return curr

        raise ValueError(f"No matching execution time found within search limit for cron '{self.cron_expr}'")


@dataclass
class ScheduledJob:
    cron_expr: str
    goal: str
    job_id: str = field(default_factory=lambda: f"job_{uuid.uuid4().hex[:8]}")
    project_id: str = "default"
    enabled: bool = True
    last_run: str | None = None
    next_run: str | None = None
    last_status: str | None = None
    last_error: str | None = None
    created_at: str = field(default_factory=utcnow_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "cron_expr": self.cron_expr,
            "goal": self.goal,
            "project_id": self.project_id,
            "enabled": self.enabled,
            "last_run": self.last_run,
            "next_run": self.next_run,
            "last_status": self.last_status,
            "last_error": self.last_error,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScheduledJob:
        return cls(
            job_id=data.get("job_id") or f"job_{uuid.uuid4().hex[:8]}",
            cron_expr=data.get("cron_expr", "* * * * *"),
            goal=data.get("goal", ""),
            project_id=data.get("project_id", "default"),
            enabled=data.get("enabled", True),
            last_run=data.get("last_run"),
            next_run=data.get("next_run"),
            last_status=data.get("last_status"),
            last_error=data.get("last_error"),
            created_at=data.get("created_at") or utcnow_iso(),
        )


class TaskScheduler:
    """Persistent scheduler managing scheduled jobs, due task execution, and alerts."""

    def __init__(self, storage_path: Path | str | None = None, lock_timeout: float = 10.0) -> None:
        if storage_path is not None:
            self.storage_path = Path(storage_path)
        else:
            env_file = os.getenv("HEX_SCHEDULES_FILE") or os.getenv("HARNESS_SCHEDULES_FILE")
            if env_file:
                self.storage_path = Path(env_file)
            else:
                data_dir = os.getenv("HEX_DATA_DIR") or os.getenv("HARNESS_DATA_DIR")
                if data_dir:
                    self.storage_path = Path(data_dir) / "schedules.json"
                else:
                    self.storage_path = Path.home() / ".hex" / "schedules.json"
        self.lock_timeout = float(lock_timeout)

    def _with_jobs_lock(self, mutator: Any) -> Any:
        """Run a load-modify-save mutation under the scheduler tick lock."""
        lock_path = self.storage_path.with_name(self.storage_path.name + ".lock")
        deadline = time.monotonic() + self.lock_timeout
        while True:
            with _tick_lock(lock_path) as acquired:
                if acquired:
                    return mutator()
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Could not acquire the scheduler lock {lock_path}")
            time.sleep(0.05)

    def load_jobs(self) -> list[ScheduledJob]:
        """Safely loads scheduled jobs from the JSON storage file."""
        if not self.storage_path.is_file():
            return []
        try:
            with open(self.storage_path, encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return [ScheduledJob.from_dict(item) for item in data if isinstance(item, dict)]
                elif isinstance(data, dict) and "jobs" in data:
                    return [ScheduledJob.from_dict(item) for item in data["jobs"] if isinstance(item, dict)]
                return []
        except Exception as exc:
            logger.warning("Failed to load scheduled jobs from %s: %s", self.storage_path, exc)
            return []

    def save_jobs(self, jobs: list[ScheduledJob] | None = None) -> None:
        """Persists jobs atomically to disk using os.replace to prevent read corruption."""
        if jobs is None:
            jobs = self.load_jobs()
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        temp_file = self.storage_path.with_name(f"{self.storage_path.name}.tmp.{uuid.uuid4().hex[:6]}")
        payload = [j.to_dict() for j in jobs]
        with open(temp_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_file, self.storage_path)

    def add_job(self, cron_expr: str, goal: str, project_id: str = "default") -> ScheduledJob:
        """Validates cron, calculates initial next_run, and persists a new ScheduledJob."""
        parser = CronParser(cron_expr)
        if not parser.is_valid():
            raise ValueError(f"Invalid cron expression: '{cron_expr}' ({parser._error})")

        now = datetime.now(timezone.utc)
        next_run = parser.next_run_after(now).isoformat()

        job = ScheduledJob(
            cron_expr=cron_expr,
            goal=goal,
            project_id=project_id,
            enabled=True,
            next_run=next_run,
        )

        def _mutate() -> ScheduledJob:
            jobs = self.load_jobs()
            jobs.append(job)
            self.save_jobs(jobs)
            return job

        return self._with_jobs_lock(_mutate)

    def remove_job(self, job_id: str) -> bool:
        """Removes a scheduled job by job_id. Returns True if removed, False if not found."""

        def _mutate() -> bool:
            jobs = self.load_jobs()
            initial_count = len(jobs)
            jobs = [j for j in jobs if j.job_id != job_id]
            if len(jobs) < initial_count:
                self.save_jobs(jobs)
                return True
            return False

        return self._with_jobs_lock(_mutate)

    def list_jobs(self, include_disabled: bool = True) -> list[ScheduledJob]:
        """Lists all registered scheduled jobs."""
        jobs = self.load_jobs()
        if include_disabled:
            return jobs
        return [j for j in jobs if j.enabled]

    def get_due_jobs(self, now: datetime | None = None) -> list[ScheduledJob]:
        """Returns all enabled jobs whose next_run timestamp is due (<= now)."""
        current_time = now or datetime.now(timezone.utc)
        if current_time.tzinfo is None:
            current_time = current_time.replace(tzinfo=timezone.utc)

        jobs = self.load_jobs()
        due: list[ScheduledJob] = []
        for j in jobs:
            if not j.enabled:
                continue
            if not j.next_run:
                due.append(j)
                continue
            try:
                next_dt = datetime.fromisoformat(j.next_run)
                if next_dt.tzinfo is None:
                    next_dt = next_dt.replace(tzinfo=timezone.utc)
                if next_dt <= current_time:
                    due.append(j)
            except Exception:
                due.append(j)
        return due

    def execute_due_jobs(
        self,
        orchestrator: HarnessOrchestrator,
        notifier: WebhookNotifier | None = None,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Run one scheduler tick under an inter-process lock (B38).

        The tick is skipped (returns []) when another process already holds the
        lock, giving non-overlap. Due jobs are claimed durably *before* execution
        so a crash mid-run cannot refire the same occurrence.
        """
        current_time = now or datetime.now(timezone.utc)
        if current_time.tzinfo is None:
            current_time = current_time.replace(tzinfo=timezone.utc)

        lock_path = self.storage_path.with_name(self.storage_path.name + ".lock")
        with _tick_lock(lock_path) as acquired:
            if not acquired:
                logger.info("Scheduler tick skipped; another tick holds %s", lock_path)
                return []
            return self._execute_due_jobs_locked(orchestrator, notifier, current_time)

    def _compute_next_run(self, job: ScheduledJob, base_dt: datetime) -> str:
        try:
            return CronParser(job.cron_expr).next_run_after(base_dt).isoformat()
        except Exception as exc:
            logger.warning("Failed to compute next_run for job %s: %s", job.job_id, exc)
            return (base_dt + timedelta(days=1)).isoformat()

    def _execute_due_jobs_locked(
        self,
        orchestrator: HarnessOrchestrator,
        notifier: WebhookNotifier | None,
        current_time: datetime,
    ) -> list[dict[str, Any]]:
        all_jobs = self.load_jobs()
        job_map = {j.job_id: j for j in all_jobs}
        due_jobs = self.get_due_jobs(current_time)
        results: list[dict[str, Any]] = []

        # Durable claim BEFORE execution (B38): advance next_run to the next
        # occurrence after the tick time and persist it now, so a crash during
        # the run cannot refire this occurrence. Missed intervals are coalesced
        # into a single catch-up fire (next_run jumps past them rather than
        # replaying each); a missing/unparseable next_run is repaired here
        # instead of leaving the job perpetually due.
        claimed: list[ScheduledJob] = []
        for due_job in due_jobs:
            job = job_map.get(due_job.job_id, due_job)
            job.last_run = current_time.isoformat()
            job.next_run = self._compute_next_run(job, current_time)
            claimed.append(job)
        if claimed:
            self.save_jobs(list(job_map.values()))

        for job in claimed:
            req = TaskSubmitRequest(
                goal=job.goal,
                project_id=job.project_id,
            )
            task_result: dict[str, Any] = {}
            error_msg: str | None = None

            try:
                task_result = orchestrator.submit_and_run(req, auto_execute=True)
                status = task_result.get("status")
                if status in ("FAILED", "REJECTED", "NEEDS_ATTENTION"):
                    error_msg = task_result.get("terminal_reason") or f"Task execution ended with status {status}"
            except Exception as exc:
                error_msg = str(exc)
                task_result = {
                    "status": "ERROR",
                    "error": error_msg,
                    "job_id": job.job_id,
                }

            job.last_status = "FAILED" if error_msg else str(task_result.get("status") or "COMPLETED")
            job.last_error = error_msg
            # Persist each outcome immediately so a crash after this job does not
            # lose its status; next_run was already claimed above.
            self.save_jobs(list(job_map.values()))

            # Dispatch failure alert if needed
            if error_msg and notifier is not None:
                try:
                    if hasattr(notifier, "send_alert"):
                        notifier.send_alert(
                            title=f"Scheduled Job Failed: {job.job_id}",
                            message=f"Goal: {job.goal}\nError: {error_msg}",
                            details={"job_id": job.job_id, "project_id": job.project_id, "error": error_msg},
                        )
                except Exception as notify_exc:
                    logger.warning("Failed to send webhook alert for job %s: %s", job.job_id, notify_exc)

            results.append({
                "job_id": job.job_id,
                "goal": job.goal,
                "last_run": job.last_run,
                "next_run": job.next_run,
                "task_result": task_result,
                "error": error_msg,
            })

        # Run idle reflection drainage & memory lifecycle maintenance when no due jobs ran
        if not due_jobs:
            self.run_cognition_maintenance(orchestrator)

        return results

    def run_cognition_maintenance(
        self,
        orchestrator: HarnessOrchestrator,
        workspace_root: Path | str | None = None,
        retention_days: int = 30,
        max_reflections: int = 5,
    ) -> dict[str, Any]:
        """Run idle reflection queue drainage and memory lifecycle demotion sweeps."""
        ws = workspace_root or getattr(orchestrator, "default_workspace", None)
        if not isinstance(ws, (str, Path)):
            return {"reflections": None, "lifecycle": None}

        ws_path = Path(ws).resolve()
        out: dict[str, Any] = {"reflections": None, "lifecycle": None}

        if hasattr(orchestrator, "check_and_run_idle_workers") and callable(
            orchestrator.check_and_run_idle_workers
        ):
            try:
                out["reflections"] = orchestrator.check_and_run_idle_workers(
                    workspace_root=ws_path,
                    max_items=max_reflections,
                )
            except Exception as exc:
                logger.warning("Scheduler idle reflection worker failed: %s", exc)

        if hasattr(orchestrator, "run_lifecycle_maintenance") and callable(
            orchestrator.run_lifecycle_maintenance
        ):
            try:
                out["lifecycle"] = orchestrator.run_lifecycle_maintenance(
                    workspace_root=ws_path,
                    retention_days=retention_days,
                )
            except Exception as exc:
                logger.warning("Scheduler lifecycle maintenance failed: %s", exc)

        return out

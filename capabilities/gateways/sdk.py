"""Shared adapter SDK for HEX messaging gateways.

Every platform adapter (Telegram, Discord, Slack, Email, ...) speaks the same
contract: normalize inbound messages, authorize senders through a pairing
store that defaults to deny, and record every outbound message in a durable
delivery ledger before it is sent.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from harness_core.i18n import t

logger = logging.getLogger(__name__)

MAX_DELIVERY_ATTEMPTS = 3


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def message_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class IncomingMessage:
    """A normalized inbound platform message."""

    platform: str
    message_id: str
    chat_id: str
    sender_id: str
    text: str
    timestamp: str = ""
    raw: dict[str, Any] | None = None


@dataclass(frozen=True)
class OutgoingMessage:
    """A normalized outbound platform message."""

    platform: str
    chat_id: str
    text: str
    reply_to: str = ""


@dataclass(frozen=True)
class DeliveryRecord:
    """Durable state of one outbound delivery."""

    delivery_id: str
    platform: str
    chat_id: str
    text: str
    status: str
    attempts: int
    remote_id: str
    error: str
    created_at: str
    updated_at: str


_DELIVERY_SCHEMA = """
CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    text TEXT NOT NULL,
    text_sha256 TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    remote_id TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_deliveries_status ON deliveries(status, created_at);
"""


class DeliveryLedger:
    """SQLite-backed outbound delivery journal (thread-safe)."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.executescript(_DELIVERY_SCHEMA)

    def enqueue(self, message: OutgoingMessage) -> str:
        delivery_id = f"dlv_{uuid.uuid4().hex[:12]}"
        now = _now_iso()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO deliveries(delivery_id, platform, chat_id, text, text_sha256, status,"
                " attempts, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?)",
                (delivery_id, message.platform, message.chat_id, message.text, message_sha256(message.text), now, now),
            )
        return delivery_id

    def mark_sent(self, delivery_id: str, remote_id: str = "") -> DeliveryRecord:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE deliveries SET status = 'sent', attempts = attempts + 1, remote_id = ?,"
                " error = '', updated_at = ? WHERE delivery_id = ?",
                (remote_id, _now_iso(), delivery_id),
            )
        record = self.get(delivery_id)
        if record is None:  # pragma: no cover - the row was just updated
            raise KeyError(delivery_id)
        return record

    def mark_failed(self, delivery_id: str, error: str) -> DeliveryRecord:
        """Record a failed attempt; stays pending until attempts are exhausted."""
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT attempts FROM deliveries WHERE delivery_id = ?", (delivery_id,)
            ).fetchone()
            attempts = int(row["attempts"]) + 1 if row is not None else MAX_DELIVERY_ATTEMPTS
            status = "pending" if attempts < MAX_DELIVERY_ATTEMPTS else "failed"
            self._conn.execute(
                "UPDATE deliveries SET attempts = ?, status = ?, error = ?, updated_at = ? WHERE delivery_id = ?",
                (attempts, status, str(error)[:500], _now_iso(), delivery_id),
            )
        record = self.get(delivery_id)
        if record is None:  # pragma: no cover - the row was just updated
            raise KeyError(delivery_id)
        return record

    def _row_to_record(self, row: sqlite3.Row) -> DeliveryRecord:
        return DeliveryRecord(
            delivery_id=row["delivery_id"],
            platform=row["platform"],
            chat_id=row["chat_id"],
            text=row["text"],
            status=row["status"],
            attempts=int(row["attempts"]),
            remote_id=row["remote_id"],
            error=row["error"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def get(self, delivery_id: str) -> DeliveryRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM deliveries WHERE delivery_id = ?", (delivery_id,)
            ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def pending(self, limit: int = 100) -> list[DeliveryRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM deliveries WHERE status = 'pending' ORDER BY created_at LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def prune(self, days: int = 30) -> int:
        """Delete finished deliveries older than *days*; returns rows removed."""
        cutoff = datetime.now(timezone.utc).timestamp() - max(0, days) * 86_400
        cutoff_iso = datetime.fromtimestamp(cutoff, tz=timezone.utc).isoformat()
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "DELETE FROM deliveries WHERE status != 'pending' AND created_at < ?", (cutoff_iso,)
            )
            return int(cursor.rowcount or 0)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class PairingStore:
    """JSON-backed pairing records; defaults to deny for every platform."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"open": False, "users": {}}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Ignoring unreadable pairing store %s (deny by default): %s", self.path, exc)
            return {"open": False, "users": {}}
        if not isinstance(raw, dict):
            return {"open": False, "users": {}}
        users = raw.get("users") if isinstance(raw.get("users"), dict) else {}
        return {"open": bool(raw.get("open", False)), "users": users}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(self._data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temporary, self.path)

    @staticmethod
    def _key(platform: str, user_id: str) -> str:
        return f"{platform}:{user_id}"

    @property
    def open_mode(self) -> bool:
        with self._lock:
            return bool(self._data.get("open"))

    def set_open(self, value: bool) -> None:
        """Explicitly allow every sender (audited, off by default)."""
        with self._lock:
            self._data["open"] = bool(value)
            self._save()

    def is_paired(self, platform: str, user_id: str) -> bool:
        with self._lock:
            if self._data.get("open"):
                return True
            return self._key(platform, str(user_id)) in self._data["users"]

    def pair(self, platform: str, user_id: str, label: str = "") -> dict[str, Any]:
        record = {"platform": platform, "user_id": str(user_id), "label": label, "paired_at": _now_iso()}
        with self._lock:
            self._data["users"][self._key(platform, str(user_id))] = record
            self._save()
        return record

    def unpair(self, platform: str, user_id: str) -> bool:
        with self._lock:
            if self._data["users"].pop(self._key(platform, str(user_id)), None) is None:
                return False
            self._save()
            return True

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._data["users"].values())


class PairingCodeManager:
    """Short-lived one-time pairing codes (in-memory)."""

    def __init__(
        self,
        pairing: PairingStore,
        ttl_seconds: float = 600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.pairing = pairing
        self.ttl_seconds = float(ttl_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._codes: dict[str, tuple[str, float]] = {}

    def generate(self, platform: str) -> str:
        code = secrets.token_hex(3).upper()
        with self._lock:
            self._codes[code] = (platform, self._clock() + self.ttl_seconds)
        return code

    def redeem(self, platform: str, code: str, user_id: str, label: str = "") -> bool:
        with self._lock:
            entry = self._codes.pop(str(code).strip().upper(), None)
        if entry is None:
            return False
        entry_platform, expires_at = entry
        if entry_platform != platform or self._clock() > expires_at:
            return False
        self.pairing.pair(platform, user_id, label=label or "pairing-code")
        return True


class GatewayAdapter(ABC):
    """Base class for platform adapters: poll, authorize, deliver."""

    platform: str = ""

    def __init__(
        self,
        transport: Any,
        *,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Callable[[IncomingMessage], Any] | None = None,
    ) -> None:
        self.transport = transport
        self.pairing = pairing
        self.ledger = ledger
        self.on_message = on_message

    @abstractmethod
    def poll(self) -> list[IncomingMessage]:
        """Fetch new inbound messages (oldest first)."""

    @abstractmethod
    def send(self, message: OutgoingMessage) -> str:
        """Send one message and return the remote id."""

    def authorize(self, message: IncomingMessage) -> bool:
        """Pairing check; a missing pairing store means deny."""
        if self.pairing is None:
            logger.warning(
                "SECURITY_AUDIT: %s",
                t("gateway.no_pairing_store", platform=self.platform, sender=message.sender_id),
            )
            return False
        if not self.pairing.is_paired(self.platform, message.sender_id):
            logger.warning(
                "SECURITY_AUDIT: %s",
                t("gateway.unpaired_sender", platform=self.platform, sender=message.sender_id),
            )
            return False
        return True

    def deliver(self, message: OutgoingMessage) -> DeliveryRecord:
        """Send through the ledger when available, recording the outcome."""
        if self.ledger is None:
            remote_id = self.send(message)
            now = _now_iso()
            return DeliveryRecord(
                delivery_id="",
                platform=message.platform,
                chat_id=message.chat_id,
                text=message.text,
                status="sent",
                attempts=1,
                remote_id=remote_id,
                error="",
                created_at=now,
                updated_at=now,
            )
        delivery_id = self.ledger.enqueue(message)
        try:
            remote_id = self.send(message)
        except Exception as exc:  # transport errors are recorded, never lost
            record = self.ledger.mark_failed(delivery_id, str(exc))
            logger.warning("%s delivery %s failed: %s", self.platform, delivery_id, exc)
            return record
        return self.ledger.mark_sent(delivery_id, remote_id)

    def retry_pending(self, limit: int = 50) -> int:
        """Re-send pending deliveries; returns how many were sent."""
        if self.ledger is None:
            return 0
        sent = 0
        for record in self.ledger.pending(limit=limit):
            try:
                remote_id = self.send(OutgoingMessage(record.platform, record.chat_id, record.text))
            except Exception as exc:
                self.ledger.mark_failed(record.delivery_id, str(exc))
                continue
            self.ledger.mark_sent(record.delivery_id, remote_id)
            sent += 1
        return sent

    def dispatch(self, message: IncomingMessage) -> bool:
        """Authorize then hand the message to the callback."""
        if not self.authorize(message):
            return False
        if self.on_message is not None:
            self.on_message(message)
        return True

    def run_once(self) -> int:
        """One poll cycle; returns the number of dispatched messages."""
        return sum(1 for message in self.poll() if self.dispatch(message))


class WebhookGatewayAdapter(GatewayAdapter):
    """Base for platforms whose ingress is a webhook (nothing to poll)."""

    def poll(self) -> list[IncomingMessage]:
        return []

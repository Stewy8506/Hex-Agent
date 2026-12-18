"""Matrix gateway adapter built on the shared gateway SDK."""

from __future__ import annotations

import json
import logging
import os
import urllib.parse
import urllib.request
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any, Protocol

from harness_core.capabilities.gateways.sdk import (
    DeliveryLedger,
    GatewayAdapter,
    IncomingMessage,
    OutgoingMessage,
    PairingStore,
)

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class MatrixConfig:
    """Matrix homeserver settings."""

    homeserver: str = "https://matrix.org"
    access_token: str = ""
    room_id: str = ""
    user_id: str = ""

    @classmethod
    def from_env(cls) -> MatrixConfig:
        return cls(
            homeserver=os.getenv("MATRIX_HOMESERVER", "https://matrix.org"),
            access_token=os.getenv("MATRIX_ACCESS_TOKEN", ""),
            room_id=os.getenv("MATRIX_ROOM_ID", ""),
            user_id=os.getenv("MATRIX_USER_ID", ""),
        )


class MatrixTransport(Protocol):
    """Minimal Matrix client-server API surface."""

    def call(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]: ...


class HttpMatrixTransport:
    """Thin Matrix client-server transport (JSON over HTTPS)."""

    def __init__(self, homeserver: str, access_token: str) -> None:
        if not access_token:
            raise ValueError("Matrix access token is required")
        self.homeserver = homeserver.rstrip("/")
        self.access_token = access_token

    def call(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        request = urllib.request.Request(
            f"{self.homeserver}{path}",
            data=json.dumps(payload).encode("utf-8") if payload is not None else None,
            headers={
                "Authorization": f"Bearer {self.access_token}",
                "Content-Type": "application/json",
            },
            method=method,
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            body = response.read().decode("utf-8")
        return json.loads(body) if body else {}


class MatrixBotGateway(GatewayAdapter):
    """Poll one Matrix room and send messages into it."""

    platform = "matrix"

    def __init__(
        self,
        transport: MatrixTransport,
        *,
        config: MatrixConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or MatrixConfig()
        self._seen: deque[str] = deque(maxlen=200)

    def poll(self) -> list[IncomingMessage]:
        if not self.config.room_id:
            return []
        room = urllib.parse.quote(self.config.room_id, safe="")
        data = self.transport.call("GET", f"/_matrix/client/v3/rooms/{room}/messages?dir=b&limit=50")
        messages: list[IncomingMessage] = []
        for raw in reversed(data.get("chunk") or []):
            if not isinstance(raw, dict) or raw.get("type") != "m.room.message":
                continue
            event_id = str(raw.get("event_id") or "")
            if not event_id or event_id in self._seen:
                continue
            sender = str(raw.get("sender") or "")
            if sender == self.config.user_id:
                continue
            self._seen.append(event_id)
            content = raw.get("content") if isinstance(raw.get("content"), dict) else {}
            messages.append(
                IncomingMessage(
                    platform=self.platform,
                    message_id=event_id,
                    chat_id=str(raw.get("room_id") or self.config.room_id),
                    sender_id=sender,
                    text=str(content.get("body") or ""),
                    timestamp=str(raw.get("origin_server_ts") or ""),
                    raw=raw,
                )
            )
        return messages

    def send(self, message: OutgoingMessage) -> str:
        room = message.chat_id or self.config.room_id
        if not room:
            raise ValueError("Matrix room is required")
        quoted = urllib.parse.quote(room, safe="")
        transaction_id = uuid.uuid4().hex[:12]
        data = self.transport.call(
            "PUT",
            f"/_matrix/client/v3/rooms/{quoted}/send/m.room.message/{transaction_id}",
            {"msgtype": "m.text", "body": message.text},
        )
        return str(data.get("event_id") or transaction_id)

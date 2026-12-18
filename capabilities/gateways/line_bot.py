"""LINE Messaging API gateway adapter built on the shared gateway SDK."""

from __future__ import annotations

import json
import logging
import os
import urllib.request
from dataclasses import dataclass
from typing import Any, Protocol

from harness_core.capabilities.gateways.sdk import (
    DeliveryLedger,
    IncomingMessage,
    OutgoingMessage,
    PairingStore,
    WebhookGatewayAdapter,
)

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class LineConfig:
    """LINE channel settings."""

    channel_access_token: str = ""
    user_id: str = ""
    base_url: str = "https://api.line.me"

    @classmethod
    def from_env(cls) -> LineConfig:
        return cls(
            channel_access_token=os.getenv("LINE_CHANNEL_ACCESS_TOKEN", ""),
            user_id=os.getenv("LINE_USER_ID", ""),
            base_url=os.getenv("LINE_API_BASE", "https://api.line.me"),
        )


class LineTransport(Protocol):
    """LINE Messaging API surface the adapter needs."""

    def push_text(self, user_id: str, text: str) -> dict[str, Any]: ...


class HttpLineTransport:
    """Thin LINE Messaging API transport."""

    def __init__(self, channel_access_token: str, base_url: str = "https://api.line.me") -> None:
        if not channel_access_token:
            raise ValueError("LINE channel access token is required")
        self.channel_access_token = channel_access_token
        self.base_url = base_url.rstrip("/")

    def push_text(self, user_id: str, text: str) -> dict[str, Any]:
        request = urllib.request.Request(
            f"{self.base_url}/v2/bot/message/push",
            data=json.dumps({"to": user_id, "messages": [{"type": "text", "text": text}]}).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.channel_access_token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            body = response.read().decode("utf-8")
        return json.loads(body) if body else {}


class LineBotGateway(WebhookGatewayAdapter):
    """Receive LINE webhook events and push replies."""

    platform = "line"

    def __init__(
        self,
        transport: LineTransport,
        *,
        config: LineConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or LineConfig()

    def handle_event(self, payload: dict[str, Any]) -> list[IncomingMessage]:
        """Normalize a LINE webhook payload."""
        messages: list[IncomingMessage] = []
        for event in payload.get("events") or []:
            if not isinstance(event, dict) or event.get("type") != "message":
                continue
            message = event.get("message") if isinstance(event.get("message"), dict) else {}
            if message.get("type") != "text":
                continue
            sender = str((event.get("source") or {}).get("userId") or "")
            text = str(message.get("text") or "")
            if not sender or not text:
                continue
            messages.append(
                IncomingMessage(
                    platform=self.platform,
                    message_id=str(message.get("id") or ""),
                    chat_id=sender,
                    sender_id=sender,
                    text=text,
                    timestamp=str(event.get("timestamp") or ""),
                    raw=event,
                )
            )
        return messages

    def dispatch_event(self, payload: dict[str, Any]) -> int:
        return sum(1 for message in self.handle_event(payload) if self.dispatch(message))

    def send(self, message: OutgoingMessage) -> str:
        data = self.transport.push_text(message.chat_id or self.config.user_id, message.text)
        sent = data.get("sentMessages") or []
        return str(sent[0].get("id") or "") if sent and isinstance(sent[0], dict) else ""

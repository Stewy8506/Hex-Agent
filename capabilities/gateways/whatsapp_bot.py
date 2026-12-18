"""WhatsApp (whatsmeow bridge) gateway adapter on the shared gateway SDK."""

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
class WhatsAppConfig:
    """WhatsApp bridge settings."""

    bridge_url: str = "http://127.0.0.1:8080"
    bridge_token: str = ""

    @classmethod
    def from_env(cls) -> WhatsAppConfig:
        return cls(
            bridge_url=os.getenv("WHATSAPP_BRIDGE_URL", "http://127.0.0.1:8080"),
            bridge_token=os.getenv("WHATSAPP_BRIDGE_TOKEN", ""),
        )


class WhatsAppTransport(Protocol):
    """WhatsApp bridge surface the adapter needs."""

    def send_text(self, chat_id: str, text: str) -> dict[str, Any]: ...


class HttpWhatsAppTransport:
    """Thin whatsmeow-bridge REST transport (``POST /send``)."""

    def __init__(self, bridge_url: str, bridge_token: str = "") -> None:
        if not bridge_url:
            raise ValueError("WhatsApp bridge URL is required")
        self.bridge_url = bridge_url.rstrip("/")
        self.bridge_token = bridge_token

    def send_text(self, chat_id: str, text: str) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if self.bridge_token:
            headers["Authorization"] = f"Bearer {self.bridge_token}"
        request = urllib.request.Request(
            f"{self.bridge_url}/send",
            data=json.dumps({"chatId": chat_id, "message": text}).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            body = response.read().decode("utf-8")
        return json.loads(body) if body else {}


class WhatsAppBotGateway(WebhookGatewayAdapter):
    """Receive WhatsApp bridge webhooks and send replies through the bridge."""

    platform = "whatsapp"

    def __init__(
        self,
        transport: WhatsAppTransport,
        *,
        config: WhatsAppConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or WhatsAppConfig()

    def handle_event(self, payload: dict[str, Any]) -> list[IncomingMessage]:
        """Normalize a bridge webhook payload."""
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        sender = str(data.get("chatId") or data.get("from") or "")
        text = str(data.get("body") or data.get("message") or "")
        if not sender or not text:
            return []
        return [
            IncomingMessage(
                platform=self.platform,
                message_id=str(data.get("messageId") or data.get("id") or ""),
                chat_id=sender,
                sender_id=sender,
                text=text,
                timestamp=str(data.get("timestamp") or ""),
                raw=data,
            )
        ]

    def dispatch_event(self, payload: dict[str, Any]) -> int:
        return sum(1 for message in self.handle_event(payload) if self.dispatch(message))

    def send(self, message: OutgoingMessage) -> str:
        data = self.transport.send_text(message.chat_id, message.text)
        return str(data.get("messageId") or data.get("id") or "")

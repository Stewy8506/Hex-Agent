"""Google Chat gateway adapter built on the shared gateway SDK."""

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
class GoogleChatConfig:
    """Google Chat webhook settings."""

    webhook_url: str = ""

    @classmethod
    def from_env(cls) -> GoogleChatConfig:
        return cls(webhook_url=os.getenv("GOOGLE_CHAT_WEBHOOK_URL", ""))


class GoogleChatTransport(Protocol):
    """Google Chat surface the adapter needs."""

    def post_message(self, webhook_url: str, text: str) -> dict[str, Any]: ...


class HttpGoogleChatTransport:
    """Thin Google Chat webhook transport."""

    def post_message(self, webhook_url: str, text: str) -> dict[str, Any]:
        if not webhook_url:
            raise ValueError("Google Chat webhook URL is required")
        request = urllib.request.Request(
            webhook_url,
            data=json.dumps({"text": text}).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=UTF-8"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            body = response.read().decode("utf-8")
        return json.loads(body) if body else {}


class GoogleChatBotGateway(WebhookGatewayAdapter):
    """Receive Google Chat events and reply through the webhook."""

    platform = "google_chat"

    def __init__(
        self,
        transport: GoogleChatTransport,
        *,
        config: GoogleChatConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or GoogleChatConfig()

    def handle_event(self, payload: dict[str, Any]) -> list[IncomingMessage]:
        """Normalize a Google Chat event payload."""
        message = payload.get("message") if isinstance(payload, dict) else None
        if not isinstance(message, dict):
            return []
        sender = str((message.get("sender") or {}).get("name") or "")
        text = str(message.get("text") or "")
        if not sender or not text:
            return []
        return [
            IncomingMessage(
                platform=self.platform,
                message_id=str(message.get("name") or ""),
                chat_id=sender,
                sender_id=sender,
                text=text,
                timestamp=str(message.get("createTime") or ""),
                raw=message,
            )
        ]

    def dispatch_event(self, payload: dict[str, Any]) -> int:
        return sum(1 for message in self.handle_event(payload) if self.dispatch(message))

    def send(self, message: OutgoingMessage) -> str:
        data = self.transport.post_message(self.config.webhook_url, message.text)
        return str(data.get("name") or "")

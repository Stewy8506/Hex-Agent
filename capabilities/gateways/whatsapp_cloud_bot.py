"""WhatsApp Cloud API gateway adapter built on the shared gateway SDK."""

from __future__ import annotations

import json
import logging
import os
import urllib.request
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
class WhatsAppCloudConfig:
    """WhatsApp Cloud API settings."""

    phone_number_id: str = ""
    access_token: str = ""
    verify_token: str = ""
    api_base: str = "https://graph.facebook.com/v20.0"

    @classmethod
    def from_env(cls) -> WhatsAppCloudConfig:
        return cls(
            phone_number_id=os.getenv("WHATSAPP_PHONE_NUMBER_ID", ""),
            access_token=os.getenv("WHATSAPP_ACCESS_TOKEN", ""),
            verify_token=os.getenv("WHATSAPP_VERIFY_TOKEN", ""),
            api_base=os.getenv("WHATSAPP_API_BASE", "https://graph.facebook.com/v20.0"),
        )


class WhatsAppCloudTransport(Protocol):
    """Graph API surface the adapter needs."""

    def send_message(self, phone_number_id: str, payload: dict[str, Any]) -> dict[str, Any]: ...


class HttpWhatsAppCloudTransport:
    """Thin WhatsApp Cloud API transport."""

    def __init__(self, access_token: str, api_base: str = "https://graph.facebook.com/v20.0") -> None:
        if not access_token:
            raise ValueError("WhatsApp access token is required")
        self.access_token = access_token
        self.api_base = api_base.rstrip("/")

    def send_message(self, phone_number_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            f"{self.api_base}/{phone_number_id}/messages",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.access_token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            body = response.read().decode("utf-8")
        return json.loads(body) if body else {}


class WhatsAppCloudBotGateway(GatewayAdapter):
    """Webhook-driven WhatsApp Cloud adapter: ingress via handle_webhook, egress via Graph."""

    platform = "whatsapp_cloud"

    def __init__(
        self,
        transport: WhatsAppCloudTransport,
        *,
        config: WhatsAppCloudConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or WhatsAppCloudConfig()

    def poll(self) -> list[IncomingMessage]:
        """Webhook-driven: there is nothing to poll."""
        return []

    def handle_webhook(self, payload: dict[str, Any]) -> list[IncomingMessage]:
        """Normalize a WhatsApp Cloud webhook payload into messages."""
        messages: list[IncomingMessage] = []
        for entry in payload.get("entry") or []:
            if not isinstance(entry, dict):
                continue
            for change in entry.get("changes") or []:
                value = (change or {}).get("value") if isinstance(change, dict) else None
                if not isinstance(value, dict):
                    continue
                for raw in value.get("messages") or []:
                    if not isinstance(raw, dict):
                        continue
                    sender = str(raw.get("from") or "")
                    text = str(((raw.get("text") or {}).get("body")) or "")
                    if not sender or not text:
                        continue
                    messages.append(
                        IncomingMessage(
                            platform=self.platform,
                            message_id=str(raw.get("id") or ""),
                            chat_id=sender,
                            sender_id=sender,
                            text=text,
                            timestamp=str(raw.get("timestamp") or ""),
                            raw=raw,
                        )
                    )
        return messages

    def dispatch_webhook(self, payload: dict[str, Any]) -> int:
        """Authorize and dispatch every message in a webhook payload."""
        return sum(1 for message in self.handle_webhook(payload) if self.dispatch(message))

    def send(self, message: OutgoingMessage) -> str:
        if not message.chat_id:
            raise ValueError("WhatsApp recipient is required")
        data = self.transport.send_message(
            self.config.phone_number_id,
            {
                "messaging_product": "whatsapp",
                "to": message.chat_id,
                "type": "text",
                "text": {"body": message.text},
            },
        )
        sent = data.get("messages") or []
        return str(sent[0].get("id") or "") if sent and isinstance(sent[0], dict) else ""

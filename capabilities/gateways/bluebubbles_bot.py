"""BlueBubbles (Apple Messages server) gateway adapter on the shared gateway SDK."""

from __future__ import annotations

import json
import logging
import os
import urllib.parse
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
class BlueBubblesConfig:
    """BlueBubbles server settings."""

    server_url: str = "http://localhost:1234"
    password: str = ""
    chat_guid: str = ""

    @classmethod
    def from_env(cls) -> BlueBubblesConfig:
        return cls(
            server_url=os.getenv("BLUEBUBBLES_SERVER_URL", "http://localhost:1234"),
            password=os.getenv("BLUEBUBBLES_PASSWORD", ""),
            chat_guid=os.getenv("BLUEBUBBLES_CHAT_GUID", ""),
        )


class BlueBubblesTransport(Protocol):
    """BlueBubbles server surface the adapter needs."""

    def post_text(self, chat_guid: str, text: str) -> dict[str, Any]: ...


class HttpBlueBubblesTransport:
    """Thin BlueBubbles REST transport."""

    def __init__(self, server_url: str, password: str) -> None:
        if not server_url:
            raise ValueError("BlueBubbles server URL is required")
        self.server_url = server_url.rstrip("/")
        self.password = password

    def post_text(self, chat_guid: str, text: str) -> dict[str, Any]:
        query = urllib.parse.urlencode({"password": self.password}) if self.password else ""
        url = f"{self.server_url}/api/v1/message/text" + (f"?{query}" if query else "")
        request = urllib.request.Request(
            url,
            data=json.dumps({"chatGuid": chat_guid, "message": text, "method": "apple-script"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            body = response.read().decode("utf-8")
        return json.loads(body) if body else {}


class BlueBubblesBotGateway(WebhookGatewayAdapter):
    """Receive BlueBubbles webhooks and send iMessage replies."""

    platform = "bluebubbles"

    def __init__(
        self,
        transport: BlueBubblesTransport,
        *,
        config: BlueBubblesConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or BlueBubblesConfig()

    def handle_event(self, payload: dict[str, Any]) -> list[IncomingMessage]:
        """Normalize a BlueBubbles ``new-message`` webhook."""
        if payload.get("type") not in (None, "new-message"):
            return []
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        sender = str((data.get("handle") or {}).get("address") or "")
        chats = data.get("chats") if isinstance(data.get("chats"), list) else []
        chat_guid = str((chats[0] if chats else {}).get("guid") or data.get("chatGuid") or sender)
        text = str(data.get("text") or "")
        if not sender or not text:
            return []
        return [
            IncomingMessage(
                platform=self.platform,
                message_id=str(data.get("guid") or ""),
                chat_id=chat_guid,
                sender_id=sender,
                text=text,
                timestamp=str(data.get("dateCreated") or ""),
                raw=data,
            )
        ]

    def dispatch_event(self, payload: dict[str, Any]) -> int:
        return sum(1 for message in self.handle_event(payload) if self.dispatch(message))

    def send(self, message: OutgoingMessage) -> str:
        data = self.transport.post_text(message.chat_id or self.config.chat_guid, message.text)
        inner = data.get("data") if isinstance(data.get("data"), dict) else {}
        return str(inner.get("guid") or "")

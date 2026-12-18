"""QQ Bot gateway adapter built on the shared gateway SDK."""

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
class QQConfig:
    """QQ bot settings."""

    app_id: str = ""
    token: str = ""
    base_url: str = "https://api.sgroup.qq.com"

    @classmethod
    def from_env(cls) -> QQConfig:
        return cls(
            app_id=os.getenv("QQ_APP_ID", ""),
            token=os.getenv("QQ_BOT_TOKEN", ""),
            base_url=os.getenv("QQ_API_BASE", "https://api.sgroup.qq.com"),
        )


class QQTransport(Protocol):
    def send_message(self, channel_id: str, text: str) -> dict[str, Any]: ...


class HttpQQTransport:
    """Thin QQ Bot API transport."""

    def __init__(self, token: str, base_url: str = "https://api.sgroup.qq.com") -> None:
        if not token:
            raise ValueError("QQ bot token is required")
        self.token = token
        self.base_url = base_url.rstrip("/")

    def send_message(self, channel_id: str, text: str) -> dict[str, Any]:
        request = urllib.request.Request(
            f"{self.base_url}/channels/{channel_id}/messages",
            data=json.dumps({"content": text, "msg_type": 0}).encode("utf-8"),
            headers={
                "Authorization": f"Bot {self.token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8") or "{}")


class QQBotGateway(WebhookGatewayAdapter):
    """Receive QQ bot events and reply to their channel."""

    platform = "qq"

    def __init__(
        self,
        transport: QQTransport,
        *,
        config: QQConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or QQConfig()

    def handle_event(self, payload: dict[str, Any]) -> list[IncomingMessage]:
        data = payload.get("d") if isinstance(payload.get("d"), dict) else payload
        if not isinstance(data, dict):
            return []
        sender = str((data.get("author") or {}).get("id") or data.get("user_id") or "")
        text = str(data.get("content") or "")
        if not sender or not text:
            return []
        return [
            IncomingMessage(
                platform=self.platform,
                message_id=str(data.get("id") or ""),
                chat_id=str(data.get("channel_id") or sender),
                sender_id=sender,
                text=text,
                timestamp=str(data.get("timestamp") or ""),
                raw=data,
            )
        ]

    def dispatch_event(self, payload: dict[str, Any]) -> int:
        return sum(1 for message in self.handle_event(payload) if self.dispatch(message))

    def send(self, message: OutgoingMessage) -> str:
        data = self.transport.send_message(message.chat_id, message.text)
        return str(data.get("id") or data.get("msg_id") or "")

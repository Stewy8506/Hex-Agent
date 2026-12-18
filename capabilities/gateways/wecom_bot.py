"""WeCom (WeChat Work) gateway adapter built on the shared gateway SDK."""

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
class WeComConfig:
    """WeCom robot settings."""

    webhook_url: str = ""

    @classmethod
    def from_env(cls) -> WeComConfig:
        return cls(webhook_url=os.getenv("WECOM_WEBHOOK_URL", ""))


class WeComTransport(Protocol):
    def post_text(self, webhook_url: str, text: str) -> dict[str, Any]: ...


class HttpWeComTransport:
    """Thin WeCom group-robot webhook transport."""

    def post_text(self, webhook_url: str, text: str) -> dict[str, Any]:
        if not webhook_url:
            raise ValueError("WeCom webhook URL is required")
        request = urllib.request.Request(
            webhook_url,
            data=json.dumps({"msgtype": "text", "text": {"content": text}}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            body = response.read().decode("utf-8")
        return json.loads(body) if body else {}


class WeComBotGateway(WebhookGatewayAdapter):
    """Receive WeCom callback messages and reply through the robot webhook."""

    platform = "wecom"

    def __init__(
        self,
        transport: WeComTransport,
        *,
        config: WeComConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or WeComConfig()

    def handle_event(self, payload: dict[str, Any]) -> list[IncomingMessage]:
        sender = str(payload.get("FromUserName") or payload.get("from") or "")
        text = str(payload.get("Content") or payload.get("text") or "")
        if not sender or not text:
            return []
        return [
            IncomingMessage(
                platform=self.platform,
                message_id=str(payload.get("MsgId") or ""),
                chat_id=str(payload.get("AgentID") or sender),
                sender_id=sender,
                text=text,
                raw=dict(payload),
            )
        ]

    def dispatch_event(self, payload: dict[str, Any]) -> int:
        return sum(1 for message in self.handle_event(payload) if self.dispatch(message))

    def send(self, message: OutgoingMessage) -> str:
        data = self.transport.post_text(self.config.webhook_url, message.text)
        return str(data.get("errmsg") or "")

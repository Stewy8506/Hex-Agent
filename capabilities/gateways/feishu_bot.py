"""Feishu (Lark) gateway adapter built on the shared gateway SDK."""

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
class FeishuConfig:
    """Feishu app settings."""

    app_id: str = ""
    app_secret: str = ""
    chat_id: str = ""
    base_url: str = "https://open.feishu.cn"

    @classmethod
    def from_env(cls) -> FeishuConfig:
        return cls(
            app_id=os.getenv("FEISHU_APP_ID", ""),
            app_secret=os.getenv("FEISHU_APP_SECRET", ""),
            chat_id=os.getenv("FEISHU_CHAT_ID", ""),
            base_url=os.getenv("FEISHU_BASE_URL", "https://open.feishu.cn"),
        )


class FeishuTransport(Protocol):
    """Feishu surface the adapter needs."""

    def send_text(self, chat_id: str, text: str) -> dict[str, Any]: ...


class HttpFeishuTransport:
    """Thin Feishu Open API transport with tenant token acquisition."""

    def __init__(self, app_id: str, app_secret: str, base_url: str = "https://open.feishu.cn") -> None:
        if not app_id or not app_secret:
            raise ValueError("Feishu app id and secret are required")
        self.app_id = app_id
        self.app_secret = app_secret
        self.base_url = base_url.rstrip("/")
        self._token = ""

    def _tenant_token(self) -> str:
        if self._token:
            return self._token
        request = urllib.request.Request(
            f"{self.base_url}/open-apis/auth/v3/tenant_access_token/internal",
            data=json.dumps({"app_id": self.app_id, "app_secret": self.app_secret}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            data = json.loads(response.read().decode("utf-8"))
        self._token = str(data.get("tenant_access_token") or "")
        return self._token

    def send_text(self, chat_id: str, text: str) -> dict[str, Any]:
        request = urllib.request.Request(
            f"{self.base_url}/open-apis/im/v1/messages?receive_id_type=chat_id",
            data=json.dumps(
                {"receive_id": chat_id, "msg_type": "text", "content": json.dumps({"text": text})}
            ).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self._tenant_token()}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8") or "{}")


class FeishuBotGateway(WebhookGatewayAdapter):
    """Receive Feishu events and reply into their chat."""

    platform = "feishu"

    def __init__(
        self,
        transport: FeishuTransport,
        *,
        config: FeishuConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or FeishuConfig()

    def handle_event(self, payload: dict[str, Any]) -> list[IncomingMessage]:
        """Normalize a Feishu event callback."""
        event = payload.get("event") if isinstance(payload, dict) else None
        message = event.get("message") if isinstance(event, dict) else None
        if not isinstance(message, dict):
            return []
        sender = str(
            ((event.get("sender") or {}).get("sender_id") or {}).get("open_id")
            or (message.get("chat_id") or "")
        )
        try:
            text = str((json.loads(message.get("content") or "{}") or {}).get("text") or "")
        except json.JSONDecodeError:
            text = str(message.get("content") or "")
        if not sender or not text:
            return []
        return [
            IncomingMessage(
                platform=self.platform,
                message_id=str(message.get("message_id") or ""),
                chat_id=str(message.get("chat_id") or sender),
                sender_id=sender,
                text=text,
                timestamp=str(message.get("create_time") or ""),
                raw=message,
            )
        ]

    def dispatch_event(self, payload: dict[str, Any]) -> int:
        return sum(1 for message in self.handle_event(payload) if self.dispatch(message))

    def send(self, message: OutgoingMessage) -> str:
        data = self.transport.send_text(message.chat_id or self.config.chat_id, message.text)
        content = data.get("data") if isinstance(data.get("data"), dict) else {}
        return str(content.get("message_id") or "")

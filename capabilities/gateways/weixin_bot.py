"""Weixin (WeChat official account) gateway adapter on the shared gateway SDK."""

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
class WeixinConfig:
    """WeChat official-account settings."""

    app_id: str = ""
    app_secret: str = ""
    open_id: str = ""
    base_url: str = "https://api.weixin.qq.com"

    @classmethod
    def from_env(cls) -> WeixinConfig:
        return cls(
            app_id=os.getenv("WEIXIN_APP_ID", ""),
            app_secret=os.getenv("WEIXIN_APP_SECRET", ""),
            open_id=os.getenv("WEIXIN_OPEN_ID", ""),
            base_url=os.getenv("WEIXIN_API_BASE", "https://api.weixin.qq.com"),
        )


class WeixinTransport(Protocol):
    def send_text(self, open_id: str, text: str) -> dict[str, Any]: ...


class HttpWeixinTransport:
    """Thin WeChat customer-service message transport."""

    def __init__(self, app_id: str, app_secret: str, base_url: str = "https://api.weixin.qq.com") -> None:
        if not app_id or not app_secret:
            raise ValueError("Weixin app id and secret are required")
        self.app_id = app_id
        self.app_secret = app_secret
        self.base_url = base_url.rstrip("/")
        self._token = ""

    def _access_token(self) -> str:
        if self._token:
            return self._token
        request = urllib.request.Request(
            f"{self.base_url}/cgi-bin/token?grant_type=client_credential&appid={self.app_id}&secret={self.app_secret}",
            method="GET",
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            data = json.loads(response.read().decode("utf-8"))
        self._token = str(data.get("access_token") or "")
        return self._token

    def send_text(self, open_id: str, text: str) -> dict[str, Any]:
        request = urllib.request.Request(
            f"{self.base_url}/cgi-bin/message/custom/send?access_token={self._access_token()}",
            data=json.dumps({"touser": open_id, "msgtype": "text", "text": {"content": text}}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8") or "{}")


class WeixinBotGateway(WebhookGatewayAdapter):
    """Receive WeChat callback messages and reply via customer service."""

    platform = "weixin"

    def __init__(
        self,
        transport: WeixinTransport,
        *,
        config: WeixinConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or WeixinConfig()

    def handle_event(self, payload: dict[str, Any]) -> list[IncomingMessage]:
        sender = str(payload.get("FromUserName") or payload.get("from") or "")
        text = str(payload.get("Content") or payload.get("text") or "")
        if not sender or not text:
            return []
        return [
            IncomingMessage(
                platform=self.platform,
                message_id=str(payload.get("MsgId") or ""),
                chat_id=sender,
                sender_id=sender,
                text=text,
                raw=dict(payload),
            )
        ]

    def dispatch_event(self, payload: dict[str, Any]) -> int:
        return sum(1 for message in self.handle_event(payload) if self.dispatch(message))

    def send(self, message: OutgoingMessage) -> str:
        data = self.transport.send_text(message.chat_id or self.config.open_id, message.text)
        return str(data.get("msgid") or data.get("errmsg") or "")

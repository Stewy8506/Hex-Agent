"""SMS gateway adapter (Twilio-shaped) built on the shared gateway SDK."""

from __future__ import annotations

import base64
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
class SMSConfig:
    """Twilio-style SMS settings."""

    account_sid: str = ""
    auth_token: str = ""
    from_number: str = ""
    to_number: str = ""
    base_url: str = "https://api.twilio.com"

    @classmethod
    def from_env(cls) -> SMSConfig:
        return cls(
            account_sid=os.getenv("TWILIO_ACCOUNT_SID", ""),
            auth_token=os.getenv("TWILIO_AUTH_TOKEN", ""),
            from_number=os.getenv("TWILIO_FROM_NUMBER", ""),
            to_number=os.getenv("TWILIO_TO_NUMBER", ""),
            base_url=os.getenv("TWILIO_API_BASE", "https://api.twilio.com"),
        )


class SMSTransport(Protocol):
    """SMS provider surface the adapter needs."""

    def send_sms(self, from_number: str, to_number: str, body: str) -> dict[str, Any]: ...


class HttpSMSTransport:
    """Thin Twilio Messages API transport."""

    def __init__(self, account_sid: str, auth_token: str, base_url: str = "https://api.twilio.com") -> None:
        if not account_sid or not auth_token:
            raise ValueError("SMS account sid and auth token are required")
        self.account_sid = account_sid
        self.auth_token = auth_token
        self.base_url = base_url.rstrip("/")

    def send_sms(self, from_number: str, to_number: str, body: str) -> dict[str, Any]:
        credentials = base64.b64encode(f"{self.account_sid}:{self.auth_token}".encode()).decode("ascii")
        request = urllib.request.Request(
            f"{self.base_url}/2010-04-01/Accounts/{self.account_sid}/Messages.json",
            data=urllib.parse.urlencode({"From": from_number, "To": to_number, "Body": body}).encode("utf-8"),
            headers={
                "Authorization": f"Basic {credentials}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8") or "{}")


class SMSBotGateway(WebhookGatewayAdapter):
    """Receive SMS webhooks and send replies."""

    platform = "sms"

    def __init__(
        self,
        transport: SMSTransport,
        *,
        config: SMSConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or SMSConfig()

    def handle_webhook(self, form: dict[str, Any]) -> list[IncomingMessage]:
        """Normalize an inbound SMS webhook form."""
        sender = str(form.get("From") or "")
        text = str(form.get("Body") or "")
        if not sender or not text:
            return []
        return [
            IncomingMessage(
                platform=self.platform,
                message_id=str(form.get("MessageSid") or ""),
                chat_id=sender,
                sender_id=sender,
                text=text,
                raw=dict(form),
            )
        ]

    def dispatch_webhook(self, form: dict[str, Any]) -> int:
        return sum(1 for message in self.handle_webhook(form) if self.dispatch(message))

    def send(self, message: OutgoingMessage) -> str:
        data = self.transport.send_sms(
            self.config.from_number,
            message.chat_id or self.config.to_number,
            message.text,
        )
        return str(data.get("sid") or "")

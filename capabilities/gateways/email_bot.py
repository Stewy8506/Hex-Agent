"""Email gateway adapter built on the shared gateway SDK."""

from __future__ import annotations

import email
import logging
from dataclasses import dataclass
from email import policy
from typing import Any, Callable, Protocol

from harness_core.capabilities.gateways.sdk import (
    DeliveryLedger,
    GatewayAdapter,
    IncomingMessage,
    OutgoingMessage,
    PairingStore,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EmailConfig:
    """Email adapter settings."""

    address: str = ""
    display_name: str = "HEX"
    subject_prefix: str = "[HEX]"


class EmailTransport(Protocol):
    """Transport surface an email adapter needs (IMAP/SMTP in production)."""

    def fetch_unread(self) -> list[dict[str, Any]]: ...

    def send(self, to: str, subject: str, body: str) -> str: ...


def _extract_body(raw: dict[str, Any]) -> str:
    """Best-effort plain-text body from a text field or a raw RFC822 message."""
    if raw.get("text"):
        return str(raw["text"])
    source = raw.get("raw")
    if not isinstance(source, (str, bytes)):
        return str(raw.get("body") or "")
    payload = source.encode("utf-8") if isinstance(source, str) else source
    message = email.message_from_bytes(payload, policy=policy.default)
    part = message.get_body(preferencelist=("plain",)) if hasattr(message, "get_body") else None
    if part is not None:
        try:
            return str(part.get_content())
        except (KeyError, LookupError):
            decoded = part.get_payload(decode=True)
            return decoded.decode("utf-8", "replace") if decoded else ""
    decoded = message.get_payload(decode=True)
    return decoded.decode("utf-8", "replace") if decoded else ""


class EmailBotGateway(GatewayAdapter):
    """Poll mailbox messages through an injected transport and reply by email."""

    platform = "email"

    def __init__(
        self,
        transport: EmailTransport,
        *,
        config: EmailConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Callable[[IncomingMessage], Any] | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or EmailConfig()

    def poll(self) -> list[IncomingMessage]:
        messages: list[IncomingMessage] = []
        for raw in self.transport.fetch_unread():
            if not isinstance(raw, dict):
                continue
            sender = str(raw.get("from") or raw.get("sender") or "")
            messages.append(
                IncomingMessage(
                    platform=self.platform,
                    message_id=str(raw.get("message_id") or raw.get("id") or ""),
                    chat_id=sender,
                    sender_id=sender,
                    text=_extract_body(raw),
                    timestamp=str(raw.get("date") or ""),
                    raw=raw,
                )
            )
        return messages

    def send(self, message: OutgoingMessage) -> str:
        if not message.chat_id:
            raise ValueError("email recipient is required")
        subject = f"{self.config.subject_prefix} reply"
        return self.transport.send(message.chat_id, subject, message.text)

"""Signal gateway adapter built on the shared gateway SDK.

The transport abstracts ``signal-cli`` (or a signal-cli REST bridge): the
adapter only normalizes envelopes and sends text replies.
"""

from __future__ import annotations

import logging
import os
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


@dataclass(frozen=True)
class SignalConfig:
    """Signal account settings."""

    account: str = ""
    cli_path: str = "signal-cli"

    @classmethod
    def from_env(cls) -> SignalConfig:
        return cls(
            account=os.getenv("SIGNAL_ACCOUNT", ""),
            cli_path=os.getenv("SIGNAL_CLI_PATH", "signal-cli"),
        )


class SignalTransport(Protocol):
    """signal-cli surface the adapter needs."""

    def receive(self, timeout: float = 1.0) -> list[dict[str, Any]]: ...

    def send(self, recipient: str, text: str) -> str: ...


class SignalBotGateway(GatewayAdapter):
    """Poll signal-cli envelopes and reply to their senders."""

    platform = "signal"

    def __init__(
        self,
        transport: SignalTransport,
        *,
        config: SignalConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or SignalConfig()

    def poll(self) -> list[IncomingMessage]:
        messages: list[IncomingMessage] = []
        for raw in self.transport.receive():
            if not isinstance(raw, dict):
                continue
            envelope = raw.get("envelope") if isinstance(raw.get("envelope"), dict) else raw
            data = envelope.get("dataMessage") if isinstance(envelope.get("dataMessage"), dict) else {}
            sender = str(envelope.get("source") or envelope.get("sourceNumber") or "")
            text = str(data.get("message") or "")
            if not sender or not text:
                continue
            timestamp = str(envelope.get("timestamp") or "")
            messages.append(
                IncomingMessage(
                    platform=self.platform,
                    message_id=timestamp,
                    chat_id=sender,
                    sender_id=sender,
                    text=text,
                    timestamp=timestamp,
                    raw=raw,
                )
            )
        return messages

    def send(self, message: OutgoingMessage) -> str:
        if not message.chat_id:
            raise ValueError("Signal recipient is required")
        return self.transport.send(message.chat_id, message.text)

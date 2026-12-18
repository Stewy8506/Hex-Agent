"""SimpleX gateway adapter built on the shared gateway SDK.

The transport models the simplex-chat daemon (WebSocket JSON commands out,
events in). The adapter normalizes ``newChatItems`` events and sends text with
the daemon's structured ``/_send <target> json [...]`` command.
"""

from __future__ import annotations

import json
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
class SimplexConfig:
    """SimpleX daemon settings."""

    ws_url: str = "ws://127.0.0.1:5225"

    @classmethod
    def from_env(cls) -> SimplexConfig:
        return cls(ws_url=os.getenv("SIMPLEX_WS_URL", "ws://127.0.0.1:5225"))


class SimplexTransport(Protocol):
    """simplex-chat daemon surface the adapter needs."""

    def send_command(self, command: str) -> str: ...

    def receive(self, timeout: float = 1.0) -> list[dict[str, Any]]: ...


def build_send_command(chat_id: str, text: str) -> str:
    """Structured send command addressing *chat_id* (``@contact`` or ``#group``)."""
    items = [{"msgContent": {"type": "text", "text": str(text)}}]
    return f"/_send {chat_id} json {json.dumps(items)}"


class SimplexBotGateway(GatewayAdapter):
    """Poll daemon events and reply over the same command channel."""

    platform = "simplex"

    def __init__(
        self,
        transport: SimplexTransport,
        *,
        config: SimplexConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or SimplexConfig()

    def poll(self) -> list[IncomingMessage]:
        messages: list[IncomingMessage] = []
        for event in self.transport.receive():
            if not isinstance(event, dict):
                continue
            response = event.get("resp") if isinstance(event.get("resp"), dict) else event
            if response.get("type") not in ("newChatItems", "newChatItem"):
                continue
            raw_items = response.get("chatItems")
            if not isinstance(raw_items, list):
                single = response.get("chatItem")
                raw_items = [single] if single else []
            for wrapper in raw_items:
                if not isinstance(wrapper, dict):
                    continue
                chat_item = wrapper.get("chatItem") if isinstance(wrapper.get("chatItem"), dict) else {}
                content = chat_item.get("content") if isinstance(chat_item.get("content"), dict) else {}
                text = str((content.get("msgContent") or {}).get("text") or "")
                chat_info = wrapper.get("chatInfo") if isinstance(wrapper.get("chatInfo"), dict) else {}
                contact = chat_info.get("contact") if isinstance(chat_info.get("contact"), dict) else {}
                group = chat_info.get("groupInfo") if isinstance(chat_info.get("groupInfo"), dict) else {}
                sender = str(contact.get("contactId") or group.get("groupId") or "")
                if not sender or not text:
                    continue
                meta = chat_item.get("meta") if isinstance(chat_item.get("meta"), dict) else {}
                messages.append(
                    IncomingMessage(
                        platform=self.platform,
                        message_id=str(meta.get("itemId") or ""),
                        chat_id=sender,
                        sender_id=sender,
                        text=text,
                        timestamp=str(meta.get("itemTs") or ""),
                        raw=wrapper,
                    )
                )
        return messages

    def send(self, message: OutgoingMessage) -> str:
        if not message.chat_id:
            raise ValueError("SimpleX chat id is required")
        return self.transport.send_command(build_send_command(message.chat_id, message.text))

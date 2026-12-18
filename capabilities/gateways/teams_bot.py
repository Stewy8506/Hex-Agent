"""Microsoft Teams gateway adapter built on the shared gateway SDK."""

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
class TeamsConfig:
    """Bot Framework settings."""

    service_url: str = ""
    access_token: str = ""

    @classmethod
    def from_env(cls) -> TeamsConfig:
        return cls(
            service_url=os.getenv("TEAMS_SERVICE_URL", ""),
            access_token=os.getenv("TEAMS_ACCESS_TOKEN", ""),
        )


class TeamsTransport(Protocol):
    """Bot Framework surface the adapter needs."""

    def send_activity(self, service_url: str, conversation_id: str, activity: dict[str, Any]) -> dict[str, Any]: ...


class HttpTeamsTransport:
    """Thin Bot Framework connector transport."""

    def __init__(self, access_token: str) -> None:
        if not access_token:
            raise ValueError("Teams access token is required")
        self.access_token = access_token

    def send_activity(self, service_url: str, conversation_id: str, activity: dict[str, Any]) -> dict[str, Any]:
        url = f"{service_url.rstrip('/')}/v3/conversations/{conversation_id}/activities"
        request = urllib.request.Request(
            url,
            data=json.dumps(activity).encode("utf-8"),
            headers={"Authorization": f"Bearer {self.access_token}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            body = response.read().decode("utf-8")
        return json.loads(body) if body else {}


class TeamsBotGateway(WebhookGatewayAdapter):
    """Receive Bot Framework activities and reply to their conversation."""

    platform = "teams"

    def __init__(
        self,
        transport: TeamsTransport,
        *,
        config: TeamsConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or TeamsConfig()

    def handle_activity(self, activity: dict[str, Any]) -> list[IncomingMessage]:
        """Normalize one Bot Framework activity."""
        if not isinstance(activity, dict) or activity.get("type") != "message":
            return []
        sender = str((activity.get("from") or {}).get("id") or "")
        conversation = str((activity.get("conversation") or {}).get("id") or "")
        text = str(activity.get("text") or "")
        if not sender or not text:
            return []
        return [
            IncomingMessage(
                platform=self.platform,
                message_id=str(activity.get("id") or ""),
                chat_id=conversation or sender,
                sender_id=sender,
                text=text,
                timestamp=str(activity.get("timestamp") or ""),
                raw=activity,
            )
        ]

    def dispatch_activity(self, activity: dict[str, Any]) -> int:
        return sum(1 for message in self.handle_activity(activity) if self.dispatch(message))

    def send(self, message: OutgoingMessage) -> str:
        data = self.transport.send_activity(
            self.config.service_url,
            message.chat_id,
            {"type": "message", "text": message.text},
        )
        return str(data.get("id") or "")

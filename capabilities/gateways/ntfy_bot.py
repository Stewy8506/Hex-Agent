"""ntfy gateway adapter built on the shared gateway SDK."""

from __future__ import annotations

import json
import logging
import urllib.parse
import urllib.request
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

REQUEST_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class NtfyConfig:
    """ntfy server settings."""

    base_url: str = "https://ntfy.sh"
    topic: str = ""
    token: str = ""

    @classmethod
    def from_env(cls) -> NtfyConfig:
        import os

        return cls(
            base_url=os.getenv("NTFY_BASE_URL", "https://ntfy.sh"),
            topic=os.getenv("NTFY_TOPIC", ""),
            token=os.getenv("NTFY_TOKEN", ""),
        )


class NtfyTransport(Protocol):
    """Minimal ntfy surface."""

    def publish(self, topic: str, text: str, title: str = "") -> dict[str, Any]: ...

    def poll(self, topic: str, since: str = "all") -> list[dict[str, Any]]: ...


class HttpNtfyTransport:
    """Thin ntfy HTTP transport (publish + JSON poll)."""

    def __init__(self, base_url: str, token: str = "") -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "text/plain"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def publish(self, topic: str, text: str, title: str = "") -> dict[str, Any]:
        headers = self._headers()
        if title:
            headers["Title"] = title
        request = urllib.request.Request(
            f"{self.base_url}/{urllib.parse.quote(topic)}",
            data=text.encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            body = response.read().decode("utf-8")
        return json.loads(body) if body.strip().startswith("{") else {}

    def poll(self, topic: str, since: str = "all") -> list[dict[str, Any]]:
        request = urllib.request.Request(
            f"{self.base_url}/{urllib.parse.quote(topic)}/json?poll=1&since={urllib.parse.quote(since)}",
            headers=self._headers(),
            method="GET",
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            body = response.read().decode("utf-8")
        events: list[dict[str, Any]] = []
        for line in body.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                logger.warning("Ignoring non-JSON ntfy line: %s", line[:80])
                continue
            if isinstance(event, dict):
                events.append(event)
        return events


class NtfyBotGateway(GatewayAdapter):
    """Poll an ntfy topic and publish replies to it."""

    platform = "ntfy"

    def __init__(
        self,
        transport: NtfyTransport,
        *,
        config: NtfyConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
        since: str = "all",
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or NtfyConfig()
        self.since = since
        self._seen: set[str] = set()

    def poll(self) -> list[IncomingMessage]:
        if not self.config.topic:
            return []
        messages: list[IncomingMessage] = []
        for event in self.transport.poll(self.config.topic, since=self.since):
            if event.get("event") != "message":
                continue
            event_id = str(event.get("id") or "")
            if not event_id or event_id in self._seen:
                continue
            self._seen.add(event_id)
            messages.append(
                IncomingMessage(
                    platform=self.platform,
                    message_id=event_id,
                    chat_id=str(event.get("topic") or self.config.topic),
                    sender_id=str(event.get("title") or event.get("topic") or "ntfy"),
                    text=str(event.get("message") or ""),
                    timestamp=str(event.get("time") or ""),
                    raw=event,
                )
            )
        return messages

    def send(self, message: OutgoingMessage) -> str:
        topic = message.chat_id or self.config.topic
        if not topic:
            raise ValueError("ntfy topic is required")
        data = self.transport.publish(topic, message.text)
        return str(data.get("id") or f"ntfy-{topic}")

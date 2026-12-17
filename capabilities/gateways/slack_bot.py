"""Slack gateway adapter built on the shared gateway SDK."""

from __future__ import annotations

import json
import logging
import os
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
class SlackConfig:
    """Slack adapter settings resolved from the environment."""

    bot_token: str = ""
    channel_id: str = ""
    base_url: str = "https://slack.com/api"

    @classmethod
    def from_env(cls) -> SlackConfig:
        return cls(
            bot_token=os.getenv("SLACK_BOT_TOKEN", ""),
            channel_id=os.getenv("SLACK_CHANNEL_ID", ""),
        )


class SlackTransport(Protocol):
    """Minimal Slack Web API surface the adapter needs."""

    def call_api(self, method: str, payload: dict[str, Any]) -> dict[str, Any]: ...


class HttpSlackTransport:
    """Thin Slack Web API transport (JSON over HTTPS)."""

    def __init__(self, bot_token: str, base_url: str = "https://slack.com/api") -> None:
        if not bot_token:
            raise ValueError("Slack bot token is required")
        self.bot_token = bot_token
        self.base_url = base_url.rstrip("/")

    def call_api(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            f"{self.base_url}/{method}",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.bot_token}",
                "Content-Type": "application/json; charset=utf-8",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            data = json.loads(response.read().decode("utf-8"))
        if not isinstance(data, dict) or not data.get("ok"):
            error = (data or {}).get("error", "unknown") if isinstance(data, dict) else "invalid response"
            raise RuntimeError(f"Slack API error for {method}: {error}")
        return data


def _ts_float(value: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


class SlackBotGateway(GatewayAdapter):
    """Poll a Slack channel and send replies through the Web API."""

    platform = "slack"

    def __init__(
        self,
        transport: SlackTransport,
        *,
        config: SlackConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or SlackConfig()
        self._last_ts = 0.0

    def poll(self) -> list[IncomingMessage]:
        """Fetch the newest channel messages, oldest first, once each."""
        if not self.config.channel_id:
            return []
        data = self.transport.call_api(
            "conversations.history", {"channel": self.config.channel_id, "limit": 50}
        )
        messages: list[IncomingMessage] = []
        raw_messages = data.get("messages")
        for raw in reversed(raw_messages if isinstance(raw_messages, list) else []):
            if not isinstance(raw, dict) or raw.get("subtype") or raw.get("bot_id"):
                continue
            timestamp = str(raw.get("ts") or "")
            if _ts_float(timestamp) <= self._last_ts:
                continue
            messages.append(
                IncomingMessage(
                    platform=self.platform,
                    message_id=timestamp,
                    chat_id=str(raw.get("channel") or self.config.channel_id),
                    sender_id=str(raw.get("user") or ""),
                    text=str(raw.get("text") or ""),
                    timestamp=timestamp,
                    raw=raw,
                )
            )
        for message in messages:
            self._last_ts = max(self._last_ts, _ts_float(message.timestamp))
        return messages

    def send(self, message: OutgoingMessage) -> str:
        channel = message.chat_id or self.config.channel_id
        if not channel:
            raise ValueError("Slack channel is required")
        payload: dict[str, Any] = {"channel": channel, "text": message.text}
        if message.reply_to:
            payload["thread_ts"] = message.reply_to
        data = self.transport.call_api("chat.postMessage", payload)
        nested = data.get("message") if isinstance(data.get("message"), dict) else {}
        return str(data.get("ts") or nested.get("ts") or "")

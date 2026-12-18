"""Mattermost gateway adapter built on the shared gateway SDK."""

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
class MattermostConfig:
    """Mattermost server settings."""

    base_url: str = "http://localhost:8065"
    token: str = ""
    channel_id: str = ""
    user_id: str = ""

    @classmethod
    def from_env(cls) -> MattermostConfig:
        return cls(
            base_url=os.getenv("MATTERMOST_URL", "http://localhost:8065"),
            token=os.getenv("MATTERMOST_TOKEN", ""),
            channel_id=os.getenv("MATTERMOST_CHANNEL_ID", ""),
            user_id=os.getenv("MATTERMOST_USER_ID", ""),
        )


class MattermostTransport(Protocol):
    """Minimal Mattermost REST surface."""

    def call(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]: ...


class HttpMattermostTransport:
    """Thin Mattermost REST transport."""

    def __init__(self, base_url: str, token: str) -> None:
        if not token:
            raise ValueError("Mattermost token is required")
        self.base_url = base_url.rstrip("/")
        self.token = token

    def call(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload).encode("utf-8") if payload is not None else None,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
            method=method,
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            body = response.read().decode("utf-8")
        return json.loads(body) if body else {}


class MattermostBotGateway(GatewayAdapter):
    """Poll one Mattermost channel and reply into it."""

    platform = "mattermost"

    def __init__(
        self,
        transport: MattermostTransport,
        *,
        config: MattermostConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or MattermostConfig()
        self._seen: set[str] = set()

    def poll(self) -> list[IncomingMessage]:
        channel = self.config.channel_id
        if not channel:
            return []
        data = self.transport.call("GET", f"/api/v4/channels/{channel}/posts?per_page=50")
        posts = data.get("posts") if isinstance(data.get("posts"), dict) else {}
        order = data.get("order") if isinstance(data.get("order"), list) else []
        messages: list[IncomingMessage] = []
        for post_id in reversed(order):
            post = posts.get(post_id) if isinstance(posts, dict) else None
            if not isinstance(post, dict) or post_id in self._seen:
                continue
            if str(post.get("user_id") or "") == self.config.user_id:
                continue
            self._seen.add(str(post_id))
            messages.append(
                IncomingMessage(
                    platform=self.platform,
                    message_id=str(post_id),
                    chat_id=str(post.get("channel_id") or channel),
                    sender_id=str(post.get("user_id") or ""),
                    text=str(post.get("message") or ""),
                    timestamp=str(post.get("create_at") or ""),
                    raw=post,
                )
            )
        return messages

    def send(self, message: OutgoingMessage) -> str:
        channel = message.chat_id or self.config.channel_id
        if not channel:
            raise ValueError("Mattermost channel is required")
        data = self.transport.call("POST", "/api/v4/posts", {"channel_id": channel, "message": message.text})
        return str(data.get("id") or "")

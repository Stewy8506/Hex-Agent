"""Raft gateway adapter built on the shared gateway SDK.

Raft delivers messages to a local bridge webhook and the agent replies through
the raft CLI; the transport abstracts both.
"""

from __future__ import annotations

import logging
import os
import subprocess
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

CLI_TIMEOUT_SECONDS = 60.0


@dataclass(frozen=True)
class RaftConfig:
    """Raft CLI settings."""

    cli_path: str = "raft"
    bridge_token: str = ""

    @classmethod
    def from_env(cls) -> RaftConfig:
        return cls(
            cli_path=os.getenv("RAFT_CLI_PATH", "raft"),
            bridge_token=os.getenv("RAFT_BRIDGE_TOKEN", ""),
        )


class RaftTransport(Protocol):
    """Raft delivery surface."""

    def deliver(self, chat_id: str, text: str, reply_to: str = "") -> str: ...


class CliRaftTransport:
    """raft CLI transport (argv only, never a shell)."""

    def __init__(self, cli_path: str = "raft") -> None:
        self.cli_path = cli_path

    def deliver(self, chat_id: str, text: str, reply_to: str = "") -> str:
        args = [self.cli_path, "messages", "send", "--chat", str(chat_id), "--content", "-"]
        if reply_to:
            args += ["--reply-to", str(reply_to)]
        completed = subprocess.run(
            args,
            input=text,
            capture_output=True,
            text=True,
            timeout=CLI_TIMEOUT_SECONDS,
            check=False,
        )
        if completed.returncode != 0:
            raise RuntimeError(
                f"raft CLI exited {completed.returncode}: {(completed.stderr or '').strip()[:200]}"
            )
        output = (completed.stdout or "").strip()
        return output.splitlines()[-1] if output else ""


class RaftBotGateway(WebhookGatewayAdapter):
    """Receive Raft bridge webhooks and deliver replies through the CLI."""

    platform = "raft"

    def __init__(
        self,
        transport: RaftTransport,
        *,
        config: RaftConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or RaftConfig()

    def handle_event(self, payload: dict[str, Any]) -> list[IncomingMessage]:
        """Normalize a Raft bridge wake payload."""
        sender = str(payload.get("sender") or payload.get("user_id") or payload.get("from") or "")
        text = str(payload.get("content") or payload.get("text") or payload.get("message") or "")
        chat = str(payload.get("chat_id") or payload.get("channel_id") or sender)
        if not sender or not text:
            return []
        return [
            IncomingMessage(
                platform=self.platform,
                message_id=str(payload.get("message_id") or payload.get("id") or ""),
                chat_id=chat,
                sender_id=sender,
                text=text,
                raw=dict(payload),
            )
        ]

    def dispatch_event(self, payload: dict[str, Any]) -> int:
        return sum(1 for message in self.handle_event(payload) if self.dispatch(message))

    def send(self, message: OutgoingMessage) -> str:
        return self.transport.deliver(message.chat_id, message.text, message.reply_to)

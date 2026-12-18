"""Buzz gateway adapter built on the shared gateway SDK.

Buzz is driven through the buzz CLI (block/buzz); the transport abstracts the
CLI so tests never spawn it.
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
class BuzzConfig:
    """Buzz CLI settings."""

    cli_path: str = "buzz"
    private_key: str = ""  # BUZZ_PRIVATE_KEY (nsec/hex): passed via env only, never logged

    @classmethod
    def from_env(cls) -> BuzzConfig:
        return cls(
            cli_path=os.getenv("BUZZ_CLI_PATH", "buzz"),
            private_key=os.getenv("BUZZ_PRIVATE_KEY", ""),
        )


class BuzzTransport(Protocol):
    """Buzz CLI surface the adapter needs."""

    def send_message(self, channel_id: str, text: str, reply_to: str = "") -> str: ...


class CliBuzzTransport:
    """buzz CLI transport (argv only, never a shell)."""

    def __init__(self, cli_path: str = "buzz", private_key: str = "") -> None:
        self.cli_path = cli_path
        self.private_key = private_key

    def send_message(self, channel_id: str, text: str, reply_to: str = "") -> str:
        args = [self.cli_path, "messages", "send", "--channel", str(channel_id), "--content", "-"]
        if reply_to:
            args += ["--reply-to", str(reply_to)]
        env = dict(os.environ)
        if self.private_key:
            env["BUZZ_PRIVATE_KEY"] = self.private_key
        completed = subprocess.run(
            args,
            input=text,
            capture_output=True,
            text=True,
            timeout=CLI_TIMEOUT_SECONDS,
            env=env,
            check=False,
        )
        if completed.returncode != 0:
            raise RuntimeError(
                f"buzz CLI exited {completed.returncode}: {(completed.stderr or '').strip()[:200]}"
            )
        output = (completed.stdout or "").strip()
        return output.splitlines()[-1] if output else ""


class BuzzBotGateway(WebhookGatewayAdapter):
    """Receive Buzz events and reply through the CLI."""

    platform = "buzz"

    def __init__(
        self,
        transport: BuzzTransport,
        *,
        config: BuzzConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or BuzzConfig()

    def handle_event(self, payload: dict[str, Any]) -> list[IncomingMessage]:
        """Normalize a Buzz event payload."""
        sender = str(payload.get("author") or payload.get("sender") or payload.get("pubkey") or "")
        text = str(payload.get("content") or payload.get("text") or "")
        channel = str(payload.get("channel_id") or payload.get("channel") or sender)
        if not sender or not text:
            return []
        return [
            IncomingMessage(
                platform=self.platform,
                message_id=str(payload.get("event_id") or payload.get("id") or ""),
                chat_id=channel,
                sender_id=sender,
                text=text,
                raw=dict(payload),
            )
        ]

    def dispatch_event(self, payload: dict[str, Any]) -> int:
        return sum(1 for message in self.handle_event(payload) if self.dispatch(message))

    def send(self, message: OutgoingMessage) -> str:
        return self.transport.send_message(message.chat_id, message.text, message.reply_to)

"""IRC gateway adapter built on the shared gateway SDK."""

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
class IRCConfig:
    """IRC connection settings."""

    server: str = "irc.libera.chat"
    port: int = 6697
    nick: str = "hex"
    channel: str = ""
    use_tls: bool = True

    @classmethod
    def from_env(cls) -> IRCConfig:
        return cls(
            server=os.getenv("IRC_SERVER", "irc.libera.chat"),
            port=int(os.getenv("IRC_PORT", "6697")),
            nick=os.getenv("IRC_NICK", "hex"),
            channel=os.getenv("IRC_CHANNEL", ""),
            use_tls=os.getenv("IRC_TLS", "1").strip().lower() in ("1", "true", "yes", "on"),
        )


class IRCTransport(Protocol):
    """Line-oriented IRC transport."""

    def connect(self, server: str, port: int, nick: str, use_tls: bool) -> None: ...

    def send_line(self, line: str) -> None: ...

    def read_line(self, timeout: float = 1.0) -> str | None: ...


def parse_privmsg(line: str) -> dict[str, str] | None:
    """Parse ``:nick!user@host PRIVMSG #chan :text`` into its parts."""
    if not line.startswith(":") or " PRIVMSG " not in line:
        return None
    prefix, rest = line[1:].split(" PRIVMSG ", 1)
    nick = prefix.split("!", 1)[0]
    if " :" not in rest:
        return None
    channel, text = rest.split(" :", 1)
    return {"nick": nick, "channel": channel.strip(), "text": text}


class IRCBotGateway(GatewayAdapter):
    """Poll an IRC channel and reply over the same connection."""

    platform = "irc"

    def __init__(
        self,
        transport: IRCTransport,
        *,
        config: IRCConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or IRCConfig()
        self._connected = False

    def connect(self) -> None:
        self.transport.connect(self.config.server, self.config.port, self.config.nick, self.config.use_tls)
        self._connected = True

    def poll(self) -> list[IncomingMessage]:
        if not self._connected:
            self.connect()
        messages: list[IncomingMessage] = []
        while True:
            line = self.transport.read_line(timeout=0.2)
            if line is None:
                break
            parsed = parse_privmsg(line)
            if parsed is None or parsed["nick"] == self.config.nick:
                continue
            messages.append(
                IncomingMessage(
                    platform=self.platform,
                    message_id=f"irc-{parsed['channel']}-{len(messages)}",
                    chat_id=parsed["channel"],
                    sender_id=parsed["nick"],
                    text=parsed["text"],
                    raw=parsed,
                )
            )
        return messages

    def send(self, message: OutgoingMessage) -> str:
        target = message.chat_id or self.config.channel
        if not target:
            raise ValueError("IRC channel is required")
        self.transport.send_line(f"PRIVMSG {target} :{message.text}")
        return f"irc-{target}"

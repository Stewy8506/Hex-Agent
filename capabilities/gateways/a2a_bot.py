"""A2A (Agent-to-Agent) gateway adapter built on the shared gateway SDK."""

from __future__ import annotations

import json
import logging
import os
import urllib.request
import uuid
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

REQUEST_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True)
class A2AConfig:
    """A2A peer settings (the agent card URL or an explicit JSON-RPC endpoint)."""

    base_url: str = ""
    rpc_url: str = ""
    context_id: str = ""

    @classmethod
    def from_env(cls) -> A2AConfig:
        return cls(
            base_url=os.getenv("A2A_BASE_URL", ""),
            rpc_url=os.getenv("A2A_RPC_URL", ""),
            context_id=os.getenv("A2A_CONTEXT_ID", ""),
        )


class A2ATransport(Protocol):
    """A2A JSON-RPC surface."""

    def send_rpc(self, url: str, body: dict[str, Any]) -> dict[str, Any]: ...


class HttpA2ATransport:
    """Thin A2A JSON-RPC transport."""

    def send_rpc(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        if not url:
            raise ValueError("A2A endpoint URL is required")
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            payload = response.read().decode("utf-8")
        return json.loads(payload) if payload else {}


def text_message(text: str, context_id: str = "") -> dict[str, Any]:
    """Build an A2A v1 user message with one text part."""
    message: dict[str, Any] = {
        "role": "user",
        "parts": [{"kind": "text", "text": str(text)}],
    }
    if context_id:
        message["contextId"] = context_id
    return message


def extract_texts(payload: dict[str, Any]) -> list[str]:
    """Text parts from an A2A task result (artifacts plus status message)."""
    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, dict):
        result = payload if isinstance(payload, dict) else {}
    texts: list[str] = []
    for artifact in result.get("artifacts") or []:
        if not isinstance(artifact, dict):
            continue
        for part in artifact.get("parts") or []:
            if isinstance(part, dict) and part.get("kind") == "text" and part.get("text"):
                texts.append(str(part["text"]))
    status = result.get("status") if isinstance(result.get("status"), dict) else {}
    message = status.get("message")
    if isinstance(message, dict):
        for part in message.get("parts") or []:
            if isinstance(part, dict) and part.get("kind") == "text" and part.get("text"):
                texts.append(str(part["text"]))
    return texts


class A2ABotGateway(WebhookGatewayAdapter):
    """Call A2A peers and normalize their task events."""

    platform = "a2a"

    def __init__(
        self,
        transport: A2ATransport,
        *,
        config: A2AConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or A2AConfig()
        self.last_reply: list[str] = []

    def handle_event(self, payload: dict[str, Any]) -> list[IncomingMessage]:
        """Normalize an A2A result into incoming messages (sender = context id)."""
        result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
        context_id = str(result.get("contextId") or self.config.context_id or "a2a-peer")
        task_id = str(result.get("id") or "")
        return [
            IncomingMessage(
                platform=self.platform,
                message_id=f"{task_id}:{index}",
                chat_id=context_id,
                sender_id=context_id,
                text=text,
                raw=result,
            )
            for index, text in enumerate(extract_texts(payload))
        ]

    def send(self, message: OutgoingMessage) -> str:
        """Send a message to the peer; the reply texts are kept in ``last_reply``."""
        url = self.config.rpc_url or self.config.base_url
        body = {
            "jsonrpc": "2.0",
            "id": f"hex-{uuid.uuid4().hex[:12]}",
            "method": "SendMessage",
            "params": {"message": text_message(message.text, self.config.context_id)},
        }
        data = self.transport.send_rpc(url, body)
        self.last_reply = extract_texts(data)
        result = data.get("result") if isinstance(data, dict) else None
        return str((result or {}).get("id") or "") if isinstance(result, dict) else ""

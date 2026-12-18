"""Photon gateway adapter built on the shared gateway SDK.

Photon is served by a local Spectrum sidecar on loopback: inbound events arrive
as NDJSON from ``GET /inbound`` and outbound messages are POSTed to ``/send``.
The transport abstracts the sidecar; the upstream Photon authentication lives
in the sidecar, not in this adapter.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
import urllib.error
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

SIDECAR_DEFAULT_HOST = "127.0.0.1"
SIDECAR_DEFAULT_PORT = 8789
# The sidecar's own contract (it is the Spectrum bridge shipped with Hermes).
SIDECAR_TOKEN_HEADER = "X-Hermes-Sidecar-Token"
MAX_MESSAGE_LENGTH = 8000
REQUEST_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class PhotonConfig:
    """Photon sidecar settings."""

    host: str = SIDECAR_DEFAULT_HOST
    port: int = SIDECAR_DEFAULT_PORT
    token: str = ""
    space_id: str = ""

    @classmethod
    def from_env(cls) -> PhotonConfig:
        return cls(
            host=os.getenv("PHOTON_SIDECAR_HOST", SIDECAR_DEFAULT_HOST),
            port=int(os.getenv("PHOTON_SIDECAR_PORT", str(SIDECAR_DEFAULT_PORT))),
            token=os.getenv("PHOTON_SIDECAR_TOKEN", ""),
            space_id=os.getenv("PHOTON_SPACE_ID", ""),
        )


class PhotonTransport(Protocol):
    """Sidecar surface the adapter needs."""

    def post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]: ...

    def read_inbound(self, timeout: float = 1.0) -> list[dict[str, Any]]: ...


class HttpPhotonTransport:
    """Loopback HTTP transport with a background NDJSON inbound reader."""

    def __init__(self, host: str = SIDECAR_DEFAULT_HOST, port: int = SIDECAR_DEFAULT_PORT, token: str = "") -> None:
        self.base_url = f"http://{host}:{int(port)}"
        self.token = token
        self._events: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1000)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def _headers(self) -> dict[str, str]:
        return {SIDECAR_TOKEN_HEADER: self.token} if self.token else {}

    def post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", **self._headers()},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            body = response.read().decode("utf-8")
        return json.loads(body) if body else {}

    def _read_loop(self) -> None:
        while not self._stop.is_set():
            request = urllib.request.Request(
                f"{self.base_url}/inbound", headers=self._headers(), method="GET"
            )
            try:
                with urllib.request.urlopen(request, timeout=5.0) as response:
                    for raw in response:
                        if self._stop.is_set():
                            return
                        line = raw.decode("utf-8", "replace").strip()
                        if not line:
                            continue
                        try:
                            event = json.loads(line)
                        except json.JSONDecodeError:
                            logger.warning("Ignoring non-JSON Photon inbound line: %s", line[:80])
                            continue
                        try:
                            self._events.put_nowait(event)
                        except queue.Full:
                            logger.warning("Photon inbound queue is full; dropping an event")
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                logger.debug("Photon inbound stream dropped (%s); retrying", exc)
                self._stop.wait(1.0)
            else:
                # The sidecar closed the stream cleanly: reconnect after a pause.
                self._stop.wait(0.2)

    def read_inbound(self, timeout: float = 1.0) -> list[dict[str, Any]]:
        if self._thread is None:
            self._thread = threading.Thread(target=self._read_loop, name="photon-inbound", daemon=True)
            self._thread.start()
        events: list[dict[str, Any]] = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                events.append(self._events.get_nowait())
            except queue.Empty:
                break
        return events

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None


class PhotonBotGateway(GatewayAdapter):
    """Poll sidecar inbound events and send replies through the sidecar."""

    platform = "photon"

    def __init__(
        self,
        transport: PhotonTransport,
        *,
        config: PhotonConfig | None = None,
        pairing: PairingStore | None = None,
        ledger: DeliveryLedger | None = None,
        on_message: Any | None = None,
    ) -> None:
        super().__init__(transport, pairing=pairing, ledger=ledger, on_message=on_message)
        self.config = config or PhotonConfig()

    def normalize_event(self, event: dict[str, Any]) -> list[IncomingMessage]:
        """Normalize one sidecar inbound event."""
        space = event.get("space") if isinstance(event.get("space"), dict) else {}
        sender = event.get("sender") if isinstance(event.get("sender"), dict) else {}
        content = event.get("content") if isinstance(event.get("content"), dict) else {}
        space_id = str(space.get("id") or "")
        if not space_id:
            return []
        sender_id = str(sender.get("id") or space.get("phone") or space_id)
        if content.get("type") == "reply" and isinstance(content.get("content"), dict):
            content = content["content"]
        content_type = content.get("type")
        if content_type == "text":
            text = str(content.get("text") or "")
        elif content_type == "attachment":
            text = f"[attachment] {content.get('name') or content.get('mimeType') or ''}".strip()
        elif content_type == "voice":
            text = "[voice message]"
        else:
            text = str(content.get("text") or f"[{content_type or 'unknown'} message]")
        if not text:
            return []
        return [
            IncomingMessage(
                platform=self.platform,
                message_id=str(event.get("messageId") or ""),
                chat_id=space_id,
                sender_id=sender_id,
                text=text,
                timestamp=str(event.get("timestamp") or ""),
                raw=event,
            )
        ]

    def poll(self) -> list[IncomingMessage]:
        messages: list[IncomingMessage] = []
        for event in self.transport.read_inbound():
            if isinstance(event, dict):
                messages.extend(self.normalize_event(event))
        return messages

    def send(self, message: OutgoingMessage) -> str:
        space_id = message.chat_id or self.config.space_id
        if not space_id:
            raise ValueError("Photon space id is required")
        data = self.transport.post(
            "/send",
            {"spaceId": space_id, "text": message.text[:MAX_MESSAGE_LENGTH], "format": "markdown"},
        )
        return str(data.get("messageId") or data.get("id") or "")

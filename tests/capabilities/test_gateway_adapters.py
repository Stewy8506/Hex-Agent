"""Contract and normalization tests for the messaging matrix adapters."""

from __future__ import annotations

import importlib
import unittest
from pathlib import Path

from harness_core.capabilities.gateways.irc_bot import IRCBotGateway, IRCConfig, parse_privmsg
from harness_core.capabilities.gateways.matrix_bot import MatrixBotGateway, MatrixConfig
from harness_core.capabilities.gateways.mattermost_bot import MattermostBotGateway, MattermostConfig
from harness_core.capabilities.gateways.ntfy_bot import NtfyBotGateway, NtfyConfig
from harness_core.capabilities.gateways.sdk import DeliveryLedger, GatewayAdapter, PairingStore
from harness_core.capabilities.gateways.signal_bot import SignalBotGateway, SignalConfig
from harness_core.capabilities.gateways.whatsapp_cloud_bot import (
    WhatsAppCloudBotGateway,
    WhatsAppCloudConfig,
)

from tests.capabilities.gateway_contract import run_gateway_contract


class FakeIRCTransport:
    def __init__(self, lines: list[str] | None = None) -> None:
        self.lines = list(lines or [])
        self.connected: tuple | None = None
        self.sent: list[str] = []

    def connect(self, server: str, port: int, nick: str, use_tls: bool) -> None:
        self.connected = (server, port, nick, use_tls)

    def send_line(self, line: str) -> None:
        self.sent.append(line)

    def read_line(self, timeout: float = 1.0) -> str | None:
        return self.lines.pop(0) if self.lines else None


class FakeMatrixTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []
        self.messages = [
            {"event_id": "$e2", "sender": "@alice:x", "type": "m.room.message", "room_id": "!r:server", "content": {"body": "second"}, "origin_server_ts": 2000},
            {"event_id": "$e1", "sender": "@alice:x", "type": "m.room.message", "room_id": "!r:server", "content": {"body": "first"}, "origin_server_ts": 1000},
        ]

    def call(self, method: str, path: str, payload: dict | None = None) -> dict:
        self.calls.append((method, path, payload))
        if method == "GET":
            return {"chunk": list(self.messages)}
        return {"event_id": "$sent"}


class FakeWhatsAppTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []

    def send_message(self, phone_number_id: str, payload: dict) -> dict:
        self.sent.append((phone_number_id, payload))
        return {"messages": [{"id": "wamid.1"}]}


class FakeSignalTransport:
    def __init__(self) -> None:
        self.inbox = [
            {"envelope": {"source": "+1555", "timestamp": 123, "dataMessage": {"message": "hi"}}}
        ]
        self.sent: list[tuple[str, str]] = []

    def receive(self, timeout: float = 1.0) -> list[dict]:
        items, self.inbox = self.inbox, []
        return items

    def send(self, recipient: str, text: str) -> str:
        self.sent.append((recipient, text))
        return "ts-1"


class FakeMattermostTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []
        self.posts = {"p1": {"id": "p1", "user_id": "u1", "channel_id": "c1", "message": "hello", "create_at": 1}}

    def call(self, method: str, path: str, payload: dict | None = None) -> dict:
        self.calls.append((method, path, payload))
        if method == "GET":
            return {"order": ["p1"], "posts": self.posts}
        return {"id": "p2"}


class FakeNtfyTransport:
    def __init__(self) -> None:
        self.events = [{"id": "n1", "event": "message", "topic": "hex", "title": "alice", "message": "hi", "time": 1}]
        self.published: list[tuple[str, str]] = []

    def poll(self, topic: str, since: str = "all") -> list[dict]:
        return list(self.events)

    def publish(self, topic: str, text: str, title: str = "") -> dict:
        self.published.append((topic, text))
        return {"id": "np1"}


def _pairing(tmp_path: Path) -> PairingStore:
    return PairingStore(tmp_path / "pairing.json")


def _ledger(tmp_path: Path) -> DeliveryLedger:
    return DeliveryLedger(tmp_path / "delivery.db")


class TestIRCAdapter(unittest.TestCase):
    def test_parse_privmsg(self) -> None:
        parsed = parse_privmsg(":alice!u@h PRIVMSG #hex :hello world")
        self.assertEqual(parsed, {"nick": "alice", "channel": "#hex", "text": "hello world"})
        self.assertIsNone(parse_privmsg("PING :server"))
        self.assertIsNone(parse_privmsg(":alice!u@h JOIN #hex"))

    def test_contract(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            transport = FakeIRCTransport([":alice!u@h PRIVMSG #hex :hi", ":hex!u@h PRIVMSG #hex :own"])
            adapter = IRCBotGateway(transport, config=IRCConfig(channel="#hex"), pairing=_pairing(tmp_path), ledger=_ledger(tmp_path))
            summary = run_gateway_contract(adapter, paired_sender="alice", chat_id="#hex", text="reply")
            self.assertEqual(summary["remote_id"], "irc-#hex")
            self.assertEqual(transport.sent, ["PRIVMSG #hex :reply"])
            self.assertEqual(transport.connected[0], "irc.libera.chat")


class TestMatrixAdapter(unittest.TestCase):
    def test_contract_and_dedupe(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            transport = FakeMatrixTransport()
            adapter = MatrixBotGateway(transport, config=MatrixConfig(room_id="!r:server"), pairing=_pairing(tmp_path), ledger=_ledger(tmp_path))
            summary = run_gateway_contract(adapter, paired_sender="@alice:x", chat_id="!r:server", text="reply")
            self.assertEqual(summary["remote_id"], "$sent")
            self.assertEqual([m.text for m in adapter.poll()], [])
            send_call = [c for c in transport.calls if c[0] == "PUT"][0]
            self.assertIn("/send/m.room.message/", send_call[1])


class TestWhatsAppCloudAdapter(unittest.TestCase):
    def test_webhook_and_send(self) -> None:
        import tempfile

        payload = {
            "entry": [
                {"changes": [{"value": {"messages": [
                    {"from": "15551234567", "id": "wamid.1", "timestamp": "1", "text": {"body": "hello"}}
                ]}}]}
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            transport = FakeWhatsAppTransport()
            adapter = WhatsAppCloudBotGateway(transport, config=WhatsAppCloudConfig(phone_number_id="pn1"), pairing=_pairing(tmp_path), ledger=_ledger(tmp_path))
            self.assertEqual(adapter.poll(), [])
            received: list = []
            adapter.on_message = received.append
            self.assertEqual(adapter.dispatch_webhook(payload), 0)  # unpaired
            adapter.pairing.pair("whatsapp_cloud", "15551234567")
            self.assertEqual(adapter.dispatch_webhook(payload), 1)
            self.assertEqual(received[0].text, "hello")
            summary = run_gateway_contract(adapter, paired_sender="15551234567", chat_id="15551234567", text="reply")
            self.assertEqual(summary["remote_id"], "wamid.1")
            self.assertEqual(transport.sent[0][1]["text"], {"body": "reply"})


class TestSignalAdapter(unittest.TestCase):
    def test_contract(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            transport = FakeSignalTransport()
            adapter = SignalBotGateway(transport, config=SignalConfig(account="+1555"), pairing=_pairing(tmp_path), ledger=_ledger(tmp_path))
            summary = run_gateway_contract(adapter, paired_sender="+1555", chat_id="+1555", text="reply")
            self.assertEqual(summary["remote_id"], "ts-1")
            self.assertEqual(transport.sent, [("+1555", "reply")])


class TestMattermostAdapter(unittest.TestCase):
    def test_contract(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            transport = FakeMattermostTransport()
            adapter = MattermostBotGateway(transport, config=MattermostConfig(channel_id="c1"), pairing=_pairing(tmp_path), ledger=_ledger(tmp_path))
            summary = run_gateway_contract(adapter, paired_sender="u1", chat_id="c1", text="reply")
            self.assertEqual(summary["remote_id"], "p2")


class TestNtfyAdapter(unittest.TestCase):
    def test_contract(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            transport = FakeNtfyTransport()
            adapter = NtfyBotGateway(transport, config=NtfyConfig(topic="hex"), pairing=_pairing(tmp_path), ledger=_ledger(tmp_path))
            summary = run_gateway_contract(adapter, paired_sender="alice", chat_id="hex", text="reply")
            self.assertEqual(summary["remote_id"], "np1")
            self.assertEqual(transport.published, [("hex", "reply")])


ADAPTER_MODULES = [
    "slack_bot",
    "email_bot",
    "irc_bot",
    "matrix_bot",
    "whatsapp_cloud_bot",
    "signal_bot",
    "mattermost_bot",
    "ntfy_bot",
]


class TestRoster(unittest.TestCase):
    def test_every_adapter_module_exposes_a_gateway(self) -> None:
        for name in ADAPTER_MODULES:
            module = importlib.import_module(f"harness_core.capabilities.gateways.{name}")
            gateways = [
                value
                for value in vars(module).values()
                if isinstance(value, type) and issubclass(value, GatewayAdapter) and value is not GatewayAdapter
            ]
            self.assertTrue(gateways, f"{name} exposes no GatewayAdapter subclass")

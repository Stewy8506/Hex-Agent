"""Contract and normalization tests for the messaging matrix adapters."""

from __future__ import annotations

import importlib
import unittest
from pathlib import Path

from harness_core.capabilities.gateways.irc_bot import IRCBotGateway, IRCConfig, parse_privmsg
from harness_core.capabilities.gateways.matrix_bot import MatrixBotGateway, MatrixConfig
from harness_core.capabilities.gateways.mattermost_bot import MattermostBotGateway, MattermostConfig
from harness_core.capabilities.gateways.ntfy_bot import NtfyBotGateway, NtfyConfig
from harness_core.capabilities.gateways.sdk import (
    DeliveryLedger,
    GatewayAdapter,
    OutgoingMessage,
    PairingStore,
)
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


class FakeGoogleChatTransport:
    def __init__(self) -> None:
        self.posted: list[tuple[str, str]] = []

    def post_message(self, webhook_url: str, text: str) -> dict:
        self.posted.append((webhook_url, text))
        return {"name": "spaces/1/messages/2"}


class FakeTeamsTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, dict]] = []

    def send_activity(self, service_url: str, conversation_id: str, activity: dict) -> dict:
        self.sent.append((service_url, conversation_id, activity))
        return {"id": "act-1"}


class FakeFeishuTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send_text(self, chat_id: str, text: str) -> dict:
        self.sent.append((chat_id, text))
        return {"data": {"message_id": "om_1"}}


class FakeLineTransport:
    def __init__(self) -> None:
        self.pushed: list[tuple[str, str]] = []

    def push_text(self, user_id: str, text: str) -> dict:
        self.pushed.append((user_id, text))
        return {"sentMessages": [{"id": "m1"}]}


class FakeSMSTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    def send_sms(self, from_number: str, to_number: str, body: str) -> dict:
        self.sent.append((from_number, to_number, body))
        return {"sid": "SM1"}


class FakeDingTalkTransport:
    def __init__(self) -> None:
        self.posted: list[tuple[str, str]] = []

    def post_text(self, webhook_url: str, text: str) -> dict:
        self.posted.append((webhook_url, text))
        return {"errmsg": "ok"}


class FakeWeComTransport(FakeDingTalkTransport):
    pass


class FakeWeixinTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send_text(self, open_id: str, text: str) -> dict:
        self.sent.append((open_id, text))
        return {"msgid": 1}


class FakeQQTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send_message(self, channel_id: str, text: str) -> dict:
        self.sent.append((channel_id, text))
        return {"id": "qq-1"}


class TestBatchB4B5Adapters(unittest.TestCase):
    """Inbound normalization and outbound payloads for the B4/B5 adapters."""

    def _tmp(self):
        import tempfile

        return tempfile.TemporaryDirectory()

    def test_google_chat(self) -> None:
        from harness_core.capabilities.gateways.google_chat_bot import GoogleChatBotGateway, GoogleChatConfig

        transport = FakeGoogleChatTransport()
        with self._tmp() as tmp:
            adapter = GoogleChatBotGateway(transport, config=GoogleChatConfig(webhook_url="https://chat.example/hook"), pairing=_pairing(Path(tmp)), ledger=_ledger(Path(tmp)))
            event = {"message": {"name": "spaces/1/messages/1", "text": "hello", "sender": {"name": "users/1"}}}
            received: list = []
            adapter.on_message = received.append
            self.assertEqual(adapter.dispatch_event(event), 0)  # unpaired
            adapter.pairing.pair("google_chat", "users/1")
            self.assertEqual(adapter.dispatch_event(event), 1)
            self.assertEqual(received[0].text, "hello")
            self.assertEqual(adapter.send(received[0]), "spaces/1/messages/2")
            self.assertEqual(transport.posted, [("https://chat.example/hook", "hello")])

    def test_teams(self) -> None:
        from harness_core.capabilities.gateways.teams_bot import TeamsBotGateway, TeamsConfig

        transport = FakeTeamsTransport()
        with self._tmp() as tmp:
            adapter = TeamsBotGateway(transport, config=TeamsConfig(service_url="https://smba.example"), pairing=_pairing(Path(tmp)), ledger=_ledger(Path(tmp)))
            activity = {"type": "message", "id": "a1", "text": "hi", "from": {"id": "u1"}, "conversation": {"id": "c1"}}
            received: list = []
            adapter.on_message = received.append
            adapter.pairing.pair("teams", "u1")
            self.assertEqual(adapter.dispatch_activity(activity), 1)
            adapter.send(received[0])
            self.assertEqual(transport.sent[0][:2], ("https://smba.example", "c1"))
            self.assertEqual(transport.sent[0][2]["text"], "hi")

    def test_feishu(self) -> None:
        from harness_core.capabilities.gateways.feishu_bot import FeishuBotGateway, FeishuConfig

        transport = FakeFeishuTransport()
        with self._tmp() as tmp:
            adapter = FeishuBotGateway(transport, config=FeishuConfig(chat_id="oc_1"), pairing=_pairing(Path(tmp)), ledger=_ledger(Path(tmp)))
            payload = {"event": {"message": {"message_id": "om_1", "chat_id": "oc_1", "content": "{\"text\": \"hola\"}"}, "sender": {"sender_id": {"open_id": "ou_1"}}}}
            received: list = []
            adapter.on_message = received.append
            adapter.pairing.pair("feishu", "ou_1")
            self.assertEqual(adapter.dispatch_event(payload), 1)
            self.assertEqual(received[0].text, "hola")
            self.assertEqual(adapter.send(received[0]), "om_1")
            self.assertEqual(transport.sent, [("oc_1", "hola")])

    def test_line(self) -> None:
        from harness_core.capabilities.gateways.line_bot import LineBotGateway, LineConfig

        transport = FakeLineTransport()
        with self._tmp() as tmp:
            adapter = LineBotGateway(transport, config=LineConfig(user_id="U1"), pairing=_pairing(Path(tmp)), ledger=_ledger(Path(tmp)))
            payload = {"events": [{"type": "message", "timestamp": 1, "source": {"userId": "U1"}, "message": {"type": "text", "id": "m1", "text": "hey"}}]}
            received: list = []
            adapter.on_message = received.append
            adapter.pairing.pair("line", "U1")
            self.assertEqual(adapter.dispatch_event(payload), 1)
            self.assertEqual(adapter.send(received[0]), "m1")
            self.assertEqual(transport.pushed, [("U1", "hey")])

    def test_sms(self) -> None:
        from harness_core.capabilities.gateways.sms_bot import SMSBotGateway, SMSConfig

        transport = FakeSMSTransport()
        with self._tmp() as tmp:
            adapter = SMSBotGateway(transport, config=SMSConfig(from_number="+111", to_number="+222"), pairing=_pairing(Path(tmp)), ledger=_ledger(Path(tmp)))
            form = {"From": "+1555", "Body": "text me", "MessageSid": "SM1"}
            received: list = []
            adapter.on_message = received.append
            adapter.pairing.pair("sms", "+1555")
            self.assertEqual(adapter.dispatch_webhook(form), 1)
            self.assertEqual(adapter.send(received[0]), "SM1")
            self.assertEqual(transport.sent, [("+111", "+1555", "text me")])

    def test_dingtalk_and_wecom(self) -> None:
        from harness_core.capabilities.gateways.dingtalk_bot import DingTalkBotGateway, DingTalkConfig
        from harness_core.capabilities.gateways.wecom_bot import WeComBotGateway, WeComConfig

        for gateway_cls, config, transport, platform, payload in (
            (DingTalkBotGateway, DingTalkConfig(webhook_url="https://oapi.example"), FakeDingTalkTransport(), "dingtalk",
             {"text": {"content": "hi"}, "senderId": "user-1", "msgId": "m1"}),
            (WeComBotGateway, WeComConfig(webhook_url="https://qyapi.example"), FakeWeComTransport(), "wecom",
             {"Content": "hi", "FromUserName": "user-1", "MsgId": "m1"}),
        ):
            with self._tmp() as tmp:
                adapter = gateway_cls(transport, config=config, pairing=_pairing(Path(tmp)), ledger=_ledger(Path(tmp)))
                received: list = []
                adapter.on_message = received.append
                adapter.pairing.pair(platform, "user-1")
                self.assertEqual(adapter.dispatch_event(payload), 1)
                adapter.send(received[0])
                self.assertEqual(transport.posted, [(config.webhook_url, "hi")])

    def test_weixin(self) -> None:
        from harness_core.capabilities.gateways.weixin_bot import WeixinBotGateway, WeixinConfig

        transport = FakeWeixinTransport()
        with self._tmp() as tmp:
            adapter = WeixinBotGateway(transport, config=WeixinConfig(open_id="o1"), pairing=_pairing(Path(tmp)), ledger=_ledger(Path(tmp)))
            received: list = []
            adapter.on_message = received.append
            adapter.pairing.pair("weixin", "from-1")
            self.assertEqual(adapter.dispatch_event({"Content": "hi", "FromUserName": "from-1"}), 1)
            adapter.send(received[0])
            self.assertEqual(transport.sent, [("from-1", "hi")])

    def test_qq(self) -> None:
        from harness_core.capabilities.gateways.qq_bot import QQBotGateway

        transport = FakeQQTransport()
        with self._tmp() as tmp:
            adapter = QQBotGateway(transport, pairing=_pairing(Path(tmp)), ledger=_ledger(Path(tmp)))
            received: list = []
            adapter.on_message = received.append
            adapter.pairing.pair("qq", "author-1")
            self.assertEqual(adapter.dispatch_event({"d": {"id": "m1", "content": "hi", "author": {"id": "author-1"}, "channel_id": "c1"}}), 1)
            self.assertEqual(adapter.send(received[0]), "qq-1")
            self.assertEqual(transport.sent, [("c1", "hi")])


ADAPTER_MODULES.extend(
    [
        "google_chat_bot",
        "teams_bot",
        "feishu_bot",
        "line_bot",
        "sms_bot",
        "dingtalk_bot",
        "wecom_bot",
        "weixin_bot",
        "qq_bot",
    ]
)


class FakeA2ATransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.response = {
            "result": {
                "id": "task-1",
                "contextId": "ctx-1",
                "artifacts": [{"parts": [{"kind": "text", "text": "answer"}]}],
            }
        }

    def send_rpc(self, url: str, body: dict) -> dict:
        self.calls.append((url, body))
        return self.response


class FakeBlueBubblesTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def post_text(self, chat_guid: str, text: str) -> dict:
        self.sent.append((chat_guid, text))
        return {"data": {"guid": "msg-1"}}


class FakeSimplexTransport:
    def __init__(self) -> None:
        self.events = [
            {
                "resp": {
                    "type": "newChatItems",
                    "chatItems": [
                        {
                            "chatInfo": {"contact": {"contactId": 7}},
                            "chatItem": {"meta": {"itemId": 1}, "content": {"msgContent": {"text": "hello"}}},
                        }
                    ],
                }
            }
        ]
        self.commands: list[str] = []

    def send_command(self, command: str) -> str:
        self.commands.append(command)
        return command

    def receive(self, timeout: float = 1.0) -> list[dict]:
        items, self.events = self.events, []
        return items


class TestBatchB6Adapters(unittest.TestCase):
    def _tmp(self):
        import tempfile

        return tempfile.TemporaryDirectory()

    def test_a2a(self) -> None:
        from harness_core.capabilities.gateways.a2a_bot import A2ABotGateway, A2AConfig

        transport = FakeA2ATransport()
        with self._tmp() as tmp:
            adapter = A2ABotGateway(transport, config=A2AConfig(base_url="https://peer.example", context_id="ctx-1"), pairing=_pairing(Path(tmp)), ledger=_ledger(Path(tmp)))
            from harness_core.capabilities.gateways.sdk import OutgoingMessage

            adapter.pairing.pair("a2a", "ctx-1")
            payload = {"result": {"id": "task-1", "contextId": "ctx-1", "artifacts": [{"parts": [{"kind": "text", "text": "answer"}]}]}}
            self.assertEqual(len(adapter.handle_event(payload)), 1)
            self.assertEqual(adapter.handle_event(payload)[0].text, "answer")
            remote = adapter.send(OutgoingMessage(platform="a2a", chat_id="ctx-1", text="question"))
            self.assertEqual(remote, "task-1")
            url, body = transport.calls[0]
            self.assertEqual(url, "https://peer.example")
            self.assertEqual(body["method"], "SendMessage")
            self.assertEqual(body["params"]["message"]["parts"][0], {"kind": "text", "text": "question"})
            self.assertEqual(adapter.last_reply, ["answer"])

    def test_bluebubbles(self) -> None:
        from harness_core.capabilities.gateways.bluebubbles_bot import BlueBubblesBotGateway, BlueBubblesConfig

        transport = FakeBlueBubblesTransport()
        with self._tmp() as tmp:
            adapter = BlueBubblesBotGateway(transport, config=BlueBubblesConfig(chat_guid="iMessage;-;a@b"), pairing=_pairing(Path(tmp)), ledger=_ledger(Path(tmp)))
            payload = {"type": "new-message", "data": {"guid": "m1", "text": "hi", "handle": {"address": "a@b"}, "chats": [{"guid": "iMessage;-;a@b"}]}}
            adapter.pairing.pair("bluebubbles", "a@b")
            received: list = []
            adapter.on_message = received.append
            self.assertEqual(adapter.dispatch_event(payload), 1)
            self.assertEqual(adapter.send(received[0]), "msg-1")
            self.assertEqual(transport.sent, [("iMessage;-;a@b", "hi")])

    def test_simplex(self) -> None:
        from harness_core.capabilities.gateways.simplex_bot import SimplexBotGateway, build_send_command

        transport = FakeSimplexTransport()
        with self._tmp() as tmp:
            adapter = SimplexBotGateway(transport, pairing=_pairing(Path(tmp)), ledger=_ledger(Path(tmp)))
            messages = adapter.poll()
            self.assertEqual(messages[0].sender_id, "7")
            self.assertEqual(messages[0].text, "hello")
            adapter.send(messages[0])
            self.assertTrue(transport.commands[0].startswith("/_send 7 json "))
            self.assertIn("hello", transport.commands[0])
        self.assertIn("json", build_send_command("@7", "text"))


ADAPTER_MODULES.extend(["a2a_bot", "bluebubbles_bot", "simplex_bot"])


class FakeWhatsAppBridgeTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send_text(self, chat_id: str, text: str) -> dict:
        self.sent.append((chat_id, text))
        return {"messageId": "wa-1"}


class FakeBuzzTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    def send_message(self, channel_id: str, text: str, reply_to: str = "") -> str:
        self.sent.append((channel_id, text, reply_to))
        return "buzz-1"


class FakeRaftTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    def deliver(self, chat_id: str, text: str, reply_to: str = "") -> str:
        self.sent.append((chat_id, text, reply_to))
        return "raft-1"


class TestRemainingB6Adapters(unittest.TestCase):
    def _tmp(self):
        import tempfile

        return tempfile.TemporaryDirectory()

    def test_whatsapp(self) -> None:
        from harness_core.capabilities.gateways.whatsapp_bot import WhatsAppBotGateway

        transport = FakeWhatsAppBridgeTransport()
        with self._tmp() as tmp:
            adapter = WhatsAppBotGateway(transport, pairing=_pairing(Path(tmp)), ledger=_ledger(Path(tmp)))
            payload = {"data": {"chatId": "123@s.whatsapp.net", "body": "hi", "messageId": "m1"}}
            received: list = []
            adapter.on_message = received.append
            adapter.pairing.pair("whatsapp", "123@s.whatsapp.net")
            self.assertEqual(adapter.dispatch_event(payload), 1)
            self.assertEqual(adapter.send(received[0]), "wa-1")
            self.assertEqual(transport.sent, [("123@s.whatsapp.net", "hi")])

    def test_buzz(self) -> None:
        from harness_core.capabilities.gateways.buzz_bot import BuzzBotGateway

        transport = FakeBuzzTransport()
        with self._tmp() as tmp:
            adapter = BuzzBotGateway(transport, pairing=_pairing(Path(tmp)), ledger=_ledger(Path(tmp)))
            payload = {"author": "npub1", "content": "hi", "channel_id": "chan-1", "event_id": "e1"}
            received: list = []
            adapter.on_message = received.append
            adapter.pairing.pair("buzz", "npub1")
            self.assertEqual(adapter.dispatch_event(payload), 1)
            self.assertEqual(
                adapter.send(OutgoingMessage(platform="buzz", chat_id="chan-1", text="hi")), "buzz-1"
            )
            self.assertEqual(transport.sent, [("chan-1", "hi", "")])

    def test_raft(self) -> None:
        from harness_core.capabilities.gateways.raft_bot import RaftBotGateway

        transport = FakeRaftTransport()
        with self._tmp() as tmp:
            adapter = RaftBotGateway(transport, pairing=_pairing(Path(tmp)), ledger=_ledger(Path(tmp)))
            payload = {"sender": "u1", "content": "hi", "chat_id": "c1", "message_id": "m1"}
            received: list = []
            adapter.on_message = received.append
            adapter.pairing.pair("raft", "u1")
            self.assertEqual(adapter.dispatch_event(payload), 1)
            self.assertEqual(
                adapter.send(OutgoingMessage(platform="raft", chat_id="c1", text="hi")), "raft-1"
            )
            self.assertEqual(transport.sent, [("c1", "hi", "")])


ADAPTER_MODULES.extend(["whatsapp_bot", "buzz_bot", "raft_bot"])


class FakePhotonTransport:
    def __init__(self, events: list[dict] | None = None) -> None:
        self.events = list(events or [])
        self.posted: list[tuple[str, dict]] = []

    def post(self, path: str, payload: dict) -> dict:
        self.posted.append((path, payload))
        return {"messageId": "ph-1"}

    def read_inbound(self, timeout: float = 1.0) -> list[dict]:
        items, self.events = self.events, []
        return items


class TestPhotonAdapter(unittest.TestCase):
    def _tmp(self):
        import tempfile

        return tempfile.TemporaryDirectory()

    @staticmethod
    def _event(content: dict, *, space: str = "space-1", sender: str = "user-1", message_id: str = "m1") -> dict:
        return {
            "messageId": message_id,
            "space": {"id": space, "type": "dm"},
            "sender": {"id": sender},
            "content": content,
            "timestamp": 1,
        }

    def test_normalization(self) -> None:
        from harness_core.capabilities.gateways.photon_bot import PhotonBotGateway

        transport = FakePhotonTransport(
            [
                self._event({"type": "text", "text": "hello"}),
                self._event({"type": "reply", "targetMessageId": "m0", "content": {"type": "text", "text": "quoted reply"}}),
                self._event({"type": "attachment", "name": "photo.png"}),
                self._event({"type": "reaction"}),
                {"sender": {"id": "x"}, "content": {"type": "text", "text": "no space"}},
            ]
        )
        with self._tmp() as tmp:
            adapter = PhotonBotGateway(transport, pairing=_pairing(Path(tmp)), ledger=_ledger(Path(tmp)))
            messages = adapter.poll()
        self.assertEqual(
            [message.text for message in messages],
            ["hello", "quoted reply", "[attachment] photo.png", "[reaction message]"],
        )
        self.assertEqual(adapter.normalize_event({"content": {"type": "text", "text": "no space"}}), [])

    def test_send_payload(self) -> None:
        from harness_core.capabilities.gateways.photon_bot import PhotonBotGateway

        transport = FakePhotonTransport()
        with self._tmp() as tmp:
            adapter = PhotonBotGateway(transport, pairing=_pairing(Path(tmp)), ledger=_ledger(Path(tmp)))
            self.assertEqual(adapter.send(OutgoingMessage(platform="photon", chat_id="space-1", text="reply")), "ph-1")
        self.assertEqual(
            transport.posted,
            [("/send", {"spaceId": "space-1", "text": "reply", "format": "markdown"})],
        )

    def test_http_transport_round_trip(self) -> None:
        import threading
        import time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Handler(BaseHTTPRequestHandler):
            tokens: list[str] = []
            sent: list[dict] = []

            def do_GET(self) -> None:  # noqa: N802 (http.server API)
                type(self).tokens.append(self.headers.get("X-Hermes-Sidecar-Token", ""))
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.end_headers()
                self.wfile.write(
                    b'{"messageId": "m1", "space": {"id": "s"}, "sender": {"id": "u"}, "content": {"type": "text", "text": "hi"}}\n'
                )
                self.wfile.flush()

            def do_POST(self) -> None:  # noqa: N802 (http.server API)
                import json

                length = int(self.headers.get("Content-Length", "0"))
                type(self).sent.append(json.loads(self.rfile.read(length)))
                data = b'{"messageId": "ph-http"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args) -> None:
                return

        from harness_core.capabilities.gateways.photon_bot import HttpPhotonTransport

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        transport = HttpPhotonTransport("127.0.0.1", server.server_port, token="tok")
        try:
            self.assertEqual(transport.post("/send", {"spaceId": "s", "text": "t"}), {"messageId": "ph-http"})
            deadline = time.monotonic() + 3
            events: list[dict] = []
            while time.monotonic() < deadline and not events:
                events = transport.read_inbound(timeout=0.2)
        finally:
            transport.close()
            server.shutdown()
            thread.join(timeout=2)
        self.assertEqual(events[0]["messageId"], "m1")
        self.assertEqual(Handler.tokens[0], "tok")
        self.assertEqual(Handler.sent, [{"spaceId": "s", "text": "t"}])


ADAPTER_MODULES.extend(["photon_bot"])

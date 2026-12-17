"""Tests for the gateway adapter SDK, delivery ledger, pairing and adapters."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from harness_core.capabilities.gateways.email_bot import EmailBotGateway, EmailConfig
from harness_core.capabilities.gateways.sdk import (
    DeliveryLedger,
    IncomingMessage,
    OutgoingMessage,
    PairingCodeManager,
    PairingStore,
)
from harness_core.capabilities.gateways.slack_bot import SlackBotGateway, SlackConfig

from tests.capabilities.gateway_contract import run_gateway_contract


class FakeSlackTransport:
    def __init__(self) -> None:
        self.api_calls: list[tuple[str, dict[str, Any]]] = []
        self.history = [
            {"ts": "1700000000.000200", "user": "U1", "text": "second", "channel": "C1"},
            {"ts": "1700000000.000100", "user": "U1", "text": "first", "channel": "C1"},
            {"ts": "1700000000.000150", "user": "UBOT", "text": "bot", "bot_id": "B1", "channel": "C1"},
        ]
        self.fail_send = False

    def call_api(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.api_calls.append((method, dict(payload)))
        if method == "conversations.history":
            return {"ok": True, "messages": list(self.history)}
        if method == "chat.postMessage":
            if self.fail_send:
                raise RuntimeError("slack down")
            return {"ok": True, "ts": "1700000000.000900"}
        raise AssertionError(method)


class FakeEmailTransport:
    RAW = (
        "From: alice@example.com\r\nTo: hex@example.com\r\nSubject: hi\r\n"
        "Message-ID: <m1@example.com>\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
        "Hello HEX\r\n"
    )

    def __init__(self) -> None:
        self.unread: list[dict[str, Any]] = [
            {"from": "alice@example.com", "raw": self.RAW, "message_id": "m1"}
        ]
        self.sent: list[tuple[str, str, str]] = []
        self.fail_send = False

    def fetch_unread(self) -> list[dict[str, Any]]:
        return list(self.unread)

    def send(self, to: str, subject: str, body: str) -> str:
        if self.fail_send:
            raise RuntimeError("smtp down")
        self.sent.append((to, subject, body))
        return f"sent-{len(self.sent)}"


def _slack(tmp_path: Path) -> SlackBotGateway:
    return SlackBotGateway(
        FakeSlackTransport(),
        config=SlackConfig(channel_id="C1"),
        pairing=PairingStore(tmp_path / "pairing.json"),
        ledger=DeliveryLedger(tmp_path / "delivery.db"),
    )


def _email(tmp_path: Path) -> EmailBotGateway:
    return EmailBotGateway(
        FakeEmailTransport(),
        config=EmailConfig(address="hex@example.com"),
        pairing=PairingStore(tmp_path / "pairing.json"),
        ledger=DeliveryLedger(tmp_path / "delivery.db"),
    )


# --- adapters --------------------------------------------------------------


def test_slack_poll_normalizes_filters_and_dedupes(tmp_path: Path) -> None:
    adapter = _slack(tmp_path)
    messages = adapter.poll()
    assert [message.text for message in messages] == ["first", "second"]
    assert all(message.sender_id == "U1" for message in messages)
    assert adapter.poll() == []


def test_email_poll_parses_raw_message(tmp_path: Path) -> None:
    adapter = _email(tmp_path)
    (message,) = adapter.poll()
    assert message.sender_id == "alice@example.com"
    assert message.chat_id == "alice@example.com"
    assert "Hello HEX" in message.text


def test_contract_slack(tmp_path: Path) -> None:
    summary = run_gateway_contract(_slack(tmp_path), paired_sender="U1", chat_id="C1", text="hi")
    assert summary["remote_id"] == "1700000000.000900"


def test_contract_email(tmp_path: Path) -> None:
    summary = run_gateway_contract(
        _email(tmp_path), paired_sender="alice@example.com", chat_id="alice@example.com", text="hi"
    )
    assert summary["remote_id"].startswith("sent-")


# --- pairing ---------------------------------------------------------------


def test_pairing_defaults_to_deny(tmp_path: Path) -> None:
    store = PairingStore(tmp_path / "pairing.json")
    assert not store.is_paired("slack", "U1")
    store.pair("slack", "U1", label="owner")
    assert store.is_paired("slack", "U1")
    assert not store.is_paired("email", "U1")
    assert PairingStore(tmp_path / "pairing.json").list()[0]["label"] == "owner"
    store.set_open(True)
    assert store.is_paired("email", "anyone")
    assert store.unpair("slack", "U1") is True


def test_pairing_codes_single_use_and_expiry(tmp_path: Path) -> None:
    store = PairingStore(tmp_path / "pairing.json")
    now = [100.0]
    codes = PairingCodeManager(store, ttl_seconds=60, clock=lambda: now[0])
    code = codes.generate("slack")
    assert codes.redeem("slack", code, "U1") is True
    assert store.is_paired("slack", "U1")
    assert codes.redeem("slack", code, "U2") is False  # single use
    expired = codes.generate("slack")
    now[0] += 61
    assert codes.redeem("slack", expired, "U3") is False


# --- delivery ledger -------------------------------------------------------


def test_delivery_ledger_persists(tmp_path: Path) -> None:
    path = tmp_path / "delivery.db"
    ledger = DeliveryLedger(path)
    delivery_id = ledger.enqueue(OutgoingMessage("slack", "C1", "hello"))
    ledger.mark_sent(delivery_id, "ts-1")
    ledger.close()

    reopened = DeliveryLedger(path)
    record = reopened.get(delivery_id)
    assert record is not None and record.status == "sent" and record.remote_id == "ts-1"


def test_failed_delivery_retries_then_gives_up(tmp_path: Path) -> None:
    adapter = _slack(tmp_path)
    adapter.transport.fail_send = True
    record = adapter.deliver(OutgoingMessage("slack", "C1", "hello"))
    assert record.status == "pending" and record.attempts == 1
    assert adapter.retry_pending() == 0
    assert adapter.retry_pending() == 0
    final = adapter.ledger.get(record.delivery_id)
    assert final is not None and final.status == "failed" and final.attempts == 3


def test_retry_pending_succeeds_after_recovery(tmp_path: Path) -> None:
    adapter = _slack(tmp_path)
    adapter.transport.fail_send = True
    record = adapter.deliver(OutgoingMessage("slack", "C1", "hello"))
    adapter.transport.fail_send = False
    assert adapter.retry_pending() == 1
    assert adapter.ledger.get(record.delivery_id).status == "sent"


def test_delivery_ledger_prune(tmp_path: Path) -> None:
    ledger = DeliveryLedger(tmp_path / "delivery.db")
    delivery_id = ledger.enqueue(OutgoingMessage("slack", "C1", "old"))
    ledger.mark_sent(delivery_id, "ts")
    with sqlite3.connect(str(ledger.path)) as conn:
        conn.execute("UPDATE deliveries SET created_at = '2000-01-01T00:00:00+00:00'")
    assert ledger.prune(days=30) == 1
    assert ledger.get(delivery_id) is None


def test_manager_polls_sdk_adapters(tmp_path: Path) -> None:
    from harness_core.capabilities.gateways.manager import GatewayManager

    manager = GatewayManager(orchestrator=None, slack_gateway=_slack(tmp_path), email_gateway=_email(tmp_path))
    counts = manager.poll_once()
    assert {"slack", "email"} <= set(counts)
    names = {item["name"] for item in manager.get_status()["gateways"]}
    assert names == {"slack", "email"}

"""Reusable contract assertions every gateway adapter must satisfy."""

from __future__ import annotations

from typing import Any, Callable

from harness_core.capabilities.gateways.sdk import (
    DeliveryLedger,
    GatewayAdapter,
    IncomingMessage,
    OutgoingMessage,
    PairingStore,
)


def run_gateway_contract(
    adapter: GatewayAdapter,
    *,
    paired_sender: str,
    chat_id: str,
    text: str,
) -> dict[str, Any]:
    """Exercise the shared adapter contract and return a summary.

    Asserts: poll normalizes inbound messages; an unpaired sender is dropped;
    a paired sender is dispatched; egress is recorded in the delivery ledger.
    """
    received: list[IncomingMessage] = []
    adapter.on_message = received.append
    assert adapter.pairing is not None, "contract requires a pairing store"
    assert adapter.ledger is not None, "contract requires a delivery ledger"

    polled = adapter.poll()
    assert all(isinstance(item, IncomingMessage) for item in polled)

    probe = IncomingMessage(
        platform=adapter.platform,
        message_id="contract-1",
        chat_id=chat_id,
        sender_id=paired_sender,
        text="probe",
    )
    adapter.pairing.unpair(adapter.platform, paired_sender)
    assert adapter.dispatch(probe) is False, "unpaired sender must be dropped"
    assert received == []

    adapter.pairing.pair(adapter.platform, paired_sender)
    assert adapter.dispatch(probe) is True, "paired sender must be dispatched"
    assert [item.message_id for item in received] == ["contract-1"]

    record = adapter.deliver(OutgoingMessage(platform=adapter.platform, chat_id=chat_id, text=text))
    assert record.status == "sent", record.error
    stored = adapter.ledger.get(record.delivery_id)
    assert stored is not None and stored.status == "sent"
    assert stored.remote_id == record.remote_id

    return {"polled": len(polled), "remote_id": record.remote_id}

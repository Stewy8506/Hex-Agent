# P6 — Messaging Gateway Breadth: Design

Status: planned
Parent: [HERMES_PARITY_PLAN.md](../HERMES_PARITY_PLAN.md)
Target parity: Hermes gateway with 26 platform adapters, gateway streaming, pairing/authz and
a delivery ledger (`plugins/platforms/*`, `gateway/`).

## Why

HEX has two hand-built adapters (Telegram 850 lines, Discord 890 lines) that each re-implement
config, authorization, polling and bridging, plus a 182-line manager. There is no shared
adapter contract, no durable delivery record and no pairing flow. Hermes serves 26 platforms
from one gateway process.

## Current state (verified)

- `capabilities/gateways/telegram_bot.py`: `TelegramConfig`, transport protocol + HTTP and
  mock transports, whitelist authz (`is_user_authorized`/`is_chat_authorized`), polling,
  approval requests, bridge.
- `capabilities/gateways/discord_bot.py`: the same shape, send-only ingress.
- `capabilities/gateways/manager.py`: supervises Telegram polling and Discord outbound.
- `gateways/` holds only 14-line compatibility shims.
- Tests: `tests/capabilities/test_telegram_gateway.py`, `test_discord_and_gateway_manager.py`.

## Design

### Adapter SDK (`capabilities/gateways/sdk.py`)

- `IncomingMessage(platform, message_id, chat_id, sender_id, text, timestamp, raw)` and
  `OutgoingMessage(platform, chat_id, text, reply_to)`.
- `DeliveryLedger` (SQLite, `$HEX_HOME/gateway_delivery.db`): every outbound message is
  enqueued before sending, then marked `sent` (with remote id) or `failed` (error, attempts,
  bounded retries). `pending()`, `get()`, `prune(days)`. Durable across restarts.
- `PairingStore` (JSON, atomic): which `(platform, user_id)` are paired, with labels and
  timestamps; `is_paired`, `pair`, `unpair`, `list`.
- `PairingCodeManager`: short-lived one-time codes (`generate(platform)`,
  `redeem(platform, code, user_id)`), TTL bounded.
- `GatewayAdapter` ABC:
  - `platform` class attribute.
  - abstract `poll() -> list[IncomingMessage]`, `send(message) -> str` (returns remote id).
  - `authorize(message) -> bool` - paired users only by default, with an explicit
    open-mode opt-in recorded in the pairing store.
  - `deliver(message) -> DeliveryRecord` - ledger-backed send with retry and status.
  - `dispatch(incoming)` - authz check, then `on_message` callback.
  - `run_once() -> int` - poll, authorize, dispatch; returns handled count.

### Adapters

| Adapter | Transport | Ingress | Egress |
| :--- | :--- | :--- | :--- |
| Slack (`slack_bot.py`) | `SlackTransport` protocol + HTTP (urllib, timeout) | `conversations.history` cursor polling | `chat.postMessage` |
| Email (`email_bot.py`) | `EmailTransport` protocol (fetch/send) | unread message dicts parsed with `email` | SMTP-style send |

Both are constructed with an injected transport, so contract tests run against fakes with no
network. Credentials resolve from env in `from_env()` classmethods.

### Manager wiring

`GatewayManager` gains optional `slack_gateway` and `email_gateway` parameters, polled in
`poll_once()` and stopped in `stop()` like Telegram (manager.py is not ratchet-capped).

### Contract kit

`tests/capabilities/gateway_contract.py` provides `run_gateway_contract(factory)` asserting,
for each adapter: polling normalizes messages, unpaired senders are rejected, paired senders
dispatch, egress goes through the ledger and reaches `sent`, a transport failure records
`failed` and retries, and delivery survives a ledger reopen.

## Slices

| Slice | Deliverable | Commit |
| :--- | :--- | :--- |
| S1 | SDK: messages, delivery ledger, pairing, adapter base | `feat(P6): gateway adapter SDK` |
| S2 | Slack + email adapters on the SDK | `feat(P6): Slack and email gateway adapters` |
| S3 | manager wiring, contract kit, docs | `docs(P6): gateway adapter contract and operations` |

## Tests

- Ledger: enqueue → pending; mark sent; failure increments attempts; reopen persists; prune.
- Pairing: unpaired rejected; pair/unpair; persistence; pairing code single use and expiry.
- Slack fake transport: history pages normalize; postMessage records; unauthorized sender dropped.
- Email fake transport: unread parsing (multipart text), send recorded; unauthorized dropped.
- Contract kit passes for both adapters.
- Manager: poll_once includes slack/email counts when provided.

## Acceptance

- `python -m pytest tests/capabilities -q` green including the new tests.
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py` green.
- No network in tests (transports are fakes; the repo's network fence enforces it).

## Risks

- Real platform APIs differ from the fakes; transports stay thin and version-tolerant, and
  the adapter logic is what the contract tests pin.
- Pairing must default to deny (an unconfigured gateway is closed, not open).
- SQLite ledger writes happen on the send path; keep them short and indexed.

## Out of scope

- Matrix/Signal/IRC/WhatsApp adapters (same SDK, follow-up slices), streaming partial updates
  per platform, and webhook ingress servers.

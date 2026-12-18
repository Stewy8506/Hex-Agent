# F5 — Messaging Matrix: Design

Status: planned
Parent: [HERMES_FULL_PARITY_PLAN.md](../HERMES_FULL_PARITY_PLAN.md)
Target parity: Hermes gateway roster (26 platform adapters) on HEX's adapter SDK.

## Why

P6 delivered the adapter SDK (normalized messages, durable delivery ledger,
deny-by-default pairing, contract kit) with Slack and email. Hermes ships 26
platform adapters. Each remaining adapter is now a transport + a normalization
function + `poll()`/`send()`.

## Current state (verified)

- SDK: `capabilities/gateways/sdk.py` (messages, ledger, pairing, base adapter).
- Adapters: Telegram (legacy full adapter), Discord (legacy), Slack, email.
- Hermes roster (26): a2a, bluebubbles, buzz, dingtalk, discord, email, feishu,
  google_chat, irc, line, matrix, mattermost, ntfy, photon, qqbot, raft, signal,
  simplex, slack, sms, teams, telegram, wecom, weixin, whatsapp, whatsapp_cloud.

## Design

Every adapter follows the P6 contract: injectable transport, `poll()` returning
`IncomingMessage`s (empty for webhook-driven platforms), `send()` returning the
remote id, pairing-based authorization and ledger-backed delivery. Webhook
platforms additionally expose `handle_webhook(payload) -> list[IncomingMessage]`.

Adapters are grouped into batches, each with contract tests using fake
transports (no network; the test network fence enforces it):

| Batch | Adapters | Transport shape |
| :--- | :--- | :--- |
| B1 | IRC, Matrix | line protocol / HTTP JSON |
| B2 | WhatsApp Cloud, Signal | webhook JSON + Graph POST / signal-cli subprocess |
| B3 | Mattermost, ntfy | HTTP posts / HTTP publish + JSON poll |
| B4 | Google Chat, Teams, Feishu, LINE, SMS | provider HTTP APIs |
| B5 | DingTalk, WeCom, WeChat(Weixin), QQ | provider HTTP APIs |
| B6 | a2a, bluebubbles, buzz, photon, raft, Simplex | remaining roster |

This phase delivers B1-B3 (8 adapters total with Slack/email) and records B4-B6
as follow-up batches on the same contract; each batch is committed separately.

Details per adapter:

- **IRC** (`irc_bot.py`): `IRCTransport` (connect/send_line/read_line);
  parse `PRIVMSG #chan :text`, nick sender, ignore own messages; `send`
  emits `PRIVMSG <chat> :<text>`.
- **Matrix** (`matrix_bot.py`): `MatrixTransport.call(method, path, payload)`;
  poll `GET /_matrix/client/v3/rooms/{room}/messages?dir=b`; send
  `PUT /rooms/{room}/send/m.room.message/{txn}`; sender is `sender`.
- **WhatsApp Cloud** (`whatsapp_cloud_bot.py`): webhook payload parsing
  (`entry[].changes[].value.messages[]`), Graph `POST /{phone_number_id}/messages`;
  poll returns [] and `handle_webhook` normalizes.
- **Signal** (`signal_bot.py`): `SignalTransport.receive()/send(recipient, text)`
  modelled on `signal-cli`; poll drains receive().
- **Mattermost** (`mattermost_bot.py`): `GET /api/v4/channels/{id}/posts`,
  `POST /api/v4/posts`.
- **ntfy** (`ntfy_bot.py`): publish `POST /{topic}`; poll `GET /{topic}/json?poll=1&since=`.

All configs resolve from environment variables (`MATRIX_*`, `IRC_*`,
`WHATSAPP_*`, `SIGNAL_*`, `MATTERMOST_*`, `NTFY_*`) with `from_env()`.

## Acceptance

- Each adapter passes the shared contract kit (`tests/capabilities/gateway_contract.py`)
  with fake transports, plus adapter-specific normalization tests.
- A roster test records which Hermes platform names are implemented.
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py` green.
- `docs/guides/GATEWAYS.md` lists the new adapters and their env vars.

## Risks

- API shapes differ per platform; transports are thin and injectable so a wrong
  guess is a one-file fix, while the tested contract (normalize/authorize/deliver)
  is stable.
- Webhook platforms need the HTTP ingress from F6 for production use; the
  adapter's `handle_webhook` is the stable seam.

## Out of scope

- Production webhook servers, media upload/download, per-platform rich formatting.

# Messaging Gateways: Adapters, Pairing and Delivery

HEX connects agents to chat platforms through gateway adapters in
`harness_core.capabilities.gateways`.

## Adapter contract

Every adapter built on the SDK (`capabilities/gateways/sdk.py`) provides:

- `poll() -> list[IncomingMessage]` - normalize inbound platform messages.
- `send(OutgoingMessage) -> str` - one outbound message, returning the remote id.
- `authorize(message) -> bool` - pairing check (deny by default).
- `deliver(message) -> DeliveryRecord` - ledger-backed send with recorded outcome.
- `dispatch(message) -> bool` - authorize, then hand to `on_message`.
- `run_once() -> int` - one poll/authorize/dispatch cycle.

The reusable contract assertions live in
`tests/capabilities/gateway_contract.py` and must pass for every adapter.

## Pairing (default deny)

`PairingStore` records which `(platform, user_id)` may talk to the agent. An
adapter with no pairing store, or an unpaired sender, is rejected and audited
(`SECURITY_AUDIT` log line). Open mode is explicit:

```python
from harness_core.capabilities.gateways.sdk import PairingStore

pairing = PairingStore("~/.hex/gateway_pairing.json")
pairing.pair("slack", "U12345", label="owner")
pairing.set_open(True)   # audited opt-out of pairing; off by default
```

`PairingCodeManager` issues single-use, TTL-bounded codes
(`generate(platform)` / `redeem(platform, code, user_id)`).

## Delivery ledger

`DeliveryLedger` (`$HEX_HOME/gateway_delivery.db`) journals every outbound
message before it is sent: `pending` → `sent` (remote id) or `failed` after
`MAX_DELIVERY_ATTEMPTS`. `retry_pending()` re-sends pending rows after an
outage; `prune(days)` clears old finished rows. The ledger survives restarts.

## Adapters and configuration

| Adapter | Env | Notes |
| :--- | :--- | :--- |
| Telegram | `TELEGRAM_BOT_TOKEN`, allowlists | existing full adapter |
| Discord | `DISCORD_BOT_TOKEN` | send-only ingress |
| Slack | `SLACK_BOT_TOKEN`, `SLACK_CHANNEL_ID` | polls `conversations.history`, sends `chat.postMessage` |
| Email | `EmailConfig(address=...)` | injected IMAP/SMTP transport, parses RFC822 bodies |
| IRC | `IRC_SERVER`, `IRC_PORT`, `IRC_NICK`, `IRC_CHANNEL` | line-protocol polling over an injected transport |
| Matrix | `MATRIX_HOMESERVER`, `MATRIX_ACCESS_TOKEN`, `MATRIX_ROOM_ID`, `MATRIX_USER_ID` | room messages via the client-server API |
| WhatsApp Cloud | `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_VERIFY_TOKEN` | webhook ingress (`handle_webhook`), Graph API egress |
| Signal | `SIGNAL_ACCOUNT`, `SIGNAL_CLI_PATH` | `signal-cli`-shaped transport |
| Mattermost | `MATTERMOST_URL`, `MATTERMOST_TOKEN`, `MATTERMOST_CHANNEL_ID` | REST posts |
| ntfy | `NTFY_BASE_URL`, `NTFY_TOPIC`, `NTFY_TOKEN` | JSON poll + publish |
| Google Chat | `GOOGLE_CHAT_WEBHOOK_URL` | webhook ingress and egress |
| Teams | `TEAMS_SERVICE_URL`, `TEAMS_ACCESS_TOKEN` | Bot Framework activities |
| Feishu | `FEISHU_APP_ID`, `FEISHU_APP_SECRET`, `FEISHU_CHAT_ID` | Open API messages |
| LINE | `LINE_CHANNEL_ACCESS_TOKEN`, `LINE_USER_ID` | Messaging API push |
| SMS | `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER` | Twilio Messages API |
| DingTalk | `DINGTALK_WEBHOOK_URL` | robot webhook |
| WeCom | `WECOM_WEBHOOK_URL` | group robot webhook |
| Weixin | `WEIXIN_APP_ID`, `WEIXIN_APP_SECRET`, `WEIXIN_OPEN_ID` | customer-service messages |
| QQ | `QQ_APP_ID`, `QQ_BOT_TOKEN` | QQ Bot API |
| A2A | `A2A_BASE_URL`, `A2A_RPC_URL`, `A2A_CONTEXT_ID` | Agent-to-Agent JSON-RPC (SendMessage) |
| BlueBubbles | `BLUEBUBBLES_SERVER_URL`, `BLUEBUBBLES_PASSWORD`, `BLUEBUBBLES_CHAT_GUID` | iMessage server REST + webhooks |
| SimpleX | `SIMPLEX_WS_URL` | simplex-chat daemon (WebSocket JSON commands/events) |
| Buzz | `BUZZ_CLI_PATH`, `BUZZ_PRIVATE_KEY` | buzz CLI transport (argv, no shell) |
| Raft | `RAFT_CLI_PATH`, `RAFT_BRIDGE_TOKEN` | bridge webhook ingress, raft CLI delivery |
| WhatsApp | `WHATSAPP_BRIDGE_URL`, `WHATSAPP_BRIDGE_TOKEN` | whatsmeow bridge REST (`/send`) |
| Photon | `PHOTON_SIDECAR_HOST`, `PHOTON_SIDECAR_PORT`, `PHOTON_SIDECAR_TOKEN`, `PHOTON_SPACE_ID` | Spectrum sidecar (NDJSON inbound, `/send` outbound) |

`GatewayManager(..., slack_gateway=..., email_gateway=...)` supervises the SDK
adapters alongside Telegram/Discord (`poll_once`, background polling thread,
`get_status`).

Transports are injected, so tests run entirely against fakes - no network.

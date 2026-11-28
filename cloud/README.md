# `cloud`

**Client integration for HEX accounts, device trust, signed updates/configuration, authenticated peer transport, personal sync, Teams, cloud services, and the device-to-device provider-key vault.**

In [`pyproject.toml`](../pyproject.toml), this directory is packaged as the top-level **`cloud`** package, alongside `harness_core`. Cloud features are additive: unauthenticated, offline, or unconfigured installations retain local agent functionality.

## Dependencies and security boundaries

- `cryptography>=42.0.0` provides Ed25519, X25519, HKDF, and AES-GCM.
- `websockets>=12.0` provides signaling, WebSocket peer transport, and relay connections.
- `aioquic>=1.9.2,<2.0` provides QUIC; `aiortc>=1.9.0,<2.0` provides WebRTC DataChannels.
- [`storage/vault_keychain.py`](../storage/README.md) persists account/device credentials in OS Keychain services. Provider keys use the separate `hex.provider-keyvault` service.
- `cloud/session.py:resolve_base_url()` resolves an explicit URL, then `HEX_BACKEND_URL`, then `http://127.0.0.1:8787`. `HEX_CLOUD_BASE_URL` is reserved for model-provider endpoints.
- Signed server envelopes are verified against the advertised server key before use. Local security denials and kill switches take precedence over remote enablement.
- Plaintext remote WebSockets are rejected. Secure peers authenticate device signing keys, derive encrypted session keys, and reject replay, malformed frames, and oversized payloads.

## Modules

| File | Responsibility |
| :--- | :--- |
| `__init__.py` | Lazy exports for auth, transport, sync, Team mesh/scope, relay, and WebRTC primitives |
| `auth_client.py` | Device identity, encrypted device IDs, enrollment challenges, auth/device/release/config HTTP client |
| `session.py` | Keychain-backed account lifecycle, enrollment reuse, proactive token refresh, verified update/config access |
| `flags.py` | Process-wide verified flag/kill-switch singleton with offline defaults |
| `remote_config.py` | Signed flag/profile/routing evaluation with local-denial precedence |
| `updater.py` | Signed release-envelope verification, compatibility/yank checks, canonical JSON, rollback checkpoints |
| `signaling.py` | Peer discovery, revocation, kill switches, host leases, P2P signaling, signed turn ACKs, failover requests |
| `p2p_transport.py` | `hex-p2p-v1` authenticated encrypted in-memory, WebSocket/WSS, and QUIC sessions |
| `webrtc_transport.py` | Device-pinned WebRTC DataChannel transport with bounded chunking |
| `relay_transport.py` | Ticket-paired stateless relay for opaque encrypted frames |
| `transport_broker.py` | Signal-driven WebRTC/relay negotiation, fallback, and revocation-driven tunnel shutdown |
| `sync_contract.py` | `SyncEnvelope`, `SyncStream`, canonical JSON, and ledger/cognition scope helpers |
| `sync_engine.py` | Bidirectional personal ledger/cognition sync, cursors, acknowledgements, and conflict reporting |
| `sync_control.py` | ACP sync status/run and persistent signaled peer sessions |
| `cognition_sync.py` | Versioned cognition manifests, deletion tombstones, safe skill bundles, SkillSpector-gated activation |
| `registry_client.py` | Sparse-index search/metadata, signed install manifests, local scanning and rollback |
| `integrations_client.py` | OAuth catalogue/PKCE/connect/list/rotate/health/disconnect; provider tokens remain server-side |
| `cloud_tasks.py` | Encrypted task submission/status/cancellation and keychain-backed worker lifecycle |
| `telemetry.py` | Opt-in allowlisted operational metrics and aggregate latency |
| `notifications.py` | Cloud notification preference management |
| `support_client.py` | Redacted support-ticket creation/listing and doctor-bundle attachment |
| `team_mesh.py` | Canonical signed `TurnCommitBundle`/ACK contracts and host-epoch/sequence fencing |
| `team_runtime.py` | Team lifecycle, roster/role checks, peer links, orchestrator hooks, activity, queue, approvals, vault, status |
| `team_transport.py` | Versioned `team_*` control messages, chunking, receipts, catch-up, and peer queries |
| `team_scope.py` | Process/thread-safe next-turn reservation against verified backend leases |
| `team_outbox.py` | Durable verified-turn staging and bounded local history |
| `team_replication.py` | Workspace/proof/ledger/cognition validation, staged application, retention pruning, and doctor |
| `team_history.py` | Signed turn, payload, and backend receipt archive |
| `team_fastlane.py` | Signed presence/activity events, advisory scopes, blackboard, task offers, and peer answers |
| `team_presence.py` | Orchestrator state-to-peer-presence mapping |
| `team_approval.py` | Signed exact-invocation requests, one-time decisions, and local/remote approval bridge |
| `key_vault.py` | OS-keychain provider-key export/import and authenticated peer-transfer validation |
| `peer_dispatch.py` | Shared peer-query dispatch support |

## Implemented surfaces

### ACP

[`hex_cli/acp.py`](../hex_cli/README.md) exposes typed JSON-RPC methods and pushes `cloud/event` / `team/event` notifications to desktop clients:

- Account/device: `cloud/auth/{status,register,login,logout}`, `cloud/devices/{list,revoke}`
- Updates/config/signaling: `cloud/update/check`, `cloud/config/evaluate`, `cloud/signal/{start,stop,status}`
- Personal sync: `cloud/sync/{status,run}`
- Cloud services: `cloud/telemetry/{status,record,latency}`, `cloud/support/{create,list}`, `cloud/notifications/set`
- Vault: `cloud/vault/{status,push,pull,activate}`
- Teams: lifecycle, peer links, handoff, flush, activity, scopes, blackboard, contracts, peer queries, approvals, task queue, conflict report, replication doctor, and pruning under `team/*`

### CLI

[`hex_cli/commands/`](../hex_cli/README.md) provides:

- `hex cloud` plus `hex cloud task`, `hex cloud worker`, and `hex cloud integrations`
- `hex registry {search,get,install}`
- `hex telemetry {status,record,latency}`
- `hex support {list,create}`
- `hex notifications set`
- `hex sync {status,run}`
- `hex team` for roster, invites, sessions, leases, and failover
- `hex update` and `hex doctor --bundle`

The desktop uses these runtime capabilities through [`Hex-App`](../../Hex-App/README.md). The TUI is not a required Teams surface.

## Personal sync scope

`SyncEngine` advertises `ledger` and `cognition`. The shared `SyncStream` enum also reserves `workspace`, but personal workspace sync is not currently advertised or executed. Verified Team turns replicate workspace deltas through a separate protocol.

Cognition sync covers `USER.md`, `SOUL.md`, workspace `MEMORY.md` / `GUARDRAILS.md`, and workspace skill bundles. Conflicting edits are preserved rather than silently overwritten; inbound skills must pass local SkillSpector scanning before activation.

## Teams and provider keys

The normative Teams design is [`TEAMS_ARCHITECTURE.md`](../TEAMS_ARCHITECTURE.md). The shipped transport uses authenticated `aioquic` QUIC, WebSocket/WSS, `aiortc` WebRTC, and HEX's encrypted relay—not Iroh. Jujutsu is an optional conflict-reporting adapter, not a replication dependency.

Provider API keys never enter backend databases, telemetry, support bundles, proof/replication payloads, or ACP responses. They are stored only in OS Keychain and transferred directly between authenticated enrolled peers. Vault results contain provider IDs and transfer metadata, never key values.

## Verification

```bash
python -m pytest tests/cloud/ -v
python -m pytest tests/integration/ -v
```

Tests cover signed-envelope verification, enrollment/session behavior, encrypted loopback/WebSocket/QUIC/WebRTC/relay transports, personal sync conflicts and skill gates, Team fencing/replication/approvals/queue/vault, cloud clients, and live-backend lifecycle integration.

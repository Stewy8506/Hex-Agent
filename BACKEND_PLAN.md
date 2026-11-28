# HEX Harness — Backend Integration Plan (`hex-backend` ↔ `Harness`)

**Version:** 1.2  
**Updated:** 2026-11-28  
**Status:** Client integration phases A–C and 1–6 implemented and tested  
**Companion PRD:** `../hex-backend/PRD.md`  
**Backend Repository:** `../hex-backend` (Phases 1–6 implemented & tested)  
**Target Codebase:** `Harness` (`hex-ai`, `crates/hex-protocol`, `crates/hex-tui`) and the sibling `Hex-App` desktop repository  
**Normative Teams design:** [`TEAMS_ARCHITECTURE.md`](TEAMS_ARCHITECTURE.md)

This document records the delivered client integration and its deviations from the original plan. For the shipped Team transport, bundle schema, roles, and limitations, use `TEAMS_ARCHITECTURE.md`; the backend PRD remains a product-requirements document.

---

## 1. Purpose & Design Invariants

This document defines the full client-side architecture, Team Mesh collaboration & failover protocol, wire contracts, and module hooks connecting `Harness` with `hex-backend`:

1. **Offline-First & Zero Lock-In**: HEX remains 100% functional locally with no backend account required. Cloud auth, P2P sync, team hosting, remote config, cloud workers, and future model serving are strictly additive layers.
2. **Minimal-DB & Zero-Knowledge Boundary**: `Harness` never uploads plaintext chats, source code, skills, or memory files (`USER.md`, `SOUL.md`, `MEMORY.md`, `GUARDRAILS.md`) to `hex-backend`'s database. The backend database stores only coordination metadata (accounts, rotating refresh hashes, **encrypted device IDs** + Ed25519 pubkeys, team RBAC rosters, monotonic `host_epoch` leases, hashed API keys, encrypted OAuth envelopes, and hash-chained security audit logs).
3. **Direct E2EE P2P Data Plane**: All personal cross-device sync and team codebase/ledger replication flows directly between authenticated, non-revoked devices over E2EE P2P tunnels (with stateless encrypted relay fallback when strict NAT blocks direct traversal).
4. **Reuse Existing `Harness` Primitives**: Integration builds directly on `ledger.db` (SHA-256 hash chains), `storage/cow.py` (CoW snapshots & CAS deltas), `capabilities/proof.py` (Merkle `ProofArtifact`), `cognition/skillspector.py`, `storage/vault_keychain.py`, and `hex_cli/acp.py` (`crates/hex-protocol`).

---

## 2. Client Module Architecture in `Harness`

```text
Harness/
├── cloud/                            # Client integration package (implemented)
│   ├── auth_client.py                # Client-side encrypted device IDs + auth HTTP client
│   ├── session.py                    # Keychain-backed account/session lifecycle
│   ├── signaling.py                  # Discovery, revocations, kill switches, host leases, ACKs
│   ├── updater.py                    # Signed 8-component manifest verifier + rollback tracker
│   ├── remote_config.py              # Signed feature flags/routing with local-denial precedence
│   ├── p2p_transport.py              # Authenticated E2EE framing + in-memory/WS/WSS/QUIC
│   ├── webrtc_transport.py           # Device-pinned WebRTC DataChannels
│   ├── relay_transport.py            # Ticket-paired, zero-persistence ciphertext relay
│   ├── transport_broker.py           # Signal-driven WebRTC/relay negotiation + revocation
│   ├── sync_contract.py              # Shared sync envelope/canonical JSON contract
│   ├── sync_engine.py                # Bidirectional ledger/cognition personal sync
│   ├── sync_control.py               # ACP sync status/run and persistent signaled sessions
│   ├── cognition_sync.py             # Cognition manifests, tombstones, gated skill activation
│   ├── registry_client.py            # Sparse-index installer + SkillSpector gate bridge
│   ├── integrations_client.py        # OAuth catalogue/PKCE/connect/rotate/health/disconnect
│   ├── cloud_tasks.py                # Cloud task dispatch, retrieval, and worker lifecycle
│   ├── telemetry.py                  # Opt-in operational-only telemetry
│   ├── notifications.py              # Notification preference client
│   ├── support_client.py             # Support tickets + redacted doctor bundle attachments
│   ├── team_mesh.py                  # Signed bundles/ACKs and host_epoch fencing
│   ├── team_runtime.py               # Roster, peer links, queue, vault, hooks, and status
│   ├── team_transport.py             # Versioned Team control messages and chunking
│   ├── team_scope.py                 # Locked next-turn reservation against verified leases
│   ├── team_outbox.py                # Durable verified-turn staging
│   ├── team_replication.py           # Delta/proof/ledger/cognition validation and pruning
│   ├── team_history.py               # Signed turn/receipt archive
│   ├── team_fastlane.py              # Signed activity, soft scopes, blackboard, peer answers
│   ├── team_presence.py              # Orchestrator presence mapping
│   ├── team_approval.py              # Signed one-time Team approval requests/decisions
│   └── key_vault.py                  # OS-keychain provider-key payloads and peer transfer checks
├── providers/
│   └── hex_gateway_provider.py       # [Implemented - dormant] OpenAI-compatible adapter for hex-backend inference
├── crates/hex-protocol/src/
│   ├── backend.rs                    # [Implemented] Shared Rust wire types: DeviceEnrollment, ServerPubkey, HostLease, ReleaseManifest, SignedEnvelope
│   └── p2p.rs                        # [Implemented] Shared Rust wire types: SyncEnvelope, TurnCommitBundle (canonical digest), ElectionVote
└── tests/cloud/
    └── test_cloud_client.py          # [Implemented] Unit & signed-envelope contract tests
```

---

## 3. Existing `Harness` Module Integration Map

| Existing `Harness` Module | Delivered Integration | Connected `hex-backend` System |
| :--- | :--- | :--- |
| `storage/vault_keychain.py` | Persist device signing material, encrypted device ID, account/session credentials, OAuth envelopes, and provider-key vault entries in OS Keychain services. | **#1 Identity & Auth**, **#7 Integrations**, **Teams vault** |
| `storage/db.py` & `storage/ledger_sync.py` | Cursor-based event export/import, base-hash verification, idempotent replay, atomic merge, and isolated branches for divergent chains. | **Personal Sync**, **Team Mesh** |
| `storage/cow.py` | Snapshot workspaces, export/import bounded delta archives, exclude sensitive paths, and optionally report conflicts through `JujutsuWorkspaceAdapter`. | **Team Mesh (Post-Turn Replication)** |
| `cloud/team_replication.py` | Preserve the base snapshot and pending journal; prune bounded history and orphaned staging; report integrity/disk usage. | **Team Mesh recovery** |
| `capabilities/proof.py` | Produce signed proof artifacts whose author, task, session/epoch/turn, and Merkle root are verified during replication. | **Team Mesh**, **#10 Security** |
| `agent/orchestrator.py` | Invoke `team_turn_hook` only after verified completion and `team_presence_hook` on state changes. Execution remains `STANDARD` or `FAST_PATH`. | **Team Mesh**, **#4 Cloud Tasks** |
| `cloud/team_approval.py` & `cloud/team_runtime.py` | Verify signed exact-invocation requests/decisions and enforce `owner`/`admin`/`developer` eligibility; deny `observer`. | **#1 RBAC**, **Team Mesh** |
| `agent/approval_lease.py` | Continue to own local temporal/session leases independently of remote Team decisions. | **Local approval policy** |
| `cloud/cognition_sync.py` | Version manifests for `USER.md`, `SOUL.md`, `MEMORY.md`, `GUARDRAILS.md`, and workspace skills; preserve conflicting edits and deletion tombstones. | **Personal cognition sync**, **Team replication** |
| `cognition/skillspector.py` & `skill_engine/` | Scan every received or registry-installed skill before activation; retain candidate/quarantine handling. | **Personal Sync**, **#6 Registry** |
| `harness_core/config_loader.py` & `models/model_metadata.py` | Merge verified remote profiles, flags, kill switches, and routing with local configuration; local security denials win. Model metadata remains an offline probe. | **#3 Feature Flags & Remote Config** |
| `agent/router.py` & `providers/hex_gateway_provider.py` | Provide a dormant OpenAI-compatible gateway for `self_hosted_gpu` or `upstream_proxy`, forwarding validated `prefix_cache_key` only when enabled. | **#13 Model Serving Gateway** |
| `hex_cli/acp.py`, `cloud/sync_control.py` & `crates/hex-protocol/` | Serve typed ACP over stdio; run personal sync and Team control over authenticated E2EE sessions; use HTTPS for backend services. | **Team Mesh**, **Personal Sync**, **#4 Cloud Tasks** |
| `hex_cli/cli.py` & `hex_cli/doctor.py` | Provide `hex cloud`, `hex cloud task`, `hex cloud worker`, `hex cloud integrations`, `hex registry`, `hex telemetry`, `hex support`, `hex notifications`, `hex sync`, `hex team`, and redacted `hex doctor --bundle`. | **#1, #2, #4–#7, #9, #11, #12** |
| `Hex-App` | Deliver account/device controls, update/config checks, notifications, Teams status/activity/approvals/handoff, task queue, conflicts, and provider-key vault. | **#1, #2, #4, #11, Team Mesh** |

---

## 4. Team Collaboration, Post-Turn Replication & Failover Specification

### 4.1 Team Formation & RBAC Permission Matrix
Teams are created and managed via `hex-backend` (`/v1/teams`, `/v1/teams/{team_id}/invites`, `/v1/teams/invites/accept`, `/v1/teams/{team_id}/members`). Invite tokens are single-use, email-bound, time-limited, and stored strictly as SHA-256 hashes.

| Role | Manage Members & Invites | Create Project Sessions | Eligible as Primary Host | Submit Prompts & Approve R0–R4 Leases | Trigger Manual Host Handoff | Watch Live ACP Stream |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`owner`** | Yes (all) | Yes | Yes | Yes | Yes | Yes |
| **`admin`** | Yes (non-owners) | Yes | Yes | Yes | Yes | Yes |
| **`developer`** | No | Yes | Yes | Yes | Automatic failover only | Yes |
| **`observer`** | No | No | **No (excluded)** | **No (read-only)** | No | Yes |

### 4.2 Peer-Executed, Coordinator-Sequenced Model
- Each shared project session (`project_session_id` + `repo_fingerprint`) has exactly one active Primary Host under a signed `HostLease` (`host_epoch`, `primary_device_record_id`, `last_committed_turn_seq`).
- Each teammate runs their own local orchestrator, copy-on-write workspace, model router, and tool gateway. Hex Desktop attaches to that local ACP server over stdio; Teams control does not expose a remote ACP stream over an ALPN protocol.
- `TEAM_PRIMARY_HOST` and `TEAM_REPLICA_PEER` are logical `TeamMeshCoordinator` states. They do not extend `ExecutionMode`, which remains `STANDARD` and `FAST_PATH`.
- A local turn is packaged only after verification. A replica peer submits its signed turn to the Coordinator; the Coordinator validates, obtains the backend commit receipt, applies it, and fans it out.
- Signed fast-lane activity provides advisory file/symbol scopes, contracts, blackboard notes, peer queries, and task offers. These hints do not replace local tool policy or hard filesystem isolation.

### 4.3 Post-Turn Atomic Replication (`VERIFYING -> COMPLETED`)
After a verified local completion, `agent/orchestrator.py` invokes `team_turn_hook`. `cloud/team_runtime.py` and `cloud/team_outbox.py` package and durably stage the turn.

1. The signed `TurnCommitBundle` contains exactly `project_session_id`, `host_epoch`, `turn_seq`, `cow_delta_sha256`, `ledger_chain_tip`, `memory_delta_sha256`, and `proof_merkle_root`. The signed envelope separately identifies `author_device_record_id` and `protocol_version`.
2. The bundle digest is SHA-256 over canonical JSON. The separate payload contains the base workspace tree hash, base64 delta archive, signed proof, complete ledger delta, and cognition manifest.
3. The Coordinator validates the author signature, role/device trust, session/epoch/sequence, archive/proof/ledger/cognition hashes, and base-tree continuity before applying the staged delta.
4. The backend records the exact next turn under the active lease and returns a signed receipt. Peers verify that receipt and send signed turn ACKs through signaling.
5. `TeamHistory` archives the signed bundle, payload, and receipt. Reapplying identical content is idempotent; conflicting reuse of a sequence/digest is rejected.

The canonical schema and limits are specified in [`TEAMS_ARCHITECTURE.md`](TEAMS_ARCHITECTURE.md). Replication does not use Jujutsu change IDs, Git pack bundles, or BLAKE3.

### 4.4 Host Death Detection, Randomized Failover & Graceful Handoff
- **Heartbeat & Failure Detection**: Primary Host emits `HEARTBEAT(host_epoch, turn_seq)` every 3 seconds. If missed for more than 10 seconds, connected Replica Peers send `request_failover` over `/v1/signal` (or `POST /v1/sessions/{id}/failover`).
- **Eligibility & Election**:
  1. `hex-backend` filters online team peers to those that are: trusted, marked `host_eligible=true`, not the failed device, and holding an RBAC role in `{owner, admin, developer}` (`observer` devices are strictly excluded even if they ACK'd a higher turn).
  2. Among eligible peers, `hex-backend` selects the subset holding the highest replicated `last_turn_seq` (`max(turn_seq)`), then chooses a new Primary Host via cryptographically random selection (`secrets.choice`).
  3. `hex-backend` atomically increments `host_epoch` (`epoch -> epoch + 1`), signs the new `HostLease`, and broadcasts `host_lease_updated` over WebSocket to all connected team peers.
- **Graceful Admin Handoff**: An `owner` or `admin` can explicitly transfer Primary Host ownership to a specific online eligible device via `POST /v1/sessions/{id}/failover` with `target_device_id`.
- **Split-Brain Fencing**: Every client (`TeamMeshCoordinator.apply_signed_host_lease`) and the backend (`record_turn_commit`) strictly reject any lease or turn commit with an older `host_epoch`. If the crashed former host comes back online with `epoch=1` after failover moved the session to `epoch=2`, it is automatically demoted to `TEAM_REPLICA_PEER` and pulls missed `TurnCommitBundle`s from the new host.

---

## 5. Additional Wire Protocols (`Harness` ↔ `hex-backend`)

### 5.1 Auth, Encrypted Device Enrollment & Personal P2P Sync
- Client generates an Ed25519 device keypair and computes `encrypted_device_id = dev_enc_v1:...` client-side (`cloud/auth_client.py`) before calling `POST /v1/devices/register`; enrollment requires signing a single-use nonce from `POST /v1/devices/challenge` to prove private-key possession.
- Rotating refresh credentials detect reuse and revoke the entire token family; revoking a device (`POST /v1/devices/{id}/revoke`) immediately broadcasts `device_revoked` / `peer_revoked` over `/v1/signal` so sibling devices drop its P2P tunnel.
- Personal multi-device sync currently negotiates two capabilities: `ledger-sync` (hash-chained `ledger.db` events and dialogue turns) and `cognition-sync` (`USER.md`, `SOUL.md`, `MEMORY.md`, `GUARDRAILS.md`, and `~/.hex/skills/` gated by `SkillSpector`). The shared `SyncStream` enum reserves `workspace`, but `SyncEngine` does not advertise or execute a personal workspace-sync capability. Workspace deltas are replicated through verified Team turns.
- `hex sync status` reports capabilities and peer cursors; `hex sync run` performs an encrypted exchange with a pinned WebSocket peer. ACP exposes `cloud/sync/status` and `cloud/sync/run`. Persistent signaled WebRTC and relay sessions are also available through `cloud/sync_control.py`.

### 5.2 Independent 8-Component Updates, Feature Flags & Kill Switches
- `POST /v1/releases/check` and `GET /v1/releases/manifest/{channel}` return signed envelopes covering all 8 components (`hex-core`, `hex-desktop`, `hex-tui`, `hex-protocol`, `hex-cli`, `hex-skills-builtin`, `hex-graphify`, `hex-skillspector-rules`), enforcing `min_supported_version`, cross-component `requires` compatibility, and yanked-version rollbacks (`~/.hex/rollback.json`).
- `GET /v1/config/evaluate` returns signed feature flags, config profiles (`default`, `low_bandwidth`, `strict_enterprise`), remote model routing, and active kill switches. Emergency kill switches (`POST /v1/config/kill-switch`) push live over `/v1/signal` (`kill_switch_updated`) and immediately override enabled flags.

### 5.3 Registry, Integrations, Cloud Tasks, Telemetry, Notifications, Support & Dormant Inference
- **Registry (`GET /v1/registry/search`, `POST /v1/registry/packages/{id}/install-manifest`)**: Zero-DB sparse index with signed R0–R4 permission manifests and hard `SkillSpector` quarantine blocking.
- **Integrations (`/v1/integrations/*`)**: PKCE OAuth2 initiation, encrypted token envelopes, rotation, health checks, and disconnect/revoke for GitHub, GitLab, Slack, Discord, Google Workspace, and Custom connectors.
- **Cloud Tasks (`/v1/cloud-tasks/*`)**: Priority queue (`interactive` / `standard` / `batch`) with retry recovery, cancellation, resource limits, and short-TTL E2EE result pointers.
- **Telemetry (`/v1/telemetry/events`)**: Opt-in operational metrics only; hard privacy wall rejects any prompt, response, source code, file path, or secret fields.
- **Notifications (`/v1/notifications/preferences/{category}`)**: Real-time WebSocket push; `security` and `billing` alerts are non-disableable.
- **Support (`/v1/support/tickets`)**: Ticket creation with optional redacted `hex doctor --bundle` archive pointers and incident-linked batch resolution.
- **Dormant Model Serving (`/v1/inference/*`)**: Disabled on Day 1 (`HEX_INFERENCE_GATEWAY_ENABLED=false`, returns `503`). Future-ready for `self_hosted_gpu` (rented vLLM/SGLang GPU nodes with KV-cache sticky routing keyed on HEX's frozen Turn-0 `prefix_cache_key`) and `upstream_proxy` (direct commercial providers with 429 credential rotation).

---

## 6. Phased Implementation Status (`Harness` Side)

### Phase A: Crypto & Wire-Contract Hardening (backend + shared)
- [x] `hex-backend`: all envelope signing migrated from shared-secret HMAC to persistent Ed25519 identity key (`HEX_SIGNING_KEY_PATH`), published via `GET /v1/server/pubkey` and `/health`; access JWTs switched HS256 -> EdDSA.
- [x] `hex-backend`: device enrollment now requires a single-use challenge nonce (`POST /v1/devices/challenge`) signed with the device's real Ed25519 private key; pubkeys validated/normalized at registration.
- [x] `hex-backend`: integration token vault upgraded to AES-256-GCM (`enc_v2`) with persisted master key (`HEX_MASTER_KEY_PATH`). Outbound webhooks remain per-webhook HMAC (by design).
- [x] `cloud/`: real Ed25519 device keypairs + challenge signing in `auth_client.py`; Ed25519 envelope verification in `updater.py` / `remote_config.py` / `team_mesh.py`.
- [x] `crates/hex-protocol/src/{backend,p2p}.rs` implemented with cross-language contract tests (TurnCommitBundle canonical digest parity Python <-> Rust).

### Phase B: Account & Devices End-to-End (harness core + desktop)
- [x] `cloud/session.py`: `CloudAccountManager` — keychain-persisted device identity (Ed25519 keypair via `storage/vault_keychain.py`) and session tokens, enroll-once/reuse `device_record_id`, JWT-`exp`-driven auto-refresh (401 -> rotate -> retry), offline-safe `CloudAccountError`; base URL from `--base-url` > `HEX_BACKEND_URL` (config `cloud.base_url`) > `http://127.0.0.1:8787`. (`HEX_CLOUD_BASE_URL` is reserved for the model-provider endpoint, agent/router.py.)
- [x] `cloud/auth_client.py`: `refresh()`, `list_devices()`, `revoke_device()`; `identity_material()`/`identity_from_material()` for keychain round-trip of the keypair.
- [x] ACP (`hex_cli/acp.py`): `cloud/auth/{status,register,login,logout}` + `cloud/devices/{list,revoke}` methods and `cloud/event` push notifications (login/logout/revoke) for the desktop.
- [x] CLI: `hex cloud {status,register,login,logout,devices,revoke}` (`hex_cli/commands/cloud_account.py`), human + `--json` output, getpass password prompt.
- [x] Desktop (`Hex-App`): typed `AcpClient`/`AcpBridge` cloud methods, `AcpEvent::CloudAccount` demux, Account modal (hand-rolled email/password entry, login/register, device roster + revoke + sign out), header device button and sidebar account footer wired (email + "Cloud connected"/"Local mode").
- [x] Tests: unit tests with memory keychain + cross-repo e2e (`tests/cloud/test_backend_integration.py`) booting real hex-backend under uvicorn: register -> login -> challenge enrollment -> device list -> re-login reuse -> self-revocation -> token rotation.

### Phase C: Updater, Remote Config & Signaling Live (harness core + desktop)
- [x] `cloud/auth_client.py`: `fetch_server_pubkey()`, `get_manifest(channel)`, `check_updates(token, installed, channel, platform)`, `evaluate_config(token, tier/channel/profile/beta)`; platform falls back to manifest `"any"` artifacts.
- [x] `cloud/session.py`: `check_updates()` / `evaluate_remote_config()` / `release_manifest()` — every envelope verified against `GET /v1/server/pubkey` before use; `access_token()` / `device_record_id()` providers for the signal link.
- [x] `cloud/flags.py`: process-wide verified-flags singleton (`flag_enabled()`, `active_kill_switches()`); `config_loader.py` maps config `cloud:` section (`base_url` -> `HEX_BACKEND_URL`, channel/profile/tier/beta vars). `models/model_metadata.py` intentionally NOT flag-gated — it is context-length probing with no natural flag consumers (documented deviation).
- [x] `cloud/signaling.py`: `SignalLink` — real `websockets.sync` client to `/v1/signal` with reconnect/backoff, token re-read per attempt, thread-safe `send_turn_ack`/`send_p2p_signal`/`request_failover`, `status()`, injectable connect factory; `websockets>=12.0` dependency.
- [x] ACP: `cloud/update/check`, `cloud/config/evaluate`, `cloud/signal/{start,stop,status}`; `cloud/auth/logout` stops the signal link.
- [x] CLI: `hex update` (`hex_cli/commands/update.py`) — human + `--json`, `--manifest` view, `--channel`; uses `harness_core.__version__` for `hex-core`.
- [x] Desktop: `CloudUpdatePlan`/`CloudFlags` wire types + `cloud_update_check`/`cloud_config_evaluate` bridge calls; startup/sign-in update check; update banner between header and feed (addition tint = eligible, deletion tint = mandatory/incompatible); header bell with count badge (pending approvals + update) routing to first approval or account modal.
- [x] Tests: local Ed25519-signed envelope units (`test_update_config.py`), SignalLink fake-socket units (`test_signal_link.py`), live-backend e2e additions (signed release check incl. yank rollback, manifest tamper detection, remote-config flags, real WS connect + outbound frames).

### Phase 1: Auth, Device Trust & Personal P2P Sync
- [x] Implement `cloud/auth_client.py` (client-side encrypted device IDs + auth/enrollment HTTP client).
- [x] Implement `cloud/signaling.py` (peer discovery, P2P signal routing, revocation & kill-switch listener).
- [x] Hook `cloud/auth_client.py` into `storage/vault_keychain.py` for OS Keychain persistence (via `cloud/session.py`).
- [x] Add the Python `SyncEnvelope`/`SyncStream` wire contract matching `crates/hex-protocol/src/p2p.rs`.
- [x] Add cursor-based ledger/dialogue export and import with base-hash verification, idempotent replay, atomic merges, and isolated hash-verified branches for divergent remote chains (`storage/ledger_sync.py`).
- [x] Add versioned cognition/memory manifests with three-way conflict preservation, deletion tombstones, safe skill packaging, and staged SkillSpector-gated activation/candidate/quarantine handling (`cloud/cognition_sync.py`).
- [x] Add authenticated Ed25519/X25519 handshake, directional AES-GCM framing, replay protection, and an in-memory loopback (`cloud/p2p_transport.py`).
- [x] Implement `cloud/sync_engine.py`: deterministic peer roles, workspace/capability negotiation, task catalogs, paged ledger acknowledgements, cognition acknowledgements, persistent per-peer cursors, conflict reporting, and encrypted two-instance loopback/WebSocket/QUIC tests.
- [x] Add a real WebSocket transport with loopback-only plaintext WS, certificate-verified WSS, mandatory client peer pinning, optional server allowlists, bounded connections, and encrypted `sync_engine.py` network tests (`cloud/p2p_transport.py`).
- [x] Add a QUIC transport with mandatory certificate verification and device pinning, `hex-p2p-v1` ALPN, one length-delimited encrypted stream per connection, optional server allowlists, bounded lifecycle cleanup, and incremental `sync_engine.py` network tests (`cloud/p2p_transport.py`).
- [x] Add WebRTC DataChannels with non-trickle SDP exchange, caller-supplied STUN/STUNS, device pinning, bounded frame chunking/backpressure, and encrypted `sync_engine.py` network tests (`cloud/webrtc_transport.py`).
- [x] Add a stateless ticket-paired relay with 256-bit capabilities, loopback-only plaintext or verified WSS, opaque ciphertext forwarding, strict control-message validation, lifecycle limits, and encrypted `sync_engine.py` network tests (`cloud/relay_transport.py`).
- [x] Automate WebRTC SDP and relay-ticket negotiation through authenticated signaling, with direct-transport fallback (`cloud/transport_broker.py`).
- [x] Shut down long-lived peer tunnels immediately on device revocation or an active connectivity kill switch (`cloud/transport_broker.py`).
- [x] Add `hex sync` CLI/ACP wiring and expose the shared sync engine through the control plane, including persistent signaled WebRTC/relay sessions (`cloud/sync_control.py`, `hex_cli/commands/sync.py`).
- [x] Add cloud package to `pyproject.toml` and wire CLI subcommands (`hex cloud status/register/login/logout/devices/revoke`, `hex sync status/run`).

### Phase 2: Component Updater & Remote Configuration
- [x] Implement `cloud/updater.py` (signed manifest verifier, compatibility gate, rollback checkpoints).
- [x] Implement `cloud/remote_config.py` (signed flag & routing merger with local-denial precedence).
- [x] Hook `cloud/remote_config.py` into `harness_core/config_loader.py` (config `cloud:` section -> `HEX_BACKEND_URL` + channel/profile/tier/beta env) and add `hex update` (Phase C). `models/model_metadata.py` deviation: it is offline context-length probing with no flag consumers; artificial gating skipped.

### Phase 3: Team Mesh, Post-Turn Replication & Failover
- [x] Implement `cloud/team_mesh.py` (`TeamMeshCoordinator`, monotonic `host_epoch` fencing, `TurnCommitBundle` validation).
- [x] Add the verified-turn hook in `agent/orchestrator.py` (`team_turn_hook` + `_commit_verified_team_turn`), presence hook, CoW delta packager in `storage/cow.py`, durable outbox, sequence allocator, replication service, history archive, retention pruning, and doctor.
- [x] Implement signed exact-invocation Team approvals in `cloud/team_approval.py` / `cloud/team_runtime.py` (`owner`/`admin`/`developer` allowed; `observer` denied) while retaining local leases in `agent/approval_lease.py`; add `hex team` control-plane commands.
- [x] Add typed `crates/hex-protocol` models and wire the `Hex-App` Team UI: session/roster/Coordinator status, approvals, handoff, soft scopes, activity, blackboard, peer queries, shared task queue, conflict reporting, provider-key vault, replication doctor, and pruning.

### Phase 4: Skill/Plugin Registry & Integrations
- [x] Implement `cloud/registry_client.py` (sparse-index search, signed install manifests, local `SkillSpector` check).
- [x] Connect OAuth connectors to `hex-backend` `/v1/integrations/*`: `cloud/integrations_client.py` (catalogue, PKCE start/callback, connect, list, rotate, health, disconnect — tokens never returned to clients), `hex cloud integrations` CLI, and live-backend e2e tests; chat gateways resolve connector state through the same client.

### Phase 5: Cloud Workers, Telemetry, Notifications & Support
- [x] Implement `cloud/cloud_tasks.py`, `cloud/telemetry.py`, `cloud/support_client.py`, and `hex doctor --bundle`.
- [x] Wire live WebSocket notifications from `cloud/signaling.py` into `Hex-App` (`cloud/event` push channel). `hex-tui` remains out of scope.

### Phase 6: Optional Managed Model Serving & Inference Gateway (Dormant on Day 1)
- [x] Add dormant `providers/hex_gateway_provider.py` wired to `agent/router.py` (bypassed unless `HEX_INFERENCE_GATEWAY_ENABLED=true`), forwarding `prefix_cache_key` for KV-cache sticky routing on rented GPUs.

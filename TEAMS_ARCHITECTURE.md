# HEX Teams Architecture

> Implemented multi-device collaboration for the HEX Agent, with matching ACP models and Hex Desktop controls.

## Overview

HEX Teams coordinates a shared project session across enrolled devices. One eligible online device is the **Primary Host**; other eligible devices act as replica peers. The active Coordinator serializes verified turn commits, while peer-authored work, activity, approvals, and provider-key transfers travel over authenticated encrypted peer sessions.

The implementation lives in [`cloud/`](cloud/), the agent hooks in [`agent/orchestrator.py`](agent/orchestrator.py), the control plane in the sibling [`hex-backend`](../hex-backend/README.md), and the desktop controls in [`Hex-App`](../Hex-App/README.md). The backend stores coordination metadata, not chats, source code, cognition files, or provider API keys.

### Delivered versus target design

This document describes the shipped implementation. The earlier target design named Iroh, Jujutsu packs, BLAKE3, and dedicated ALPN streams. Those are **not** the current wire model:

- Direct secure sessions use `aioquic` QUIC, WebSocket/WSS, or an in-memory transport. The personal sync command can also select these transports.
- Team runtime transport selection is `auto`, `webrtc`, or `relay`. WebRTC uses `aiortc`; the relay is HEX's ticket-paired encrypted WebSocket relay.
- There is no Iroh dependency, Iroh Node ID, QNT, or Iroh ALPN stream.
- Turn replication uses SHA-256 hashes over canonical JSON and a base64 tar delta, not Jujutsu change packs or BLAKE3.
- `jj` is an optional conflict-reporting adapter for an existing colocated Jujutsu workspace. Teams and copy-on-write execution do not require it.
- Team modes are logical states of `TeamMeshCoordinator`, not values of `ExecutionMode`.

## 1. Trust and roles

Device enrollment binds a device record to its Ed25519 public key through a backend challenge. Peer transport performs its own Ed25519-authenticated handshake, derives session keys with X25519/HKDF, and frames application bytes with AES-256-GCM (`hex-p2p-v1` / `HXP1`). Remote plaintext WebSockets are not accepted as secure peer transports.

The backend wire and RBAC role names are:

| Role | Host / turn / approval eligibility |
| :--- | :--- |
| `owner` | Eligible |
| `admin` | Eligible |
| `developer` | Eligible |
| `observer` | Excluded from hosting, turn authorship, activity authorship, and Team approval decisions |

Eligibility also requires a trusted, non-revoked device. The runtime's peer-link allowlist includes host-eligible `owner`, `admin`, and `developer` devices; observers are not treated as replication or vault peers.

## 2. Coordinator, heartbeat, and failover

Creating a backend project session establishes a signed host lease. Each lease contains a monotonically increasing `host_epoch`; every turn, activity event, and approval is bound to the session and epoch.

- The backend signaling hub defaults to a **3-second** Coordinator heartbeat and a **10-second** stale timeout.
- Heartbeats are accepted only from the active Coordinator at the current epoch.
- Automatic failover considers trusted, online, host-eligible members and prefers the highest verified applied turn sequence. Tied candidates are selected randomly.
- Explicit handoff targets one eligible online device and requires member-management permission.
- Failover increments the epoch. Stale-epoch commits and activity are rejected, preventing two Coordinators from advancing the same sequence.
- A peer uses catch-up and local replication history to recover missing turns; persisted pending turns remain available for later flush.

The coordinator reports `LOCAL`, `TEAM_PRIMARY_HOST`, or `TEAM_REPLICA_PEER`. These strings are internal Team mesh states. [`agent/models.py`](agent/models.py) intentionally defines only `ExecutionMode.STANDARD` and `ExecutionMode.FAST_PATH`.

## 3. Agent integration

`HarnessOrchestrator` accepts `team_turn_hook` and `team_presence_hook`. Teams do not add new execution modes:

1. State changes notify the Team runtime through the presence hook.
2. The existing standard or fast-path flow executes the task in a copy-on-write workspace.
3. Only after completion, verification, and proof generation does `_commit_verified_team_turn()` invoke the turn hook.
4. The runtime packages the verified delta and persists it in the durable outbox.
5. A local Coordinator commits and fans out the turn; a replica peer submits it to the Coordinator.

Local temporal/session approval leases remain in [`agent/approval_lease.py`](agent/approval_lease.py). Signed cross-device Team approvals and role enforcement live in [`cloud/team_approval.py`](cloud/team_approval.py) and [`cloud/team_runtime.py`](cloud/team_runtime.py). These are separate mechanisms.

## 4. Slow lane: verified turn replication

### Turn reservation

`TeamScopeAllocator` reserves the next `turn_seq` against a verified backend lease. It combines an in-process lock with an OS process lock and rejects another task already owning that sequence. The allocation is:

```json
{
  "project_session_id": "dev_...",
  "host_epoch": 1,
  "turn_seq": 1
}
```

This is turn-sequence fencing, not an AST-level file-lock table. The fast-lane scope claims below provide separate advisory blast-radius coordination.

### Durable outbox

`TeamTurnOutbox` records the task ID, attempt ID, workspace directory, base snapshot, and signed proof before publication. A verified turn can therefore survive a disconnected or failed peer. Default history bounds are 256 records and 1 GiB; individual payloads are bounded to 64 MiB.

### Signed commit bundle

[`cloud/team_mesh.py`](cloud/team_mesh.py) defines the exact bundle fields:

```json
{
  "project_session_id": "dev_...",
  "host_epoch": 1,
  "turn_seq": 1,
  "cow_delta_sha256": "sha256:<64 lowercase hex>",
  "ledger_chain_tip": "sha256:<64 lowercase hex>",
  "memory_delta_sha256": "sha256:<64 lowercase hex>",
  "proof_merkle_root": "<64 lowercase hex>"
}
```

The signed envelope adds `author_device_record_id`, `protocol_version`, and an `ed25519:` signature. Its signing domain is `hex/turn-commit-bundle/v1\0`. `compute_digest()` hashes canonical JSON with SHA-256:

```python
json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
```

The bundle does **not** carry a `jj_change_id`, Git tree OID, BLAKE3 pack hash, touched-symbol list, ledger checkpoint sequence, or blackboard notes.

### Replication payload and validation

The separate payload carries the base workspace tree hash, base64 delta archive, signed proof, complete ledger delta, and cognition manifest. `TeamReplicationService` verifies:

- exact field sets and protocol versions;
- the bundle signature and the signed proof against the enrolled author key;
- session, epoch, turn, author, task, and Merkle-root agreement;
- archive SHA-256, archive size, extraction safety, and sensitive-path exclusions;
- ledger chain continuity and the signed ledger-chain tip;
- cognition manifest ownership and SHA-256;
- base-tree agreement and that the resulting workspace actually advances.

The default archive limit is 48 MiB, expanded workspace limit is 512 MiB, and ledger delta limit is 10,000 events. Application is staged and recoverable. Reapplying an identical turn is idempotent; reusing a sequence or digest with different content is rejected.

`TeamHistory` archives signed turns, payloads, and backend receipts. `TeamReplicationService.retention_prune()` can bound historical records and remove orphaned staging/snapshots while preserving the base snapshot and pending journal needed for the next turn. `doctor_report(deep=True)` checks base trees and reports disk usage, pending turns, and integrity problems.

## 5. Fast lane: presence, activity, and coordination

[`cloud/team_fastlane.py`](cloud/team_fastlane.py) defines signed, epoch-bound activity events with this shape:

```json
{
  "version": 1,
  "event_id": "...",
  "kind": "PEER_STATE",
  "project_session_id": "dev_...",
  "host_epoch": 1,
  "author_device_record_id": "dev_...",
  "created_at": 0,
  "summary": "...",
  "paths": [],
  "symbols": [],
  "data": {}
}
```

Implemented event kinds are `PEER_STATE`, `INTENT_CLAIM`, `SCOPE_RELEASE`, `CONTRACT_CHANGE`, `BLACKBOARD_NOTE`, `PEER_QUERY_ANSWER`, `TASK_OFFER`, and `CONFLICT_RECONCILE_NEEDED`. Peer states are `IDLE`, `PLANNING`, `RUNNING`, `VERIFYING`, and `COMPLETED`.

Scope claims are advisory coordination hints with a 1–300 second TTL. They can be renewed or released. Activity text is redacted, path metadata is validated, credential paths are rejected, and events are capped at 24 KiB. Signatures use `hex/team-activity/v1\0`.

`TeamRuntime.peer_activity_advisor()` can filter peer activity through Graphify before it influences a local model prompt. Peer queries are bounded, target another eligible device, and cache a signed answer event. They do not bypass model, tool, or secret-egress policy.

## 6. Task queue

The shared queue is implemented as signed fast-lane `TASK_OFFER` events, not backend task storage:

1. `offer_task(task_id, goal, paths=..., symbols=...)` publishes an open offer.
2. `offered_tasks()` returns the still-open offers for the current epoch.
3. `claim_task(...)` acquires a soft scope claim and publishes the claim state and claim ID.
4. `claim_next_task(...)` selects the first open offer whose advertised path scope does not overlap the caller's requested paths.

Hex Desktop exposes offer, list, claim, scope renew/release, and status controls. Claiming work does not itself execute a model turn or bypass approvals.

## 7. Remote Team approvals

[`cloud/team_approval.py`](cloud/team_approval.py) signs exact invocation requests and one-time decisions with Ed25519 under `hex/team-approval/v1\0`. A request binds session, epoch, task, tool, risk class, argument SHA-256, summary, author, nonce, creation time, and expiry. Request lifetimes are limited to 300 seconds.

`TeamApprovalBridge` races the local operator's approval path against valid signed remote decisions. Remote decisions fail closed: malformed, stale, mismatched, replayed, unauthorized, or observer-authored decisions do not approve a tool call. Only `owner`, `admin`, and `developer` roles can respond.

This does not replace the local 15-minute session lease. It provides the cross-device decision channel for a specific pending invocation.

## 8. Provider-key vault

Provider API keys move directly between enrolled devices through [`cloud/key_vault.py`](cloud/key_vault.py):

- at rest, keys live only in the OS keychain under `hex.provider-keyvault`;
- the payload kind is `hex/key-vault/1`;
- a transfer is addressed to an authenticated peer and its enrolled Ed25519 signing key;
- `push` sends selected existing provider keys; `pull` requests selected providers from a peer;
- the receiver verifies that `from_device` matches the authenticated sender before importing;
- supported providers are `anthropic`, `openai`, `gemini`, `antigravity`, `openrouter`, `hex_gateway`, and `custom`;
- a transfer carries at most eight keys, at most 8,192 characters per key, and at most 256 KiB per frame.

Vault ACP responses report provider IDs, peer/device IDs, and transfer results—never key values. Backend databases, telemetry, support archives, proof bundles, replication stores, and logs do not receive provider keys. Hex Desktop's Teams panel lists stored provider IDs and eligible vault peers without displaying secrets.

## 9. Transport and wire control

`SecurePeerSession` provides authenticated encrypted byte streams. Team control messages are versioned JSON objects over that session; large turn payloads use 512 KiB chunks with an aggregate 64 MiB limit. Team protocol version 1 includes:

| Area | Message types |
| :--- | :--- |
| Session / scope | `team_hello`, `team_scope_request`, `team_scope_result`, `team_scope_error` |
| Turn replication | `team_turn_begin`, `team_turn_submit`, `team_turn_ack`, `team_turn_error` |
| Recovery | `team_catchup_request`, `team_catchup_result` |
| Activity / queries | `team_activity`, `team_activity_submit`, `team_activity_ack`, `team_activity_error`, `team_query_request`, `team_query_result`, `team_query_error` |
| Approvals | `team_approval_request`, `team_approval_decision`, `team_approval_ack`, `team_approval_decision_ack` |

There are no separate `hex/presence/1`, `hex/delta/1`, `hex/query/1`, or `hex/ui-feed/1` ALPN streams. Personal sync has its own versioned ledger/cognition control protocol and supports WebSocket, QUIC, signaled WebRTC, and signaled relay transports.

## 10. Workspace and cognition boundaries

Team turns replicate the verified workspace delta, ledger delta, signed proof, and cognition manifest. The delta publisher excludes credential files, ignored runtime directories, databases/WAL files, and other sensitive workspace paths.

`JujutsuWorkspaceAdapter` is created only when `jj` is installed and the workspace has a colocated `.jj` directory. `check_and_report_conflicts()` can publish bounded `CONFLICT_RECONCILE_NEEDED` activities. The adapter does not make Jujutsu mandatory and does not provide automatic semantic conflict resolution.

## 11. Operational surface

Harness CLI commands include `hex team`, `hex sync`, and `hex doctor --bundle`. ACP exposes typed Team lifecycle, activity, task, replication, approval, and vault methods to Hex Desktop.

A Teams session starts only with a backend Team session and signed host lease. If signaling, the lease, eligible peers, or an encrypted transport is unavailable, the runtime reports the error rather than treating the session as replicated. Local non-Team execution remains available independently.

Useful checks:

```bash
python -m pytest tests/cloud/ -v
cargo test -p hex-protocol
```

## 12. Module map

| Module | Responsibility |
| :--- | :--- |
| `cloud/team_runtime.py` | Team lifecycle, roster/role checks, peer links, hooks, activity, queue, vault, and status |
| `cloud/team_mesh.py` | Host-lease fencing, signed bundles/ACKs, epoch and sequence validation |
| `cloud/team_transport.py` | Versioned Team control messages, chunking, receipts, catch-up, approvals |
| `cloud/team_scope.py` | Locked next-turn allocation against verified leases |
| `cloud/team_outbox.py` | Durable verified-turn staging and bounded history |
| `cloud/team_replication.py` | Delta/proof/ledger/cognition validation, application, pruning, doctor |
| `cloud/team_history.py` | Signed turn and receipt archive |
| `cloud/team_fastlane.py` | Signed activity, advisory scope claims, blackboard, peer answers |
| `cloud/team_presence.py` | Presence event mapping into fast-lane peer state |
| `cloud/team_approval.py` | Signed exact-invocation requests, one-time decisions, approval bridge |
| `cloud/key_vault.py` | OS-keychain provider-key payloads and authenticated peer transfer validation |
| `cloud/p2p_transport.py` | Authenticated encrypted in-memory, WebSocket/WSS, and QUIC sessions |
| `cloud/webrtc_transport.py` | Signaled WebRTC DataChannel peer transport |
| `cloud/relay_transport.py` | Ticket-paired stateless encrypted relay transport |
| `cloud/sync_engine.py` | Personal ledger and cognition synchronization |
| `cloud/cognition_sync.py` | Versioned cognition manifests and validated skill installation |
| `storage/cow.py` | Workspace snapshots/deltas and optional Jujutsu conflict adapter |
| `storage/ledger_sync.py` | Hash-chained event export, validation, and merge |
| `crates/hex-protocol/` | Shared Rust ACP request/result/event models and wire compatibility |
| `Hex-App/src/ui/teams.rs` | Desktop Teams status, queue, scope, approval, handoff, and vault controls |

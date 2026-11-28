# `hex-protocol`

**Shared ACP JSON-RPC 2.0 client, typed wire models, unified diff parser, and control-plane/Teams schemas for HEX Agent.**

`hex-protocol` (`edition = "2021"`, `version = "0.1.0"`) is shared by the native terminal cockpit ([`hex-tui`](../hex-tui/README.md)) and GPUI desktop app ([`hex-desktop`](../../../Hex-App/README.md)). It connects Rust frontends to `python -m harness_core.client.cli acp` and mirrors the Python ACP and Teams contracts.

## Overview

- **Protocol dialect:** JSON-RPC 2.0 over newline-delimited frames using HEX's ACP-style dialect (`protocolVersion: "2024-11-05"`), with streaming text/thought deltas, tool lifecycles, approval gates, Plan / Agent / Code session modes, structured todos, durable plan artifacts, blocking clarification, paged history, model discovery, settings, projects, cloud accounts, Teams, and the provider-key vault.
- **Lossless notifications:** request/response multiplexing is separate from inbound notification fan-out. Consumers can use a broadcast feed or a byte-budgeted lossless `mpsc` queue with semaphore backpressure.
- **Cross-language parity:** golden digests and replay fixtures cover canonical JSON shapes shared with `hex_cli/acp.py` and `cloud/team_mesh.py`.
- **Typed client versus server inventory:** the Python ACP server dispatches the runtime method inventory. `AcpClient` provides typed convenience methods for the surfaces listed below; additional server methods can be invoked through the generic request API.

## Core Stack

| Dependency | Purpose |
| :--- | :--- |
| `tokio` | Async subprocess/stdio I/O, framing, timeouts, and channels |
| `serde`, `serde_json` | Camel-case ACP and snake-case backend/Teams serialization |
| `sha2` | Canonical SHA-256 for `TurnCommitBundle` |
| `thiserror`, `anyhow` | Typed errors and propagation |
| `futures`, `log` | Async utilities and child-stderr draining |

## Module Architecture

```text
crates/hex-protocol/
├── Cargo.toml
├── src/
│   ├── lib.rs       # Module exports and top-level re-exports
│   ├── client.rs    # AcpClient, subprocess/stream transport, typed RPC methods
│   ├── models.rs    # ACP, project, provider, cloud, Teams, and vault wire models
│   ├── diff.rs      # Unified diff parser and side-by-side alignment
│   ├── error.rs     # AcpError
│   ├── backend.rs   # Ed25519 control-plane contracts
│   └── p2p.rs       # TurnCommitBundle, SyncEnvelope, SyncStream, ElectionVote
└── tests/
    ├── protocol_test.rs   # Transport, diff, paging, approvals, projects, Teams/vault
    └── live_acp_test.rs   # Optional live Python ACP subprocess handshake
```

## 1. Asynchronous JSON-RPC Client

### Transport and Resource Guards

- `AcpClient::from_streams(reader, writer)` accepts any async duplex transport.
- `AcpClient::spawn(command, args, cwd)` spawns a child with piped stdio, `kill_on_drop(true)`, and non-blocking stderr draining.
- `AcpClient::spawn_acp_server(workspace_root)` locates the engine through `HEX_REPO_ROOT`, workspace/executable ancestry, or sibling checkout discovery. Python resolution checks `HEX_PYTHON_BIN`, `VIRTUAL_ENV`, the repository `.venv`, `python3`, then `python`, validating `harness_core.client.cli` and `yaml` imports.
- `MAX_WIRE_FRAME_BYTES = 8 MiB` bounds inbound lines.
- `NOTIFICATION_BUFFER_BYTES = 16 MiB` bounds lossless notification retention with semaphore permits.
- The default request timeout is 60 seconds and is configurable with `set_timeout`.
- `subscribe()` provides a broadcast feed; `subscribe_closed()` reports authoritative EOF/transport loss; `subscribe_lossless()` provides backpressure.

### Typed RPC Methods

- **Lifecycle:** `initialize`, `ping`, `close`, `negotiated_contract`, `supports_feature`
- **Sessions:** `session_new`, `session_load`, `session_load_paged`, `session_load_task_paged`, `session_list`, `session_rename`, `session_delete`, `session_archive`, `session_pin`, `session_models`, `session_set_mode`
- **Turns and history:** `session_prompt`, `session_prompt_params`, `session_prompt_paged`, `session_prompt_with_attachments`, `session_cancel`, `session_command`, `session_history`, `session_history_content`, `session_tool_result`, `session_subagents`
- **Clarification:** `session_clarify_response`
- **Approvals and tools:** `session_approval_decision`, `session_approval_decision_with_ttl`, `tools_list`, `tools_call`, `tools_policy_get`, `tools_policy_set`
- **Configuration and providers:** `config_get`, `config_set`, `providers_list`, `set_provider_credential`, `delete_provider_credential`, `set_provider_endpoint`
- **Projects:** `project_list`, `project_add`, `project_switch`, `project_remove`
- **Maintenance:** `gc_preview`
- **Cloud account/devices:** `cloud_auth_status`, `cloud_auth_register`, `cloud_auth_login`, `cloud_auth_logout`, `cloud_devices_list`, `cloud_devices_revoke`, `cloud_update_check`, `cloud_config_evaluate`
- **Teams lifecycle:** `team_start`, `team_status`, `team_stop`, `team_connect`, `team_handoff`, `team_disconnect`, `team_flush`
- **Teams activity and scopes:** `team_activity_status`, `team_scope_claim`, `team_scope_release`, `team_scope_renew`, `team_blackboard_note`, `team_contract_change`, `team_peer_query`
- **Teams approvals and queue:** `team_approval_status`, `team_approval_respond`, `team_task_offer`, `team_task_claim`, `team_task_list`
- **Teams maintenance:** `team_conflict_report`, `team_replication_doctor`, `team_replication_prune`
- **Provider-key vault:** `vault_status`, `vault_push`, `vault_pull`, `vault_activate`

The Python server additionally exposes personal sync, signaling, telemetry, support, and notification methods under `cloud/*`. The current `AcpClient` does not provide named convenience methods for each of those RPCs; callers that need them use `send_request` with the server's wire contract. Registry and integration management remain CLI/backend surfaces rather than ACP methods.

## 2. Typed Wire Models

### Core ACP and Streaming

- `RequestId`, `JsonRpcRequest`, `JsonRpcResponse`, `JsonRpcError`, `JsonRpcNotification`
- `Role`, `ContentBlock`, `Message`, `SessionStatus`
- `ClientInfo`, `ClientCapabilities`, `InitializeParams`, `ServerInfo`, `ServerCapabilities`, `InitializeResponse`
- Session create/load/history/paging/prompt/cancel/list/mutation models
- `SessionMode`: lowercase `plan`, `agent`, and `code`, with `ask` accepted as a Plan alias and Agent as the default
- `SessionUpdateNotification`: `agent_response`, `agent_thought`, `tool`, `stream_end`, and terminal `status`, with optional `SessionUsage`, `mode`, `todos`, and `plan`
- `TodoItem`, `TodoStatus`, and `PlanArtifact` provide typed planning snapshots
- `ClarifyRequestNotification`, `ClarifyResponseParams`, and `ClarifyResponseResult` for blocking clarification
- `ToolUpdate`: nested start/complete/error lifecycle, duration, payload, and optional diff
- `ApprovalRequestNotification`, `ApprovalDecisionParams`, `ApprovalDecisionResponse`
- `SessionCommand*`, `ToolResultPage*`, `SubagentInfo`, `SessionSubagentsResponse`

Session mode is live-session state: `session/new`, `session/load`, and restarted sessions default to Agent, while prompts carry the selected mode and `session/update` announces runtime changes. Todo and plan fields are session-scoped structured snapshots/artifacts; plan paths are confined to `.hex/plans/*.md` by the runtime. `session/clarifyRequest` is a server notification that blocks the turn until the owning session answers through `session/clarifyResponse`, skips, times out, is canceled, or is superseded.

### Configuration, Providers, and Tools

- `SettingsConfig` with model, runtime, web-search, cloud, learning, retention, and notification settings
- `ConfigSettingKind`, `ConfigSettingSpec`, `ConfigSettingsSchema`, `ConfigGetResponse`, revision-checked `ConfigSetResponse`
- `ProviderDescriptor`, `ProvidersListResponse`, credential source/storage and mutation models, endpoint mutation response
- `CatalogModel`, `ModelCatalog`, `ToolDefinition`, `ToolsListResponse`, `ToolPolicyMode`, `ToolPolicyEntry`, `ToolsPolicyResponse`, `ToolPolicyMutationResponse`
- `GcPreviewResponse`, `ToolCallParams`, `ToolCallResponse`

Provider credential responses describe storage source and mutation status. They do not return secret values.

### Projects, Cloud, Teams, and Vault

- `ProjectRecord`, `ProjectListResponse`, `ProjectMutationResponse`, `ProjectRemoveResponse`
- `CloudAuthStatus`, `CloudDevice`, `CloudDevicesList`, `CloudRevokeResult`, `CloudEvent`, `CloudUpdateItem`, `CloudUpdatePlan`, `CloudFlags`
- `TeamPeerStatus` includes the peer signing public key used to authenticate direct vault transfers
- `TeamRuntimeStatus`, `TeamEvent`, `TeamActivityEvent`, `TeamScopeLock`, `TeamActivityStoreStatus`, `TeamActivityStatus`, `TeamActivityMutation`
- Scope claim/release/renew, blackboard note, contract change, and peer-query params/results
- `TeamTaskOfferParams`, `TeamTaskClaimParams`, `TeamTaskClaimResult`, `TeamTaskOfferData`, `TeamTaskOffer`, `TeamTaskList`
- `TeamApprovalRequest`, `TeamApprovalStatus`, `TeamApprovalRespondParams`, `TeamApprovalResponse`, `TeamHandoffParams`
- `TeamConflictReport`, `TeamConflictReported`, `TeamReplicationSessionHealth`, `TeamReplicationProblem`, `TeamReplicationDoctor`, `TeamReplicationPruneParams`, `TeamReplicationPruneResult`
- `VaultStatus`, `VaultTransferParams`, `VaultTransferResult`, `VaultActivateResult`

Teams and vault results carry IDs, roles, state, hashes, and transfer metadata. Provider API keys are never serialized into ACP responses.

## 3. Unified Diff Parser

`UnifiedDiff::parse(raw)` handles `diff --git`, new/deleted file modes, binary markers, `---`/`+++` paths including `/dev/null`, hunks, context/addition/deletion lines, tracked line numbers, and `\ No newline at end of file` metadata. `side_by_side(file_index)` aligns deletion/addition runs for two-column diff viewers.

## 4. Control-Plane and Teams Schemas

- `backend.rs`: `ServerPubkey`, `SignedEnvelope`, `DeviceEnrollment`, `HostLease`, `ComponentSpec`, and `ReleaseManifest`.
- `p2p.rs`: `TurnCommitBundle` and `SignedTurnCommitBundle` use canonical JSON SHA-256 and match Python `cloud/team_mesh.py`.
- `SyncStream` contains `Ledger`, `Cognition`, and `Workspace`. **`Workspace` is reserved; personal `SyncEngine` advertises only ledger and cognition.** Verified Team turns replicate workspace deltas through the Teams protocol.
- `SyncEnvelope` and `ElectionVote` model encrypted personal-sync envelopes and Coordinator election records.

The shipped transport stack is `aioquic` QUIC, `aiortc` WebRTC, WebSocket/WSS, and HEX's encrypted relay. These Rust schemas do not imply an Iroh dependency. Jujutsu remains an optional conflict-reporting adapter on the Python side.

## 5. Error Model

`AcpError` covers `Io`, `Json`, `Rpc(JsonRpcError)`, `ConnectionClosed`, `Timeout`, `ChannelClosed`, `InvalidResponse`, and `ProcessExited(Option<i32>)`.

## Usage

```rust
use hex_protocol::client::AcpClient;
use hex_protocol::models::ClientInfo;

async fn run() -> Result<(), hex_protocol::AcpError> {
    let client = AcpClient::spawn_acp_server(None).await?;
    let init = client.initialize(Some(ClientInfo {
        name: "my-client".into(),
        version: "0.1.0".into(),
    })).await?;
    let mut updates = client.subscribe_lossless().await;
    let session = client.session_new(None, None).await?;
    println!("Connected to {} ({})", init.server_info.name, session.session_id);
    Ok(())
}
```

## Environment Variables

- `HEX_PYTHON_BIN`: explicit Python interpreter.
- `VIRTUAL_ENV`: virtual environment searched before the repository `.venv` and system Python.
- `HEX_REPO_ROOT`: engine-root override.

## Build and Verification

```bash
cargo build -p hex-protocol
cargo test -p hex-protocol
cargo clippy -p hex-protocol --all-targets
```

`protocol_test.rs` covers duplex lifecycle, concurrent multiplexing, diffs, paging, approvals, projects, and Teams/vault contracts. `live_acp_test.rs` exercises a live Python server when its runtime dependencies are available and skips gracefully otherwise. Inline unit suites live in `client.rs`, `models.rs`, `diff.rs`, `backend.rs`, and `p2p.rs`.

# HEX Roadmap — Delivered Platforms and Deferred Work

**Version:** 2.0  
**Updated:** 2026-11-28  
**Normative references:** [Backend Plan](BACKEND_PLAN.md), [Teams Architecture](TEAMS_ARCHITECTURE.md), [System Architecture](docs/architecture/ARCHITECTURE.md), [Desktop Motion Plan](ANIMATIONS_PLAN.md), and the sibling [backend PRD](../hex-backend/PRD.md).

Backend integration phases A–G, the Harness Teams runtime, and the desktop Teams surface are delivered. This file now distinguishes shipped behavior from product ideas that remain unscheduled. The backend PRD remains a requirements document; where it differs from the implementation, [Backend Plan](BACKEND_PLAN.md) and [Teams Architecture](TEAMS_ARCHITECTURE.md) describe the current system.

Standing delivery rules remain: commit completed work, never push without an explicit request, and never add the sibling backend or runtime data to this repository. Team and account surfaces are desktop-first. Signed backend envelopes are verified against the advertised server identity before use.

## Delivered Backend Integration

| Phase | Delivered capability | Primary implementation |
| :--- | :--- | :--- |
| **A** | Ed25519 server identity, signed JWTs, challenge-based device enrollment, AES-256-GCM secret envelopes, and shared Rust control-plane schemas | `cloud/`, `crates/hex-protocol/src/backend.rs`, backend auth/devices/security services |
| **B** | Cloud account/device management, ACP account methods, `hex cloud`, and desktop account controls | `cloud/account.py`, `hex_cli/commands/cloud_account.py`, `Hex-App` |
| **C** | Signed release checks, remote configuration and flags, WebSocket signaling, update notifications, and desktop settings | `cloud/flags.py`, `cloud/signaling.py`, `hex_cli/acp.py`, `hex_cli/commands/update.py` |
| **D** | Team roster/RBAC, project sessions, Coordinator leases, verified turn replication, durable outbox, catch-up/history, approvals, fast-lane activity, shared task queue, provider-key vault, ACP/CLI/desktop surfaces | `cloud/team_*.py`, `cloud/key_vault.py`, `agent/orchestrator.py`, `crates/hex-protocol/src/{client,p2p}.rs`, `Hex-App/src/ui/teams.rs` |
| **E** | Authenticated E2EE personal sync for ledger and cognition; WebSocket, QUIC, WebRTC, and relay transports | `cloud/p2p_transport.py`, `cloud/sync_engine.py`, `cloud/sync_control.py`, `storage/ledger_sync.py`, `cloud/cognition_sync.py` |
| **F** | Signed sparse-index registry, OAuth integration catalogue/connections/health checks, ACP methods, and CLI commands | `cloud/registry_client.py`, `cloud/integrations.py`, `hex_cli/commands/registry.py` |
| **G** | Cloud task/worker lifecycle, privacy-bounded telemetry, notifications, support tickets, redacted diagnostic bundles, and a dormant managed inference adapter | `cloud/cloud_tasks.py`, `cloud/telemetry.py`, `cloud/notifications.py`, `cloud/support_client.py`, `providers/hex_gateway_provider.py` |

Implementation landmarks are Harness commits `283db24` and `1b00425`, backend commit `5a62bf3`, and desktop commit `2ca02dd`. Subsequent fixes are part of the delivered baseline.

## Current Architectural Boundaries

### Teams

- A peer authors and signs its turn; the Coordinator sequences it and fans it out. This is not a model where only the Primary Host may execute work.
- `HarnessOrchestrator` integrates through `team_turn_hook` and `team_presence_hook`. `ExecutionMode` remains `STANDARD` or `FAST_PATH`; `LOCAL`, `TEAM_PRIMARY_HOST`, and `TEAM_REPLICA_PEER` are logical Coordinator states.
- Replication uses verified CoW tar deltas, canonical JSON SHA-256, signed `TurnCommitBundle` records, host-epoch fencing, acknowledgements, and durable catch-up state.
- The shipped transports are `aioquic` QUIC, `aiortc` WebRTC, WebSocket/WSS, and HEX's ticket-paired encrypted relay. There is no Iroh dependency or Iroh ALPN stream.
- Jujutsu is an optional conflict-reporting adapter for an existing colocated `.jj` workspace. Neither CoW execution nor Team replication requires it.
- Local temporal approval leases remain in `agent/approval_lease.py`. Remote Team approval signatures and RBAC live in `cloud/team_approval.py` and `cloud/team_runtime.py`.
- Provider keys move directly between authenticated enrolled devices through `cloud/key_vault.py` and are stored only in the OS keychain. They do not enter the backend database, ACP responses, logs, telemetry, or support bundles.

See [Teams Architecture](TEAMS_ARCHITECTURE.md) for the exact wire schema, limits, roles, failover behavior, and operational commands.

### Personal Sync and Cloud Services

- `SyncEngine` advertises only `ledger` and `cognition`. `SyncStream.Workspace` is reserved by the shared contract but is not an active personal sync capability. Workspace deltas replicate through verified Team turns.
- Personal sync commands are `hex sync status` and `hex sync run`; ACP exposes `cloud/sync/status` and `cloud/sync/run`.
- Cloud task workers use `cloud/cloud_tasks.py` and `hex cloud worker`; there is no `CLOUD_WORKER` execution mode.
- The managed inference adapter is dormant unless both client and backend are enabled. The client gate is `HEX_INFERENCE_GATEWAY_ENABLED=true`; it also requires a signed-in token and an allowed loopback or HTTPS backend URL. It never becomes a fallback provider.
- Mixture-of-Agents is a programmatic `ReActLoop` capability configured with `ReActConfig(moa_config=...)`. There is no YAML `moa:` parser or `/moa` client command.

## Operator Command Inventory

| Command | Current subcommands |
| :--- | :--- |
| `hex cloud` | `status`, `register`, `login`, `logout`, `devices`, `revoke`, `task`, `worker`, `integrations` |
| `hex registry` | `search`, `get`, `install` |
| `hex telemetry` | `status`, `record`, `latency` |
| `hex support` | `list`, `create` |
| `hex notifications` | `set` |
| `hex sync` | `status`, `run` |
| `hex team` | `list`, `create`, `invite`, `accept`, `members`, `role`, `sessions`, `session-create`, `lease`, `failover` |
| `hex project` | `list`, `add`, `use`, `switch`, `prune`, `clean` |
| `hex doctor` | Diagnostics plus `--bundle [PATH]` for a redacted local support archive |

The slash catalog contains 53 commands: 46 available in the Python console, 35 in the Rust TUI, and 24 through ACP. The ACP server currently dispatches 77 methods. See [CLI documentation](hex_cli/README.md) and [protocol documentation](crates/hex-protocol/README.md).

## Delivered Desktop Work

The source-built GPUI app now provides live ACP chat, lossless coalesced streaming, reasoning disclosures, tool diffs, approval cards and modals, attachments, real token usage, session lifecycle/search/history, model selection, editable settings, cloud account/update controls, registered-project switching, the Teams workspace, and a native Extensions manager.

- **DX1 — Shell honesty:** real usage reporting; removed dead controls and misleading placeholder navigation.
- **DX2 — Session management:** rename, delete, archive, pin, search, and durable titles/history.
- **DX3 — Settings:** revision-checked `config/get` and `config/set`, provider credentials/endpoints, tool policy, skills, and runtime settings.
- **DX4 — Feed fidelity:** live thought/reasoning updates, bounded diffs, approval cards, and attachments.
- **Project navigation:** `project/list`, `project/add`, `project/switch`, and `project/remove` are implemented across ACP, `hex-protocol`, and desktop.
- **Teams:** runtime lifecycle, roster, scopes, blackboard, contracts, peer queries, task queue, approvals, handoff, conflict reporting, and provider-key vault controls.
- **Extensions:** secure local/Git/registry lifecycle, SkillSpector gating, keychain-only secrets, MCP registration/teardown, typed ACP/Rust models, marketplace discovery/update, exact project lockfiles, validated declarative native themes and owner-bound structured tool cards, and a native manager with Discover search, details, approval, credentials, and health.
- **Motion AN1–AN4:** spring core, animated modals, feed/composer interactions, and shell/layout motion, with reduced-motion handling and deterministic tests.

Files, Terminal, Browser, Notebook, and Automations destinations remain absent rather than being presented as working panes. Manual visual QA remains user-run; automated tests do not establish native rendering quality. See [Extensions](docs/guides/EXTENSIONS.md) for the delivered bundle, trust, credential, CLI, ACP, and desktop contracts.

## Deferred and Unscheduled

The following are backlog items, not claims of current support:

- Packaged desktop releases and broader platform distribution; the GPUI app remains source-built and experimental.
- Native visual QA of motion, responsive layouts, and long-running desktop sessions on each supported OS/GPU configuration.
- Product scope for a workspace file tree/read-only preview, integrated terminal, browser pane, notebooks, and scheduled UI automations. Optional extension WASM/Wasmtime sandboxing remains unscheduled; executable package formats are not enabled.
- Personal workspace-file synchronization beyond the active ledger/cognition capabilities.
- Advanced PRD capabilities not present in the current backend, including object-storage telemetry lifecycle, external account recovery/passkeys, enterprise policy controls, and production cloud-worker artifact storage.
- Managed GPU/upstream inference activation. The adapter and backend routes exist but remain disabled by default.
- AN-U, the optional GPUI upgrade spike, remains deferred and gated. AN1–AN4 do not require a GPUI upgrade.

No audio work, TUI expansion, backend runtime changes, or GPUI upgrade is part of the current delivery baseline.

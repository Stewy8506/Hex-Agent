# HEX System Architecture

This document provides a detailed overview of the core architectural subsystems powering **HEX Agent**.

---

## 1. High-Level Architecture Overview

HEX is structured into six primary architectural planes:

```text
┌─────────────────────────────────────────────────────────────────────────────┐
│                       PRESENTATION & INTERACTION LAYER                      │
│   Native macOS GPUI Cockpit (experimental) · Native Ratatui TUI             │
│          Agent Client Protocol (ACP) JSON-RPC 2.0 · Web Control Surface     │
├─────────────────────────────────────────────────────────────────────────────┤
│                        AUTONOMOUS ORCHESTRATION CORE                        │
│       ReAct Loop · Task Scheduler · Mixture-of-Agents (MoA) Multi-Model     │
│  Timeline Rewind & Soft Branching · Approval Leases · Repetition Sentry     │
├─────────────────────────────────────────────────────────────────────────────┤
│                         ACTIVE COGNITION & MEMORY                           │
│     Slot #4 Frozen Turn-0 Prompt · AST-Scoped Memory · Negative Guardrails   │
│     Zettelkasten Contradiction Resolution · SkillSpector Gate · Verify Hooks │
├─────────────────────────────────────────────────────────────────────────────┤
│                        MODEL RESILIENCE & INTEGRATION                       │
│    Multi-Key CredentialPool · HTTP 429 Jittered Backoff · Model Cooldowns   │
│     30s Endpoint Blackholing · Local Socket Probes · OS Keychain Vault      │
├─────────────────────────────────────────────────────────────────────────────┤
│                          STORAGE & ISOLATION ENGINE                         │
│     Copy-on-Write (CoW APFS/OverlayFS) · PostgreSQL 16 + SQLite WAL Dual    │
│     SHA-256 Hash Chaining · Scoped TTL Retention & CAS Mark-and-Sweep GC    │
├─────────────────────────────────────────────────────────────────────────────┤
│                       CLOUD CONTROL, SYNC & TEAMS                          │
│   Signed Backend Clients · Ledger/Cognition Sync · Coordinator/Fencing     │
│  Verified Turn Replication · Remote Approvals · OS-Keychain Provider Vault │
└─────────────────────────────────────────────────────────────────────────────┘
```

---

## 2. Native macOS GPUI Desktop Cockpit (`Hex-App`) — Experimental

HEX features a state-of-the-art native desktop application built using Zed's GPU-accelerated **GPUI** framework (`Hex-App`):

The illustration below is a design reference, not an inventory of currently exposed navigation destinations.

```text
┌───────────────────────────┬────────────────────────────────────────────────────────┐
│  HEX DESKTOP  ● ● ●       │  Workspace: /Development/Harness  git:(main)  ● Claude │
├───────────────────────────┼────────────────────────────────────────────────────────┤
│  [+] New Session (⌘N)     │  ┌──────────────────────────────────────────────────┐  │
│                           │  │ ❯ Add rate-limiting middleware to FastAPI router │  │
│  TODAY                    │  └──────────────────────────────────────────────────┘  │
│  ● Auth Rate Limiter  12m │  ┌─ 💭 Thinking Process (3.2s) ──────────────────────┐ │
│  ● Database Schema    2h  │  │  Analyzing dependencies in pyproject.toml...      │ │
│                           │  └───────────────────────────────────────────────────┘ │
│  YESTERDAY                │  ┌─ 🔧 Tool: run_command (git status) ───────────────┐ │
│  ● Timeline Rewind    1d  │  │  Status: [Completed] · Code: 0                   │ │
│  ● GPUI Port M15      1d  │  └───────────────────────────────────────────────────┘ │
│                           │  ┌─ 📝 Diff: src/router.py ──────────────────────────┐ │
│  WORKSPACE                │  │  + from slowapi import Limiter                    │ │
│  Files: 142               │  │  + limiter = Limiter(key_func=get_remote_address) │ │
│  Sandboxes: 1 active      │  └───────────────────────────────────────────────────┘ │
│                           ├────────────────────────────────────────────────────────┤
│                           │  ❯ Type message...                                ⌘↵   │
│                           │  ▕████████░░░░░░░░░░▏ 42.1k / 200k tok · claude-3-7   │
└───────────────────────────┴────────────────────────────────────────────────────────┘
```

### 2.1 Hardware-Accelerated Rendering & macOS Vibrancy
- **Metal Pipeline**: Renders natively on Apple Silicon Metal shaders via Zed's GPUI crate, eliminating the entire Chromium/Node.js stack.
- **Blurred Vibrancy**: Configured with `WindowBackgroundAppearance::Blurred` and `TitlebarOptions` with transparent titlebar and traffic lights offset at `(14.0, 16.0)`.
- **Memory Footprint**: Native Rust + Metal stack with no bundled browser runtime; substantially lighter than Electron-based agent desktop apps.

> **Status:** The desktop cockpit is experimental and distributed from source only. `ChatView` (`chat.rs`) owns the composer, focus, keybindings, `AcpBridge`, live Teams destination, native Extensions manager, and responsive layout. Streaming text/thoughts, tool diffs, approval cards, attachments, real token usage, settings, project switching, and session management are fed by ACP. Native visual quality and platform packaging remain manual/release work; automated tests do not prove Metal rendering behavior.

### 2.2 Dark Zinc Design Tokens (`theme.rs`)
Implements a Dark Zinc visual hierarchy:
- **Canvas / Background**: `#09090b` (true zinc black)
- **Card / Surface**: `#18181b` (subtle elevation)
- **Elevated / Popover**: `#27272a` (modal cards and dropdowns)
- **Structural Borders**: `#3f3f46` (crisp 1px hairline dividers)
- **Typography**: `#fafafa` (high-contrast primary), `#a1a1aa` (muted secondary)
- **Diff Colors**: `#8fbf93` (soft sage green insertions), `#c98b8b` (muted rose red deletions)
- **Accent**: `#7aa7ff` (electric blue focus rings and active pills)

### 2.3 Component Tree & Interactive Modals
- **`ChatView`**: Root GPUI view. Routes ACP events to the session they belong to, reconciles streamed updates with the authoritative prompt response, keeps per-session drafts, and moves focus between the composer and any open modal (`Composer` and `Modal` key contexts).
- **`AppShell`**: Manages the dual-pane layout, active modals, and per-session feeds.
- **`SidebarView` & `SessionListView`**: 260px collapsible sidebar with workspace path, git branch tag, provider status indicator, and date-grouped session history (`Today`, `Yesterday`, `Previous 7 Days`).
- **`MessageFeed`**: Renders user prompts, coalesced streaming assistant text, live `<think>` disclosures, fenced code, tool cards with bounded diffs and status badges, approval cards, and cancelled/failed/disconnected notices. Assistant messages show the runtime-reported model.
- **`ComposerView` & `TokenGaugeView`**: Multiline prompt editor (`Enter` sends, `Shift+Enter` newline, `⌘Enter` also sends), attachments, active model selector, and a usage gauge driven by real router token counts and the model context limit.
- **`ToolApprovalModal`**: Allow once, allow for the session, or deny. Optional exact-match scoped leases are transmitted as `leaseTtlSeconds` and validated by the runtime; remote Team approvals use a separate signed RBAC protocol.
- **`CommandPaletteModal`**: Fuzzy searchable command overlay (`⌘K`) for switching sessions and running implemented desktop actions; unavailable custom actions report that plainly.
- **`ModelPickerModal`**: Live multi-provider model browser with context capacities; the chosen model applies to sessions started afterwards.
- **`ExtensionsModal`**: Native installed-extension and Discover manager with marketplace search/pagination, source/version/permission badges, details, skills/connectors, health, remote install/update with reapproval, project locking, lifecycle actions, and write-only keychain credential entry. Verified enabled extensions may apply explicitly selected native theme tokens or supply owner-bound, typed structured tool fields; disabled or tampered extensions cannot retain presentation metadata. See [Extensions](../guides/EXTENSIONS.md).
- **`AcpBridge`**: Handles JSON-RPC 2.0 over a spawned stdio subprocess. Socket transport is explicit-only and is never auto-adopted from an ambient path (see [ACP Integration](../reference/ACP_INTEGRATION.md)).

---

<a id="3-python-source-layout-srcharness_core"></a>

## 3. Python Source Layout (Open Repository Root)

The following is a representative view of the current open-root source layout, not a complete inventory. Physical directories are separate from the canonical `harness_core.*` Python namespace. Domain packages retain their responsibilities; focused client, platform, and filesystem helpers have dedicated internal modules.

```text
Harness/
├── harness_core/              # Substantive package anchor and shared modules
│   ├── __init__.py
│   ├── config_loader.py       # Shared configuration loading and model-selection writer
│   ├── gateway.py             # Shared tool gateway
│   ├── cloud_provider.py
│   ├── local_provider.py
│   ├── mlx_provider.py
│   ├── eval_runner.py
│   ├── graphify.py
│   ├── graphify_adapter.py
│   ├── harness2_adapter.py
│   ├── mcp_client.py
│   ├── vendor_paths.py
│   └── migrations/            # Packaged SQL migrations
├── agent/
│   ├── orchestrator.py        # Central coordination engine
│   ├── react_loop.py          # Multi-turn autonomous tool execution loop
│   ├── router.py              # Model selection and token routing
│   ├── subagent.py            # Hierarchical child agent worker pools
│   ├── moa.py                 # Mixture-of-Agents proposer/aggregator engine
│   ├── approval_lease.py      # Temporal auto-approval lease manager
│   ├── reasoning_effort.py    # Dynamic reasoning effort budgets
│   └── models.py              # Task and execution data models
├── storage/
│   ├── db.py                  # Dual-driver PostgreSQL 16 + SQLite WAL ledger
│   ├── cow.py                 # APFS clonefile / Linux OverlayFS sandboxing
│   ├── sandbox.py             # Ephemeral workspace lifecycle management
│   ├── timeline_rewind.py     # Conversational rewind and soft-branching
│   ├── vault_keychain.py      # OS Keychain secure credential storage
│   ├── gc.py                  # Scoped TTL retention and CAS garbage collection
│   ├── backup.py              # Online backup and point-in-time recovery
│   ├── project_registry.py    # Multi-workspace directory tracking
│   └── project_init.py        # Project stack discovery and .hex initialization
├── cognition/
│   ├── soul.py                # Machine DNA and persona identity (SOUL.md)
│   ├── memory.py              # Ast-scoped JIT memory and A-MEM CRUD
│   ├── reflection.py          # Automatic failure friction post-mortems
│   ├── skillspector.py        # NVIDIA AST security and malware gate
│   ├── skill_synthesizer.py   # Closed-loop skill compiler with verify: hooks
│   ├── prompt_builder.py      # 5-slot frozen Turn-0 prompt compiler
│   ├── title_synthesizer.py   # Asynchronous 2-stage LLM session titling
│   ├── repetition_sentry.py   # Loop detection and <think> tag scrubber
│   └── context_compressor.py  # Two-tier AST and log traceback compression
├── cloud/                    # Backend clients, signaling, sync, Teams, key vault, registry/integrations
│   ├── team_mesh.py          # Coordinator leases, elections, signed turn bundles
│   ├── team_runtime.py       # Peer execution, replication, scopes, queue, approvals
│   ├── team_replication.py   # Verified payload validation, history, pruning, doctor
│   ├── sync_engine.py        # Personal ledger/cognition sync
│   ├── p2p_transport.py      # WebSocket, aioquic QUIC, WebRTC, encrypted relay
│   └── key_vault.py          # Authenticated device-to-device provider-key transfer
├── runtime/
│   ├── process_registry.py    # Subprocess tracking and PID fencing
│   ├── code_kernel.py         # Persistent Jupyter/Python execution kernel
│   ├── daemon.py              # Background service daemon (launchd/systemd)
│   ├── worker_daemon.py       # Distributed task worker process
│   └── scheduler.py           # Scheduled cron and delayed automations
├── hex_cli/
│   ├── acp.py                 # Agent Client Protocol JSON-RPC 2.0 server
│   ├── tui.py                 # Terminal user interface controller
│   ├── tui_launcher.py        # TUI launcher and terminal mode detection
│   ├── ui_selector.py         # Interactive UI selector (TUI vs Desktop vs CLI)
│   ├── dashboard.py           # Zero-dependency local web dashboard
│   ├── asgi.py                # FastAPI REST API and SSE event endpoints
│   ├── cli.py                 # Public CLI command dispatcher
│   ├── onboard.py             # Public interactive onboarding entry module
│   ├── auto_setup.py          # One-click environment autodetection
│   ├── doctor.py              # Public diagnostic entry module
│   ├── commands/
│   │   ├── projects.py        # Project registry commands
│   │   ├── antigravity.py     # Antigravity authentication
│   │   ├── cloud_account.py   # Account and device commands
│   │   ├── cloud_tasks.py     # Cloud task and worker lifecycle
│   │   ├── cloud_services.py  # Telemetry, notifications, support
│   │   ├── integrations.py    # Connector catalogue/OAuth/health
│   │   ├── registry.py        # Signed package search/get/install
│   │   ├── sync.py            # Personal ledger/cognition sync
│   │   ├── team.py            # Teams, RBAC, sessions, leases, failover
│   │   └── update.py          # Signed release checks
│   ├── terminal/
│   │   ├── ansi.py            # ANSI styles and visible-width formatting
│   │   └── review.py          # Diff and review rendering
│   └── onboarding/
│       └── verification.py    # Onboarding verification helpers
├── hex_platform/
│   ├── hardware.py            # Host hardware profiling
│   └── diagnostics.py         # Platform diagnostic helpers
├── tools/
│   └── filesystem.py          # Filesystem tool implementation internals
├── skill_engine/              # Python skill compiler, execution, and retrieval engine
├── resources/                 # Resource package support
├── skills/
│   └── builtin/               # Packaged built-in skill data
├── optional-skills/           # Packaged optional skill data
├── capabilities/
│   ├── browser.py             # Playwright headless browser with ariaSnapshot
│   ├── vision.py              # Multimodal image and DOM visual diffing
│   ├── voice.py               # Hands-free spoken pair programming console
│   ├── search.py              # Fast ripgrep and semantic code search
│   ├── git_autopilot.py       # Autonomous git branching, staging, and PRs
│   ├── proof.py               # Cryptographic verification certificates
│   └── gateways/              # Telegram & Discord webhook listeners
├── models/
│   ├── credential_pool.py     # Multi-key pool, 429 rotation & cooldowns
│   └── model_metadata.py      # Provider catalog, socket probes, and specs
├── providers/                # Provider integrations
├── lsp/                      # Language-server integration
├── gateways/                 # Gateway integration
├── crates/
│   ├── hex-protocol/         # Shared Rust wire contract
│   └── hex-tui/              # Native terminal cockpit
├── Cargo.toml                # Root Cargo workspace for hex-protocol and hex-tui
├── migrations/               # Alembic migrations
└── tests/                    # Python subsystem tests
```

---

### 3.1 Internal organization and compatibility boundaries

The public Python namespace remains `harness_core`, with supported setuptools `package_dir` mappings from canonical package names to physical directories:

| Canonical package | Physical directory |
| --- | --- |
| `harness_core` | `harness_core/` |
| `harness_core.core` | `agent/` |
| `harness_core.client` | `hex_cli/` |
| `harness_core.platform` | `hex_platform/` |
| `harness_core.skills` | `skill_engine/` |
| `harness_core.resources.skills` | `skills/` |
| `harness_core.resources.skills.optional` | `optional-skills/` |
| `harness_core.{cognition,providers,models,runtime,storage,cloud,capabilities,tools,lsp,resources,gateways}` | Matching repository-root directories |

This is a physical relocation, not a new public API. The `harness_core/` anchor contains `__init__.py`, substantive shared provider, configuration, gateway, evaluation, graphify, adapter, MCP, and vendor-path modules, plus packaged SQL migrations; it is not a directory of forwarding wrappers.

- `hex_cli/commands/` keeps project and Antigravity handlers alongside cloud account/device, cloud task/worker, telemetry/notification/support, integration, registry, personal sync, Teams, and signed-update commands. The public entry modules live in `hex_cli/cli.py`, `hex_cli/acp.py`, `hex_cli/tui.py`, and `hex_cli/onboard.py`, but retain their `harness_core.client.*` import and launch names. For example, `python -m harness_core.client.cli acp` is unchanged.
- `hex_cli/terminal/ansi.py` provides ANSI formatting helpers; `hex_cli/terminal/review.py` contains diff and review rendering. `hex_cli/onboarding/verification.py` contains onboarding verification helpers.
- `hex_platform/hardware.py` and `hex_platform/diagnostics.py` contain host hardware profiling and diagnostic helpers. Configuration loading lives in `harness_core/config_loader.py`; its `update_config_yaml_model()` remains the shared model-selection writer used by onboarding and orchestration.
- `storage/project_init.py` contains project stack detection and `.hex` initialization. `tools/filesystem.py` contains filesystem tool implementations behind the existing gateway. The relocation does not split the large orchestration or storage engines wholesale; domain responsibilities are unchanged.
- Packaged skill data lives under `skills/builtin/` and `optional-skills/`, distinct from the Python engine in `skill_engine/`. Package mappings and package-data declarations preserve the canonical resource namespace.
- The Cargo workspace remains at the `Harness` repository root for `crates/hex-protocol/` and `crates/hex-tui/`. The desktop crate lives in the sibling ``Hex-App`` repository, path-depends on `../Harness/crates/hex-protocol`, and discovers the sibling engine at runtime. Run `cargo run -p hex-desktop` or `cargo test -p hex-desktop` from `Hex-App`; set `HEX_REPO_ROOT` for non-sibling layouts.
- Python tests remain grouped by subsystem under `tests/<subsystem>/`; ACP/client coverage lives in `tests/client/`, and packaging/install coverage in `tests/packaging/`. Shared fixtures remain in `tests/fixtures/`; Rust tests stay with their crates.

Development requires an editable install from the repository root: `python -m pip install -e ".[full]"`. Reinstall after the relocation to refresh setuptools' editable mappings; a raw repository-root or former source-directory `PYTHONPATH` cannot replace the package mapping. See [Contributing](https://github.com/Stewy8506/Harness/blob/main/CONTRIBUTING.md) for setup.

Root manifests, installers, and `assets/` stay in place. Documentation lives under `docs/{architecture,guides,reference,development,research}/`; design references and their relative assets live together under `docs/design/mockups/`.

---

## 4. Copy-on-Write (CoW) Filesystem Isolation

Rather than editing source code in place, HEX spawns an ephemeral sandbox for every task or subagent attempt:

- **macOS (APFS)**: Uses native `clonefile()` system calls to reflink directory trees in **<10ms**. Blocks share storage until modified.
- **Linux**: Uses kernel-level `OverlayFS` mounts (`lowerdir` = repository root, `upperdir` = ephemeral scratchpad).
- **Windows / Fallback**: Uses hard-link mirrors and temporary directory staging.

### Sandbox Lifecycle:
1. **Clone**: An instantaneous sandbox is initialized under `.hex/sandboxes/<task_id>`.
2. **Execute**: The agent modifies files, installs temporary dependencies, and executes your test runner.
3. **Verify**: The orchestrator inspects the return code and test suite output.
4. **Commit or Rollback**:
   - If tests **pass**: The file diff is atomically applied to your active branch.
   - If tests **fail**: The sandbox is discarded with **0ms** host pollution.

---

## 5. Model Resilience: Credential Pools, Socket Probes & Keychain

Production reliability requires resilient handling of upstream provider rate limits, network outages, and credential management:

```text
  ┌─────────────────────────────────────────────────────────────────────────────┐
  │                         CREDENTIAL POOL ROUTING                             │
  │                                                                             │
  │  [ Key Pool: k1, k2, k3 ] ──► Round-Robin / Least-Used Selection            │
  │                                     │                                       │
  │                                     ▼                                       │
  │                            Execute Upstream Call                            │
  │                                     │                                       │
  │            ┌────────────────────────┴────────────────────────┐              │
  │            ▼ (HTTP 200 OK)                                   ▼ (HTTP 429)   │
  │       Success Return                               Rotate to Next Key       │
  │                                              Calculate Jittered Backoff     │
  │                                              Queue (Provider, Model) Cooldown│
  │                                              30s Endpoint Blackholing Guard │
  └─────────────────────────────────────────────────────────────────────────────┘
```

### 5.1 Multi-Key Ingestion & Rotation (`credential_pool.py`)
- **Key Pools**: Supports multiple keys per provider (e.g. `ANTHROPIC_API_KEY_1`, `ANTHROPIC_API_KEY_2`).
- **Load Balancing**: Distributes calls across keys via round-robin or least-used balancing.
- **Automatic 429 Rotation**: When an HTTP 429 occurs, the pool immediately shifts traffic to alternate keys while marking the failing key with an exponential backoff timer incorporating jitter.
- **Model Cooldown Queues**: Throttled `(provider, model)` combinations enter a cooldown queue without impacting unrelated models on the same account.
- **30s Endpoint Blackholing**: If an endpoint suffers consecutive connection timeouts, it is blackholed for 30s to prevent worker stalls.

### 5.2 Local Socket Probes (`model_metadata.py`)
HEX automatically queries local inference daemons to discover active models and context capacities:
- **Ollama**: Queries `http://localhost:11434/api/show` for parameter sizes and context windows.
- **LM Studio**: Queries `http://localhost:1234/v1/models` for loaded model identifiers.
- **llama.cpp**: Queries `http://localhost:8080/props` for hardware acceleration state.
- **vLLM**: Queries `http://localhost:8000/v1/models` for active served models.

### 5.3 OS Keychain Vault (`vault_keychain.py`)
API keys and OAuth tokens can be saved directly in the operating system's native secure credential storage (macOS Keychain, Linux Secret Service, Windows Credential Manager) via the `keyring` library, eliminating unencrypted plaintext secrets on disk.

---

## 6. Conversational Workflow: Rewind, MoA & Leases

### 6.1 Conversational Timeline Rewind (`timeline_rewind.py`)
- **Turn-Targeted Rollback**: Users can invoke `/rewind <turn | -N>` to restore conversation history to a historical checkpoint.
- **Soft Branching in SQLite**: Historical turns are never hard-deleted; instead, they are preserved under a unique `branch_id` in the `tasks` table with cryptographic `TIMELINE_REWOUND` audit events.
- **Conversation-Only Scope**: Rewind archives tool messages and ReAct tool-call records associated with superseded turns. It does not move, restore, or otherwise modify workspace files; sandbox rollback is a separate operation.

### 6.2 Mixture-of-Agents (MoA) Engine (`moa.py`)
- **Programmatic Configuration**: `ReActConfig(moa_config=...)` enables `MixtureOfAgents` inside `ReActLoop`. `TwoTierModelRouter` does not accept a MoA configuration, and there is no YAML `moa:` parser or `/moa` command.
- **Proposer Layer**: Dispatches candidate generation to multiple configured LLMs in parallel.
- **Aggregator Layer**: Feeds candidate proposals and critiques to an aggregator model that cross-examines solutions and compiles a final output.
- **Graceful Degradation**: Enforces per-proposer timeouts so slow or failing models do not stall the user experience.

### 6.3 Approval Leases and Team Approvals
- **Local leases (`approval_lease.py`)**: The Python console accepts `/lease grant <command_prefix> [ttl_seconds]` (default `900`). Local leases support temporal/session scope and prefix/exact matching, expire automatically, and can be revoked.
- **ACP decisions**: `session/approvalDecision` accepts an optional integer `leaseTtlSeconds` (60–86,400). The runtime validates the range and, for an allow-again decision, grants a task/session-bound exact-invocation lease. This is separate from remote Team approvals.
- **Remote Team approvals**: `cloud/team_approval.py` and `cloud/team_runtime.py` verify Ed25519-signed exact-invocation decisions under Team RBAC. Requests expire after 300 seconds; `owner`, `admin`, and `developer` may decide, while `observer` is denied.

### 6.4 Repetition Sentry & `<think>` Scrubber (`repetition_sentry.py`)
- **Loop Detection**: Monitors sliding token n-grams and tool call signatures to identify infinite loops and repetitive failure patterns.
- **Steering Prompt Injection**: Injects out-of-band corrective prompts (`"You are repeating actions without making progress. Stop and change strategy."`).
- **Thinking Tag Purification**: Strips raw `<think>...</think>` artifacts from model outputs before committing to conversation history.

---

## 7. Storage & Cryptographic Event Ledger

HEX utilizes a dual-driver relational architecture designed for enterprise-grade durability and concurrency:

### Dual-Driver DB (`harness_core.storage.db.LedgerStore`)
- **PostgreSQL 16+**: High-throughput distributed mode with `asyncpg` connection pooling and `SELECT ... FOR UPDATE SKIP LOCKED` task queue claiming.
- **SQLite 3.35+ (WAL)**: Zero-config local embedded mode with Write-Ahead Logging and automatic checkpointing.
- **Alembic Schema Parity**: All database migrations are fully reversible and tracked via Alembic revisions.

### Cryptographic Event Chaining
Every lifecycle state change (task submission, tool execution, policy approval, completion) is recorded in `task_events` as an immutable cryptographic hash chain:

$$\text{hash}_k = \text{SHA-256}\left(\text{hash}_{k-1} \parallel \text{task\_id} \parallel \text{seq\_no} \parallel \text{event\_type} \parallel \text{payload}\right)$$

Any tampering with stored event logs breaks chain continuity and is caught by `store.verify_chain_integrity()` and `scripts/verify_event_chain.py`.

---

## 8. AST Code Intelligence (Graphify)

HEX incorporates an active code intelligence engine powered by tree-sitter:

- **Polyglot Parsing**: Indexes Python, TypeScript, JavaScript, Rust, Go, and C/C++.
- **Knowledge Graph**: Maintains a directed graph of classes, functions, interfaces, and cross-file import relationships.
- **Blast-Radius Analysis**: Before editing a function, HEX queries `graphify affected <symbol>` to identify all downstream callers and tests that must be validated.

---

## 9. Next-Gen Cognition & Self-Evolution Architecture

HEX fundamentally redesigns agent self-learning away from static flat text buffers into a multi-tiered, active cognitive loop:

```text
  ┌─────────────────────────────────────────────────────────────────────────────┐
  │                    5-SLOT SYSTEM PROMPT ARCHITECTURE                        │
  │                                                                             │
  │  Slot #1: SOUL.md Identity (Global ~/.hex/SOUL.md or Repo .hex/SOUL.md)    │
  │           Capped token budget (~300–500 tokens). Defines tone and persona. │
  │                                                                             │
  │  Slot #2: Dynamic Mode Modulator                                            │
  │           Punchy 3–4 line constraint overrides: plan / agent / code.        │
  │                                                                             │
  │  Slot #3: Environment & Tool Capabilities                                   │
  │           Tool schemas, R0–R4 safety tiers, and platform execution context. │
  │                                                                             │
  │  Slot #4: Curated Memory Snapshot (Fenced in <memory-context>)              │
  │           Frozen Turn-0 prefix snapshot: USER.md + MEMORY.md + GUARDRAILS.md│
  │           Guarantees 100% byte-for-byte prefix invariance (KV-Cache freeze).│
  │                                                                             │
  │  Slot #5: Dynamic Context, Active Files & Skills                            │
  │           Task intake, selected SKILL.md bundles, and dynamic execution.    │
  └─────────────────────────────────────────────────────────────────────────────┘
```

1. **AST-Scoped Memory Injection**: Injects symbol-specific invariants directly into `read_file` tool observation outputs rather than system prompts, keeping the prompt 100% KV-cache frozen.
2. **Negative Constraint Memory**: Maintains `.hex/memories/GUARDRAILS.md` populated with `[AVOID]` invariants when commands fail repeatedly.
3. **Zettelkasten Contradiction Resolution**: Implements the A-MEM pattern (`ADD`, `UPDATE`, `DELETE`, `NOOP`) with FTS5 keyword indexing to reconcile conflicting facts.
4. **Confidence Decay**: Promotes validated lessons to `MEMORY.md` while demoting stale knowledge (>30d unreferenced) to cold SQLite FTS5 search storage.
5. **Deterministic `verify:` Skill Hooks**: Executes automated validation assertions attached to `SKILL.md` bundles after agent editing.
6. **Cross-Repo DNA**: Separates machine-wide engineering habits (`~/.hex/USER.md`) from repository-specific architecture rules (`.hex/MEMORY.md`).

---

## 10. Supply-Chain Security & Hardware Protection

### NVIDIA SkillSpector AST Safety Gate
Before any synthesized or third-party skill bundle is written to disk, it is staged in an isolated scratchpad and scanned by the upstream NVIDIA SkillSpector engine:
- **AST Behavioral Analysis**: Runs Python AST taint checks on bundled scripts to detect socket exfiltration, shell spawns, and unauthorized reflection.
- **Prompt Injection & Steganography**: Scans for zero-width Unicode characters, bidirectional overrides, and instruction override markers.
- **OSV CVE Lookup**: Scans bundled dependencies against the live OSV advisory database.
- **Deterministic Quarantine**: Any skill scoring High or Critical risk (`gate_decision == "QUARANTINE"`) is rejected and quarantined to `.hex/quarantine/<name>/` with a forensic `audit.json`.

### Hardware Gating (`auto_reflect = "cloud_only" | "idle" | "off"`)
Spawning background reflection subagents on local hardware competes for memory bandwidth. HEX enforces strict hardware profiling:
- Under `cloud_only` or `off`, background LLM reflection is bypassed.
- Candidate friction lessons are queued to `.hex/reflections/pending_reflections.json` for offline processing.

---

## 11. Storage Lifecycle & Garbage Collection (`hex gc`)

Task execution continuously produces CoW snapshots, CAS delta tarballs, and proof bundles. To prevent unbounded disk growth while preserving auditability, HEX implements an automated, scoped retention engine (`storage/gc.py`):

```text
  ┌─────────────────────────────────────────────────────────────────────────────┐
  │                           GARBAGE COLLECTION SWEEP                          │
  │                                                                             │
  │   [ active_workspaces/ ]   [ cow_snapshots/ ]            [ cas/ ]           │
  │      Ephemeral Clones         Step Snapshots         Deduplicated Tarballs  │
  │             │                       │                         │             │
  │             ▼                       ▼                         ▼             │
  │     Query ledger.db        Query ledger.db            Mark-and-Sweep:       │
  │   status in terminal &   status in terminal &    Reference set against all  │
  │   updated_at > 24h &     updated_at > 24h &      active/pinned/recent tasks │
  │     pinned == 0            pinned == 0                        │             │
  │             │                       │                         ▼             │
  │             ▼                       ▼                Delete unreferenced    │
  │       Safe Deletion           Safe Deletion          blobs older than 7d    │
  │             │                       │                         │             │
  │             └───────────────────────┼─────────────────────────┘             │
  │                                     ▼                                       │
  │                      PRAGMA incremental_vacuum;                             │
  │               (Non-blocking; full VACUUM only via hex gc)                   │
  └─────────────────────────────────────────────────────────────────────────────┘
```

1. **Active & Pinned Task Immunity**: Tasks in `RUNNING`, `PAUSED`, `PENDING`, or `pinned = True` are strictly exempt from TTL deletion.
2. **Reference-Counted CAS Mark-and-Sweep**: Prunes only unreferenced blobs older than `7d`.
3. **Orphan Directory Race Guard**: Ephemeral scratchpads created before database commit are protected by a minimum age threshold (`mtime > 1h`).
4. **Non-Blocking Concurrency Policy**: Automated sweeps run `PRAGMA incremental_vacuum;` to reclaim unused database pages without acquiring exclusive table locks.

---

## 12. Cloud Control, Personal Sync & Teams

The [`cloud/`](https://github.com/Stewy8506/Harness/blob/main/cloud/README.md) package contains signed `hex-backend` clients, signaling and peer transports, personal sync, Teams coordination, and the provider-key vault. The normative delivered Teams design is [`TEAMS_ARCHITECTURE.md`](https://github.com/Stewy8506/Harness/blob/main/TEAMS_ARCHITECTURE.md); original Iroh/Jujutsu proposals are not the shipped transport or replication format.

### 12.1 Control-plane services

- **Account and device management**: registration, sign-in, device listing/revocation, signed release checks, and remote configuration evaluation.
- **Cloud tasks and workers**: submit/list/get/cancel/events plus worker key creation, claim, heartbeat, checkpoint, complete, fail, and release. These are service lifecycles, not additional `ExecutionMode` values.
- **Integrations and registry**: connector catalogue/OAuth/rotation/health/disconnect and signed skill-package search/get/install.
- **Telemetry, notifications, and support**: opt-in event/latency reporting, desktop notification settings, and secret-scanned support bundles. `hex doctor --bundle [PATH]` writes a local diagnostic ZIP and never uploads it automatically.

The backend receives operational metadata, task state, telemetry, and support material—not provider API-key values. Telemetry retention is configurable from 1–365 days (default 30), and webhook processing uses a 60-second in-memory dedupe window.

### 12.2 Personal device sync

`SyncEngine` synchronizes the **ledger and cognition** streams. `SyncStream::Workspace` is reserved by the shared protocol but is not advertised or executed by personal sync. Workspace deltas are replicated through verified Team turns instead.

Cognition synchronization carries manifests and tombstones, preserves conflicts, and gates activation through SkillSpector. Teams attach a cognition manifest to replicated turns; this does not turn personal sync into general workspace-file synchronization.

### 12.3 Teams execution and coordination

`HarnessOrchestrator` integrates through `team_presence_hook` and the verified `team_turn_hook`. `TeamRuntime` manages peer links, roster checks, the shared signed task queue, advisory scope claims, remote approvals, and durable replication. `TeamMeshCoordinator` tracks logical `LOCAL`, `TEAM_PRIMARY_HOST`, and `TEAM_REPLICA_PEER` states; `ExecutionMode` remains `STANDARD` or `FAST_PATH`.

Teams are **peer-executed and Coordinator-sequenced**. Eligible online peers may execute claimed work; the Coordinator orders turns and fences them by `(project_session_id, host_epoch, turn_seq)`. Default heartbeat is 3 seconds and stale timeout is 10 seconds. Automatic failover considers trusted, online, host-eligible `owner`/`admin`/`developer` devices, preferring verified replication progress; explicit handoff requires backend authorization and targets a specific eligible device.

The slow lane verifies completed CoW deltas before publishing a signed `TurnCommitBundle` and replicating the workspace archive, signed proof, ledger delta, and cognition manifest. The bundle records `cow_delta_sha256`, `ledger_chain_tip`, `memory_delta_sha256`, and `proof_merkle_root`; it does not contain Jujutsu change IDs, Git tree OIDs, BLAKE3 pack IDs, or an AST lock table. Replication has a durable outbox, history/pruning tools, and a doctor command.

The fast lane carries presence, advisory scope changes, contract changes, blackboard notes, peer queries, and redacted activity. Scope allocation reserves sequence coordinates for fencing; it is not a filesystem or AST mutex.

### 12.4 Transports and optional Jujutsu

Implemented peer transports are WebSocket/WSS, `aioquic` QUIC, `aiortc` WebRTC DataChannels, and the ticket-paired encrypted relay. There is no Iroh dependency, Iroh Node ID, QNT, or Iroh ALPN stream. Team connection selection is `auto`, `webrtc`, or `relay`; personal sync also supports QUIC and signaled WebRTC/relay paths.

`JujutsuWorkspaceAdapter` is optional conflict reporting for an existing colocated `jj` workspace. CoW staging and verified Team replication do not require Jujutsu.

### 12.5 Provider-key vault

Provider keys are enrolled-peer-to-enrolled-peer secrets. `cloud/key_vault.py` encrypts them for an authenticated destination device's signing key, transfers them over the peer channel, and stores them only in the OS keychain under `hex.provider-keyvault`. `TeamRuntime.status()` exposes the peer signing public key needed to address a transfer.

ACP, CLI, desktop, backend, telemetry, logs, analytics, memory files, skill/proof/replication payloads, and support archives expose provider IDs and transfer metadata only—never key values. The separate `storage/vault_keychain.py` service stores local provider credentials; it is not the device-to-device Team vault.

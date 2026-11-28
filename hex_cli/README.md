# `hex_cli` (`harness_core.client`)

**CLI, Python console, native TUI launcher, ACP JSON-RPC 2.0 server, local HTTP/SSE API, web dashboard, cloud/Teams controls, onboarding, and diagnostics for HEX Agent.**

`hex_cli/` maps to `harness_core.client` in [`pyproject.toml`](../pyproject.toml). It is installed as the `hex` and `harness` console scripts and is the operator control plane for local execution, registered projects, model configuration, personal sync, Teams, and backend services.

## Overview

- **Unified entry surface:** interactive terminal sessions use the native `hex-tui` binary when installed and fall back to the Python `HexConsole`; headless commands cover execution, evaluation, services, projects, sync, Teams, and diagnostics.
- **Shared slash catalog:** [`command_catalog.json`](command_catalog.json) declares **53** slash commands. Supported surfaces are Python console **46**, Rust TUI **35**, and ACP **24**. Parity tests compile and validate the same catalog across Python and Rust.
- **ACP contract:** [`acp.py`](acp.py) dispatches **77** JSON-RPC methods over stdio. The typed Rust counterpart lives in [`crates/hex-protocol`](../crates/hex-protocol/README.md).
- **Secrets stay out of command output:** provider credentials are written through dedicated credential methods or OS-keychain-backed storage. Account, Teams, vault, telemetry, support, and ACP responses expose identifiers and metadata, not provider-key values.
- **Local-first services:** CLI, ACP, dashboard, and the pure ASGI adapter use standard-library networking; optional packages add Rich, FastAPI/uvicorn, cloud, database, and transport integrations.

## Package Layout

```text
hex_cli/
├── __init__.py              # Lazy harness_core.client exports
├── cli.py                   # Top-level parser, subcommand dispatch, orderly shutdown
├── command_catalog.json     # 53 slash commands and surface availability
├── command_catalog.py       # Catalog loader, surface filter, /help formatting
├── tui_launcher.py          # Native hex-tui resolver and explicit build handoff
├── tui.py                   # Python HexConsole REPL and voice console
├── ui_selector.py           # Raw-TTY selection and masked secret prompts
├── acp.py                   # Stdio JSON-RPC 2.0 server; 77 methods
├── acp_approval.py          # Blocking approval bridge and scoped lease validation
├── server.py                # ThreadingHTTPServer REST/SSE API
├── asgi.py                  # Pure ASGI 3.0 adapter
├── dashboard.py             # Self-contained local web dashboard
├── onboard.py               # Interactive and scripted setup
├── auto_setup.py            # Hardware, toolchain, IDE, and local-model discovery
├── doctor.py                # Diagnostics and redacted support bundles
├── commands/
│   ├── antigravity.py       # Antigravity OAuth/import and quota support
│   ├── cloud_account.py     # Account and enrolled-device management
│   ├── cloud_tasks.py       # Cloud task submission and worker lifecycle
│   ├── integrations.py      # Integration catalogue, OAuth, health, disconnect
│   ├── cloud_services.py    # Telemetry, notifications, and support
│   ├── projects.py          # Project registry administration
│   ├── registry.py          # Signed registry search/get/install
│   ├── sync.py              # Personal ledger/cognition sync
│   ├── team.py              # Teams, RBAC, sessions, leases, failover
│   └── update.py            # Signed release checks
├── onboarding/
│   └── verification.py      # CoW, CAS, toolchain, and hash-chain verification
└── terminal/
    ├── ansi.py              # TrueColor and visible-width helpers
    └── review.py            # Unified/side-by-side diff and Graphify rendering
```

## Entry Points

| Invocation | Target | Behavior |
| :--- | :--- | :--- |
| `hex` / `harness` | `harness_core.client.cli:entrypoint` | Native TUI when available, otherwise Python console; first-run setup on a configured TTY |
| `python -m harness_core.client.cli` | `cli.py` | Direct module entry matching `entrypoint()` |
| `hex acp` | `acp.py` (`ACPServer.run_stdio`) | JSON-RPC 2.0 stdio server used by desktop, TUI, Zed, and Neovim |
| `hex up [--asgi]` | `server.py` / `asgi.py` | REST/SSE API and dashboard on `127.0.0.1:8420`; ASGI app at `harness_core.client.asgi:app` |
| `hex setup` / `hex onboard` | `onboard.py` | Setup wizard with automatic, quick, blank-slate, reset, and non-interactive modes |
| `hex doctor [--bundle [PATH]]` | `doctor.py` | Health audit; optionally writes a deterministic secret-scanned ZIP without uploading it |
| `hex tui` / `hex chat` / `hex voice` | `tui_launcher.py` / `tui.py` | Native cockpit, Python fallback, or voice console |

Data-directory resolution checks `HEX_DATA_DIR` / `HARNESS_DATA_DIR`, local `.hex_data` / `.harness_data`, repository data directories, `~/.hex/data`, and the initialized workspace's `.hex/data`. Test runners use isolated temporary storage.

## CLI Subcommands

### Setup, Projects, and Diagnostics

- `setup` / `onboard [stage]`: `--auto`, `--quick`, `--blank-slate`, `--reset`, `--reasoning-effort`, `--provider`, `--model`, `--base-url`, `--config-dir`, `--non-interactive`, `--defaults`
- `init`: `--workspace`, `--force`, `--data-dir`
- `project {list,add,use|switch,prune|clean}`: registered-workspace administration; `list`, `add`, and `use` support `--json`
- `doctor`: `--fix`, `--live`, `--json`, `--no-color`, `--workspace`, `--bundle [PATH]`
- `recipe [workspace]`: `--json`
- `uninstall`: `-y`/`--yes`, `--purge`, `--keep-data`, `--dry-run`, `--data-dir`

### Interactive and Server Surfaces

- `chat`, `tui`: `--check`, `--cow`, `--session`, `--build`, `--release`
- `voice`: `--muted`, `--voice-name`, `--speech-rate`
- `acp`: `--check`, `--setup`, `--workspace`
- `up`: `--host`, `--port`, `--drain-timeout`, `--asgi`

### Execution, Verification, and Local Runtime

- `run` / `exec <goal>`: `--mode`, `--branch`, `--pr`, `--base-branch`, `--dry-run`, `--react`, `--keep-artifacts`/`--pinned`
- `submit <goal>`: `--mode`, `--keep-artifacts`/`--pinned`
- `status [task_id]`, `pin <task_id>`, `unpin <task_id>`
- `eval`: `--suite {all,core,resilience,compaction,tui}`, `-v`, `--json`
- `harness2-demo`, `harness2-eval`: task, mode, substrate, proposer, runs-root, and JSON options
- `ps`: `--kill`, `--force`, `--filter`
- `worker`, `gateway {start,status}`, `gh-action`
- `schedule {add,list,remove,run-due}`
- `daemon {install,status,uninstall|remove}`; service start/stop is handled by the installed OS service, not extra daemon subcommands

### Authentication and Cloud Services

- `auth [antigravity]`: status, IDE import, explicit tokens, PKCE URL/code exchange, auth-file selection
- `quota`: `--auth-file`, `--json`
- `cloud {status,register,login,logout,devices,revoke,task,worker,integrations}`
  - `cloud task {submit,list,get,cancel,events}`
  - `cloud worker {create-key,clear-key,claim,get,heartbeat,checkpoint,complete,fail,release}`
  - `cloud integrations {catalogue,list,oauth-start,connect,rotate,health,disconnect}`
- `registry {search,get,install}`: signed package discovery and scanned installation
- `telemetry {status,record,latency}`: opt-in operational metrics only
- `support {list,create}`: redacted ticket creation; diagnostic bundles are referenced, never automatically uploaded
- `notifications set`: category enable/disable with mandatory security/billing protections enforced by the backend
- `update`: `--channel`, `--manifest`, `--base-url`, `--json`

### Sync and Teams

- `sync {status,run}`: personal sync currently covers `ledger` and `cognition`; `run` targets a pinned loopback WebSocket or certificate-verified WSS peer
- `team {list,create,invite,accept,members,role,sessions,session-create,lease,failover}`: backend roster/RBAC, project sessions, Coordinator leases, and failover

Personal workspace-file sync is not active. Workspace deltas replicate through verified Team turns. Cloud workers do not introduce a `CLOUD_WORKER` agent execution mode.

### Memory, Code Intelligence, Skills, and Storage

- `memory {list,search,history,rollback}`, `reflect`
- `search <query>`: FTS5 task/transcript search with `--project`, `--limit`, `--reindex`, `--json`
- `lsp {status,diagnostics,definition,hover}`
- `graphify {status,update,ingest,god-nodes,affected,tree}`
- `skill {synthesize,list,scan}`, `learn <target>`, `scan-skill <path>`
- `backup`, `restore <archive>`, `dump`, `gc`: retention, vacuum, workspace, and JSON options are exposed by `--help`

## Core Components

### Native TUI Launcher

Release installers place `hex-tui` at `~/.hex/bin/hex-tui`; it is never downloaded lazily. `find_hex_tui_binary()` checks `HEX_TUI_BIN`, repository Cargo outputs, alternate profiles, the installed location, `PATH`, and `~/.local/bin`. Compilation happens only with `--build` or `HEX_DEV_BUILD`. POSIX interactive launch hands off with `os.execve`; failure falls back to `HexConsole`.

### Python Console

`HexConsole` provides six TrueColor themes, raw-TTY input, `plan` / `agent` / `code` mode cycling, streaming rendering, tool approvals, and slash completion for its 46 supported commands. Console-only operations include rewind, leases, learning, reasoning, compression, identity rename, voice, projects, workers/processes, kernels, backup/dump, GC, and Harness² commands.

### ACP JSON-RPC 2.0 Server

`ACPServer` reads newline-delimited or `Content-Length` framed stdio messages, sends logs to stderr, and runs turns on worker threads so cancellation and approval decisions remain responsive. EOF/interrupt shutdown cancels active turns and revokes approval leases.

The 77 dispatched methods are:

- **Lifecycle:** `initialize`, `ping`
- **Sessions:** `session/{new,load,list,models,prompt,cancel,command,history,historyContent,toolResult,subagents,approvalDecision,rename,delete,archive,pin}`
- **Projects:** `project/{list,add,switch,remove}`
- **Tools and configuration:** `tools/{list,call,policy/get,policy/set}`, `config/{get,set}`
- **Providers:** `providers/{list,credentials/set,credentials/delete,endpoint/set}`
- **Cloud account and signaling:** `cloud/auth/{status,register,login,logout}`, `cloud/devices/{list,revoke}`, `cloud/update/check`, `cloud/config/evaluate`, `cloud/signal/{start,stop,status}`
- **Personal sync:** `cloud/sync/{status,run}`
- **Cloud services:** `cloud/telemetry/{status,record,latency}`, `cloud/support/{create,list}`, `cloud/notifications/set`
- **Provider-key vault:** `cloud/vault/{push,pull,status,activate}`
- **Teams:** `team/{status,start,stop,connect,handoff,disconnect,flush,activity/status,scope/claim,scope/release,scope/renew,blackboard/note,contract/change,peer/query,approval/status,approval/respond,task/offer,task/claim,task/list,conflict/report,replication/doctor,replication/prune}`

Streaming and persistence behavior:

- `_ThinkSplitter` separates `<think>` blocks into `agent_thought` updates, including tags split across chunks.
- Tool updates carry bounded unified diffs and bounded argument/result previews.
- Terminal `status: "Ready"` updates include real router usage and model context limits.
- `session/prompt` accepts up to 10 attachments, 64 KiB each and 256 KiB total.
- Session metadata lives under `<workspace>/.hex/data/acp_sessions/`; paged transcript turns use `history.db`.
- `config/get` and `config/set` use a whitelist, reject secret-named fields, validate values, and write atomically with revision checks.
- `acp_approval.py` emits approval requests, fails closed after `HEX_APPROVAL_TIMEOUT` (default 60 seconds), and supports one-time, session-scoped, or exact-match lease decisions.

Registry and integration management are CLI/backend capabilities; they are not ACP methods in the current 77-method dispatch table.

### REST API, ASGI, and Dashboard

`server.py` exposes task submission/status, SSE event streams, task lifecycle actions, workers, leases, skills, approvals, and artifact transfer. `asgi.py` wraps the same application as a pure ASGI 3.0 app. `dashboard.py` serves the local control surface. Optional worker authentication uses `X-Worker-Token` or `Authorization: Bearer`; `GracefulServerRunner` marks readiness `503` while draining on SIGINT/SIGTERM.

## Verification

```bash
python -m pytest tests/client/ -v
python -m pytest tests/client/test_command_catalog.py -v
python -m pytest tests/packaging/ -v
cargo test -p hex-protocol
```

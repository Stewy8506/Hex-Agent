# Operator Runbook: Autonomous AI Harness (HEX)

Canonical operational guidance for running, monitoring, administering, and troubleshooting HEX Agent and its optional `hex-backend` control plane. For product scope, see [ROADMAP.md](https://github.com/Stewy8506/Harness/blob/main/ROADMAP.md); for Teams internals, see [TEAMS_ARCHITECTURE.md](https://github.com/Stewy8506/Harness/blob/main/TEAMS_ARCHITECTURE.md); for backend/client integration, see [BACKEND_PLAN.md](https://github.com/Stewy8506/Harness/blob/main/BACKEND_PLAN.md).

---

## 1. System Architecture & Topology

### 1.1 Control Plane and Cockpits

- **CLI (`hex`)**: Primary operator interface for projects, tasks, providers, cloud services, personal sync, Teams administration, registry, telemetry, support, maintenance, and diagnostics.
- **Python console**: Interactive command surface with 46 supported slash commands.
- **Rust terminal cockpit (`hex tui`)**: Ratatui interface with split diffs and slash autocomplete.
- **Native GPUI desktop (`../Hex-App`)**: Source-built ACP client with streaming chat, tool cards, settings, project switching, session management, Teams, task queue, and provider-key vault. There is no `hex desktop` command or packaged binary yet.
- **Local task API (`hex up`)**: HTTP/SSE/optional ASGI surface on port `8420` by default. It is separate from the backend control plane.
- **Backend control plane (`hex-backend`)**: FastAPI service on port `8787` by default, providing identity, device trust, signaling, Teams leases, releases, cloud tasks, registry, integrations, telemetry, notifications, support, audit, and the dormant inference gateway.

Key local task API endpoints:

| Endpoint | Purpose |
|:---|:---|
| `POST /v1/tasks` | Submit a task |
| `GET /v1/tasks` | List tasks |
| `GET /v1/tasks/{id}` | Inspect task state and metadata |
| `GET /v1/tasks/{id}/events?stream=true` | Stream task events over SSE |
| `GET /v1/tasks/{id}/proof` | Inspect the proof bundle |
| `POST /v1/tasks/{id}:cancel` | Cancel a task |
| `GET /livez` | Liveness probe |
| `GET /healthz` | Database and CoW-storage readiness probe |

### 1.2 Storage and Isolation

- **Dual ledger drivers**: SQLite WAL for standalone deployments and PostgreSQL 16+ for shared production deployments.
- **Cryptographic event ledger**: Task events are SHA-256 hash-chained; task claims and writes use compare-and-swap fencing.
- **Copy-on-write workspaces**: APFS clones on macOS, OverlayFS/Btrfs support on Linux, and portable snapshot providers where native support is unavailable.
- **Execution sandboxes**: Bubblewrap, Docker/Podman, or a restricted subprocess fallback. Set `HEX_REQUIRE_CONFINEMENT=1` to fail closed when confinement is unavailable.
- **OS keychain**: Provider credentials and the Team provider-key vault use native keychain storage, not preference files or the backend database.

### 1.3 Model Routing and Security Gates

- Local and cloud providers are selected through the runtime configuration. Privacy classification and per-task budgets can restrict cloud egress.
- Tool execution is risk-tiered and defaults to explicit policy checks for privileged actions.
- SkillSpector scans imported skills and emits `ALLOW`, `REQUIRE_APPROVAL`, or `QUARANTINE`.
- Local approval leases and signed remote Team approvals are separate mechanisms; see §2.10.

### 1.4 Personal Sync and Teams

- **Personal sync** advertises `ledger` and `cognition`. The protocol reserves a `workspace` stream, but personal workspace-file sync is not active.
- **Teams** are peer-executed and Coordinator-sequenced. Each eligible device can execute work; the Coordinator allocates `(project_session_id, host_epoch, turn_seq)` reservations and sequences verified turn replication.
- Completed work turns package a CoW workspace archive, ledger delta, cognition manifest, and signed proof. Replication uses a durable outbox and verified staging before publication.
- Team fast-lane activity carries presence, advisory scopes, contract changes, blackboard notes, peer queries, redacted activity, and signed task offers.
- Actual peer transports are WebSocket/WSS, aioquic QUIC, aiortc WebRTC DataChannels, and the ticket-paired encrypted relay. There is no Iroh/QNT transport.
- Jujutsu is an optional conflict-reporting adapter for an existing colocated `jj` workspace. CoW snapshots and Team replication do not require Jujutsu.

### 1.5 Provider-Key Boundary

Provider API keys are write-only through ACP/desktop, stored in the local OS keychain, and transferable device-to-device only through the authenticated encrypted Team vault (`cloud/vault/*`). Key values never appear in `preferences.json`, backend databases, browser/HTML surfaces, ACP responses, logs, telemetry, memory, skills, proofs, replication payloads, doctor bundles, or support archives.

---

## 2. Core CLI and Cockpit Operations

### 2.1 Launching the Interfaces

```bash
# Python console
hex

# Rust terminal cockpit
hex tui

# Native desktop from the sibling Hex-App checkout
(cd ../Hex-App && cargo run -p hex-desktop)

# Local task HTTP/SSE server
hex up --host 127.0.0.1 --port 8420

# Optional ASGI server path, when uvicorn is installed
hex up --host 127.0.0.1 --port 8420 --asgi
```

Desktop runtime discovery honors `HEX_REPO_ROOT` and `HEX_PYTHON_BIN`. The desktop spawns `python -m harness_core.client.cli acp` directly over stdio and never auto-adopts ambient Unix sockets.

### 2.2 Workspace and Project Administration

```bash
hex project list
hex project add /path/to/project --name "my-service"
hex project use my-service
hex project switch /path/to/project
hex project prune
```

`use` aliases `switch`; `prune` aliases `clean`. There is no CLI `project remove` command; project removal is available through ACP `project/remove`.

### 2.3 Provider Authentication and Quota

```bash
hex auth --status
hex auth --import-ide
hex auth --auth-url
hex quota
hex doctor
hex doctor --live
```

Provider secrets should be supplied through the desktop write-only field or the runtime credential API. Do not paste them into tickets, shell transcripts, logs, or documentation.

### 2.4 Task Execution and Inspection

```bash
# Run a multi-step ReAct task
hex run "Implement JWT validation middleware with unit tests" --react

# Execute a quick task
hex exec "Inspect the authentication flow"

# Submit without waiting for completion
hex submit "Add regression coverage for token refresh"

# Inspect a task and its event journal
hex status <task_id>
curl -s "http://127.0.0.1:8420/v1/tasks/<task_id>/events" | jq .

# Preserve artifacts from normal GC retention
hex run "Debug the critical auth crash" --pinned
hex pin <task_id>
hex unpin <task_id>
```

Cancel a local task through the task API:

```bash
curl -sS -X POST "http://127.0.0.1:8420/v1/tasks/<task_id>:cancel" \
  -H "Content-Type: application/json" \
  -d '{}'
```

For an interactive ACP session, use `session/cancel`. There is no top-level `hex task` command.

### 2.5 Cloud Account, Tasks, Workers, and Integrations

Set `HEX_BACKEND_URL` or pass `--base-url` to a command. The default is `http://127.0.0.1:8787`.

```bash
hex cloud status
hex cloud register
hex cloud login
hex cloud devices
hex cloud revoke <device_record_id>

hex cloud task list
hex cloud task get <task_id>
hex cloud task cancel <task_id>
hex cloud task events <task_id>
hex cloud task submit "$ENCRYPTED_PAYLOAD_REF" --priority standard

hex cloud worker create-key --name "build-worker"
hex cloud worker claim
hex cloud worker heartbeat <task_id>
hex cloud worker checkpoint <task_id> "$ENCRYPTED_CHECKPOINT_REF"
hex cloud worker complete <task_id> "$ENCRYPTED_RESULT_REF"
hex cloud worker fail <task_id> --error-code WORKER_ERROR
hex cloud worker release <task_id>
hex cloud worker clear-key

hex cloud integrations catalogue
hex cloud integrations list
hex cloud integrations oauth-start <provider>
hex cloud integrations connect <provider>
hex cloud integrations health <integration_id>
hex cloud integrations rotate <integration_id>
hex cloud integrations disconnect <integration_id>
```

Cloud tasks accept opaque encrypted object references, not prompts or source code. Worker keys are scoped for claiming tasks and stored in the OS keychain. Inspect each subcommand with `--help` before supplying identifiers or limits.

### 2.6 Registry, Telemetry, Notifications, and Support

```bash
hex registry search <query>
hex registry get <package_id>
hex registry install <package_id> --destination /path/to/new/install

hex telemetry status
hex telemetry record --kind model_latency --enable --metric provider=local --metric milliseconds=42
hex telemetry latency

hex notifications set --category task --enabled true
hex support list
hex support create --category bug --subject "..." --description-file ./issue.txt
hex doctor --bundle ./doctor-bundle.zip
```

Telemetry is opt-in and allowlisted. `hex doctor --bundle` writes a local, secret-scanned ZIP and never uploads it automatically. A support ticket accepts only a redacted bundle reference, never raw source or credentials.

### 2.7 Personal Device Sync

```bash
hex sync status
hex sync run "$PEER_WS_URL" \
  --peer-id "$PEER_DEVICE_RECORD_ID" \
  --peer-key "ed25519:$PEER_SIGNING_PUBLIC_KEY"
```

`sync run` requires an explicitly pinned peer device record ID and Ed25519 signing key. Plain `ws://` is loopback-only; remote connections require certificate-verified `wss://`. The runtime also supports signaled QUIC, WebRTC, and relay transports, but the CLI `sync run` command is the WebSocket path.

Only ledger and cognition capabilities are exchanged. Conflicting ledger histories are preserved in isolated branches, and incoming cognition is activated through the normal verification/SkillSpector gates. Workspace deltas are replicated by verified Team turns, not personal sync. Provider keys use the separate Team vault.

### 2.8 Teams Administration and Runtime Operations

The CLI administers backend team RBAC and leases:

```bash
hex team list
hex team create --name "Platform"
hex team invite --team <team_id> --email user@example.com --role developer
hex team accept --token <invite_token>
hex team members --team <team_id>
hex team role --team <team_id> --user <user_id> --role admin
hex team sessions --team <team_id>
hex team session-create --team <team_id> --name "App" --device <device_record_id>
hex team lease --session <project_session_id>
hex team failover --session <project_session_id> --target-device <device_record_id>
```

Roles are `owner`, `admin`, `developer`, and `observer`. `observer` cannot execute host-eligible work or decide privileged Team approvals. Explicit manual handoff requires backend `owner` or `admin`; `developer` may participate in automatic failover when otherwise eligible. Desktop eligibility hints are advisory and never override backend authorization.

The live runtime is operated from the desktop Teams workspace or the corresponding `team/*` ACP methods:

1. Enter the team ID and project session ID, then Start.
2. Connect an enrolled peer with `auto`, `webrtc`, or `relay` transport.
3. Use Refresh to reload status, open task offers, and vault status.
4. Offer or claim shared tasks, acquire advisory scopes, and publish notes/contract changes.
5. Use Flush to deliver durable outbox turns; use Handoff for an authorized Coordinator transfer.
6. Use the replication doctor when staging, history, or integrity reports indicate a problem.

Provider-key push/pull is available only for a running peer with a verified signing public key. The UI displays provider IDs and transfer metadata, never key values. Activating a pulled key copies it into the local credential store under OS-keychain protection.

### 2.9 Storage Hygiene and Garbage Collection

```bash
hex gc --dry-run
hex gc --json
hex gc --workspace-ttl 24h --cas-ttl 7d
hex gc --full-vacuum
hex gc --no-vacuum
```

Retention settings can be stored in workspace `.hex/config.toml` or `.hex/config.yaml`, with global `~/.hex/config.*` as fallback:

```toml
[retention]
workspace_ttl = "24h"
cas_ttl = "7d"
auto_vacuum = true
```

The orphan race guard is derived as `min(3600, workspace_ttl)` and is not a separate configuration key. Active and pinned tasks are protected; CAS collection is reference-aware. Prefer `hex gc --dry-run` and `hex gc` over manually deleting ledger, workspace, or snapshot directories.

Team replication retains its own base snapshot, pending journal, history bounds, and pruning lifecycle. Do not remove Team staging or history directories as a general cleanup shortcut.

### 2.10 Rewind, Mixture-of-Agents, and Approval Leases

#### Conversation Rewind

```text
/rewind 3
/rewind -2
```

Rewind creates a soft conversation branch and archives tool messages associated with superseded turns. It does **not** move, restore, or otherwise modify workspace files.

#### Mixture-of-Agents

MoA is configured programmatically with `ReActConfig(moa_config=...)` and runs inside `ReActLoop`. `TwoTierModelRouter` does not accept a MoA configuration. There is no YAML `moa:` parser or `/moa` command.

#### Local Approval Leases

```text
/lease grant cargo test 900
/lease grant git 3600
/lease list
/lease revoke <lease_id>
```

The TTL is an integer number of seconds and defaults to `900`; `15m` and `1h` are not accepted. Local leases support temporal/session scope and prefix or exact matching.

ACP `session/approvalDecision` accepts optional integer `leaseTtlSeconds` from `60` through `86400`. For allow-again decisions, the runtime grants a task/session-bound exact-invocation lease. This is separate from remote Team approvals, which use Ed25519-signed exact-invocation requests, one-time decisions, Team RBAC, and a 300-second request lifetime.

### 2.11 SkillSpector and Quarantine Response

Run `hex scan-skill <path>` or use the registry install flow, which verifies and scans before installation.

| Decision | Score | Runtime effect |
|:---|:---|:---|
| `ALLOW` | `< 25` | Eligible for normal activation |
| `REQUIRE_APPROVAL` | `25–59` | Candidate requires explicit approval before activation |
| `QUARANTINE` | `>= 60` or risk escalation | Blocked and quarantined |

Inspect the generated scan report, verify suspicious constructs against the actual skill source, and rescan after remediation. Do not bypass quarantine by manually copying a rejected bundle into an active skill directory.

### 2.12 Extension Operations

Install a local bundle for review, inspect it, then explicitly approve and enable it:

```bash
hex extensions install /path/to/extension
hex extensions show <extension-id>
hex extensions doctor
hex extensions enable <extension-id>
hex extensions disable <extension-id>
hex extensions uninstall <extension-id>
```

Installation is disabled and `candidate` by default. Enable checks manifest integrity, SkillSpector state, required keychain secrets, and MCP registration; failed activation rolls back runtime registrations. Extension secrets are write-only through desktop/ACP and live under the `HEX Extensions` keychain service. Never place their values in manifests, logs, support bundles, or configuration files.

Discover remote HTTPS MCP entries with `hex extensions search`; install an exact registry version with `hex extensions install-registry`, or a Git bundle with `hex extensions install-git`. Configure Git marketplaces under `.hex/extensions/sources.json`. Use `hex extensions check-updates` and `hex extensions update <id>`; updates always require reapproval. `hex extensions lock` pins exact versions/commits and manifest digests in `.hex/extensions.lock.json`; `hex extensions sync` restores locked entries disabled for review.

The desktop manager is available from **Settings → Tools → Manage extensions** and the command palette. Its Discover view supports marketplace search/pagination, remote install, update checks/update, and project locking alongside details, skills/connectors, health, local folder install, explicit approval, lifecycle actions, and credential metadata. See [Extensions](EXTENSIONS.md) for the full bundle and security contract.

### 2.13 Daemon and Service Management

```bash
hex daemon install
hex daemon status
hex daemon uninstall
```

`remove` aliases `uninstall`. There are no `daemon start`, `daemon stop`, or `daemon logs` subcommands. Start/stop the installed service through the operating system, and inspect logs through the service manager path reported by `hex daemon status`.

```bash
# macOS launchd: substitute the service label reported by hex daemon status
launchctl print "gui/$(id -u)/<service-label>"

# Linux systemd: substitute the installed unit name
journalctl -u <service-name> -n 50 --no-pager
```

---

## 3. Production Deployment and Monitoring

### 3.1 Built-In Server

```bash
hex up --host 0.0.0.0 --port 8420 --drain-timeout 10
```

`hex up` has no `--workers` option. For an ASGI deployment, run `hex up --asgi` or invoke uvicorn directly:

```bash
uvicorn harness_core.client.asgi:app \
  --host 0.0.0.0 \
  --port 8420 \
  --timeout-graceful-shutdown 30 \
  --log-level info
```

### 3.2 systemd Example

Install the package into a service virtual environment and keep credentials in a root-controlled environment file rather than inline in the unit.

```ini
[Unit]
Description=HEX Agent Production Server
After=network.target postgresql.service
Wants=postgresql.service

[Service]
Type=simple
User=hex
Group=hex
WorkingDirectory=/opt/hex
EnvironmentFile=/etc/hex/hex.env
Environment=HARNESS_DATA_DIR=/var/lib/harness
ExecStart=/opt/hex/.venv/bin/hex up --host 0.0.0.0 --port 8420 --drain-timeout 10
Restart=always
RestartSec=5s
KillSignal=SIGTERM
TimeoutStopSec=30
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now hex.service
```

### 3.3 Health Checks

```bash
curl -s http://127.0.0.1:8420/livez | jq .
curl -s http://127.0.0.1:8420/healthz | jq .
```

`/healthz` returns `503` while draining or when the database/CoW write canary fails. A healthy response includes `database: "ok"` and `cow_storage: "ok"`; worker counts are reported as operational metrics.

For the backend, run its own service health check and inspect the FastAPI process directly. Do not confuse backend `/v1/*` routes with the local task API on port `8420`.

---

## 4. Backup, Restore, and Upgrade Safety

### 4.1 Local Backup and Restore

```bash
hex backup --output ./hex-backup.zip
hex backup --quick --output ./hex-quick-backup.zip
hex restore ./hex-backup.zip --dry-run
hex restore ./hex-backup.zip --target /path/to/restore
```

Backups exclude transient workspaces, caches, virtual environments, and lock/journal files. Restore validates archive paths and rejects zip-slip traversal. Provider secrets in the OS keychain are not portable backup contents; re-enroll or transfer them through the secure vault after restoring on another device.

### 4.2 PostgreSQL Backup

Use `pg_dump` against the configured production database and protect the resulting archive as sensitive operational data.

```bash
pg_dump -h "$PGHOST" -U "$PGUSER" -d "$PGDATABASE" -Fc -f ./hex-backup.dump
```

Test `pg_restore` into an isolated database before relying on a backup. Stop or drain writers before restoring into the authoritative database.

### 4.3 Upgrade and Rollback

1. Back up the ledger and configuration.
2. Run `hex doctor --json` and record the current package/component versions.
3. Apply the release through the normal package or installer path.
4. Run migrations and verify the ledger event chain before reopening traffic.
5. If rollback is required, deploy the previous verified application release and restore a compatible backup.

Do not assume a database downgrade is supported merely because an application rollback exists. Review the target migration graph and test Alembic downgrade procedures in an isolated copy before changing a production schema.

---

## 5. Incident Response

### 5.1 Runaway Task or Stuck Turn

```bash
hex status <task_id>
curl -sS -X POST "http://127.0.0.1:8420/v1/tasks/<task_id>:cancel" \
  -H "Content-Type: application/json" \
  -d '{}'
```

For an ACP chat turn, send `session/cancel`. Confirm the server-reported terminal state and inspect `/v1/tasks/{id}/events` for the recorded transition.

### 5.2 `ConcurrencyFenceError`

A stale worker can recover after its lease expires and another worker receives a newer fencing token. Rejecting the stale write is the intended split-brain protection.

1. Identify the task and current lease holder.
2. Confirm the stale worker has stopped or reconnected and fetched current state.
3. Let the active worker finish, or cancel and resubmit through the normal lifecycle.
4. Never edit fencing tokens or event-chain rows directly to force the old worker's write through.

### 5.3 Teams Replication Problems

1. Refresh the Teams workspace and verify peer trust, roles, transport, and Coordinator lease.
2. Use Flush to retry durable outbox delivery.
3. Run `team/replication/doctor` through ACP and inspect integrity/disk reports.
4. Check that peers have compatible verified turn history before handoff or failover.
5. Preserve replication staging and pending journals; do not manually delete them to clear an error.

For explicit handoff, the backend requires `owner` or `admin`. Automatic failover considers trusted, online, host-eligible `owner`/`admin`/`developer` peers with the strongest verified replication progress.

### 5.4 Provider-Key or Vault Problems

- Confirm both devices are enrolled, trusted, running in the same Team session, and connected.
- Confirm the target peer exposes a verified signing public key.
- Inspect only provider IDs and transfer metadata; never request or log a key value.
- If a transfer is missing, retry push/pull through the desktop vault UI.
- If local keychain access fails, repair OS keychain access or re-enroll; do not fall back to plaintext configuration or support bundles.

### 5.5 Diagnostic Collection

```bash
hex doctor --json
hex doctor --bundle ./doctor-bundle.zip
hex support create --category bug --subject "..." --description-file ./issue.txt
```

Review the bundle before sharing it. The bundle is secret-scanned and local by default, but operators remain responsible for checking workspace metadata and attachments before uploading or linking it to a ticket.

---

## 6. Verification and Manual QA

```bash
python -m pytest tests/ -v
cargo test --manifest-path crates/hex-tui/Cargo.toml
```

For desktop verification, use the commands in `Hex-App/docs/testing.md`. Automated tests cover protocol, state, motion math, and headless GPUI behavior. Interactive Metal rendering, live Python ACP subprocess behavior, native window interactions, and Windows/Linux runtime behavior still require manual QA; this runbook does not claim those were visually verified.

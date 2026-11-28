# Security Policy

## Supported Versions

Security updates and patches are actively maintained for the latest minor release series of **HEX Agent** (`hex-ai`):

| Version | Supported |
| :--- | :---: |
| `0.22.x` | Yes |
| `< 0.22.0` | No |

## Reporting a Vulnerability

**Please do not report security vulnerabilities through public GitHub issues.**

Instead, report vulnerabilities privately using **GitHub Security Advisories** on the `Stewy8506/Harness` repository (**Security** tab -> **Advisories** -> **Report a vulnerability**).

### What to Include
- Affected component (`hex-core`, `hex-desktop`, `hex-tui`, `hex-protocol`, `hex-cli`, `skill_engine`, `SkillSpector`, `storage/cow.py`, or `cloud/`)
- Exact version (`hex --version`) and OS/architecture
- Minimal reproduction steps or proof-of-concept payload
- Potential impact (e.g., sandbox escape, R0–R4 approval bypass, prompt injection / Unicode smuggling bypass, credential leak)

## Response Timeline

- **Initial acknowledgement:** Within 48 hours
- **Triage & severity assessment:** Within 5 business days
- **Fix & coordinated disclosure:** Target 14–30 days depending on severity

## Security Scope

We are especially interested in reports affecting:
- **R0–R4 Tool Gateway & Approval Leases** (`harness_core/gateway.py`, `agent/approval_lease.py`)
- **Copy-on-Write (CoW) Sandbox Isolation** (`storage/cow.py`, `storage/sandbox.py`)
- **SkillSpector AST & Prompt-Injection Gate** (`cognition/skillspector.py`)
- **Credential & OS Keychain Vault** (`storage/vault_keychain.py`, `models/credential_pool.py`, `cloud/key_vault.py`)
- **ACP Server & Cloud/P2P Protocol** (`hex_cli/acp.py`, `crates/hex-protocol/`, `cloud/`)
- **Teams Trust, RBAC, Approvals & Replication** (`cloud/team_mesh.py`, `cloud/team_runtime.py`, `cloud/team_approval.py`, `cloud/team_replication.py`)
- **Cryptographic Event Ledger Integrity** (`storage/db.py`, `capabilities/proof.py`)

## Credential & Provider-Key Boundaries

- Provider credentials entered through ACP or desktop settings are write-only requests. Responses expose provider IDs, endpoint metadata, and status—never secret values.
- `storage/vault_keychain.py` stores local provider credentials in the operating system's secure credential store. Plaintext provider keys do not belong in configuration files, `preferences.json`, logs, telemetry, URLs, or shell history.
- `cloud/key_vault.py` is the separate **device-to-device Team vault**. It encrypts a provider key for an authenticated enrolled peer's Ed25519 signing key, transfers it over the peer channel, and stores it only in the destination OS keychain under `hex.provider-keyvault`.
- Team peer signing public keys are public routing metadata. They do not authorize a transfer by themselves: the sender must be authenticated, the destination must be enrolled, and the envelope must verify.
- The backend database, ACP responses, browser/HTML surfaces, analytics, telemetry, memory files, skill bundles, proof bundles, replication payloads, doctor bundles, and support archives must never contain provider-key values. Support tooling must continue to redact secrets before local bundle creation or upload.

## Teams Trust, Approvals & Replication

- Team wire roles are `owner`, `admin`, `developer`, and `observer`. Backend authorization is authoritative; desktop eligibility hints are not permission grants.
- Signed exact-invocation approval requests expire after 300 seconds and decisions are one-time. `owner`, `admin`, and `developer` may decide; `observer` is denied. These remote approvals are separate from local temporal/session leases in `agent/approval_lease.py`.
- The Coordinator sequences peer-executed turns and fences them with `(project_session_id, host_epoch, turn_seq)`. Scope claims are advisory sequence reservations, not an AST or filesystem lock table.
- Automatic failover considers trusted, online, host-eligible devices and verified replication progress. Explicit handoff targets an eligible online device and requires backend `owner`/`admin` authorization; `developer` is eligible for automatic failover but cannot explicitly hand off.
- Replication accepts only verified completed-turn CoW deltas. Clients validate signed envelopes, hashes, proof material, epoch/sequence fencing, payload limits, and ledger continuity before publishing or applying a bundle. The durable outbox must not turn unverified work into committed history.
- Implemented transports are WebSocket/WSS, `aioquic` QUIC, `aiortc` WebRTC DataChannels, and the ticket-paired encrypted relay. Plaintext remote peer connections are not permitted; relay tickets are bearer secrets and must not be logged. There is no Iroh/QNT transport in the delivered implementation.

## Personal Sync & Data Minimization

Personal `SyncEngine` advertises and synchronizes only `ledger` and `cognition`. `SyncStream::Workspace` is reserved, not active; workspace deltas replicate through verified Team turns. Cognition sync preserves conflicts and tombstones and gates activation through SkillSpector.

The backend stores coordination metadata, not user chats, source code, provider keys, skill contents, or cognition memories. Telemetry is opt-in and allowlisted; backend retention is configurable from 1–365 days (default 30). Diagnostic and support bundles are local, secret-scanned artifacts and are never uploaded automatically.

Out of scope: vulnerabilities requiring already-compromised local root/administrator access on the host machine, or third-party LLM provider outages.

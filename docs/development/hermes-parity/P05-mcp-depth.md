# P5 — MCP Depth: Design

Status: planned
Parent: [HERMES_PARITY_PLAN.md](../HERMES_PARITY_PLAN.md)
Target parity: Hermes MCP subsystem (`tools/mcp_tool*.py`): trust records, tool allowlists,
sampling/elicitation, OAuth, health/circuit breaker, secret masking.

## Why

HEX's MCP client (`harness_core/mcp_client.py`, 688 lines) is a competent stdio + HTTP/SSE
client with risk classification, but it has no trust model, no per-server tool allowlist, no
way to answer server-initiated requests, no health tracking and no secret hygiene in the
manifest it exposes. Hermes treats MCP as a subsystem with those properties.

## Current state (verified)

- `MCPTransport` protocol with `StdioMCPTransport` (subprocess, read/demux loop, stderr ring
  buffer) and `HttpSSEMCPTransport` (`harness_core/mcp_client.py:32-540`).
- `MCPClientAdapter.initialize()` advertises `sampling: {}` unconditionally even though no
  sampling handler exists (`mcp_client.py:566-590`).
- `discover_tools()` classifies R0-R4 risk (`mcp_client.py:592-626`).
- The stdio read loop treats every message with an `id` as a response and every message
  without one as a notification (`mcp_client.py:241-255`) - server-initiated requests
  (`sampling/createMessage`, `elicitation/create`) are silently dropped.
- `get_manifest_data()` returns server info and tool schemas only (`mcp_client.py:673-683`).
- Tests: `tests/tools/test_mcp_client.py` (mock stdio server + HTTP SSE), gateway journal and
  startup discovery tests.

## Design

### 1. Trust records and fingerprints (`harness_core/mcp_security.py`)

- `server_fingerprint(config)` = SHA-256 over canonical JSON of the *executable identity*:
  command, args, URL, env **keys**, header **keys**. Values are excluded, so rotating a secret
  never invalidates trust while changing the command/args/endpoint does.
- `MCPTrustRecord(server_id, fingerprint, approved_at, allowed_tools, oauth_token_env)`.
- `MCPTrustStore(path)` - JSON under `$HEX_HOME/mcp_trust.json`, atomic writes, thread-safe:
  `is_trusted(server_id, fingerprint)`, `trust(...)`, `revoke(...)`, `get/list`,
  `require_trusted(server_id, config)` raising `MCPUntrustedServerError`.
- Trust is per machine and per server id; a changed fingerprint requires re-approval.

### 2. Tool allowlists

`MCPTrustRecord.allowed_tools` (None = all). `MCPClientAdapter(allowed_tools=...)` filters
`discover_tools()` and records skipped names; the allowlist normally comes from the trust
record.

### 3. Sampling and elicitation

- `StdioMCPTransport.set_request_handler(handler)`; the read loop routes messages with both
  `method` and `id` to the handler and writes its JSON-RPC response back under the write lock.
- `MCPClientAdapter` dispatches `sampling/createMessage` and `elicitation/create` to handlers
  registered with `set_sampling_handler` / `set_elicitation_handler`; `roots/list` returns an
  empty root list. Unsupported methods answer `-32601`, a raising handler answers `-32603`.
- `initialize()` advertises `sampling`/`elicitation` capabilities **only** when a handler is
  installed (no more protocol lies).

### 4. OAuth

The trust record stores an **env-var reference** (`oauth_token_env`), never a token. The HTTP
transport accepts a `token_provider: Callable[[], str | None]` used for the `Authorization`
header (static bearer today; interactive browser flow lands with the gateway work in P6).
`MCPTrustStore` never persists secret values.

### 5. Health and circuit breaker (`harness_core/mcp_health.py`)

`CircuitBreaker(failure_threshold=3, recovery_timeout=30, clock=...)` with closed/open/
half-open states, thread-safe. `MCPClientAdapter(circuit_breaker=...)`:
`call_tool` rejects while open (`MCPCircuitOpenError`), records success on return and
failure on exception. `snapshot()` exposes the state for doctor/diagnostics.

### 6. Secret masking

`mask_secrets(mapping)` masks values whose key looks credential-bearing
(`KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|AUTH`) but preserves `${secret:name}` references.
`get_manifest_data()` includes the masked server config when the adapter was given one, so
display, telemetry and support bundles never see raw values.

### Deferred

OSV malware preflight (needs network and package resolution) - documented as a follow-up;
the trust/allowlist layer is the guard that matters locally.

## Slices

| Slice | Deliverable | Commit |
| :--- | :--- | :--- |
| S1 | `mcp_security.py` (fingerprint, trust store, masking) | `feat(P5): MCP trust records and secret masking` |
| S2 | sampling/elicitation routing in transport + adapter, capability honesty | `feat(P5): MCP sampling and elicitation` |
| S3 | allowlists, circuit breaker, manifest masking, docs | `feat(P5): MCP allowlists and circuit breaker` |

## Tests

- Fingerprint: stable for the same config; changes with command/args/url/env key; unchanged
  when only an env value changes.
- Trust store: untrusted by default, trust/revoke, persistence, fingerprint change forces
  re-approval, `require_trusted` raises.
- Masking: credential keys masked, ordinary values kept, `${secret:x}` kept.
- Adapter: allowlist filters discovery; sampling handler is dispatched and advertised;
  without a handler the capability is not advertised and a request gets `-32601`;
  a raising handler gets `-32603`.
- Stdio routing: a mock server that sends a sampling request receives the handler's answer
  (real subprocess).
- Breaker: opens after N failures, rejects while open, half-opens after cooldown, closes on
  success; `call_tool` integrates it.

## Acceptance

- `python -m pytest tests/tools -q` green including the new tests.
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py` green.
- Manifests never contain a raw secret (asserted in tests).

## Risks

- Server-initiated request handling runs in the reader thread; handlers must be bounded and
  must never block on the same transport (documented).
- Trust file writes must stay atomic; a corrupted store fails closed (untrusted).
- Masking must be applied at every manifest exit, not only one call site.

## Out of scope

- Interactive OAuth browser flow and OSV preflight (deferred as above).

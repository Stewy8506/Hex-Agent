# F2 — ACP Full Conformance: Design

Status: planned
Parent: [HERMES_FULL_PARITY_PLAN.md](../HERMES_FULL_PARITY_PLAN.md)
Target parity: Hermes standard ACP adapter (`acp_adapter/`, 106 ACP test files).

## Why

HEX's ACP already uses the standard method *names* and gains standard initialize/update
fields in standard mode, but it lacks the client-capability half of the protocol: the
agent cannot call `fs/read_text_file`, `fs/write_text_file` or `terminal/*` on the client,
permission requests are a private notification, and `session/load` rejects standard
parameters.

## Current state (verified)

- `hex_cli/acp.py` (639+ lines): `ACPServer` with mixins, `handle_request`, `run_stdio`
  (worker thread for `session/prompt`, main loop for everything else, notification handling).
- `hex_cli/acp_standard.py`: standard initialize fields, dialect detection, and a
  `session/update` mapping (`agent_message_chunk`, `agent_thought_chunk`, `tool_call`,
  `tool_call_update`, `current_mode_update`).
- `_handle_initialize` records the standard fields but not `clientCapabilities`
  (`hex_cli/acp_sessions.py:165-205`).
- `session/prompt` already accepts standard prompt content blocks (`acp_sessions.py:510-520`).
- `session/cancel` notifications receive no response (fixed in P7).
- `session/load` accepts only `sessionId|taskId|paged` (`acp_sessions.py:378-388`).
- Approvals use the private `session/approvalRequest` notification + `session/approvalDecision`
  (`hex_cli/acp_approval.py:136`).

## Design

### F2a - Server -> client request infrastructure and fs/terminal capabilities

The stdio loop currently only routes client -> server traffic. Standard ACP needs the
reverse direction while a turn runs:

- `ACPServer.client_request(method, params, timeout=30.0)`:
  - assigns `hex-srv-<n>` ids, writes the JSON-RPC request with `_emit` (thread-safe),
    waits on a per-id event, and returns the result;
  - a response arriving on stdin (`no method`, known id) resolves the pending call in the
    `run_stdio` loop and is never answered;
  - timeout removes the pending entry and raises `ACPClientTimeout`; a client error
    raises `ACPClientError`.
- Client capabilities are recorded from standard `initialize` (`clientCapabilities`).
- `ACPStandardClientMixin` (in `hex_cli/acp_standard.py`) exposes:
  - `client_read_text_file(session_id, path, line=None, limit=None) -> str`
  - `client_write_text_file(session_id, path, content) -> None`
  - `client_terminal_create(session_id, command, args, env, cwd, output_byte_limit) -> str`
  - `client_terminal_output(session_id, terminal_id) -> dict`
  - `client_terminal_wait(session_id, terminal_id, timeout) -> dict`
  - `client_terminal_kill(session_id, terminal_id)`, `client_terminal_release(...)`
  - each checks the advertised capability first and fails with a clear `ACPClientError`.

### F2b - Permission requests

In standard mode, approvals are sent as `session/request_permission` with
`{sessionId, toolCall, options: [allow_once, allow_always, reject_once]}` through
`client_request`; the selected option maps back onto the existing `ApprovalDecision`
(lease handling included). The private notification stays for HEX-native clients.

### F2c - Session load, plan and mode updates

- `session/load` accepts standard `cwd`/`mcpServers` (ignored beyond workspace resolution)
  in standard mode and replays history as `session/update` notifications.
- Plan updates gain a standard `plan` mapping (entries derived from the markdown checklist),
  mode updates already map to `current_mode_update`.

### F2d - Golden transcripts

A scripted fake client drives a full stdio exchange (initialize -> new -> load -> prompt with
fs/terminal/permission round-trips -> cancel), normalizes ids and compares against a JSONL
fixture, proving both directions of the wire in one test.

## Slices and commits

| Slice | Commit |
| :--- | :--- |
| F2a | `feat(F2): ACP client requests with fs and terminal capabilities` |
| F2b | `feat(F2): standard ACP permission requests` |
| F2c | `feat(F2): standard session load and update mappings` |
| F2d | `test(F2): golden ACP transcripts and docs` |

## Acceptance

- A fake client answering `fs/read_text_file`, `fs/write_text_file` and `terminal/*` is
  exercised end to end over stdio.
- A client that did not advertise a capability gets a clear error, not a hang.
- Timeouts are bounded and leave no pending entries.
- The golden transcript matches its fixture.
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py` green.

## Risks

- Deadlock: the worker waits for a response while the main loop must keep reading; the
  pending map is registered *before* the request is written.
- A client that dies mid-turn must fail the waiting worker: EOF handling resolves all
  pending requests with a connection error.
- Permission mapping touches a security boundary; the default stays deny.

## Out of scope

- Client-side editor features beyond the standard capability set.

# Agent Client Protocol (ACP) Integration

HEX implements the **Agent Client Protocol (ACP)** over standard JSON-RPC 2.0 stdio transport, allowing you to use HEX as an intelligent, autonomous partner directly inside your favorite code editors.

---

## 1. Zed Editor

Add HEX as an external assistant in your `.zed/settings.json` (or global `~/.config/zed/settings.json`):

```json
{
  "agent": {
    "name": "HEX",
    "command": "hex",
    "args": ["acp"],
    "protocol": "acp"
  }
}
```

Once configured, toggle the assistant in Zed (`Cmd+?` or `Ctrl+?`) and select **HEX**.

---

## 2. Neovim (`avante.nvim` / `codecompanion`)

In your Neovim Lua configuration:

```lua
-- avante.nvim configuration
require('avante').setup({
  provider = "acp",
  acp_command = { "hex", "acp" },
})
```

---

## 3. Native macOS GPUI Desktop Cockpit (experimental)

The **HEX Desktop Cockpit** (`Hex-App`) embeds an ACP client (`AcpBridge`) that spawns the Python engine as a local stdio subprocess:
- Streaming deltas, tool start/complete updates, and authoritative turn completion are consumed through the canonical wire contract below; replayed fixtures in `tests/fixtures/acp_wire` keep the Python server and Rust clients in lockstep.
- Operator approvals round-trip through `session/approvalDecision`. An optional integer `leaseTtlSeconds` (60–86,400) is validated by the runtime; allow-again decisions receive a task/session-bound exact-invocation lease. Cancellation uses `session/cancel` and the turn ends in the server-reported `cancelled` state. Remote Team approvals use a separate signed RBAC protocol.
- Plan / Agent / Code mode is live-session state. New, reloaded, and restarted sessions default to Agent; cached desktop sessions preserve their current mode. Plan mode is read-only except for planning checklists and canonical Markdown artifacts under `.hex/plans/`.
- Structured todo snapshots, durable plan cards, and blocking `session/clarifyRequest` / `session/clarifyResponse` exchanges keep planning state authoritative in the runtime. Plan cards support Copy, Open, Implement Plan, and Refine Plan; Open revalidates workspace confinement and rejects symlink escapes.
- The end-to-end flow (connect, prompt, tool card, cancel, failure, session switching) is covered against a mock ACP server in `Hex-App/tests/test_chat_flow.rs`; the approval round-trip, including the 15-minute lease payload, is covered in `Hex-App/tests/test_desktop_integration.rs`.
- Launch from the sibling desktop repository with `cd ../Hex-App && cargo run -p hex-desktop`; there is no `hex desktop` subcommand yet.

---

## 4. Canonical `session/update` Wire Contract

The Python server (`hex_cli/acp.py`) is the source of truth. Both Rust clients (`hex-tui`, `hex-desktop`) consume these exact shapes, typed in `hex_protocol::models` (`SessionUpdateNotification`, `ToolUpdate`, `SessionPromptResponse`).

| `updateType` | Payload | Meaning |
| --- | --- | --- |
| `agent_response` | `delta`: text chunk | Streamed assistant token/text delta. |
| `tool` | `tool`: `{eventType, toolId, callId, durationMs, payload}` | Tool lifecycle. `eventType` is `start` (payload = arguments, truncated to 300 chars), `complete`, or `error`. `callId` correlates start/complete (`<toolId>_<ms>`). `durationMs` is set on completion. |
| `mode` | `mode`: `Plan`/`Agent`/`Code` | Authoritative live-session mode change. |
| `todo` | `todos`: `[{id, content, status, parent?, updatedAt?}]` | Authoritative replacement snapshot for the session checklist. |
| `plan` | `plan`: `{path, title, markdown?}` | Durable Markdown artifact written under `.hex/plans/`. |
| `stream_end` | `status`: `Ready` | Emitted after a streamed turn finishes. Terminal. |
| `status` | `status`: `Ready`/`Completed`/`Cancelled`/`Failed`; optional `delta` (full answer when nothing streamed) | Turn status. Terminal when status is a completion state. |

Operator approvals arrive as a separate notification method, `session/approvalRequest` (payload includes `approvalId`); clients respond with the `session/approvalDecision` request.

Blocking clarification uses `session/clarifyRequest` with `{sessionId, clarifyId, question, options, context, allowFreeform}`. The owning client responds through `session/clarifyResponse` with `{sessionId, clarifyId, answer, selectedOption?, skipped}` and receives `{clarifyId, status, applied?}`. The runtime enforces session ownership, non-empty answers unless skipped, listed-option/freeform policy, conflicting answer/option rejection, and a 4,000-character limit. Timeout, cancellation, or a follow-up prompt releases the blocked tool with a skipped/superseded result.

The final `session/prompt` response is authoritative: `{sessionId, status: "completed"|..., content: [{type: "text", text}], taskId}`. Clients must treat the response (not just notification timing) as turn completion.

**Shared fixtures:** `tests/fixtures/acp_wire/*.jsonl` are captured from the real Python server running a scripted orchestrator and replayed by both Rust client test suites. Regenerate with:

```bash
python tests/client/test_acp_wire_contract.py --regenerate
```

`tests/client/test_acp_wire_contract.py` fails if the server's emitted shapes drift from the checked-in fixtures; the Rust suites fail if client parsing drifts.

### Session lifecycle (F05)

- **Durable transcripts.** Sessions and their turn history are persisted under `<workspace>/.hex/data/acp_sessions/`. `session/load` resumes a session even in a fresh server process and returns the full `history` (prompt/response turns) so clients can replay the dialogue; `session/list` includes durable sessions. The TUI honors `--session <id>` by loading and replaying that transcript before falling back to a new session.
- **Conversation context.** Follow-up `session/prompt` turns carry prior dialogue (`constraints.conversation_history`, last 10 turns) into task execution, so the model sees the conversation, not just the latest prompt.
- **Concurrent cancellation.** `session/prompt` executes on a worker thread while the stdio loop keeps reading. `session/cancel` during a turn sets the cooperative cancel flag, transitions the ledger task to `CANCELED`, and rolls back the uncommitted CoW layer; execution stops at the next tool/step/synthesis boundary. The turn then emits `updateType=status` with `status=Cancelled` and a final response with `status="cancelled"`. Cancellation is per-turn: the next prompt runs normally.
- **Authoritative completion.** Clients seal a turn on `stream_end`, a terminal `status` (`Ready`/`Completed`/`Cancelled`/`Failed`), or the final `session/prompt` response — never on a delta-gap timer.

### Planning modes and artifacts

- `session/new` accepts `mode` (`plan`, `agent`, or `code`; `ask` aliases `plan`), and `session/prompt` carries the live mode in `constraints.mode` / `allowed_tools`. Mode is not persisted in ACP session metadata: new, reloaded, and restarted sessions default to Agent.
- Plan mode filters model-visible tools and persists a gateway allowlist. Mutating tools, terminal execution, memory writes, and implementation delegation are denied; read-only inspection, planning todos, `.hex/plans/` artifacts, clarification, and researcher/planner delegation remain available.
- `write_plan` atomically writes timestamped Markdown files only beneath `<workspace>/.hex/plans/`. Absolute paths, traversal, alternate roots, non-Markdown files, and symlink escapes are rejected.
- `todo` updates replace the session checklist and use structured `{id, content, status, parent?, updatedAt?}` items. Session load hydrates the workspace checklist when present.
- Clarification is blocking in every mode. The pending request is owned by its session; cancellation and follow-up prompts wake the waiter, and responses are validated before release.

---

## 5. Diagnostics & Environment Setup

Verify that the ACP server is operational and your environment is ready:

```bash
# Verify ACP readiness and environment health
hex acp --check

# Generate ready-to-paste editor configuration snippets
hex acp --setup

# Start ACP server manually over stdio (JSON-RPC 2.0)
hex acp
```

### Supported ACP Features:
- Multi-turn conversational chat with live token streaming and durable session transcripts.
- Workspace file reading and editing in isolated Copy-on-Write staging.
- Slash commands through `session/command`, shared with the runtime command catalog.
- JSON-RPC methods covering sessions, projects, providers, tool policy, configuration, maintenance, cloud services, personal sync, Teams, and the provider-key vault.
- Live Plan / Agent / Code session modes, read-only Plan-mode enforcement, structured todos, durable `.hex/plans/` artifacts, and blocking clarification.
- Interactive operator policy approvals for high-risk tool actions (R3/R4), including validated optional exact-invocation leases.
- Project listing, creation, switching, and removal; provider credential/endpoint metadata management; Teams status, scopes, queue, approvals, replication health/pruning; and authenticated device-to-device vault push/pull/status/activation.
- Provider credential and vault responses contain provider IDs, endpoints, and transfer metadata only—never secret values. The backend, telemetry, logs, and support bundles also never receive provider-key values.

The server method inventory is authoritative in `hex_cli/acp.py`; the typed Rust convenience surface is documented in [`crates/hex-protocol/README.md`](https://github.com/Stewy8506/Harness/blob/main/crates/hex-protocol/README.md). Python exposes some sync, signaling, telemetry, support, and notification RPCs that do not yet have named `AcpClient` convenience methods; generic `send_request` remains available for those methods.

## Standard ACP Compatibility Mode

HEX's native dialect (`hex-private-acp/1`) is the default. A client that sends
the standard initialize parameters (an integer `protocolVersion` plus
`clientCapabilities`, instead of `hexContractVersion`) switches the server into
standard mode:

- `initialize` returns the standard fields (`protocolVersion: 1`,
  `agentCapabilities`, `agentInfo`, `authMethods`) alongside HEX's extras.
- `clientCapabilities` are recorded; when `fs.readTextFile`, `fs.writeTextFile`
  or `terminal` are advertised, the server can call the client's
  `fs/read_text_file`, `fs/write_text_file` and
  `terminal/create|output|wait_for_exit|kill|release` methods through
  server→client JSON-RPC requests.
- Approvals are sent as `session/request_permission` with `allow_once`,
  `allow_always` and `reject_once` options; the selection maps onto the same
  approval/lease logic as HEX's private approval flow.
- Every `session/update` carries a standard `update` object
  (`agent_message_chunk`, `agent_thought_chunk`, `tool_call`,
  `tool_call_update`, `current_mode_update`, `plan`) while HEX's private fields
  remain intact.
- `session/load` accepts the standard `cwd` and `mcpServers` parameters, and
  `session/cancel` is accepted as a notification (no response).

Golden transcripts in `tests/fixtures/acp_standard/` pin the wire shapes.

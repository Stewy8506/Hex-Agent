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
- The end-to-end flow (connect, prompt, tool card, cancel, failure, session switching) is covered against a mock ACP server in `Hex-App/tests/test_chat_flow.rs`; the approval round-trip, including the 15-minute lease payload, is covered in `Hex-App/tests/test_desktop_integration.rs`.
- Launch from the sibling desktop repository with `cd ../Hex-App && cargo run -p hex-desktop`; there is no `hex desktop` subcommand yet.

---

## 4. Canonical `session/update` Wire Contract

The Python server (`hex_cli/acp.py`) is the source of truth. Both Rust clients (`hex-tui`, `hex-desktop`) consume these exact shapes, typed in `hex_protocol::models` (`SessionUpdateNotification`, `ToolUpdate`, `SessionPromptResponse`).

| `updateType` | Payload | Meaning |
| --- | --- | --- |
| `agent_response` | `delta`: text chunk | Streamed assistant token/text delta. |
| `tool` | `tool`: `{eventType, toolId, callId, durationMs, payload}` | Tool lifecycle. `eventType` is `start` (payload = arguments, truncated to 300 chars), `complete`, or `error`. `callId` correlates start/complete (`<toolId>_<ms>`). `durationMs` is set on completion. |
| `stream_end` | `status`: `Ready` | Emitted after a streamed turn finishes. Terminal. |
| `status` | `status`: `Ready`/`Completed`/`Cancelled`/`Failed`; optional `delta` (full answer when nothing streamed) | Turn status. Terminal when status is a completion state. |

Operator approvals arrive as a separate notification method, `session/approvalRequest` (payload includes `approvalId`); clients respond with the `session/approvalDecision` request.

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
- 24 slash commands through `session/command`, from the 53-command catalog shared with the console and TUI.
- 77 JSON-RPC methods covering sessions, projects, providers, tool policy, configuration, maintenance, cloud services, personal sync, Teams, and the provider-key vault.
- Interactive operator policy approvals for high-risk tool actions (R3/R4), including validated optional exact-invocation leases.
- Project listing, creation, switching, and removal; provider credential/endpoint metadata management; Teams status, scopes, queue, approvals, replication health/pruning; and authenticated device-to-device vault push/pull/status/activation.
- Provider credential and vault responses contain provider IDs, endpoints, and transfer metadata only—never secret values. The backend, telemetry, logs, and support bundles also never receive provider-key values.

The server method inventory is authoritative in `hex_cli/acp.py`; the typed Rust convenience surface is documented in [`crates/hex-protocol/README.md`](../../crates/hex-protocol/README.md). Python exposes some sync, signaling, telemetry, support, and notification RPCs that do not yet have named `AcpClient` convenience methods; generic `send_request` remains available for those methods.

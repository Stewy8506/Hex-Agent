# Desktop Client Contract

What a desktop client (the GPUI app in the sibling repository, or any other
front end) can rely on when it talks to a HEX host. The capability matrix for
each desktop feature lives in
[desktop-capability-matrix.json](../development/hermes-parity/desktop-capability-matrix.json)
and is validated against this codebase by `tests/client/test_desktop_matrix.py`.

## Transports

A desktop client uses one of two transports:

1. **ACP over stdio** - spawn `hex acp` as a child process and speak JSON-RPC
   2.0 on stdin/stdout (`Content-Length` framing or newline-delimited JSON).
   This is the editor/desktop integration path; it needs no network auth.
2. **HTTP API** - `hex up` serves the control plane on loopback by default
   (`127.0.0.1:8420`) or another host with authentication. The web dashboard is
   a reference client of this API.

## HTTP authentication

- `HEX_WEB_TOKEN` (or an explicit token) enables authentication.
- Requests send `X-Worker-Token: <token>`, `Authorization: Bearer <token>` or `?token=`.
- `POST /v1/auth/session` returns a signed HttpOnly `hex_session` cookie
  (12-hour TTL, SameSite=Strict); `DELETE /v1/auth/session` clears it.
- A non-loopback bind without a token is refused.
- Probes `/livez` and `/healthz` are public; every other route requires auth.

## HTTP surface

| Area | Routes |
| :--- | :--- |
| Tasks | `GET/POST /v1/tasks`, `GET /v1/tasks/{id}`, `GET /v1/tasks/{id}/events` (SSE with `?stream=true`), `/proof`, `/artifacts`, `/diff`, `/comments`, `POST /v1/tasks/{id}:pause|resume|fork|cancel|invoke-skill`, `POST /v1/tasks/{id}:transition` |
| Approvals | `GET /v1/approvals`, `POST /v1/approvals/{id}:decide` |
| Review | `POST /v1/tasks/{id}/comments`, `DELETE /v1/comments/{id}` |
| Artifacts | `POST /v1/artifacts/delta`, `GET /v1/artifacts/{id}/file` |
| Skills | `GET /v1/skills`, `POST /v1/skills:import`, `GET /v1/skills/{id}/scans|revisions` |
| Workers/leases | `GET /v1/workers`, `POST /v1/workers/register|heartbeat`, `POST /v1/leases/{id}:renew|release` |
| Models/config | `GET /v1/models`, `GET/PUT /v1/config` |
| Processes | `GET /v1/processes`, `GET /v1/processes/{id}/output` |
| Control | `GET /v1/auth/whoami`, `GET /v1/audit`, `GET /livez`, `GET /healthz`, `GET /` |
| Teams/cloud | `POST /v1/leases/...`, `GET /v1/tasks/claim`, `POST /v1/tasks/claim`, `POST /v1/workers/...` |

Payloads are JSON; the dashboard's `api()` helper shows the exact shapes.

## ACP surface

`initialize` negotiates the dialect:

- **HEX-native**: send `hexContractVersion` (1..N). The reply carries
  `protocolDialect: "hex-private-acp/1"`, `hexContractVersion`, `capabilities`
  and `serverInfo`.
- **Standard ACP**: send an integer `protocolVersion` and `clientCapabilities`.
  The reply adds `protocolVersion: 1`, `agentCapabilities`, `agentInfo` and
  `authMethods`, and every `session/update` gains a standard `update` object
  (`agent_message_chunk`, `agent_thought_chunk`, `tool_call`,
  `tool_call_update`, `current_mode_update`, `plan`).

Core methods: `session/new`, `session/load`, `session/list`, `session/prompt`,
`session/cancel` (also accepted as a notification), `session/models`,
`session/command`, `session/history`, `session/historyContent`,
`session/approvalDecision`, `session/clarifyResponse`, `project/*`,
`tools/list`, `tools/call`, `skills/list`, `extensions/*`, `mcp/servers/*`,
`config/get|set`, `providers/*`, `cloud/*`, `team/*` (see `_SUPPORTED_METHODS`
in `hex_cli/acp.py` for the authoritative list).

Client-provided capabilities (standard mode): `fs/read_text_file`,
`fs/write_text_file`, `terminal/create|output|wait_for_exit|kill|release`.
Approvals in standard mode use `session/request_permission` with
`allow_once`/`allow_always`/`reject_once` options; the private dialect uses
`session/approvalRequest` + `session/approvalDecision`.

## Stability rules

- The contract version is negotiated at `initialize`; clients send the highest
  version they support and the server replies with its own.
- Changes are additive: new methods, new `session/update` types and new response
  fields. A client must ignore unknown methods and update types.
- The standard `update` object is additive to the private fields, never a
  replacement.
- Client requests to the server are answered with JSON-RPC errors
  (`-32601` unknown method, `-32602` invalid params, `-32000` execution error).

## Implementing a desktop client

Minimum for a chat client: `initialize` (standard), `session/new`,
`session/prompt`, `session/cancel`, render `session/update`, and answer
`session/request_permission`. For file/terminal features, advertise the `fs`
and `terminal` client capabilities and answer the corresponding requests. For
workspace features (artifacts, diff review, comments, models, config,
processes) use the HTTP API with a token or session cookie.

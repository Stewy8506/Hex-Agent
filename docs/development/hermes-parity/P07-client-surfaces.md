# P7 — Client Surfaces and i18n: Design

Status: planned
Parent: [HERMES_PARITY_PLAN.md](../HERMES_PARITY_PLAN.md)
Target parity: Hermes standard ACP adapter, authenticated web dashboard, i18n
(`acp_adapter/`, `web/`, `agent/i18n.py`).

## Why

Hermes' surfaces are interoperable and localized; HEX's are capable but closed
in places. The audit verified: web GET routes are unauthenticated when a token is
configured, `hex up` never passes one, ACP declares itself a private dialect,
and there is no i18n layer.

## Current state (verified)

- `hex_cli/server.py` (847 lines) already exposes the full control API: tasks
  CRUD/actions, events (with SSE mode at `:811-815`), proof, artifacts,
  approvals, workers, leases, skills, transitions. Auth is enforced only for
  worker/mutating routes (`:60-85`), and `hex up` calls `run_http_server` with
  no token (`hex_cli/cli.py:1354`).
- `hex_cli/dashboard.py` (380 lines) is a functional embedded SPA: task list,
  workers, skills, approvals, task detail (events/proof), task actions,
  approval decisions, skill import. It polls, it does not stream.
- `hex_cli/acp.py` (639 lines) dispatches the standard method *names*
  (`initialize`, `session/new`, `session/prompt`, `session/cancel`,
  `session/update`, ...) with HEX-private payload shapes; `initialize` returns
  `protocolDialect: "hex-private-acp/1"` and the MCP-style
  `protocolVersion: "2024-11-05"` (`hex_cli/acp_sessions.py:165-195`).
  `session/new` already accepts a `cwd` (`acp_sessions.py:206-214`).
- Wire fixtures exist and are shared with the Rust client
  (`tests/fixtures/acp_wire/*.jsonl`, `tests/client/test_acp_wire_contract.py`).
- No i18n module exists.

## Slices

### S1 - Web authentication on every route

- Enforce the token for every route except a small public set: `/`, `/livez`,
  `/healthz` (the dashboard shell is public; every `/v1/*` call is not).
- Resolve the token from the explicit argument, then `HEX_WEB_TOKEN`, inside
  `run_http_server`, so `hex up` gains auth without touching the
  ratchet-capped CLI file.
- Reject with 401 and no data leakage; constant-time comparison.
- Tests: every route rejects a missing/wrong token when configured; public
  routes stay open; the env token is picked up.

### S2 - Dashboard streaming and diff review

- `GET /v1/tasks/{id}/diff` returning the workspace diff for a task, reusing
  `storage/cow.compute_workspace_diff` and the task workspace resolution the
  Telegram adapter uses (`capabilities/gateways/telegram_bot.py:339`).
- Dashboard: subscribe to `/v1/tasks/{id}/events?stream=true` via `EventSource`
  for live events, render the diff endpoint, keep polling as fallback.
- Tests: route returns a diff for a task with a CoW workspace and 404
  otherwise; SSE framing already covered by existing tests.

### S3 - i18n framework

- `harness_core/i18n.py`: locale resolution (`HEX_LANG`, then `LANG`,
  then `en`), JSON catalogs under `harness_core/locales/`, `t(key, **params)`
  with a fallback chain locale → en → key, thread-safe cache and catalog
  reload for tests.
- Initial catalogs: `en` (source of truth) and `es`.
- Wiring: ACP unknown-method error, web 401/404 error messages and the
  gateway security-audit lines use `t()` (all in uncapped files).
- Tests: fallback chain, interpolation, unknown key, locale resolution,
  catalog completeness (every en key exists in es or is explicitly marked).

### S4 - ACP standard compatibility

- `initialize`: when the params are standard (`protocolVersion` integer,
  `clientCapabilities`), answer with the standard fields
  (`protocolVersion: 1`, `agentCapabilities`, `agentInfo`, `authMethods`) while
  keeping HEX extras; keep the private dialect for HEX-native clients.
- `session/prompt`: accept the standard prompt content-block list
  (`[{type: "text", text}]`) in addition to HEX's shape.
- `session/cancel`: accept it as a JSON-RPC notification (no id) and send no
  response.
- `session/update`: in standard mode additionally emit
  `agent_message_chunk` updates with the standard content shape.
- Golden transcript tests for a standard client against the scripted
  orchestrator, reusing the wire-contract harness.

## Acceptance

- `python -m pytest tests/client tests/capabilities -q` green including new tests.
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py` green.
- A standard-ACP initialize/prompt/cancel transcript matches its golden fixture.
- `HEX_WEB_TOKEN=... hex up` serves the dashboard while `/v1/tasks` requires the token.

## Risks

- Auth changes can break the desktop/TUI dashboard flows; the public set keeps
  the shell loadable and every data call authenticated.
- ACP dual-mode must not regress the Rust client: the private dialect stays the
  default unless the client sends standard params.
- Audit-hook and network-fence isolation from P1 applies to all new tests.

## Out of scope

- fs/* and terminal/* client capabilities in ACP (requires gateway integration),
  SSR/React dashboard, full translation of every CLI string.

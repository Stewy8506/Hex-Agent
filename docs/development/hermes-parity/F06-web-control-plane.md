# F6 — Web Control Plane 2.0: Design

Status: planned
Parent: [HERMES_FULL_PARITY_PLAN.md](../HERMES_FULL_PARITY_PLAN.md)
Target parity: Hermes web dashboard (FastAPI + React, cookie/SSO sessions, audit), while keeping
HEX's dependency-light stdlib server.

## Why

P7 authenticated every route and added i18n, a task-diff endpoint and dashboard SSE. What is
still missing versus a real control plane: sessions you can log into (not a token in every
URL), an audit trail, inline diff review, and UI for settings/models/terminals.

## Current state (verified)

- `hex_cli/server.py` (~880 lines): complete `/v1` API (tasks, events with SSE, proof,
  artifacts, approvals, workers, leases, skills, transitions, diff), token auth on every
  route except `/livez`/`/healthz` (`c85f982`), token from header, Bearer or `?token=`.
- `hex_cli/dashboard.py` (~400 lines): embedded SPA with task list/detail, diff view, SSE
  subscription, approvals, skills, workers.
- `hex_cli/asgi.py`: ASGI adapter; `hex up` binds `127.0.0.1` by default.
- No session cookie, no audit log, no diff comments, no settings/model UI.
- The repo has no JS toolchain or browser test runner.

## Slices

### F6a - Sessions and audit log

- `POST /v1/auth/session` (token in body/header) → sets an HMAC-signed, HttpOnly,
  SameSite=Strict cookie (`hex_session`, 12h TTL, signed with the server token + a per-process
  nonce); `DELETE /v1/auth/session` clears it; `GET /v1/auth/whoami` reports the session.
- Auth accepts the cookie OR the existing header/query token (backward compatible).
- Audit log: append-only SQLite table in `$HEX_HOME/audit.db` recording `{at, actor, action,
  route, method, outcome, detail}` for auth events and every mutating API call; `GET
  /v1/audit?limit=` (authenticated) returns the newest entries.
- Tests: cookie set/verify/expiry/tamper; wrong token rejected; audit rows written for
  login, logout and a mutating call; audit endpoint requires auth.

### F6b - Web client upgrade

- Diff review comments: `GET/POST /v1/tasks/{id}/comments`, `DELETE /v1/comments/{id}`,
  persisted in the ledger (`task_comments` table: id, task_id, file, line, body, author,
  created_at). The dashboard renders comments next to the diff and posts new ones.
- Settings and model pickers in the dashboard backed by existing `config/get|set` and
  `providers/list` endpoints (web equivalents: `GET/PUT /v1/config`, `GET /v1/models`).
- Terminal-lite: `GET /v1/processes`, `GET /v1/processes/{id}/output` expose the process
  registry (already redacted) and the dashboard shows their output.
- Tests: comment CRUD (auth, validation, persistence across reopen), config get/set, model
  list, process output redaction.

### F6c - Remote access safety and guide

- `run_http_server`/`get_asgi_app` refuse a non-loopback bind without an auth token
  (`HEX_WEB_TOKEN`), and warn loudly when one is set.
- `docs/guides/REMOTE_ACCESS.md`: token setup, TLS termination (reverse proxy), SSH tunnel,
  mobile browser usage, and the threat model (token = full control-plane access).

## Acceptance

- Server contract tests for every new endpoint (auth on each, happy path and errors).
- The dashboard markup/JS references only endpoints covered by tests; a manual QA checklist
  covers rendering (the repo has no browser runner - documented deviation from "Playwright in
  CI" in the program plan, which would add a Node/Playwright toolchain).
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py` green.
- Remote-access guide committed; non-loopback binding without a token is refused (tested).

## Risks

- Cookie auth adds CSRF surface: SameSite=Strict plus requiring the custom header for
  mutating requests (or a CSRF token) - the design uses SameSite=Strict and keeps the token
  path for programmatic clients.
- Session signing must not be forgeable: HMAC over a nonce + expiry with the server token.
- Comments are user content: stored as text, rendered escaped, length-bounded.

## Out of scope

- SSO/OIDC (needs an identity provider), a React rewrite, and a Node-based browser test suite.

# F1 — Correctness and Security Debt: Design

Status: planned
Parent: [HERMES_FULL_PARITY_PLAN.md](../HERMES_FULL_PARITY_PLAN.md)
Goal: zero open findings from the re-audit, each fixed with a regression test that fails on `ce10efa`.

## Slices

### F1a - Background processes must stay inside the execution boundary (High)

Current: `_tool_start_process` calls `ProcessRegistry.spawn(command=...)`, which runs
`subprocess.Popen(..., shell=True, env=dict(os.environ))` (`runtime/process_registry.py:334`).
The foreground terminal tool goes through `sandbox.execute` (`harness_core/gateway.py:2454`),
so a background command escapes the confinement and inherits credentials.

Design:
- `ProcessRegistry.spawn(..., argv: list[str] | None = None, env=None)`: when `argv` is given,
  `Popen(argv, shell=False, ...)`; the environment is always `sanitize_environment(env)` plus
  `TERM`/pager defaults - never raw `os.environ`.
- `_tool_start_process` wraps `["sh", "-c", command]` with the active sandbox's argv builder
  when it is a real boundary (`BubblewrapSandbox.build_bwrap_args` or
  `DockerPodmanSandbox.build_container_args`), passing the sanitized env through. Without a
  boundary it still runs locally but with the sanitized env and records
  `confined: false` in the result.

Tests: registry never exposes `OPENAI_API_KEY` to a child; argv mode does not invoke a shell
(metacharacters are inert); gateway start_process uses the bwrap argv when the sandbox is a
BubblewrapSandbox.

### F1b - Approval leases must not authorize shell chaining (Medium)

Current: `_match_command` matches on the first token's basename, so a lease for `pytest`
matches `pytest && rm -rf /tmp/x`, and `ToolGateway.evaluate_policy` returns ALLOW before other
checks (`harness_core/gateway.py:1360-1375`).

Design:
- Split the command into shell segments with `shlex` punctuation tokens (`;`, `&&`, `||`,
  `|`, `&`) and require **every** segment to match the lease (prefix or first-token rule).
- Command substitutions/backticks/redirections are treated as opaque: a segment containing
  `$(`, backticks or a redirection never matches a prefix lease unless it is an exact match.
- `_match_command` stays pure and is unit-tested with chained, piped, substituted and plain
  commands.

Tests: lease `pytest` matches `pytest -q`, rejects `pytest && rm -rf /tmp/x`, `pytest; rm`,
`pytest | sh`, `echo $(pytest)`, and matches a compound where every segment is leased.

### F1c - Project switch must rebind every router consumer (Medium)

Current: `switch_project` rebuilds `self.router` but only `__init__` assigns
`gateway.router` (`agent/orchestrator.py:182`); `subagent_manager.router` is likewise stale.

Design: after rebuilding the router, rebind `gateway.router` and `subagent_manager.router`
(and any other attribute holding the old router - asserted by a test that enumerates them).

Test: switch projects with a fake gateway/subagent manager and assert both hold the new
router object.

### F1d - Vision fetch must be a bounded, allowlisted client (Medium)

Current: `capabilities/vision.py:82-89` calls `urlopen` on any URL with no host allowlist,
redirect check or size cap.

Design: `_fetch_remote_image(url, *, max_bytes=10 MiB)`:
- http(s) only; resolve the host and reject private/loopback/link-local/reserved addresses
  (`ipaddress.ip_address(...).is_global`) for every resolved address (anti-SSRF).
- follow redirects manually (`urllib` opener without the redirect handler) and validate each
  hop with the same rule (max 3 hops).
- require an `image/*` content type, read at most `max_bytes + 1` and reject oversized bodies.

Tests (fake HTTP responses, no network): private hosts refused (127.0.0.1, 10.x, 169.254.x),
redirect to a private host refused, non-image content type refused, oversized body refused,
public image accepted.

### F1e - PostgreSQL paths must work or not be claimed (High)

Current: `agent/orchestrator.py:765` calls `LedgerStore._execute_pg`, which does not exist;
`GovernedMemoryService` and skill persistence run SQLite-only SQL on `ledger.conn`, which is
`None` under PostgreSQL (`storage/db.py:114`).

Design:
- Replace the raw SQL with LedgerStore methods implemented for both backends
  (`set_active_workspace_tree_sha`, memory CRUD, skill scan persistence), each with a SQLite
  implementation and an async PostgreSQL sibling following the existing `*_async` pattern.
- Add a PostgreSQL test lane (CI service container; locally skipped without `HEX_TEST_PG_DSN`).

Tests: SQLite behaviour tests for each new method; the PostgreSQL lane runs the same suite
against a real server in CI.

### F1f - One module identity for providers (Medium)

Current: `providers.*` and `harness_core.providers.*` load as distinct module objects in a
source checkout (`same module: False`), duplicating registry state.

Design: first-party code must import only `harness_core.*`; extend `scripts/boundary_lint.py`
with a "no root-directory imports" rule (agent, storage, providers, ... imported as top-level
names) and fix every first-party offender. The editable-install path remains, but nothing
relies on it.

Tests: boundary lint unit tests (root import flagged, harness_core import accepted) and a
repo-wide lint run.

### F1g - Low findings batch

- Rust TUI: propagate the interactive error (non-zero exit) like the headless path.
- `light` skin: accepted by the Python CLI too (same-line choices edit; renderer entry).
- ASGI: default to `$HEX_HOME/data`, stop constructing the app at import (expose
  `get_asgi_app`; keep a lazy `app` via module `__getattr__` if needed).
- ReAct: pass `temperature`/`stop_sequences` from `ReActConfig` to the model call.
- `--check` never falls into the interactive console: fail with a clear error instead.
- Registries: prune finished subagents, title threads and cancel events.
- Antigravity tokens: write only under `$HEX_HOME`, never the current working directory.

## Acceptance

- No open findings from the re-audit in these areas.
- Every fix has a regression test; the full suite, ruff, code-health ratchet and boundary
  lint are green at every commit.
- PostgreSQL coverage depends on the CI service lane (a local skip is documented when no
  server is available).

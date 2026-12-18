# F12 — Depth and Final Parity Audit: Design

Status: planned
Parent: [HERMES_FULL_PARITY_PLAN.md](../HERMES_FULL_PARITY_PLAN.md)
Goal: measurable test depth with a ratchet, E2E coverage per surface, and an independent
final audit against the capability matrix.

## Why

F1-F11 delivered capabilities. F12 closes the loop with evidence: coverage is measured and
ratcheted, each surface has an end-to-end lane, and the final parity verdict is produced by
the same method as the original audit instead of by assertion.

## Slices

### F12a - Coverage measurement with a ratchet

- Measure the full-suite line coverage with pytest-cov (serial run; the per-file runner
  would fragment coverage data across subprocesses).
- Set `fail_under` in `[tool.coverage.report]` to the measured floor (rounded down) and make
  the CI coverage step fail below it. The floor is a ratchet: it may only rise.
- Document how to raise it in `tests/README.md`.

### F12b - E2E lanes per surface

| Surface | E2E lane |
| :--- | :--- |
| Web/HTTP | real loopback `ThreadingHTTPServer` + live HTTP requests: probes, auth (401/200), task creation, diff and audit routes |
| ACP | golden transcript over stdio (already in the suite) |
| Gateway | adapter contract kit per platform (already in the suite) |
| Workflow | CLI end-to-end (already in the suite) |
| TUI/Rust | `cargo test -p hex-tui` (CI) |
| CLI | `hex --help`, provider/update dispatch |

The web lane needs the HTTP handler factory extracted from `run_http_server` so a test can
bind an ephemeral loopback port and speak real HTTP to it.

### F12c - Final parity audit

- Refresh the capability matrix in `HERMES_FULL_PARITY_PLAN.md` with the final status.
- Produce a final audit section (appended to `audits/harness-vs-hermes-audit.md`) scoring the
  same areas as the original audit, with the count of parity rows, the remaining partial
  rows and why (environment-limited vs open engineering), and an overall grade.
- The verdict is honest: if a row cannot be ● in this environment (a desktop app in a
  sibling repo, paid cloud browser accounts), it is reported as partial with the exact
  blocker instead of being claimed.

## Acceptance

- Coverage is measured, a floor is enforced, and the command is documented.
- The web E2E lane passes against a real loopback server.
- The final audit report exists with an explicit row count and grade.
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py`,
  `boundary_lint.py`, `extract_i18n.py --check` and `check_docs_links.py` green.
- The phase log shows F1-F12 complete.

## Risks

- Coverage floors are platform-dependent (Windows skips some tests): the floor must be
  conservative and enforced on the Linux coverage shard only.
- The web E2E must not hang: ephemeral port, bounded timeouts, server shutdown in teardown.
- The final audit must resist the temptation to inflate grades: the same evidence rules as
  the first audit apply.

## Out of scope

- Buying the infrastructure needed for the rows that are environment-limited.

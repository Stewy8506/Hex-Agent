# F7 — Desktop Surface: Design

Status: planned
Parent: [HERMES_FULL_PARITY_PLAN.md](../HERMES_FULL_PARITY_PLAN.md)
Target parity: every Hermes desktop capability has a shipped home in HEX (web app, TUI,
CLI or ACP), with no hidden unsupported panes.

## Why

The GPUI desktop lives in a sibling repository and is experimental. The F7 acceptance in the
program plan is: promote the desktop to a supported surface with an in-repo contract, or
deliver a web app feature-complete matrix plus a documented desktop contract. This phase
delivers the contract and the matrix, validated against the code.

## Current state (verified)

- Surfaces in this repo: Rust TUI, Python console, ACP server, authenticated web app
  (dashboard + `/v1` API with tasks/events/proof/artifacts/approvals/diff/comments/config/
  models/processes/skills/audit), CLI.
- GPUI desktop: sibling repo, experimental, not present here.
- Hermes desktop features (from its docs): chat (status bar, fonts, repository discovery,
  model choice, subagent models/limits), file browser, artifacts, windows/tabs/panes,
  interface mode, minimize-to-tray, terminal, live subagents, git review and worktrees,
  memory graph, quick entry, voice, HUD mode, plus the browser-served workspace (phone
  access, gateway switching, terminal in the webapp).

## Slices

### F7a - Capability matrix (machine-checked)

`docs/development/hermes-parity/desktop-capability-matrix.json`: one row per Hermes desktop
feature with `{feature, hermes, hexHome, status, evidence}` where

- `hexHome` is one of `web`, `tui`, `console`, `cli`, `acp`, `desktop-sibling`, `not-applicable`,
  `deferred`;
- `status` is `parity`, `partial`, `not-applicable`, `deferred`;
- `evidence` names the concrete seam: an HTTP route (`/v1/...`), an ACP method, a CLI command
  or a test path.

A test (`tests/client/test_desktop_matrix.py`) validates every row: known status/home,
deferred rows carry a reason, every referenced HTTP route exists in `hex_cli/server.py`,
every ACP method exists in `_SUPPORTED_METHODS`, and every CLI command exists in the parser.

### F7b - Desktop contract

`docs/reference/DESKTOP_CONTRACT.md`: the supported surface a desktop client (GPUI or any
other) can build against:

- transport: ACP over stdio (standard mode) or the authenticated HTTP API;
- ACP: initialize/session new/load/prompt/cancel, `session/update` shapes, permission
  requests, fs/terminal client capabilities;
- HTTP: auth (token or session cookie), tasks, SSE events, diff, comments, approvals,
  artifacts, skills, models, config, processes, audit, health;
- stability rules: `hexContractVersion` negotiation, additive changes only, private dialect
  vs standard mode.

### F7c - Honest gaps

Rows that are `partial`/`deferred` (e.g. git worktrees, memory-graph visualization, global
quick entry, tray/HUD) stay listed with reasons and the owning phase, never hidden.

## Acceptance

- The matrix covers every feature named in the Hermes desktop docs.
- `python -m pytest tests/client/test_desktop_matrix.py -q` green.
- The contract document lists only seams that exist (checked by the matrix test).
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py` green.

## Risks

- The sibling GPUI app may drift from the contract: the contract is the source of truth and
  the matrix records the app as one client among several.
- Over-claiming: every `parity` row needs a real seam, enforced by the test.

## Out of scope

- Moving the GPUI app into this repository (not present; requires the sibling checkout).
- Tray/HUD/global-hotkey OS integration in a terminal-first product.

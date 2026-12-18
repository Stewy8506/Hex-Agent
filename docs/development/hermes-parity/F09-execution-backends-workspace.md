# F9 — Execution Backends and Workspace: Design

Status: planned
Parent: [HERMES_FULL_PARITY_PLAN.md](../HERMES_FULL_PARITY_PLAN.md)
Target parity: Hermes terminal backends (cloud sandboxes), LSP tooling, and workspace
document/tool depth.

## Why

P9 delivered the SSH backend, LSP incremental edits/actions and CDP browser automation.
What remains of the Hermes surface here: cloud sandbox backends, LSP server tooling and code
lens, document extraction for `read_file`, and richer workspace tools.

## Current state (verified)

- `storage/sandbox.py`: RestrictedSubprocess, Bubblewrap, DockerPodman, SSHSandbox, plus
  `get_default_sandbox()` with explicit opt-in selection.
- `lsp/registry.py`: `LanguageServerSpec` table; `lsp/manager.py`: lazy start, diagnostics,
  definition/references/hover, code actions, rename.
- `tools/filesystem.py`: text + image reads; no PDF/Office extraction.
- `capabilities/browser.py` + `browser_cdp.py`: HTML fallback and CDP session (navigate,
  evaluate, click, type, screenshot, AX snapshot).
- `runtime/process_registry.py`: bounded retention and checkpoint recovery.

## Slices

### F9a - Cloud sandbox backends through a configured launcher

Vendor CLIs (Modal, Daytona, Vercel Sandbox) differ per account, version and environment,
so HEX does not hard-code their syntax. `RemoteCliSandbox` implements the `ExecutionSandbox`
contract on top of a user-configured launcher argv:

- `HEX_CLOUD_SANDBOX_CMD` - launcher prefix, e.g. `daytona exec <workspace> --`.
- Selected with `HEX_SANDBOX_BACKEND=remote` (explicit opt-in; defaults unchanged).
- The remote command is appended to the launcher with `shlex` quoting; timeout and
  process-group kill reuse `_run_confined_subprocess`.
- Tests use a fake launcher executable (a script that execs the command locally), so the
  contract is verified without any vendor credentials.

### F9b - LSP tooling and code lens

- `LanguageServerSpec` gains `install_hint` and the registry a `status()` returning, per
  language, whether the server binary is on PATH plus the install hint.
- `hex doctor` reports installed/missing language servers with hints.
- `LSPClient.code_lens(file)` and a manager passthrough; the initialize capabilities
  advertise `codeLens`.

### F9c - Document extraction for read_file

- Optional `documents` extra (`pypdf>=4,<7`). `tools/filesystem.py` extracts text from PDF
  files when pypdf is installed and returns a clear, actionable error otherwise.
- Tests use a minimal hand-built PDF fixture; the extraction path is skipped when pypdf is
  absent (CI installs the extra).

### F9d - Descoped with rationale

| Hermes capability | Decision | Rationale |
| :--- | :--- | :--- |
| Browser profiles, session import, element picker, recordings | deferred | Needs a real Chrome install plus UI; the CDP session (P9) is the automation seam. |
| Cloud browser providers (Browserbase/Use) | deferred | Paid third-party accounts; transport seam is the same CDP session. |
| HTML renders / MCP apps | deferred | Desktop/web rendering surface; the web app renders JSON artifacts today. |
| SnapShots (window capture + AX text) | deferred | Desktop-only capture API; no windowing surface in a terminal product. |
| Voice STT/TTS provider table | partial | HEX ships a working voice console; a provider table is a convenience refactor, not a capability. |
| Search provider table | partial | Search works through the SQLite FTS index and the web search capability. |
| Terminal env caching + idle reaping | not applicable | HEX creates a sandbox per task; the process registry already has bounded retention and checkpoint recovery (P8). |

## Acceptance

- Fake-launcher cloud sandbox tests pass; `HEX_SANDBOX_BACKEND=remote` selects it and the
  default factory is unchanged otherwise.
- `lsp status` output is exercised through the registry `status()` test and a doctor check.
- Code lens request round-trips against the fake LSP server.
- PDF extraction test passes with the `documents` extra; the missing-extra error is tested.
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py` green.

## Risks

- The launcher is user-provided: quoting and timeout behaviour must match SSH.
- pypdf is optional: import must stay lazy so the core install is unaffected.
- Doctor output is user-facing: hints must be correct or omitted.

## Out of scope

- Installing vendor CLIs or Chrome; the descoped rows above.

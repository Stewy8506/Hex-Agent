# P9 — Execution Backends and Workspace: Design

Status: planned
Parent: [HERMES_PARITY_PLAN.md](../HERMES_PARITY_PLAN.md)
Target parity: Hermes terminal backends (SSH/cloud), CDP browser automation, and LSP depth.

## Why

Hermes runs agents anywhere (six terminal backends) and gives them a real browser and a
deep language-server integration. HEX executes through local sandboxes only, its browser
cannot run JavaScript, and its LSP client, while substantial, lacks incremental edits and
the common code-action/rename requests.

## Current state (verified)

- `storage/sandbox.py` (569 lines): `ExecutionSandbox` protocol, `RestrictedSubprocessSandbox`,
  `BubblewrapSandbox`, `DockerPodmanSandbox`, and `get_default_sandbox()` which prefers
  bwrap → docker/podman → restricted local, with a fail-closed `require_confinement` mode
  (`:531-569`). No remote backend.
- `capabilities/browser.py` (314 lines): `HeadlessBrowserSession` fetches and parses HTML into
  an ARIA-style snapshot; `click`/`type`/`screenshot`/`evaluate` explicitly report unsupported
  (no JavaScript engine).
- `lsp/` (1,410 lines): stdio client with framing, request demux, publishDiagnostics handling,
  `did_open`/`did_change`/`did_close`, definition/references/hover, and a manager with
  `sync_file` and diagnostics (`lsp/client.py:485-820`, `lsp/manager.py:26-258`).

## Slices

### S1 - SSH remote execution backend

- `SSHSandbox` implements the existing `ExecutionSandbox` protocol:
  - config: host, user, port, optional `remote_root`, ssh binary, connect timeout,
    host-key policy (`accept-new` by default, `yes` supported).
  - `from_env()` reads `HEX_SSH_HOST`, `HEX_SSH_USER`, `HEX_SSH_PORT`, `HEX_SSH_ROOT`.
  - builds `ssh -o BatchMode=yes -o StrictHostKeyChecking=... -o ConnectTimeout=... -p PORT
    [user@]host -- 'cd <remote_cwd> && exec env ... <cmd>'` with `shlex` quoting.
  - local `cwd` maps onto `remote_root` (or the same absolute path) and must stay under
    `allowed_root` when configured.
  - execution reuses `_run_confined_subprocess` for process-group timeout/kill semantics.
- `get_default_sandbox()` selects it only on explicit opt-in
  (`HEX_SANDBOX_BACKEND=ssh` or a set `HEX_SSH_HOST`), so default behaviour is unchanged.
- Tests use a fake `ssh` executable on disk that strips options and runs the remote command
  locally: argv construction, remote-root mapping, timeout kill, env forwarding, and
  `from_env` parsing are all exercised without a real host.

### S2 - LSP depth

- Incremental edits: `did_change_ranges(file_path, changes)` sending `{"range", "text"}`
  contentChanges; the initialize capabilities advertise the sync kind actually supported.
- New requests: `code_action(file, range, diagnostics)` and `rename(file, position, new_name)`
  with workspace-edit application guarded to the workspace root.
- Manager passthroughs with tests against the existing fake stdio LSP server.

### S3 - Browser CDP automation

- `CDPSession` (capabilities/browser_cdp.py) speaking the Chrome DevTools Protocol over the
  already-declared `websockets` dependency:
  - connect to a `ws://` endpoint (or launch a browser command and read the endpoint),
  - `navigate`, `evaluate`, `click`, `type` (via `Runtime.evaluate`), `screenshot`
    (`Page.captureScreenshot`), and an accessibility snapshot (`Accessibility.getFullAXTree`),
  - every operation bounded by a timeout and returning the existing `BrowserActionResult`.
- `HeadlessBrowserSession` delegates to CDP when a session is attached and keeps the HTML
  fallback when it is not.
- Tests run against a fake local CDP WebSocket server (loopback is allowed by the test
  network fence) so automation is verified without Chrome; a real-browser test is skipped
  unless Chrome is present.

## Acceptance

- `python -m pytest tests/storage tests/lsp tests/capabilities -q` green.
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py` green.
- A fake `ssh` end-to-end run returns the remote command output through `SSHSandbox.execute`.
- The CDP client drives a fake CDP server through navigate/evaluate/screenshot.

## Risks

- SSH argument quoting is security-sensitive: never interpolate unquoted user data; every
  remote fragment goes through `shlex`.
- Env forwarding over ssh exposes values in the local process list; only sanitized variables
  are forwarded and docs say so.
- CDP over websockets is async while the browser API is sync; use a dedicated event loop with
  a bounded timeout per call.
- Incremental LSP edits can desync the server's view; the client tracks document versions.

## Out of scope

- Cloud-provider SDK backends (Modal/Daytona/Vercel) - they need credentials; the SSH
  backend plus the protocol is the testable increment here.
- Full computer-use, browser profiles/session import, device emulators.

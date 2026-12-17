# P1 — Verification Foundation: Design

Status: planned (no code yet)
Parent: [HERMES_PARITY_PLAN.md](../HERMES_PARITY_PLAN.md)
Target parity: Hermes `scripts/run_tests.sh`, `tests/conftest.py` isolation, OS marker lanes,
CI orchestrator, code-health ratchet.

## Why

The audit found HEX's largest structural gap is verification: a 19-line conftest, no network
fence, no platform markers, 2 ruff rules, no type checking, no lockfile, and Windows CI legs
that cannot run because their step bodies are bash-only. Every later phase needs a trustworthy
gate, so this comes first.

## Current state (verified)

- `tests/conftest.py`: one autouse fixture (19 lines) redirecting `HOME`, `HEX_HOME`,
  `USERPROFILE`, `HEX_PROJECTS_REGISTRY`.
- 198 test files / 2,182 test functions / ~64k LOC; 167 files use `unittest.TestCase`.
- No registered markers; 3 bare `skipif`s; 74 `time.sleep` calls in tests.
- `.github/workflows/ci.yml`: 12-leg matrix (3 OS × 4 Python) running the full suite and
  `cargo test`; bash-only step bodies on Windows with no `shell: bash` (`:70-96`); no
  `timeout-minutes`, no concurrency, no caching.
- `pyproject.toml`: ruff gate is exactly `E722,S113` (`scripts/check.py:198`); no mypy/pyright
  config; dependency ranges without upper bounds; `[full]` and `[test]` extras duplicated;
  no Python lockfile.

## Design

### S1. Per-file isolated test runner (`scripts/run_tests.py`)

Hermes runs each test file in a fresh subprocess to eliminate module-level leakage and gives each
a timeout. HEX has no runner.

- Discovery: walk the requested paths for `test_*.py` (default `tests/`).
- Execution: one `subprocess` per file: `[sys.executable, "-m", "pytest", file, *passthrough]`.
- Deterministic env: `TZ=UTC`, `LANG=C.UTF-8`, `PYTHONHASHSEED=0`, `HEX_TESTING=1`.
- Parallelism: worker pool, default `-j min(4, cpu)`.
- Per-file timeout: default 300 s; on expiry kill the process group and record TIMEOUT.
- Summary: per-file PASS/FAIL/SKIP/TIMEOUT table, aggregate counts, non-zero exit if any
  failure; `--json` for CI.
- Pass-through of pytest flags (`-k`, `-q`, `--tb=...`), same ergonomics as the Hermes runner.

Tests for the runner itself use fake test files in `tmp_path` (fast pass, deliberate failure,
sleeping file killed by timeout, one flaky file retried with `--retries 1`).

### S2. Hermetic test fixtures (`tests/conftest.py` + helpers)

- **Network fence** (autouse): patch `socket.socket.connect`/`connect_ex` to raise
  `RuntimeError("network disabled in tests")` for non-loopback destinations; allow
  `127.0.0.1`/`::1` and `AF_UNIX` so local servers and IPC keep working. Escape hatch:
  `HEX_TEST_ALLOW_NETWORK=1` for tests marked `network`.
- **Home I/O guard** (session-scoped audit hook): use `sys.addaudithook` on `open` to fail
  writes outside `tmp_path`, the pytest basetemp, and explicit allowlist entries (the repo
  itself for read-only access; `HEX_HOME` redirected into tmp). Reports the offending path.
- **TMPDIR pin**: point `TMPDIR` at the session basetemp so `tempfile` never touches the host.
- **Subprocess env scrub**: strip real API keys (pattern `*_API_KEY`, `*TOKEN*`, `HEX_*` secrets)
  from `os.environ` for the session, restoring after.
- Register markers in `pyproject.toml`: `platforms`, `network`, `integration`, `live`.
- Migrate the three bare `skipif`s to `platforms(...)`.

### S3. CI hardening

- Fix Windows: give the bash-bodied steps `shell: bash` (GitHub runners ship Git Bash), or split
  into per-OS steps. This makes the advertised 12-leg matrix real.
- Add `timeout-minutes`, `concurrency` (cancel superseded PR runs), pip cache, and a cargo cache.
- Shard the Python suite (2 shards per OS) using `scripts/run_tests.py --shard i/2`.
- Upload the coverage report as an artifact.

### S4. Lint, types, dependencies, coverage

- Ruff: measure counts per rule (`ruff check --statistics`), then add rule groups that are
  fixable or small (`I` import sorting, `UP` pyupgrade, `B` bugbear, `ASYNC`, `SIM` selectively),
  auto-fix in a dedicated slice, keep a shrinking per-file ignore baseline for the rest.
  Add `ruff format --check` once a format pass is committed separately.
- Types: add `mypy` (or `pyright`) with a per-module baseline, advisory in CI first
  (`continue-on-error`), blocking for the modules touched by later phases.
- Dependencies: add upper bounds (`<next-major`) to direct deps, a generated
  `constraints.txt` lock, and make `[test]` = `[full]` + pytest instead of a duplicated list.
- Coverage: add `pytest-cov` to dev extras, produce `coverage.xml` in CI; no threshold at first,
  then ratchet to the measured baseline.

## Slices and commits

| Slice | Deliverable | Commit |
| :--- | :--- | :--- |
| S1 | `scripts/run_tests.py` + tests | `feat(P1): isolated per-file test runner` |
| S2 | hermetic fixtures, markers, skipif migration | `feat(P1): hermetic test isolation and markers` |
| S3 | CI workflow fixes, caching, sharding | `ci(P1): harden matrix, fix Windows legs, shard` |
| S4 | lint rules, type baseline, lockfile, coverage | `chore(P1): broaden lint, add type baseline, lock deps, coverage` |

## Acceptance

- `python scripts/run_tests.py tests -j 4` → all green, per-file table.
- A test that opens a socket to a public host fails under the fence; a localhost server test passes.
- `python -m pytest tests -q` → green (existing count + new tests).
- `python scripts/check.py` → ok.
- CI: all matrix legs execute (Windows included). Evidence: workflow run logs or a local
  `act`-style dry check; at minimum the YAML is linted and the step shells are explicit.
- Coverage artifact produced.

## Risks

- The audit hook is process-global and cannot be removed; it must be installed once, be cheap,
  and have a strict allowlist to avoid false positives.
- The network fence may break existing tests that reach the network implicitly; run the full
  suite after S2 and allowlist only loopback/UNIX.
- Broad ruff rules can produce hundreds of findings; the ratchet approach (baseline + shrink)
  keeps the gate green while improving.
- Windows CI fixes can only be fully validated in GitHub Actions; keep the change minimal and
  explicit.

## Out of scope

- Coverage thresholds, mutation testing, property-based testing (later phases may add them).
- Rewriting existing unittest-style tests to pytest style.

# `tests`

Python subsystem unit, integration, protocol-contract, privacy, and packaging tests for HEX Agent.

Pytest is configured in [`pyproject.toml`](../pyproject.toml) with `testpaths = ["tests"]`. Test files are grouped by subsystem; exact file and test counts intentionally live in test output rather than this document.

## Structure

| Subpackage / Folder | Focus |
| :--- | :--- |
| `fixtures/acp_wire/` | Canonical JSONL traces captured from `hex_cli/acp.py` and replayed by the Python and Rust client suites. |
| `capabilities/` | Browser/vision, path authority, chat gateways, Git automation, GitHub Actions, search, webhooks, and other capability boundaries. |
| `client/` | CLI and ACP behavior: sessions, projects, providers, configuration, Teams, vault, cloud services, notifications, feed fidelity, tool policy, retention, wire contracts, console/TUI behavior, production HTTP/SSE, diagnostics, and command-catalog parity. |
| `cloud/` | Backend clients, signed envelopes, device trust, signaling, WebSocket/QUIC/WebRTC/relay transports, personal ledger/cognition sync, registry/integrations, privacy clients, Teams runtime/control plane/scopes/fast lane/approvals/outbox/replication/history/transport, and provider-key vault. |
| `cognition/` | A-MEM CRUD, AST-scoped memory and staleness, memory lifecycle, prompt construction, repetition detection, context compaction, identity, reflection, and title synthesis. |
| `configuration/` | YAML and environment loading, overrides, and configuration boundaries. |
| `core/` | Orchestrator transitions, ReAct execution/cancellation/resilience, MoA, approval leases, subagents, DAG replanning, compaction, journal replay, mandatory gateway enforcement, and reasoning effort. |
| `integration/` | End-to-end approval, provider, CoW, benchmark-adapter, memory-isolation, audit, and compression flows. |
| `lsp/` | stdio language-server client and gateway repair integration. |
| `models/` | Credential-pool rotation/blackholing, local inference discovery, and model metadata. |
| `packaging/` | Wheel/editable package mappings, installer contract, uninstall behavior, and version identity. |
| `platform/` | Hardware/system diagnostics and cross-platform shell resolution. |
| `providers/` | Provider authentication, provider catalog, local/MLX integrations, endpoint behavior, and the dormant inference gateway. |
| `runtime/` | Code kernel, process registry, scheduler, OS daemon installer, and worker lifecycle. |
| `skills/` | Bundled resources, environment hardening, skill compilation and verification hooks, SkillSpector AST/OSV gates, and quarantine behavior. |
| `storage/` | SQLite/PostgreSQL ledger behavior, claims and fencing, CoW providers, migrations, GC, sandbox isolation, search, backup, project registry, timeline rewind, and OS-keychain storage. |
| `tools/` | Confined filesystem/process/code-kernel tools, Graphify AST and blast-radius analysis, and MCP discovery/journaling. |

## Running Tests

```bash
# Requires an editable install from the repository root.
python -m pip install -e ".[full]"

# Full Python suite (isolated: one subprocess per test file, parallel)
python scripts/run_tests.py tests -j 4

# With sharding (what CI runs), retries, or a timeout
python scripts/run_tests.py tests --shard 1/2
python scripts/run_tests.py tests --retries 1 --timeout 120

# Plain pytest still works for a focused file
python -m pytest tests/client/test_cli_commands.py -v

# Focused subsystem
python -m pytest tests/client/ -v
python -m pytest tests/cloud/ -v

# Regenerate shared ACP wire fixtures
python tests/client/test_acp_wire_contract.py --regenerate
```

Test isolation (installed by `tests/conftest.py`): non-local network connections
are blocked (`@pytest.mark.network` opts in), writes into the real home directory
fail the test, `tempfile` is pinned to the pytest basetemp, and real credentials are
scrubbed from the environment. Host-specific tests use `@pytest.mark.platforms(...)`
instead of bare `skipif`.

Rust tests stay with their crates. Run `cargo test -p hex-protocol` and, from the sibling desktop repository, `cargo test -p hex-desktop`. The desktop's GPUI tests verify protocol and interaction logic; native visual quality remains manual QA.

## Coverage

The coverage floor is a ratchet in `[tool.coverage.report]` (`fail_under`): it may only
rise. Measure locally with a serial run (the per-file runner would fragment coverage data
across subprocesses):

```bash
python -m pytest tests --cov --cov-report=term
python -m pytest tests --cov --cov-report=term --cov-fail-under=75   # what CI enforces
```

CI runs the same command in the `Coverage ratchet` job. When you add meaningful tests,
raise the floor in `pyproject.toml` and `.github/workflows/ci.yml` together.

### Known instrumentation flake

A full serial run under coverage can flake on a handful of process-registry tests
(empty PTY/pipe output under load, ~0.3% of the suite). The canonical gate is the
per-file runner (`scripts/run_tests.py`), which is green, and the plain serial run is
green; only the instrumented run is affected.

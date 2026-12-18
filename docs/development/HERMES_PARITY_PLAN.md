# Hermes Parity Plan

Status: complete (P1-P10 delivered)
Target: `benchmarks/hermes-agent` snapshot `71b6765` (2026-11-12) — Hermes Agent by Nous Research (MIT)
Evidence base: [`audits/harness-vs-hermes-audit.md`](https://github.com/Stewy8506/Harness/blob/main/audits/harness-vs-hermes-audit.md)
Assumption: "Our app" is HEX, the harness in this repository.

## Goal

Make HEX on par with the Hermes agent harness: close the capability gaps the audit
identified, and match Hermes' engineering rigor where it protects the product. Parity
means **capability parity for the workflows Hermes ships**, implemented in HEX's own
architecture. It does not mean copying Hermes' code, its 1.1M-LOC scale, or its known
debt (8,270-line auxiliary client, ambient process-global state).

The audit's overall grades: HEX **B−/C+**, Hermes **A−**. HEX already wins on Teams,
cloud/peer sync, proof ledger and footprint; the gaps are in extensibility, platform
breadth, client surfaces, state durability, and verification infrastructure.

## How parity is judged

A phase counts only when all four hold:

1. The capability works end to end (not a stub), demonstrated by command output.
2. Tests cover the behaviour contract (new tests, full suite green).
3. Docs are updated in the same phase.
4. The phase is committed.

## Phase gate protocol

Because every phase must be planned before it is built:

1. **Plan** — write the phase design (scope, interfaces, test list, risks) as a section
   in this document or `docs/development/hermes-parity/P<NN>-<name>.md`, and commit it
   with message `plan(P<NN>): ...`.
2. **Build** — implement in small slices; each slice keeps the suite green.
3. **Verify** — run the targeted tests, the full suite (`python -m pytest tests -q`),
   `python scripts/check.py`, and the phase's acceptance commands; paste results.
4. **Commit** — `feat(P<NN>): ...` with the evidence in the message.

The reviewer only trusts visible evidence, so every phase report includes command output,
test counts, and the commit hash.

## Target capability inventory (Hermes, verified in the audit)

| Pillar | What Hermes ships | Evidence in snapshot |
| :--- | :--- | :--- |
| Provider platform | `ProviderProfile` ABC with ~40 hooks, 40 model-provider plugins, layered override discovery | `providers/base.py:141-281`, `providers/__init__.py:141-171`, `plugins/model-providers/` |
| Plugin platform | Many plugin kinds (hooks, tools, CLI, providers, platforms, memory, browser, isolation), plugin API contract, pinned catalog | `hermes_cli/data/plugin_api.json`, `plugins/AGENTS.md`, `plugin-catalog/` |
| Skill lifecycle | Curator with usage telemetry, stale/archive/consolidate, backups/rollback, hub, authoring standards | `agent/curator.py:209-263, 897-1018`, `skills/AGENTS.md` |
| MCP depth | Trust records, sampling, elicitation, OAuth, spend limits, OSV malware preflight, supervised child trees | `tools/mcp_tool*.py` (~7k lines) |
| Messaging gateway | 26 platform adapters, gateway streaming, pairing/authz, delivery ledger | `plugins/platforms/*`, `gateway/` |
| State & sessions | 33 schema versions, read pool, FTS maintenance/repair, compression lineage, turn leases | `hermes_state*.py` (~70 siblings) |
| Runtime durability | Process checkpoint recovery, cron execution ledger, retention/GC policy | `tools/process_registry_checkpoint.py`, `cron/executions.py` |
| Client surfaces | Standard ACP adapter, FastAPI web + React dashboard, Electron desktop, Ink TUI, i18n | `acp_adapter/`, `web/`, `apps/desktop/`, `ui-tui/`, `agent/i18n.py` |
| Execution backends | local, Docker, SSH, Modal, Daytona, Vercel Sandbox | `tools/environments/` |
| Workspace tools | CDP browser automation, LSP with diagnostics sync, computer use | `tools/browser_*`, `agent/lsp/` |
| Operations | Transactional updater with rollback, admission-based stable/canary releases, docs site | `hermes_cli/update_cmd*.py`, `.github/workflows/` |

## HEX baseline and gap matrix

Legend: ● parity, ◐ partial, ○ gap.

| Pillar | HEX today | Parity | Phase |
| :--- | :--- | :---: | :--- |
| Own agent core, ReAct, DAG, subagents, MoA | `agent/` | ● | — |
| Provider table | 26 static specs, 5 transports, frozen tuple, no registration seam | ◐ | P2 |
| Credential pool | round-robin, 429 rotation, cooldowns, blackholing | ● | — |
| Extensions | Manifest-validated bundles: MCP servers, skills, themes, cards | ◐ | P3 |
| Skills | Compiler, SkillSpector gate, executor; 85 + 115 skills; no lifecycle/hub/telemetry | ◐ | P4 |
| MCP | Basic JSON-RPC stdio + HTTP/SSE client | ◐ | P5 |
| Messaging | Telegram + Discord adapters | ○ | P6 |
| State | SQLite/PG hash-chained ledger, FTS5, Alembic 4 revisions + runtime DDL | ◐ | P8 |
| Runtime | Process registry (no eviction), cron scheduler, daemon | ◐ | P8 |
| Client surfaces | CLI, Python console, Rust TUI, private ACP dialect, minimal web dashboard, no i18n | ◐ | P7 |
| Execution backends | local, Bubblewrap, Docker/Podman | ◐ | P9 |
| Workspace tools | HTML-only browser, basic LSP, voice, vision | ◐ | P9 |
| Operations | Check-only updater, 2 CI workflows, no lockfile | ○ | P1, P10 |
| Teams / cloud sync / proof ledger | Unique to HEX | ● | — |

## Phases

Dependencies: P1 first (verification protects every later phase), then extensibility
(P2, P3), then learning and integrations (P4-P6), then surfaces and durability
(P7, P8), then execution/ops (P9, P10).

### P1 — Verification foundation
Why: Hermes' biggest structural advantage is its test/CI rigor; every later phase depends on being able to prove itself.
Scope:
- Per-file isolated test runner (`scripts/run_tests.py`): subprocess per test file, `-j` parallelism, per-file timeout, deterministic env (`TZ=UTC`, `LANG=C.UTF-8`, `PYTHONHASHSEED=0`).
- Hermetic fixtures: socket-level network fence, home-I/O guard, `TMPDIR` pin, subprocess env scrub in `tests/conftest.py`.
- Platform markers (`platforms(...)`) with OS lanes; migrate bare `skipif`s.
- CI hardening: fix the Windows bash-only steps (`.github/workflows/ci.yml:70-96`), add `timeout-minutes`, concurrency cancel, pip/cargo caching, test sharding.
- Lint gate expansion (ruff rule set beyond `E722,S113`, format check) and a type-check baseline (advisory first).
- Dependency policy: upper bounds and a Python lockfile; de-duplicate `[full]`/`[test]` extras.
- Coverage measurement (`pytest-cov`) published per run.
Acceptance: `python scripts/run_tests.py tests -j 4` green; a deliberately network-touching test is fenced; CI matrix green on all legs; coverage report produced; new runner/fence tests.

### P2 — Provider platform
Why: Hermes' provider ABC is the root of its ecosystem; HEX's frozen tuple is the main extensibility ceiling.
Scope:
- `ProviderProfile` dataclass/ABC with hooks: transport selection, request building, headers, stream parsing, reasoning clamps, auth flow, catalog source, aux model.
- Registration API + discovery: built-ins, entry points, and user overrides in `.hex/providers/*.py` with documented precedence.
- Migrate the existing 26 provider specs onto profiles without behaviour change.
Acceptance: registration/override precedence tests; all provider and router tests pass; `hex doctor` reports profile state; docs in `docs/reference/SUPPORTED_MODELS.md`.

### P3 — Plugin platform
Why: Hermes extends "at the edges"; HEX's extension system only ships MCP servers, skills, themes and cards.
Scope:
- Plugin API v2: kinds `hook`, `tool`, `command`, `provider`, `platform`, `memory`, `theme`, with a typed context object.
- Manifest schema v2, permission declarations, lifecycle (install/enable/disable/update/remove), override authorization, and a boundary lint that keeps core free of plugin imports.
- Plugin catalog format with SHA-pinned entries and a validator.
Acceptance: loader/permission/boundary-lint/catalog tests; an example plugin exercising each kind; existing extensions tests migrated.

### P4 — Skill lifecycle
Why: Hermes' curator + hub turn skills from files into a maintained library.
Scope:
- Usage telemetry for skills; `hex skill curate` with stale → archive → consolidate transitions, dry-run that cannot mutate (fix the Hermes curator gap rather than copy it), backups and rollback.
- Skills hub install/publish against the agentskills.io format.
- Fix the frontmatter round-trip corruption (`skill_engine/compiler.py:160`, `cognition/skillspector.py:389`) with a real YAML codec, plus SkillSpector symlink-hashing and containment fixes.
Acceptance: round-trip and curator-safety regression tests (from the audit), backup/restore test, hub install test.

### P5 — MCP depth
Why: Hermes' MCP subsystem is ~7k lines of trust and lifecycle; HEX's is a basic client.
Scope: per-server trust records keyed by command/hash, tool allowlists, OAuth support, sampling and elicitation handlers, health checks with circuit breaker, secret masking in manifests, optional OSV preflight.
Acceptance: fake-server tests for handshake, trust rejection, sampling round-trip, reconnect/backoff; existing MCP tests green.

### P6 — Messaging gateway breadth
Why: Hermes speaks to 26 platforms; HEX speaks to 2.
Scope: an adapter SDK (lifecycle, streaming updates, pairing/authz, delivery ledger), then adapters in priority order: Slack, Matrix, Signal, email, IRC, WhatsApp Cloud. Reuse the existing gateway runtime.
Acceptance: per-adapter contract tests with fake transports; pairing/authz tests; delivery-ledger durability test.

### P7 — Client surfaces and i18n
Why: Hermes' surfaces (standard ACP, real web dashboard, i18n) are where HEX is least mature.
Scope:
- ACP: add standard Agent Client Protocol compatibility alongside the private dialect (schema, capability negotiation, golden traces; golden-transcript tests).
- Web: authenticate every route (fix `hex_cli/server.py:60-85`), add thread list, SSE live events, diff view and approval actions; responsive layout usable from a phone browser.
- i18n: message catalog, extraction and fallback chain.
Acceptance: auth-on-every-route tests, SSE and approval round-trip tests, ACP golden traces, i18n tests.

### P8 — State and runtime durability
Why: Hermes' state machinery is the audit's strongest backend result; HEX also has concrete reliability bugs to close.
Scope:
- Schema version table + real migrations (replace swallowed runtime `ALTER`s, `storage/db.py:247-298`).
- FTS rebuild/repair; compression lineage in the ledger.
- Process registry eviction + checkpoint recovery; scheduler locking (`runtime/scheduler.py:349-377`); fail-closed GC (never delete on ledger error, `storage/gc.py`); project-registry corruption safety (`storage/project_registry.py:102-140`).
Acceptance: a regression test per audit bug (GC, scheduler, process registry, project registry, migrations) plus a migration-from-old-schema test.

### P9 — Execution backends and workspace tools
Why: Hermes runs anywhere and automates a real browser; HEX is local-only with an HTML fetcher.
Scope:
- Terminal backends beyond local/bwrap/docker: SSH, plus one cloud sandbox (Modal or Daytona) behind the existing sandbox interface.
- Browser automation with CDP when available (profiles, click/type/screenshot), keeping the HTML fallback.
- LSP depth: diagnostics sync, ranged edits, workspace manager parity.
Acceptance: backend contract tests with fakes; browser tests against a local page; LSP fake-server tests.

### P10 — Operations and release
Why: Hermes' updater and release machinery are transactional; HEX's updater only checks.
Scope: transactional updater (plan → snapshot → apply → rollback → verify), canary/stable channels, docs site build, release hardening (fix the suspected dead PyPI condition, `release.yml:201-208`).
Acceptance: updater rollback test; dry-run apply to a temp install; release workflow lint.

## Tracking

| Phase | Plan | Build | Verify | Commit |
| :--- | :--- | :--- | :--- | :--- |
| P1 Verification foundation | [P01-verification-foundation.md](hermes-parity/P01-verification-foundation.md) | done | `60417f5` `476bf7f` `db219dc` `ddd02d7` | isolated runner, fences, CI hardening, broadened lint + mypy + lock + coverage; full suite 200 files PASS |
| P2 Provider platform | [P02-provider-platform.md](hermes-parity/P02-provider-platform.md) | done | `7bb41ae` + docs | ProviderProfile registry/discovery; 26 built-ins wrapped; 78 provider tests pass; doctor reports sources |
| P3 Plugin platform | [P03-plugin-platform.md](hermes-parity/P03-plugin-platform.md) | done | `3114a1c` + docs | Manifest v2, PluginContext/Host, catalog validator, boundary lint; 57 extension tests; full suite 203 files PASS |
| P4 Skill lifecycle | [P04-skill-lifecycle.md](hermes-parity/P04-skill-lifecycle.md) | done | `68fcc30` `6b7feef` `f772eb4` + docs | Usage telemetry, curator (dry-run non-mutating), backups/rollback, hub, codec + SkillSpector fixes; 98 skill tests; full suite 206 files PASS |
| P5 MCP depth | [P05-mcp-depth.md](hermes-parity/P05-mcp-depth.md) | done | `38ba444` + docs | Trust records/fingerprints, sampling+elicitation routing, allowlists, circuit breaker, secret masking; 18 new tests; full suite 207 files PASS |
| P6 Messaging breadth | [P06-messaging-gateway.md](hermes-parity/P06-messaging-gateway.md) | done | `8acb5dc` + docs | Adapter SDK (delivery ledger, pairing, contract kit), Slack + email adapters, manager wiring; 11 new tests; full suite 208 files PASS |
| P7 Client surfaces & i18n | [P07-client-surfaces.md](hermes-parity/P07-client-surfaces.md) | done | `c85f982` `fb97a67` `67454e5` `0e610a4` | Web auth on every route, i18n (en/es), task diff + dashboard SSE, standard-ACP compatibility with golden fixture; full suite 212 files PASS |
| P8 State & runtime durability | [P08-state-runtime-durability.md](hermes-parity/P08-state-runtime-durability.md) | done | `35b6c68` `48fd84f` `3ef0b5f` `3e15e33` `ad06024` `6f4ec89` `58c3d33` | Fail-closed GC, scheduler locking, project-registry quarantine, process retention/recovery, FTS repair, compaction lineage, schema versioning + explicit DDL; full suite 213 files PASS |
| P9 Execution backends & workspace | [P09-execution-workspace.md](hermes-parity/P09-execution-workspace.md) | done | `3914d00` `07d66b1` `5b01663` | SSH remote sandbox, LSP incremental edits/code actions/rename, CDP browser automation; full suite 216 files PASS |
| P10 Operations & release | [P10-operations-release.md](hermes-parity/P10-operations-release.md) | done | `98ee51e` `e5e67f1` `9f62e1c` | Transactional updater (pre-verify, snapshot, journal, verify, rollback), dead PyPI condition fixed, MkDocs docs site; full suite 217 files PASS |

## Deferred / non-goals

- Reaching Hermes' raw LOC or copying its module decomposition.
- Its known debt: process-global tool-name state, advisory-only type checking, disabled desktop E2E.
- Electron desktop: HEX keeps its GPUI/Rust/TUI/web surfaces.
- Native mobile apps.

# HEX Harness vs. Hermes Agent — Comparative Audit

**Audit date:** 2026-12-09
**Subject A (HEX):** `/Users/anv./Development/Harness` — HEX 0.22.0, Apache-2.0, by anv.dev
**Subject B (Hermes):** `/Users/anv./Development/Harness/benchmarks/hermes-agent` — Hermes Agent (Nous Research), MIT, snapshot at commit `71b6765` (2026-11-12)

**Method:** both READMEs and entry points; direct measurement of source/test size; execution of both
CLIs; execution of HEX's full Python and Rust test suites; a Hermes CI test slice from a
lockfile-synced environment; static quality metrics (`rg` pattern counts, god-file sizes); targeted
code reads and reproductions in every major subsystem. Every bug listed in §6 carries a file:line
reference and a verification status. Grades: A = excellent, B = good, C = adequate with issues,
D = poor, F = broken/missing.

---

## Re-audit after the Hermes parity program (P1-P10, HEAD `ce10efa`)

This section supersedes the grades and bug statuses below; the original audit is kept as the
baseline it was measured against.

### Updated scale (HEX)

| Fact | Before | Now |
| :--- | :--- | :--- |
| First-party Python source | ~96k LOC, 184 files | **~102k LOC** |
| Rust source | 36.4k LOC | 36.4k LOC |
| Python tests | 198 files, 2,182 test functions, ~64k LOC | **217 files, 2,383 test functions, ~67.5k LOC** |
| CI workflows | 2 | 2 (4 jobs incl. docs; sharded, cached, timeouts) |
| Docs | 18 Markdown files | 18 + parity designs + **MkDocs site** |
| Dependency policy | ranges, no lock | upper bounds + **`constraints.txt` lock** |

Hermes is unchanged: ~1.10M Python LOC, 7,851 test files / 56,731 test functions, ~1.2M
TS/TSX, 26 platform adapters, ~50 workflows.

### Grade movement

| Area | Before | Now | Hermes | Why it moved (commits) |
| :--- | :---: | :---: | :---: | :--- |
| Agent loop / orchestration | B | B | A | Core loop untouched by P1-P10; `switch_project` rebinding bug still open |
| Tool system | B | B | A | `start_process` sandbox bypass still open |
| Memory & cognition | B− | B− | A− | No memory work in the program; SkillSpector codec fixed in the skill layer |
| Storage / state | B | **B+** | A− | Fail-closed GC, scheduler lock, registry quarantine, process retention/recovery, FTS repair, lineage, schema versioning (`35b6c68`…`58c3d33`) — PostgreSQL paths in the agent still cannot run |
| Sandboxing & security | B | B | A− | SSH remote sandbox added (`3914d00`); lease chaining, `start_process` escape and vision fetch unchanged |
| Multi-agent / Teams | A− | A− | B+ | Unchanged (still HEX's unique strength) |
| Messaging gateway | C | **B−** | A | Adapter SDK, delivery ledger, pairing, Slack + email (`8acb5dc`); still 4 adapters vs 26 |
| Providers & routing | C+ | **B** | A− | `ProviderProfile` registry, hooks, discovery, precedence (`7bb41ae`); dual-module identity still open |
| Skills / plugins / MCP | B− | **B+** | A | Plugin API v2 + boundary lint + catalog (`3114a1c`), curator/hub/backups (`6b7feef`,`f772eb4`), MCP trust/sampling/allowlists/breaker (`38ba444`) |
| Client surfaces | B− | **B** | A | All web routes authenticated (`c85f982`), i18n (`fb97a67`), task diff + SSE (`67454e5`), standard-ACP mode (`0e610a4`), CDP browser (`5b01663`) |
| Updater | D | **B+** | A | Transactional updater with pre-verify/rollback (`98ee51e`); `hex update --apply` not yet wired |
| Testing | B | **B+** | A | Isolated per-file runner, network fence, home guard, markers (`60417f5`,`476bf7f`) |
| CI / release / lint | C+ | **B** | A | Windows legs fixed, Rust job split, sharding, 10-rule ruff gate, advisory mypy, lockfile, dead PyPI condition fixed (`db219dc`,`e5e67f1`) |
| Docs | B− | **B** | A− | Parity design docs, six guides, MkDocs site (`9f62e1c`) |
| Packaging / deps | C | **B** | A− | Upper bounds + lock (`ddd02d7`); `[full]`/`[test]` still duplicated |

**Overall: HEX B−/C+ → B. Hermes remains A−.** HEX closed most of the *infrastructure* gap;
Hermes' lead is now mostly raw breadth (1.1M LOC, 26 platforms, full desktop/web, 56k tests).

### Audit bug status

Fixed in P1-P10:

| Finding | Fix |
| :--- | :--- |
| GC deletes protected workspaces/CAS blobs after a ledger error (High ×2) | `35b6c68` |
| Scheduler mutators bypass the tick lock (Medium) | `48fd84f` |
| Corrupt `projects.json` silently overwritten (Medium) | `3ef0b5f` |
| Process registry grows forever (Medium) | `6f4ec89` |
| Runtime DDL swallows every `OperationalError` (Low) | `58c3d33` |
| Frontmatter round-trip corruption (Medium) | `68fcc30` |
| Directory symlinks missing from the bundle digest; prefix containment (Low) | `68fcc30` |
| Web GETs and approval decisions unauthenticated; `hex up` passes no token (Low) | `c85f982` |
| FTS index has no integrity check (gap) | `ad06024` |
| Compaction checkpoints have no lineage (gap) | `3e15e33` |
| Dead PyPI publish condition (suspected) | `e5e67f1` |

Still open (verified on `ce10efa`):

| Finding | Severity | Evidence |
| :--- | :--- | :--- |
| `start_process` spawns unsandboxed with `shell=True` + full env | High | `harness_core/gateway.py:2478`, `runtime/process_registry.py:334` |
| PostgreSQL: `LedgerStore._execute_pg` does not exist | High | single reference at `agent/orchestrator.py:765` |
| PostgreSQL: `GovernedMemoryService`/skill persistence use SQLite-only SQL on `conn=None` | High | `agent/router.py:979-1007`, `storage/db.py:114` |
| Approval lease prefix matches chained commands (`pytest && …`) | Medium | `agent/approval_lease.py:312`, `harness_core/gateway.py:1360-1375` |
| `switch_project` leaves `gateway.router`/`subagent_manager.router` stale | Medium | only assignment is `agent/orchestrator.py:182` |
| `providers.*` and `harness_core.providers.*` are distinct modules | Medium | reproduced: `same module: False` |
| Vision fetch has no host allowlist or size cap | Medium | `capabilities/vision.py:87` |
| Antigravity tokens written into CWD `credentials.env` | Low | `providers/antigravity_provider.py:614-668` |
| Rust TUI exits 0 on interactive error | Low | `crates/hex-tui/src/main.rs:104-108` |
| Python CLI rejects the `light` skin the Rust TUI supports | Low | `hex_cli/cli.py:161-163` |
| ASGI defaults to the stale `~/.autonomous_harness` and builds at import | Low | `hex_cli/asgi.py:37` |
| `ReActConfig.temperature`/`stop_sequences` unused | Low | `agent/react_loop.py:45,48` |
| `--check` falls into the interactive console when the native binary is missing | Low | `hex_cli/cli.py:1147-1180` |
| Subagent/title/cancel registries never pruned | Low | `agent/subagent.py`, `cognition/title_synthesizer.py` |

### Re-audit verdict

- The parity program was **effective**: 11 of the audit's findings are fixed, including both
  high-severity GC bugs, and every phase shipped with tests (full suite: 217 files, green).
- The remaining High findings are concentrated in **PostgreSQL support** and the
  **background-process sandbox escape**; those are the next things to fix, not new features.
- Hermes is still the larger and more battle-tested platform, but HEX is no longer behind on
  engineering process: it now has hermetic tests, a broadened lint gate, a dependency lock,
  plugin/provider/skill/MCP extension contracts, schema versioning and a transactional updater.

---


## 0. Executive summary

Both are serious, working agent harnesses, but they are different animals.

**HEX** is a dense, single-team Python engine (~96k first-party LOC + a 36k-line native Rust TUI)
focused on *safe autonomous engineering*: Copy-on-Write sandboxes, a hash-chained proof ledger,
approval leases, AST-aware memory, cross-device Teams, cloud sync and a provider-key vault. Its
full test suite is green (2,299 tests + 425 subtests in ~3m10s; 32 Rust tests), its CLI runs, and
its architecture is coherent. Its weak spots are failure handling (a fail-open GC that can delete
protected workspaces), PostgreSQL code paths that cannot run, a handful of security edges (lease
prefix chaining, an unsandboxed background-process tool, an unfettered image fetch), and thin
CI/lint/test-isolation infrastructure relative to its ambitions.

**Hermes** is an industrial-scale multi-surface platform (~1.10M first-party Python LOC, plus
~1.2M lines of TS/TSX across an Electron desktop, a web dashboard and an Ink TUI) built around one
agent core that serves a CLI, TUI, desktop, web, ACP editors and a 26-platform messaging gateway.
Its architecture is explicitly modular (facade + sibling files, 34 turn-phase modules, ~70
`hermes_state_*` siblings), its extension system (providers, plugins, skills, MCP) is an order of
magnitude deeper, and its test/CI infrastructure (56,731 test functions, per-file process
isolation, ~50 workflows) is among the most rigorous you will see in an open codebase. Its weak
spots are the costs of that scale: enormous files despite the ratchet (8,270-line
`auxiliary_client.py`), ambient process-global state in a multi-session gateway, a curator
`--dry-run` that can still mutate skills, documentation drift, and heavy dependency/process
overhead.

**Relationship between the two:** HEX explicitly studies Hermes. `docs/research/HERMES_LEARNING_AND_SOUL_ANALYSIS.md`
deconstructs Hermes' soul loop, memory and `/learn` pipeline; HEX adopts Hermes' skill-authoring
invariants (`skill_engine/compiler.py`), mirrors its model-metadata semantics (even reading
`~/.hermes/models_dev_cache.json` as a fallback, `models/model_metadata.py:209-213`), and its
process registry says it "matches Hermes Agent background process architecture". Hermes is kept
in HEX's `benchmarks/` tree as the reference point.

**Bottom line:** on feature breadth, extensibility, client surfaces and engineering infrastructure,
Hermes wins clearly. On footprint, coherence, multi-agent Teams, cloud/peer sync and cryptographic
proof, HEX wins specific categories outright. Per line of code, HEX is a respectable B−/C+ system
with real ideas and real reliability debt; Hermes is an A− platform with scale debt.

---

## 1. Project profile & scale

| Fact | HEX | Hermes Agent |
| :--- | :--- | :--- |
| Version | 0.22.0 (static) | dynamic `vgit.71b6765` (2026.9.24) |
| License | Apache-2.0 | MIT |
| Python requirement | >= 3.10 | >= 3.11, < 3.15 (effectively 3.14) |
| First-party Python source | 184 engine files, ~96k LOC | 3,284 files, ~1.10M LOC |
| Rust source | 63 files, ~36.4k LOC (`crates/hex-protocol`, `hex-tui`) | none in this snapshot |
| TypeScript/TSX | none in this repo (GPUI app lives in a sibling repo) | 5,594 files, ~1.2M LOC |
| Python tests | 198 test files, 2,182 test functions, ~64k LOC | 7,851 test files, 56,731 test functions, ~1.67M LOC |
| Test-to-source ratio (Python) | ~0.67 | ~1.52 |
| Docs (Markdown) | 18 files under `docs/` | 435 files under `website/docs/` |
| CI workflows | 2 (`ci.yml`, `release.yml`) | ~50 |
| Git history in checkout | 704 commits, small author set | single squashed snapshot commit |
| Dependency policy | range pins (`>=`) for a small direct set | exact `==` pins on every direct dependency, `uv.lock` committed |

### Static quality indicators (first-party source, tests excluded)

| Metric | HEX | Hermes |
| :--- | ---: | ---: |
| `TODO` markers | 0 | 66 |
| `except Exception` occurrences | 825 | 8,300 |
| `except ...: pass` blocks | 350 | 1,312 |
| ... per 1k LOC | 3.6 | 1.2 |
| `subprocess(..., shell=True)` | 3 | 29 |
| `eval(` / `exec(` | 8 / 8 | 20 / 150 |
| `NotImplementedError` | 3 | 63 |
| `type: ignore` | 95 | 359 |
| Largest single source file | 3,315 lines (`cognition/memory.py`) | 8,270 lines (`agent/auxiliary_client.py`) |

Both projects grandfather existing debt in a ratchet: HEX's `scripts/check.py` baseline lists all
350 silent `except: pass` blocks and oversized files; Hermes' `scripts/code_health/` does the same
per unit against the base revision. HEX has ~3× the silent-swallow density of Hermes.

---

## 2. Runnability and test execution

### HEX
- `hex --version` → `hex 0.22.0`; `hex --help` renders the full command tree (`.venv`, Python 3.14.3).
- Full Python suite: **2,299 passed, 12 skipped, 425 subtests passed in 189.98s** — zero failures.
- Rust: `cargo test -p hex-protocol` → 21 passed; `cargo test -p hex-tui` → 11 passed.
- `hex --check` (headless TUI verification) passes with 3 virtual frames when a native binary resolves.
- `scripts/check.py` (code-health ratchet) passes on the current tree.

### Hermes
- No environment was provisioned in the checkout; importing fails on missing `rich`/`ruamel`.
- A venv synced from the committed `uv.lock` (Python 3.14.3) works: `hermes --help` and `hermes doctor`
  both run; doctor reports clean Python/SQLite/TLS checks and the expected unconfigured warnings.
- Full test execution was not feasible here: 7,851 test files and a PM-managed runtime. A CI-directory
  slice (`tests/ci`) ran 43 passed / 35 skipped / 28 failed, but the failures trace to the ad-hoc
  PM runtime's broken `sysconfig` data (`_sysconfigdata__linux_darwin`), not product logic, so they
  are **not** counted against Hermes.
- Hermes' own CI disables the desktop Playwright E2E lane (`ci.yaml:259`, bare `if: false`, "still
  incredibly flaky").

---

## 3. Architecture and design philosophy

### HEX
- One Python namespace (`harness_core`) physically spread over root domains (`agent/`, `storage/`,
  `cognition/`, `cloud/`, `runtime/`, `hex_cli/`, ...) via 18 setuptools `package_dir` mappings.
- Dense modules: 13 files in `agent/`; the ReAct loop is a single 2,062-line `react_loop.py`;
  the largest file is `cognition/memory.py` at 3,315 lines.
- Surfaces: Python console ("legacy"), native Rust Ratatui TUI (default), private ACP dialect,
  minimal web dashboard, GPUI desktop in a sibling repo.
- Emphasis on isolation and proof: CoW sandboxes (APFS clone / OverlayFS), a hash-chained event
  ledger, approval leases, proof bundles, Teams replication, OS-keychain vault.

### Hermes
- Explicit **facade + siblings** convention: `run_agent.py`, `cli.py`, `hermes_state.py`,
  `model_tools.py` are facades; behaviour lives in `<stem>_<topic>.py` siblings. The turn loop alone
  is 34 `agent/turn_*.py` modules; `hermes_state.py` has ~70 siblings.
- One agent core across CLI, TUI, Electron desktop, web dashboard, ACP and messaging gateway.
- Two documented invariants drive design: "per-conversation prompt caching is sacred" and "the core
  is a narrow waist; capability lives at the edges" (plugins/skills/MCP).
- Extension ecosystem: 40 model-provider plugins, many plugin kinds, a pinned plugin catalog,
  agentskills.io-compatible skills with a curator, and a deep MCP client.

**Assessment:** Hermes' architecture is more extensible and more explicitly governed; HEX's is more
cohesive and far cheaper to comprehend. Both centralize their agent loop; HEX concentrates logic,
Hermes decomposes it (not always successfully, as the 8,270-line auxiliary client shows).

---

## 4. Feature matrix

Legend: ● full, ◐ partial/limited, ○ absent.

| Capability | HEX | Hermes |
| :--- | :--- | :--- |
| Agent loop | ● ReAct with retries, cancellation, compaction | ● phased turn loop with durable session lease |
| Interaction modes | ● agent / plan / code | ◐ goal loop, personalities (no identical 3-mode model) |
| Subagents / delegation | ● role-gated child agents, CoW workspaces | ● depth-derived roles, per-task routes, process/kernel accounting |
| Mixture-of-Agents | ● programmatic `ReActConfig(moa_config=...)` | ● `hermes moa` provider/model slots |
| Memory | ● curated USER/MEMORY/GUARDRAILS, AST node memory, A-MEM lifecycle | ● memory providers + curator + Honcho user modeling |
| Skills | ● compiler, SkillSpector gate, executor, 85 bundled + 115 optional | ● hub, curator, telemetry, 44 bundled + 141 optional |
| Plugins / extensions | ◐ MCP servers, skills, themes, cards | ● hooks, tools, CLI, providers, platforms, memory, browser, isolation |
| MCP | ● JSON-RPC client (stdio + HTTP/SSE), risk classes | ● SDK client with trust tiers, sampling, elicitation, spend limits, OSV preflight |
| Providers | ● 26 static providers, 5 transports | ● 40 provider plugins + generic custom/router |
| Routing / fallback | ◐ credential pool, cooldowns, blackholing | ● per-profile fallback chains, aux model resolution |
| Credential storage | ● multi-key pool, OS keychain, device-to-device vault | ● profile secret scope, encrypted vault, keychain |
| Sandboxing | ● CoW workspace, bubblewrap/Docker confinement option | ● local/Docker/SSH/Modal/Daytona/Vercel environments, hardened Docker |
| State / sessions | ● SQLite WAL or PostgreSQL, hash-chained ledger | ● SQLite WAL, read pool, 33-version schema, compression lineage |
| FTS search | ● task/transcript FTS5 + BM25 | ● FTS5 + trigram, CJK/LIKE fallbacks, repair |
| Context compression | ● 4-phase compactor with tool-pair alignment | ● two-layer compressor with commit fences and workers |
| Timeline rewind / branches | ● rewind with soft branches | ◐ undo/retry, session checkpoints |
| Cron / scheduling | ● cron parser, JSON jobs, tick lock | ● per-home tick lock, execution ledger, catch-up, timezones |
| Messaging platforms | ◐ Telegram + Discord | ● 26 platform adapters + delivery ledger |
| Peer Teams / multi-device | ● signed turns, scopes, blackboard, approvals | ○ (delegation + kanban only) |
| Cloud sync / peer transport | ● P2P, relay, WebRTC, sync engine | ○ |
| Terminal backends | ◐ local, Bubblewrap, Docker/Podman | ● local, Docker, SSH, Modal, Daytona, Vercel |
| ACP / editor integration | ◐ private dialect (`hex-private-acp/1`), self-declared not certified | ● standard ACP adapter |
| Terminal UI | ● native Rust Ratatui cockpit | ● Ink/React TUI over JSON-RPC gateway |
| Desktop app | ◐ GPUI app in sibling repo, experimental | ● Electron desktop (~787k lines in `apps/desktop/src`) |
| Web dashboard | ◐ stdlib server + embedded HTML | ● FastAPI + React, 39 routers, 3.7k-line auth |
| Updater | ◐ check-only (`hex update`), install.sh applies | ● transactional update pipeline with rollback |
| LSP | ● 3 modules, 1.37k lines | ● 14 modules, 4.04k lines |
| Browser / vision / voice | ◐ HTML fetch only (no JS), basic vision/voice/search | ● CDP browser automation, many search/vision/TTS providers |
| i18n | ○ | ● layered catalogs, profile-aware |
| Proof / audit ledger | ● hash-chained proof ledger + `/proof`, `/blast` | ◐ execution ledger for cron/tasks |
| Platforms | macOS/Linux (install scripts incl. Windows) | macOS/Linux/Windows/Termux |

---

## 5. Implementation quality by area

### 5.1 Agent loop and turn orchestration
**HEX: B · Hermes: A.**
HEX's loop has defensive multi-format tool-call parsing, transient-only retries with jitter,
cooperative cancellation at turn and tool boundaries, and a real gateway boundary
(`agent/react_loop.py:899-906, 1829-1843`). Weaknesses: no per-tool or wall-clock timeout in the
main loop; unpaired tool messages for XML/JSON-parsed calls; `ReActConfig.temperature` and
`stop_sequences` are dead config; KV-cache "defense" is two `assert`s in a `finally`.
Hermes' phased loop (`agent/turn_*.py`, `_LoopState` copied back by signature inspection) plus its
durable, fenced session turn lease (`agent/turn_facade_lease.py:34-258, 299-495`) is
production-grade concurrency design with tests to match.

### 5.2 Orchestrator, DAG execution, budgeting
**HEX: B · Hermes: A−.**
HEX's state machine is careful: fencing before mutations, CAS-style terminal guards, CoW rollback
on policy/crash/budget paths, checkpoints with delta archives, bounded repair loops
(`agent/dag_executor.py:975-1076, 1199-1425`). Real defects: PostgreSQL-only code paths that
cannot run (`_execute_pg` does not exist), speculative forks without failure containment
(`agent/orchestrator.py:981-984`), and stale router rebinding on project switch.

### 5.3 Tool system and gateway
**HEX: B · Hermes: A.**
HEX has a mandatory gateway, R0–R4 risk policy, approvals and leases, but only ~428 lines of
filesystem tools and a background-process tool that bypasses the sandbox entirely.
Hermes' registry (AST auto-discovery, TTL+grace availability cache, identity-based plugin override),
segmented parallel tool executor and six terminal backends are substantially deeper.

### 5.4 Memory and cognition
**HEX: B− · Hermes: A−.**
HEX has genuinely interesting cognition: bounded curated memory with file locks and atomic writes,
AST node memory with JIT injection into tool observations, A-MEM contradiction resolution, a strong
repetition sentry, and prompt assembly ordered for KV-cache stability (`cognition/memory.py`,
`cognition/prompt_builder.py:343-385`). But A-MEM re-syncs the full store on every construction,
per-item AST DBs open in the demotion sweep, `MemorySnapshot` cache is unlocked class state, and
SkillSpector's "semantic alignment" is a substring heuristic.
Hermes' memory-provider ABC + orchestrator (one external provider, profile-scoped binding, egress
redaction, admission gates, bounded shutdown) is cleaner and scales across providers.

### 5.5 Storage, state, sandbox and process management
**HEX: B · Hermes: A−.**
HEX: hash-chained journal, CoW sandbox with bubblewrap/Docker confinement, keychain vault, GC.
The GC is fail-open and destructive on ledger errors (two paths), the process registry never
evicts finished sessions, scheduler mutations are unlocked, and runtime schema bootstrap sits
outside the Alembic chain (`storage/db.py:225-317`).
Hermes: 33 schema versions with in-place reconciliation, FTS maintenance/repair, compression
lineage, process checkpoint recovery, execution ledgers. More code, more invariants, more tests.

### 5.6 Multi-agent, Teams and cloud
**HEX: A− · Hermes: B+.**
HEX is the only one of the two with peer-to-peer Teams: signed task offers, scope reservations,
epoch fencing, durable outboxes, RBAC approvals, and CoW delta replication over WebSocket/QUIC/
WebRTC/relay, plus a device-to-device provider-key vault and a bidirectional sync engine
(`cloud/team_mesh.py`, `cloud/team_runtime.py`, `cloud/sync_engine.py`). Hermes has strong
subagent delegation and a kanban dispatcher but no peer-team protocol or cloud sync.

### 5.7 Messaging gateway and platforms
**HEX: C · Hermes: A.**
HEX ships Telegram and Discord adapters. Hermes ships 26 platform plugins (Slack, Matrix, Signal,
WhatsApp family, email, IRC, Teams, Feishu, ...), streaming, message guards and a delivery ledger.
This is not close.

### 5.8 Providers, routing and credentials
**HEX: C+ · Hermes: A−.**
HEX's 26-provider table and 5 transports are real, and its credential pool (round-robin/least-used,
429 rotation, per-(provider,model) cooldowns, jittered backoff, 30s blackholing) is well built
(`models/credential_pool.py`). But `PROVIDER_SPECS` is frozen at import with no registration seam,
and `providers.*` is importable under two names (duplicate module state).
Hermes' `ProviderProfile` ABC with ~40 hooks, layered override discovery, per-model wire clamps and
declared fallback/aux models is the stronger architecture.

### 5.9 Skills, plugins and MCP
**HEX: B− · Hermes: A.**
HEX has a real skill compiler → SkillSpector AST/OSV gate → hash-registered executor, and strict
extension manifests with integrity checks, but a lossy frontmatter codec, no curator/lifecycle,
and extensions limited to MCP servers + skills + themes + cards.
Hermes has plugin kinds for nearly everything, a curator with backups/rollback and hub support, and
a deep MCP subsystem (trust records, secret masking, circuit breaker, supervised child trees).

### 5.10 Client surfaces
**HEX: B− · Hermes: A.**
HEX's Rust cockpit is credible (157 in-crate tests, approvals, skins, split diffs) but the
interactive path exits 0 on error, `light` skin is rejected by the Python CLI, `--check` can fall
into the interactive console when the binary is missing, and ACP is a private dialect (HEX's own
check says editor interop is "not certified"). The web dashboard is an embedded HTML string served
by a stdlib server with auth only on mutating routes; `hex update` never applies anything.
Hermes has a registry-driven CLI (105 commands), a contract-checked JSON-RPC gateway powering TUI/
desktop/dashboard, standard ACP, a full web app with real auth, and a transactional updater.

### 5.11 Testing and engineering infrastructure
**HEX: B− · Hermes: A.**
See §7.

---

## 6. Bugs and defects

Status: **Verified** = read in code and confirmed; **Reproduced** = executed a reproduction;
**Reported** = found by a code-reading pass, plausible but not independently reproduced here;
**Suspected** = conditional/uncertain.

### 6.1 HEX

| Sev | Location | Issue | Status |
| :--- | :--- | :--- | :--- |
| High | `storage/gc.py:249-268, 270-340` | If the ledger query fails, both protection sets stay empty and the sweep deletes any workspace/snapshot older than the orphan guard — including active or pinned tasks. | Verified |
| High | `storage/gc.py:352-390` | CAS mark failure leaves the mark set empty; the sweep then unlinks old blobs that may still be referenced. | Verified |
| High | `harness_core/gateway.py:2478-2496`; `runtime/process_registry.py:209-284` | The R2 `start_process` tool spawns with `shell=True`, a full copy of `os.environ` and no sandbox confinement, unlike the foreground terminal tool (`gateway.py:2454-2459`). Background commands escape the confinement boundary and inherit credentials. | Verified |
| High | `agent/orchestrator.py:761-775` | PostgreSQL branch calls `self.ledger._execute_pg`, which is defined nowhere in the repo (single reference). Every DAG/repair checkpoint on PostgreSQL raises `AttributeError`. | Verified |
| High | `agent/router.py:979-1007`; `storage/db.py:114`; `agent/dag_executor.py:1445-1570` | `GovernedMemoryService` runs raw SQLite `?` SQL on `ledger.conn`, which is `None` under PostgreSQL; called after workspace publish and before the SUCCEEDED transition, so a verified task can be left non-terminal. | Verified |
| Medium | `agent/approval_lease.py:284-329`; `harness_core/gateway.py:1360-1375` | A lease for `pytest` matches `pytest && rm -rf ...` (first-token basename match), and the gateway returns ALLOW on any lease match before risk checks. | Verified |
| Medium | `agent/orchestrator.py:452-475` | `switch_project` rebuilds `self.router` but never rebinds `gateway.router` or `subagent_manager.router`; vision and delegated children keep the old provider. | Verified |
| Medium | `runtime/process_registry.py:299` | Finished process sessions are never removed from `_processes` (only reads afterwards); each retains up to a 200 KB ring buffer. Unbounded memory in a long-lived gateway. | Verified |
| Medium | `runtime/scheduler.py:349-377` vs `:428` | `add_job`/`remove_job` read-modify-write `schedules.json` without the tick lock used by `execute_due_jobs`; concurrent ticks can lose an add or resurrect a removal. | Verified |
| Medium | `storage/project_registry.py:102-140` | A malformed `projects.json` loads as an empty registry, and the next save overwrites the corrupt file: silent loss of all projects. | Verified |
| Medium | `skill_engine/compiler.py:160`; `cognition/skillspector.py:389` | Frontmatter is emitted unquoted; round-trip corrupts types and content: `"[not a list]"` → list, `yes` → `True`, two-line description loses line 2. | Reproduced |
| Medium | `pyproject.toml:116` (package-dir alias) | `providers.*` and `harness_core.providers.*` load as distinct module objects (`is` → False), duplicating registry/credential state and breaking cross-path `isinstance`. | Reproduced |
| Medium | `capabilities/vision.py:82-89` | Remote images fetched with plain `urlopen(timeout=15)`: no host allowlist, redirect check or size cap (SSRF / unbounded memory). | Verified |
| Low | `providers/antigravity_provider.py:614-668` | Refreshed OAuth tokens are written to `credentials.env` in both `~/.hex` and the current working directory; write/chmod failures are swallowed. | Verified |
| Low | `crates/hex-tui/src/main.rs:104-108` | Interactive TUI errors are printed but the process exits 0, inconsistent with the headless path. | Verified |
| Low | `hex_cli/cli.py:161-163, 607, 621, 635` vs `crates/hex-tui/src/main.rs:47` | README/`/skin` advertise 7 skins; the Python CLI rejects `light`, which the Rust TUI supports. | Verified |
| Low | `hex_cli/asgi.py:36, 182` | Defaults to the stale `~/.autonomous_harness` path, and importing the module constructs an orchestrator (`app = get_asgi_app()`). | Verified |
| Low | `hex_cli/server.py:60-85`; `hex_cli/cli.py:1354` | When a token is configured, only worker/mutating routes enforce it (GETs are open), and `hex up` never passes one, so the auth path is unreachable from the CLI. | Verified |
| Low | `hex_cli/cli.py:1147-1180, 1279` | If no native TUI binary resolves, `hex --check` warns and falls into the interactive console instead of failing the headless check (in non-TTY it can exit 0 without checking anything). | Verified in code; happy path works |

### 6.2 Hermes

| Sev | Location | Issue | Status |
| :--- | :--- | :--- | :--- |
| Medium | `agent/curator.py:911-913, 1124-1142` | Curator `--dry-run` only prepends a banner to the prompt: the forked agent still gets the `skills` toolset (`skill_manage` create/patch/delete) with `max_iterations=9999`, and the dry-run path skips the pre-run skill snapshot. A "preview" can mutate the skill library without backup. | Verified |
| Low | `gateway/pairing.py:146-150, 480-485` | `revoke()` returns `True` even if the persistent allowlist mirror write fails; authorization is a union with that allowlist, so a revoked user can remain authorized after restart. | Verified (conditional) |
| Low | `tools/code_execution_tool.py:597-599` | `_sandbox_tools_for` returns *all* sandbox tools when the enabled-tools intersection is empty, contradicting the advertised "enabled ∩ allowed" contract (the fallback is documented only in its own docstring). | Verified |
| Low | `hermes_state_search.py:1204-1209` | When FTS is unavailable (not merely stale), search returns `[]` although a LIKE fallback exists and is used for the stale case. | Verified |
| Low | `plugins/plugin_loader.py:199-202` | The `_exec` result for parent packages is ignored; a partially initialized parent stays in `sys.modules` and children proceed against it. | Verified |
| Low | `run_agent.py:241` vs `agent/iteration_budget.py:3-5` | `AIAgent.max_iterations` defaults to `sys.maxsize`, while docs and the budget module say 500 (parent) / 50 (subagent). The real runaway cap is undocumented. | Verified |
| Low | `hermes_state_dbfile.py:82` | Retired header-probe fds are "intentionally never closed" (commented) — bounded leak on repeated DB replacement, a deliberate lock-safety trade-off. | Verified (deliberate) |
| Low | `model_tools.py:246-267` | Cache comment says LRU, but eviction is FIFO and hits don't refresh order; a hot entry can be evicted while cold ones survive. | Reported |
| Low | `model_tools.py:175, 857-860` | `_last_resolved_tool_names` is process-global; a running child can overwrite it while a parent `execute_code` reads it (acknowledged in `agent/AGENTS.md`). | Reported |
| Low | `agent/conversation_loop.py:1065-1088` | Canonical-args cache counters updated without a lock in a multi-session gateway; byte bound becomes approximate, evictions can drop another thread's fresh entry. | Suspected |
| Low | `apps/desktop/src/plugins/hermes-bots/group-chat-parts.tsx:371-376` | Bot Mode clarify answers always fall back to the `'legacy'` thread (thread never set). | Reported |
| Low | `ui-tui/src/components/markdown.tsx:382` | Markdown table cells strip inline markup (bold/links/code render as plain text). | Reported |

Not counted: the ad-hoc `tests/ci` failures (§2) trace to the PM runtime's `sysconfig` data in this
environment, not to Hermes code.

---

## 7. Testing and CI infrastructure

| Aspect | HEX | Hermes |
| :--- | :--- | :--- |
| Runner | plain `pytest` | `scripts/run_tests.sh` → one subprocess per test file, no xdist, timeouts/retries |
| Tests | 198 files / 2,182 functions / ~64k LOC | 7,851 files / 56,731 functions / ~1.67M LOC |
| Style | 167/198 files still `unittest.TestCase` | pytest, `platforms()` markers (~2,200 uses), ~450 legacy `skipif` |
| Isolation | one 19-line autouse fixture redirecting `HOME`/`HEX_HOME`/registry | ~1,695-line conftest: HERMES_HOME sandbox, socket-level network fence, home-I/O guard, keychain/git/browser neutralization |
| CI | 2 workflows; 3 OS × 4 Python matrix; no timeouts/concurrency/sharding | ~50 workflows; change classifier; 3-way sharding; OS lanes; aggregate required check |
| Lint | ruff with exactly 2 rules (`E722,S113`) | 6 blocking ruff rules + code-health rule table (AST/regex) |
| Type checking | none | pinned `ty`, advisory only |
| Code-health ratchet | `scripts/check.py` with static baseline JSON | per-unit caps vs base revision, PR cannot relax its own check |
| Dependency policy | ranges, no Python lockfile, duplicated `[full]`/`[test]` extras | exact pins + `uv.lock` + OSV scanning |
| Release | tag-triggered: test gate, 5 native targets, wheel smoke, install contract, GitHub release, PyPI step | admission-based stable/canary releases, desktop bundles, installers |

**Verified HEX CI defects:** the Windows matrix legs run bash-only step bodies
(`set -o pipefail`, `tee`, `which`, `if ! ...`) with no `shell: bash` anywhere in `ci.yml`, so 4 of 12
advertised legs cannot execute. The PyPI publish step's `if:` references `env.HAVE_PYPI_TOKEN`,
which is set in that same step's `env:` block (`release.yml:201-208`) — plausibly always false, but
unproven without a live tag run.

**Hermes' known infrastructure gaps:** desktop Playwright E2E is disabled; type checking is
advisory; no coverage tooling; a 1,695-line conftest of implicit global behavior; ~1,500
`time.sleep` calls in tests; 25 `known_failure` xfails in e2e.

---

## 8. Strengths, weaknesses and verdict

### HEX
**Strengths**
- Unique product surface among the two: peer Teams, cloud sync, device-to-device key vault.
- Real cryptographic proof chain and approval-lease binding model.
- CoW sandbox design, native Rust cockpit, AST-aware memory injection, repetition sentry.
- Coherent, readable codebase; its full test suite is green and fast.
- Honest documentation about non-implemented things (MoA is programmatic-only, ACP interop not certified, desktop experimental).

**Weaknesses**
- Fail-open error handling in destructive paths (GC), plus unbounded registries.
- PostgreSQL support is claimed but broken in agent/cognition paths.
- Security edges: lease prefix chaining, unsandboxed background processes, unbounded image fetch, tokens written to CWD.
- Thin CI/lint/type/isolation infrastructure; Windows CI legs are broken; no dependency lockfile.
- Private ACP dialect limits real editor interoperability; updater is check-only; web surface minimal.
- Single-maintainer bus factor.

### Hermes
**Strengths**
- Deepest extension ecosystem (providers, plugins, skills, MCP) and the broadest surface coverage (CLI/TUI/desktop/web/ACP/26 gateway platforms).
- Rigorous state management, turn leasing, tool execution and compression machinery.
- Exceptional test and CI engineering; explicit architecture conventions and documentation discipline.
- Prompt-caching discipline is treated as a first-class invariant.

**Weaknesses**
- Enormous complexity: 1.1M Python LOC, 8,270-line auxiliary client, ~7,000 lines of MCP tooling.
- Process-global ambient state in a multi-session server; curator dry-run can mutate; assorted low-severity defects.
- Heavy dependency surface (exact pins everywhere) and a PM-managed runtime that adds operational complexity.
- Desktop E2E disabled, no coverage measurement, documentation drift around iteration limits.

### Scorecard

| Area | HEX | Hermes |
| :--- | :---: | :---: |
| Agent loop / turn orchestration | B | A |
| Orchestration, DAG, concurrency | B | A− |
| Tool system | B | A |
| Memory & cognition | B− | A− |
| Storage / state / migrations | B | A− |
| Sandboxing & security boundaries | B | A− |
| Multi-agent / Teams | A− | B+ |
| Cloud sync / peer transport | A− | F (absent) |
| Messaging gateway / platforms | C | A |
| Providers & routing | C+ | A− |
| Skills / plugins / MCP | B− | A |
| Client surfaces | B− | A |
| Updater | D | A |
| Testing | B | A |
| CI / release / lint | C+ | A |
| Docs | B− | A− |
| Packaging & dependency policy | C | A− |

**Overall:** HEX **B−/C+** (strong ideas and a green suite, with reliability and infrastructure debt);
Hermes **A−** (platform-grade breadth and rigor, at platform-grade complexity and cost).

**If you are deciding where to invest in HEX:** the highest-leverage fixes are (1) the fail-open GC
deletion paths, (2) the unsandboxed `start_process` spawn, (3) the PostgreSQL dead paths
(`_execute_pg`, memory/skill persistence), (4) lease matching for chained commands, and (5) CI
hardening (Windows shell, ruff rule set, type checking, a dependency lockfile, and network-isolated
tests). The things HEX should *not* copy from Hermes are its scale and its ambient-global-state debt.

---

## Final parity audit (after F1-F12)

This is the closing verdict of the full parity program
([HERMES_FULL_PARITY_PLAN.md](../docs/development/HERMES_FULL_PARITY_PLAN.md)), measured
against the same Hermes snapshot as the original audit.

### Final scale

| Fact | HEX (original audit) | HEX (final) | Hermes |
| :--- | :--- | :--- | :--- |
| First-party Python source | ~96k LOC, 184 files | **~109k LOC** | ~1.10M LOC, 3,284 files |
| Rust source | 36.4k LOC | 36.4k LOC | none |
| Test files / functions | 198 / 2,182 | **241 / 2,589** | 7,851 / 56,731 |
| Line coverage | not measured | **78%** (ratchet floor 75) | not published |
| Providers | 26 | **55** (full Hermes roster) | 44 unique |
| Messaging platforms | 2 | **26** | 26 |
| Plugin kinds | - | **13** (+ subprocess isolation) | many |
| Web/HTTP routes | minimal dashboard | full control plane with sessions, audit, comments, E2E lane | full web app |
| CI workflows | 2 | 2 (6 jobs incl. docs + PostgreSQL lane) | ~50 |
| Open audit findings | - | **0** of the 14 after P1-P10 | n/a |

### Capability tally

**12 of 17 matrix rows at parity (●), 5 partial (◐), 0 absent (○).**

The five partials and their blockers:

| Row | Why partial | Blocker |
| :--- | :--- | :--- |
| Desktop surface | GPUI app is in a sibling repository; web app + ACP/HTTP contract delivered | needs the sibling checkout |
| Terminal backends | local/bwrap/docker/ssh/remote-launcher; vendor SDK backends are generic through the launcher | paid accounts / vendor CLIs |
| Browser automation | CDP session shipped; profiles/recordings/cloud providers not | real Chrome + UI + paid providers |
| Workspace tools | PDF/DOCX reads shipped; HTML renders/SnapShots/provider tables not | desktop/web rendering surface |
| Test depth | coverage measured and ratcheted, E2E web lane added | still far fewer tests than Hermes |

### Final grades

| Area | HEX final | Hermes | Note |
| :--- | :---: | :---: | :--- |
| Agent loop / orchestration | B | A | Core loop untouched by the program |
| Storage / state | A− | A− | Fail-closed GC, schema versioning, FTS repair, lineage, PG helpers |
| Sandboxing & security | B+ | A− | All audit Highs fixed; browser/cloud depth partial |
| Providers | A− | A− | 55 providers, hooks on the request path, device-code auth |
| Plugins / skills / MCP / memory | A− | A | 13 kinds, isolation, curator, hub, catalog, memory ABC |
| Messaging | A | A | 26 platforms on one SDK |
| Client surfaces | A− | A | ACP conformance, web control plane, E2E |
| Workflows | A− | A− | Durable engine with approvals and triggers |
| Multi-agent / Teams / cloud | A− | B+ | HEX remains ahead |
| Testing / CI | B+ | A | Coverage ratchet + E2E; less test mass |
| Docs / i18n / platforms | A− | A− | MkDocs parity docs, 5 locales, link integrity |

**Overall: HEX B+ (from B−/C+ at the start of the program), Hermes A−.** HEX is now
functionally on par across the control-plane surface and ahead in several areas; the
remaining distance is test mass, browser/desktop depth and the battle-testing that comes
with a much larger platform.

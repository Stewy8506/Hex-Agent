# Full Hermes Parity Program (F1-F12)

Status: planned
Target: the audited Hermes Agent snapshot (`benchmarks/hermes-agent`, `71b6765`) plus its documented product surface
Evidence base: [`audits/harness-vs-hermes-audit.md`](https://github.com/Stewy8506/Harness/blob/main/audits/harness-vs-hermes-audit.md) (re-audit at `ce10efa`)
Predecessor: [`HERMES_PARITY_PLAN.md`](HERMES_PARITY_PLAN.md) (P1-P10, delivered)

## What "100% on par" means here

Parity is a checklist, not a line count. Hermes is ~1.1M Python LOC + 1.2M TS/TSX;
HEX is ~102k Python + 36k Rust. Chasing line counts would be waste. A capability counts
as at parity when:

1. **Behaviour**: the HEX counterpart does the same job end to end (not a stub, not a subset).
2. **Proof**: contract tests cover it (and an E2E where the Hermes version has one).
3. **Surface**: it is reachable from a shipped HEX surface (CLI/TUI/ACP/web), not only a library.
4. **Safety**: it does not regress the permission, trust or sandbox model.
5. **Docs**: it is documented in the same phase.

Parity is declared per row of the capability matrix. The program ends with an independent
re-audit using the same method as the original audit, and every matrix row must be ●.

## Where HEX stands today (re-audit at `ce10efa`)

| Dimension | HEX | Hermes | Verdict |
| :--- | :--- | :--- | :--- |
| Overall grade | B | A− | behind on breadth |
| Python source | ~102k LOC | ~1.10M LOC | smaller (not a goal by itself) |
| Test functions | 2,383 | 56,731 | far behind |
| Messaging adapters | 4 (Telegram, Discord, Slack, email) | 26 | far behind |
| Desktop app | GPUI in a sibling repo (experimental) | Electron in-repo | behind |
| Web dashboard | Functional minimal SPA + authenticated API | FastAPI + React, SSO/audit | behind |
| ACP | Standard-mode initialize/update/cancel | Full standard adapter | behind |
| Providers | 26 static + profile registry | 40 plugins + ecosystem | behind |
| Plugin kinds | 7 (hook/tool/command/provider/platform/memory/theme) | Many (incl. browser, context engine, image/video, isolation) | behind |
| MCP | Trust, sampling, elicitation, allowlist, breaker | + OAuth UI, OSV preflight, spend limits, supervised trees | behind |
| Skills | Compiler, scanner, curator, hub, backups | Hub ecosystem, standards, LLM consolidation | close |
| Terminal backends | local, bwrap, docker, ssh | + Modal, Daytona, Vercel | behind |
| Browser | CDP session + HTML fallback | Profiles, picker, recordings, cloud providers | behind |
| Multi-agent / Teams | Peer Teams, cloud sync, proof ledger | Delegation/kanban only | **ahead** |
| Updater | Transactional engine + script | Fully wired pipeline | close |
| Open audit findings | 14 (incl. 4 High) | n/a | must be zero |

## Program structure

Twelve phases, each planned → built → verified → committed like P1-P10. Phases are ordered
so that correctness and contracts land before breadth, and breadth lands before the final
parity audit.

### F1 - Correctness and security debt (must be first)
Close every open audit finding on `ce10efa`:
- PostgreSQL: a real backend abstraction for agent/cognition SQL; define `_execute_pg` (or route through the async mixins); repair memory and skill persistence; a PostgreSQL test lane.
- `start_process` runs through the sandbox with a sanitized env (no `shell=True` escape).
- Lease matching understands shell chaining (`&&`, `||`, `;`, pipes) or binds to the exact argv.
- `switch_project` rebinds every router consumer; a regression test proves vision/subagents follow.
- One module identity for `providers.*` (packaging fix).
- Vision fetch: host allowlist, redirect re-check, size cap.
- Low findings: TUI exit code, `light` skin, ASGI stale path/import side effect, ReAct temperature wiring, `--check` fallback, registry pruning, antigravity token location.
Acceptance: zero open audit findings; every fix has a regression test that fails on `ce10efa`; PostgreSQL lane green in CI.

### F2 - ACP full conformance
- Client capabilities: `fs/read_text_file`, `fs/write_text_file`, `terminal/*`, `session/load`, permission requests, plan updates, available commands.
- Standard `session/update` shapes for tool calls, plans and mode changes; private dialect retained for HEX clients.
- Golden transcripts against the standard schema for initialize, new, prompt, tool round, cancel, load.
Acceptance: a standard ACP client fixture drives a full turn; every method in the spec's client/agent surface has a golden trace; no private fields required.

### F3 - Provider ecosystem
- Provider hooks used by real providers (per-model wire quirks, reasoning clamps, auth flows, catalog sources).
- Interactive auth: device-code/OAuth flows for the OAuth providers, with token storage in the keychain.
- Reach the documented Hermes provider count: 40+ providers (or every provider in Hermes' directory) with a curated catalog each.
- Entry-point provider packages and `hex provider` CLI (list/doctor/login) once the CLI file is decomposed.
Acceptance: provider catalog parity row-by-row; auth flow tested with a fake OAuth server; `hex provider doctor` reports each.

### F4 - Plugin ecosystem
- New kinds: `browser`, `context-engine`, `image-generation`, `video-generation`, `delegation`, `cron`, plus host-process isolation for plugins that ask for it.
- Plugin API reference, a public catalog with real pinned entries, install/update/remove from `hex extensions`, and boundary lint kept green.
Acceptance: one example plugin per kind; catalog validation; a plugin cannot touch core except through the API (lint + test).

### F5 - Messaging platform matrix
- Reach 26 adapters on the P6 SDK: Slack (done), Matrix, Signal, email (done), IRC, WhatsApp Cloud, Discord/Telegram migrated to the SDK, Teams, Feishu, Google Chat, Mattermost, Rocket.Chat, Zulip, SMS/Twilio, LINE, WeCom, DingTalk, QQ, Nostr, Home Assistant, ntfy, webhook, and the remaining Hermes adapters.
- Per-platform pairing/authz, streaming updates, media handling, and delivery-ledger recovery.
Acceptance: the adapter contract kit passes for every adapter; pairing tests per platform; a gateway serving 3 adapters concurrently.

### F6 - Web control plane 2.0
- Authenticated HTTP API (done) extended with cookie/SSO sessions and an audit log.
- A real web client: thread list, live SSE, diff review with inline comments, approval actions, terminal pane, settings, model picker.
- Remote access: expose the server safely (token, TLS termination guidance), mirroring Hermes' "connect from the browser".
Acceptance: server tests for every route and session type; browser E2E (Playwright) in CI; the dashboard parity checklist against Hermes' web app.

### F7 - Desktop surface
- Every Hermes desktop capability is reachable in HEX: either in the web app (F6) or the GPUI desktop, which is promoted from experimental to a supported surface with an in-repo contract (ACP/HTTP) and a feature matrix.
- If the GPUI app cannot move into this repo, the plan's acceptance is the web app feature-complete matrix plus a documented desktop contract; no "hidden" unsupported panes.
Acceptance: a feature matrix row per Hermes desktop feature with a shipped home and a test.

### F8 - MCP, skills and memory depth
- MCP: interactive OAuth, OSV malware preflight, tool spend limits, health supervision of child trees, per-tool annotations.
- Skills: LLM-assisted consolidation on top of the deterministic curator, agentskills.io publish/install with a real index, authoring standards tests.
- Memory: a provider ABC with external providers (user-modeling style), profile-scoped binding, and the existing built-in stores as one provider.
Acceptance: fake-server tests for MCP auth/preflight; a skill installs from an index and runs; two memory providers swap via config.

### F9 - Execution backends and workspace tools
- Terminal backends: Modal, Daytona, Vercel Sandbox (credential-gated, contract-tested with fakes), terminal env caching and idle reaping.
- Browser: profiles, session import, element picker, annotations, recordings, cloud browser providers.
- Workspace: HTML renders/MCP apps, SnapShots, PDF/Office extraction for `read_file`, voice STT/TTS provider table, search provider table.
- LSP: install tooling, workspace folders, diagnostics ranges, code lens.
Acceptance: backend contract tests; browser tests against a fake CDP server plus a real-Chrome skipped lane; each capability has a tool-level test.

### F10 - Durable workflows and automation
- Multi-stage workflow definitions (TypeScript-like or YAML) with schedules, webhooks and approvals, built on the scheduler and the Teams approval protocol.
- Kanban dispatcher, webhook triggers, and workflow run history.
Acceptance: a workflow runs, pauses for approval, resumes after restart, and is queryable.

### F11 - Platform, i18n and docs breadth
- Native Windows/Termux support verified in CI; i18n catalogs beyond en/es with extraction; docs site content parity for every user-facing feature (guides, reference, troubleshooting).
Acceptance: CI lanes for Windows and Termux; catalog completeness test; docs site builds with no broken internal links.

### F12 - Depth: test mass and final parity audit
- Expand the suite toward Hermes' depth in the highest-risk areas (agent loop, state, gateway, surfaces), add coverage measurement with a ratchet, and E2E lanes for each surface.
- Independent re-audit with the original method; every matrix row must be ●; the audit grade target is A− or better.
Acceptance: re-audit report with zero open findings and the matrix complete.

## Capability matrix (final target)

Legend: ● parity, ◐ partial, ○ absent. "Now" was at `ce10efa`; "Final" is after F1-F11.

| Capability | Now | Final | Target | Phase |
| :--- | :---: | :---: | :---: | :--- |
| Open audit findings | 14 | **0** | 0 | F1 |
| ACP standard surface | ◐ | ● | ● | F2 |
| Providers | ◐ (26) | ● (55) | ● (40+) | F3 |
| Plugin kinds / catalog | ◐ | ● | ● | F4 |
| Messaging adapters | ◐ (4) | ● (26) | ● (26) | F5 |
| Web app | ◐ | ● | ● | F6 |
| Desktop surface | ◐ | ◐ | ● (web + contract) | F7 |
| MCP depth | ◐ | ● | ● | F8 |
| Skills lifecycle | ◐ | ● | ● | F8 |
| Memory providers | ◐ | ● | ● | F8 |
| Terminal backends | ◐ (4) | ◐ (5) | ● (6+) | F9 |
| Browser automation | ◐ | ◐ | ● | F9 |
| Workspace tools | ◐ | ◐ | ● | F9 |
| Workflows | ◐ | ● | ● | F10 |
| Platforms / i18n / docs | ◐ | ● | ● | F11 |
| Test depth | ◐ | ◐ | ● | F12 |
| Teams / cloud / proof | ● | ● | ● | - |

Final tally: **12 ●, 5 ◐, 0 ○** (17 rows). The five partial rows are owned by
environment limits (no desktop checkout, no paid cloud browser/terminal accounts) or
test-mass depth; each is recorded with its blocker in the final audit.

## Sequencing

```
F1 correctness ─┬─> F2 ACP ─> F8 MCP/skills/memory
                ├─> F3 providers ─> F4 plugins
                ├─> F5 messaging
                ├─> F6 web ─> F7 desktop
                └─> F9 backends/workspace ─> F10 workflows
F11 platform/docs runs alongside; F12 last.
```

## Phase log

| Phase | Status | Commits | Notes |
| :--- | :--- | :--- | :--- |
| F1 Correctness & security | done | `3970eb6` `7b88295` `8485904` `a8bf111` `cb847cb` `1c6e64f` `a32e4c2` | All seven slices; PostgreSQL CI lane added (locally unverifiable: no server) |
| F2 ACP conformance | done | `573f0eb` `d840fc8` `b9a6bec` | Server→client requests, fs/terminal capabilities, standard permission requests, standard session/load + plan mapping, golden transcript; full suite 222 files PASS |
| F3 Provider ecosystem | done | `0af6919` `5534730` `f62605d` `9319093` | 55-provider catalog (full Hermes roster), request path through profile hooks, device-code auth with keychain storage, `hex provider` CLI; full suite 226 files PASS |
| F4 Plugin ecosystem | done | `9d8b223` `caedc69` `768da30` `415c96f` | Six new kinds (13 total), opt-in subprocess isolation with RPC proxies, pinned catalog entry, plugin API reference; full suite 227 files PASS |
| F5 Messaging matrix | done | `dec366f` `4dc5e8c` `a2aade8` `bf8bd52` `45adb51` | 26/26 Hermes platform adapter modules. Discord/Telegram SDK migration descoped: both already have full-featured legacy adapters, so moving them onto the SDK is interface unification with regression risk and no capability gain (tracked as refactor debt) |
| F6 Web control plane 2.0 | done | `cc0f30d` `3ef36da` | Session cookies + audit log, diff-review comments, models/config/process endpoints and dashboard panels, bind-safety guard, remote-access guide; full suite 231 files PASS |
| F7 Desktop surface | done | `d952239` | Machine-checked capability matrix (21 Hermes desktop features → shipped HEX home or documented gap) + desktop ACP/HTTP contract; 5 validation tests; full suite 232 files PASS |
| F8 MCP/skills/memory depth | done | `ca87416` `78bfb1c` `bbfff7d` | Memory provider ABC + manager, skill consolidation + pinned 83-skill catalog, MCP spend limits/annotations/OAuth refresh; full suite 236 files PASS |
| F9 Backends & workspace | done | `ea0c5fa` `ab65a16` `c8a49e8` | Cloud sandbox launcher backend, LSP server tooling + code lens + doctor section, PDF/DOCX extraction for read_file; browser/workspace rows descoped with rationale in the design doc; full suite 238 files PASS |
| F10 Workflows | done | `297b1d2` | Durable multi-stage workflow engine (SQLite run store, approvals, restart recovery, HMAC webhooks, cron triggers), CLI script and guide; 12 tests; full suite 239 files PASS |
| F11 Platform/i18n/docs | done | `8d5c8e9` `59c149c` `4ec240d` | fr/de/hi catalogs + extraction check, docs link checker with all 31 broken links fixed, platform guide + Termux guard; full suite 240 files PASS |
| F12 Depth & final parity audit | done | `094a42d` `9c1535e` `c03cbb9` | Coverage 78% with a 75 floor ratchet and CI job, real-HTTP web E2E lane, final parity audit (12 ● / 5 ◐ / 0 ○; overall HEX B+, Hermes A−) |

## Definition of done

- Every matrix row ● with evidence.
- Zero open audit findings; the re-audit grade is A− or better.
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py`, boundary lint and the docs build all green at every phase commit.
- The parity checklist and phase log are updated in the same commit as each phase.

## Risks and honest notes

- Some rows (desktop, cloud terminal backends, WhatsApp/Signal credentials) require
  infrastructure or credentials only the user can provide; those phases will stop and ask
  rather than fake it.
- Matching Hermes' 56k test functions literally is not the goal; matching its depth in risky
  areas is. F12 defines that as coverage ratchets plus E2E per surface.
- Hermes itself moves; parity is measured against the pinned snapshot plus the documented
  surface, not an endless chase.

## Open decisions (blocking final parity)

The matrix above has five partial rows. Four of them need resources only the
operator can provide; one (test depth) is a permanent ratchet.

| Row | Decision needed |
| :--- | :--- |
| Desktop surface | provide the sibling GPUI checkout, or descope |
| Workspace tools (renders/SnapShots) | same desktop checkout, or descope |
| Terminal backends | vendor cloud accounts/CLIs (Modal/Daytona/Vercel), or descope |
| Browser automation (profiles/recordings/cloud) | real Chrome + UI work + paid browser providers, or descope |

Options: (1) provide the infrastructure and the rows are implemented;
(2) descope them permanently (matrix rows become `deferred` with this rationale
and the audit grade is restated); (3) keep ratcheting only test depth
(currently 79% line coverage, floor 77).

Until one is chosen, the final audit's honest verdict stands: HEX B+, Hermes A−.

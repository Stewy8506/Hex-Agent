# F8 — MCP, Skills and Memory Depth: Design

Status: planned
Parent: [HERMES_FULL_PARITY_PLAN.md](../HERMES_FULL_PARITY_PLAN.md)
Target parity: Hermes memory-provider system, skill consolidation/hub, and MCP operational depth.

## Why

Three extension layers are still shallower than Hermes': memory is a set of built-in
stores with no provider abstraction, skill curation is deterministic only, and MCP lacks
OAuth, spend limits and richer tool metadata.

## Current state (verified)

- Memory: curated markdown stores, AST node memory and A-MEM lifecycle in `cognition/memory.py`;
  no provider ABC, no external provider binding.
- Skills: `SkillCurator` (plan/apply, backups, hub install), `SkillHub` (index/install/publish),
  `SkillSpector` gate; no LLM consolidation, no checked-in index.
- MCP: trust records, sampling/elicitation routing, allowlists, circuit breaker
  (`harness_core/mcp_*`); no OAuth token flow, spend limits or tool annotations.

## Slices

### F8a - Memory provider system (`cognition/memory_provider.py`)

- `MemoryEntry` dataclass (id, scope, project_id, subject, content, confidence, metadata).
- `MemoryProvider` ABC: `name`, `available()`, `recall(query, *, project_id, limit)`,
  `remember(entry) -> str`, `forget(entry_id) -> bool`, `shutdown()`.
- `MemoryManager`: one active external provider plus the built-in provider, profile-scoped
  binding (`bind(project_id)`), fail-open recall (a provider error is logged and the built-in
  results still return), bounded shutdown drain. Mirrors the Hermes contract: core never
  inspects provider internals.
- `BuiltinMemoryProvider` wraps the existing governed memory service (duck-typed) so the
  current behaviour is one provider among several.
- Tests: two fake providers swapped via binding, fail-open recall, shutdown drain, profile
  isolation.

### F8b - Skill consolidation and a real index

- `SkillCurator.consolidate(keeper_id, duplicate_ids, *, model_caller=None)`:
  - deterministic merge when no model caller: keeper body + a "Consolidated from" section
    listing the duplicates' bodies;
  - LLM merge when a caller is provided (prompt constrained to the Hermes authoring
    invariants, output validated by `normalize_skill_name`/`normalize_skill_description` and
    the SkillSpector gate before writing);
  - always: backup first, archive duplicates with `SUPERSEDED_BY`, never delete.
- `skill-catalog.json` at the repo root: every bundled skill pinned by `tree_sha256`, with a
  regeneration script (`scripts/build_skill_catalog.py`) and a test that every digest matches
  the on-disk bundle and that `SkillHub` can load the index.
- Authoring standards test: every bundled `SKILL.md` frontmatter has a valid name,
  description (<= 60 chars, one sentence), and parses losslessly.

### F8c - MCP operational depth

- `MCPOAuthTokenProvider` (`harness_core/mcp_security.py` or a sibling): token from the OS
  keychain, refresh against the token endpoint (injectable HTTP callable), expiry handling.
- `MCPSpendLimiter`: per-server call budget (count and/or cost) enforced by
  `MCPClientAdapter.call_tool`; a refused call raises `MCPBudgetExceeded` without touching the
  transport.
- Per-tool annotations: pass the MCP `annotations` object through `MCPToolDefinition` so
  read-only/destructive hints reach the risk classifier.
- Tests: fake token endpoint refresh, spend limiter refuses after N calls and recovers after
  a window reset, annotations influence risk classification.

## Acceptance

- `python -m pytest tests/cognition tests/skills tests/tools -q` green.
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py` green.
- `skill-catalog.json` digests verified against disk; the memory manager swaps providers.

## Risks

- Memory providers are external code: the manager must bound calls (timeouts) and never
  block core recall on a dead provider.
- LLM consolidation writes skill content: the SkillSpector gate and backups are mandatory
  before the write.
- MCP spend limits must not break existing callers: the limiter is opt-in.

## Out of scope

- Interactive MCP OAuth browser flow (needs an authorization server UI); token refresh and
  keychain storage are covered.

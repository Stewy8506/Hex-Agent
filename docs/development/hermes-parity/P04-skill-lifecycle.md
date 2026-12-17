# P4 — Skill Lifecycle: Design

Status: planned
Parent: [HERMES_PARITY_PLAN.md](../HERMES_PARITY_PLAN.md)
Target parity: Hermes curator (usage telemetry, stale/archive/consolidate, backups/rollback,
hub), plus the skill codec and SkillSpector hardening found in the audit.

## Why

HEX can compile, scan and execute skills, but nothing maintains them: no usage
telemetry, no staleness lifecycle, no backups or rollback, no hub. The audit also
found concrete correctness/security defects in the skill tooling:

- frontmatter is emitted unquoted and re-parsed lossily (`skill_engine/compiler.py:160`,
  `cognition/skillspector.py:389`): `"[not a list]"` becomes a list, `yes` becomes `True`,
  a two-line description loses its second line;
- `compute_bundle_sha256` never hashes directory symlinks (`cognition/skillspector.py:452-469`),
  so retargeting one does not change the approved digest;
- symlink containment is a string-prefix check (`str(target).startswith(str(root))`,
  `cognition/skillspector.py:559`), so a sibling like `<root>_evil` passes.

## Current state (verified)

- Skill roots: workspace `<ws>/.hex/skills`, global `$HEX_HOME/skills`
  (`skill_engine/retrieval.py:129-131`), quarantine under both `.hex/quarantine`
  (`skill_engine/compiler.py:440-447`).
- `SkillCompiler` writes active/quarantined bundles after the SkillSpector gate
  (`skill_engine/compiler.py:277-460`).
- `SkillExecutionEngine` runs verification hooks (`skill_engine/executor.py:173-457`).
- `HybridLearningRetriever` indexes skills/lessons/memories in FTS (`retrieval.py:60-546`).
- CLI: `hex skill synth|list|scan` (`hex_cli/cli.py:701-713`); `build_parser` is at its
  ratchet cap, so adding a subcommand there is deferred to P7.

## Design

### 1. Usage telemetry (`skill_engine/usage.py`)

`SkillUsageStore` on SQLite (stdlib, WAL) at `$HEX_HOME/skill_usage.db`:

```
skill_usage(skill_id TEXT PRIMARY KEY, name TEXT, root TEXT,
            use_count INTEGER, created_at TEXT, last_used_at TEXT,
            last_event TEXT, archived_at TEXT)
skill_events(id INTEGER PRIMARY KEY, skill_id TEXT, event TEXT, at TEXT, detail TEXT)
```

API: `record(skill_id, event="used", detail="")`, `stats(skill_id)`, `all_stats()`,
`mark_archived(skill_id)`, `close()`. Bounded events table (keep the newest N per skill).
`SkillExecutionEngine` gains an optional `usage_store` and records a `verified` event when
a verification hook passes; scoring/retrieval events are recorded by callers.

### 2. Curator (`skill_engine/curator.py`)

`SkillCurator(skills_root, usage_store, backup_manager, config)`:

- `scan()` → every skill directory with `SKILL.md` (id, name, mtime, usage stats).
- `plan(now=None)` → deterministic `list[CuratorAction]`:
  - `mark_stale`: unused for `stale_after_days` (default 30) and active.
  - `archive`: unused for `archive_after_days` (default 90) or stale past another 60.
  - `consolidate`: duplicate groups (same normalized name, or identical description +
    trigger) → keep the most-used/newest, archive the rest with a pointer file.
  - `reactivate`: used since being marked stale.
- `apply(plan, *, dry_run=False)` → executes `archive`/`reactivate`/`consolidate`
  transitions. **Dry-run never calls a mutator**: the branch is at the top of the apply
  loop and the returned report is the same shape as a live run. Every mutation takes a
  backup first.
- Stale/archived markers are stored in `.curator-state.json` at the skills root and in the
  usage DB, never by deleting content.

### 3. Backups and rollback (`skill_engine/backups.py`)

`SkillBackupManager(root)` under `$HEX_HOME/skill_backups/<UTC timestamp>-<reason>/`:

- `snapshot(skill_dirs)` copies each bundle (symlinks refused), writes `manifest.json`
  (skill id, relative path, sha256 of the copied tree).
- `list()` → snapshots, newest first.
- `restore(snapshot_id, *, skills_root)` verifies each stored sha before copying back,
  refuses paths outside the skills root, and never deletes unrelated skills.
- `prune(keep=10)`.

### 4. Hub (`skill_engine/hub.py`)

`SkillHub` with an index format compatible with agentskills.io skill bundles:

```json
{"version": 1, "skills": [
  {"name": "pdf-tools", "description": "...", "source": "https://.../pdf-tools.tar.gz",
   "sha256": "...", "tags": ["pdf"]}
]}
```

- `load_index(path_or_url)` (HTTPS with timeout + 5 MB cap, or a local path).
- `install(name, dest_root, index)` downloads/extracts a bundle (local dir or HTTPS
  archive), verifies the pinned sha256, rejects absolute/`..`/symlink members, runs the
  SkillSpector gate, and refuses to overwrite an existing skill.
- `publish(skill_dir, index_path)` updates a local index entry with the computed sha.

To keep the dependency surface unchanged, archives are `.tar.gz` only, extracted with
`tarfile` after member validation.

### 5. Codec and SkillSpector fixes

- `format_frontmatter_yaml`: emit with `yaml.safe_dump(..., sort_keys=False)` after
  dropping `None` values (PyYAML is already a core dependency).
- `parse_skill_frontmatter`: size-bounded (64 KB) `yaml.safe_load`; non-dict or parse
  error → `{}` plus the full body (fail closed, same default as today).
- `compute_bundle_sha256`: hash directory symlinks (`SYMLINKDIR:<rel>-><target>`), not
  just files, so retargeting changes the digest.
- containment: `target.is_relative_to(root)` instead of a string prefix.

## Slices

| Slice | Deliverable | Commit |
| :--- | :--- | :--- |
| S1 | codec + SkillSpector fixes with regression tests | `fix(P4): lossless skill frontmatter and symlink-safe scanner` |
| S2 | usage store + curator plan/apply with non-mutating dry-run | `feat(P4): skill usage telemetry and curator` |
| S3 | backups/rollback + hub install/publish | `feat(P4): skill backups and hub` |
| S4 | `scripts/skill_curate.py` CLI, docs, phase log | `docs(P4): skill lifecycle guide` |

`hex skill curate` in the main CLI is deferred to P7 because `build_parser` sits exactly
at its code-health cap; the script exposes the same operations until then.

## Tests

- Round-trip: every scalar/list/nested frontmatter shape survives emit → parse.
- Bundle hash changes when a directory symlink is retargeted.
- Containment rejects `<root>_evil` and outside symlinks.
- Usage store: record/stats/archive, bounded events, persistence across reopen.
- Curator: stale/archive/reactivate/consolidate plans; `apply(dry_run=True)` leaves the
  filesystem byte-identical (tree hash before/after); live apply backs up first.
- Backups: snapshot → mutate → restore gives the original tree; sha mismatch refused;
  path outside the skills root refused.
- Hub: index validation, install verifies sha, rejects traversal/symlink members and
  overwrite; publish updates the index.

## Acceptance

- `python -m pytest tests/skills -q` green including the new tests.
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py` green.
- `python scripts/skill_curate.py --root <tmp> plan` and `apply --dry-run` show a plan
  and change nothing; `apply` then `rollback` restores the tree hash.

## Risks

- Curator must be conservative: archive, never delete; dry-run must be structurally
  incapable of mutation.
- Tar extraction is a classic traversal vector: validate members before extracting.
- Telemetry must not become a bottleneck in the executor (single indexed upsert).

## Out of scope

- LLM-driven skill consolidation (deterministic duplicate merge only; an LLM pass can
  layer on the same plan/apply API later).
- `hex skill curate` subcommand (P7, ratchet).

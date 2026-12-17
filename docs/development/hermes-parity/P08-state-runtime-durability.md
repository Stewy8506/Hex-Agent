# P8 — State and Runtime Durability: Design

Status: planned
Parent: [HERMES_PARITY_PLAN.md](../HERMES_PARITY_PLAN.md)
Target parity: Hermes state machinery (schema versions, FTS maintenance, compression lineage,
process checkpoint recovery) plus the reliability bugs the audit found in HEX.

## Why

The audit's storage deep dive found HEX's most serious reliability defects here: a GC that
deletes protected data after a ledger error, an unbounded process registry, unlocked scheduler
mutations, and a project registry that silently loses data on corruption. Hermes' equivalent
machinery is larger and more defensive.

## Current state (verified)

- `storage/gc.py`: the workspace sweep swallows ledger errors and continues with empty
  protection sets (`:249-268`), deleting any old workspace whose task id is not in the (now
  empty) sets (`:270-340`); the CAS mark phase has the same shape (`:352-390`).
- `runtime/scheduler.py`: `add_job`/`remove_job` (`:349-377`) do load-modify-save without the
  `_tick_lock` that `execute_due_jobs` takes (`:428`).
- `storage/project_registry.py`: `_load` swallows every exception, so a corrupt
  `projects.json` becomes an empty registry and the next `_save` overwrites it (`:102-140`).
- `runtime/process_registry.py`: `_processes` only ever grows (`:299` insert; reads at
  `:545,:564`); cleanup happens at exit only.
- `storage/db.py:225-317`: runtime schema bootstrap applies `ALTER TABLE` / `CREATE TABLE`
  through repeated `try/except sqlite3.OperationalError: pass`; a locked or failing database is
  indistinguishable from an already-present column. There is no schema version row.
- `capabilities/search.py`: FTS5 index with `reindex_all(ledger)` (`:320`) but no integrity
  check/repair on startup.
- `storage/dialogue_store.py:528-575`: compaction checkpoints persist a summary + cut index
  with `type=compaction_checkpoint` metadata, but there is no lineage across successive
  checkpoints.

## Design

### S1 - Fail-closed GC (`storage/gc.py`)

- If the ledger query in `_sweep_workspaces_and_snapshots` fails, abort the whole workspace/
  snapshot sweep for this run (record the error, delete nothing). Empty protection sets are
  never treated as "nothing is protected".
- If the CAS mark phase fails, abort the CAS sweep likewise.
- `GCReport` gains a `skipped` reason so callers/tests can see the sweep was abandoned.

Tests: a GC with a ledger whose queries raise, real old workspace/snapshot/CAS dirs on disk →
nothing removed, error reported; a healthy ledger still sweeps.

### S2 - Scheduler mutation locking (`runtime/scheduler.py`)

- `add_job` and `remove_job` run their load-modify-save under the same `_tick_lock` used by the
  execution tick, so a concurrent tick cannot overwrite a just-added job or resurrect a
  removed one.
- The lock is re-entrant-safe for nested calls.

Tests: a recording lock proves both mutators acquire it; a held lock blocks a mutation until
released; concurrent add + tick keeps both jobs.

### S3 - Project registry corruption safety (`storage/project_registry.py`)

- `_load` no longer silently returns an empty registry on a parse error: the corrupt file is
  renamed to `projects.json.corrupt-<UTC timestamp>` (never deleted), a warning is logged, and
  the in-memory registry starts empty.
- `_save` writes atomically (already does) and never overwrites a corrupt file that was not
  quarantined first.

Tests: corrupt JSON → construction succeeds, original bytes preserved in the quarantine file,
next save creates a fresh valid file; valid registries are untouched.

### S4 - Process registry eviction and recovery (`runtime/process_registry.py`)

- Retain at most `MAX_RETAINED_SESSIONS` (default 64) finished sessions; on insert, evict the
  oldest finished (COMPLETED/FAILED/KILLED) sessions first. RUNNING sessions are never evicted.
- A `prune_finished()` helper for explicit maintenance and `stats()` for the doctor.
- Recovery: persist a small checkpoint of live sessions (id, command, cwd, pid, status) and
  reconcile on startup: sessions whose pid is gone are marked FAILED, live ones are reported as
  orphans. They are deliberately **not** adopted into the writable registry: this process does
  not own their handles and must never signal a pid it did not spawn.
  (Checkpoint file under `$HEX_HOME/processes.json`, atomic writes.)

Tests: inserting 100 finished sessions keeps <= 64 and never drops a RUNNING one; a stale
checkpoint entry is reconciled to FAILED; a live one is adopted.

### S5 - Schema versioning and explicit DDL (`storage/db.py`)

- Add `schema_meta(key, value)` with `schema_version = 1` on creation.
- Replace the `try/except OperationalError: pass` bootstrap with helpers:
  `_ensure_column(table, column, ddl)` (checks `PRAGMA table_info`) and `_ensure_table(sql)`
  (uses `CREATE TABLE IF NOT EXISTS`). A genuine `OperationalError` (locked/corrupt DB) now
  propagates instead of being mistaken for "already exists".
- `schema_version` is bumped when the bootstrap adds anything new.

Tests: fresh DB has the version row and all columns; a legacy DB missing a column gets it once
(idempotent on reopen); a read-only/locked DB surfaces an error instead of silently continuing.

### S6 - FTS integrity repair (`capabilities/search.py`)

- `integrity_check()` runs the FTS5 integrity-check command and returns bool.
- `ensure_healthy(ledger)` checks integrity and calls `reindex_all(ledger)` when it fails,
  logging the repair.
- Tests: a healthy index is left alone; a corrupted index (rows deleted/corrupt shadow table)
  is rebuilt from the ledger and searches again.

### S7 - Compression lineage (`storage/dialogue_store.py`)

- Each compaction checkpoint records `parent_checkpoint_id` (the previous checkpoint for the
  task) and `covered_turn_range`.
- `list_compaction_checkpoints(task_id)` returns the ordered lineage.
- Tests: three checkpoints form a parent chain and the ranges are ordered.

## Slices and commits

| Slice | Commit |
| :--- | :--- |
| S1 GC | `fix(P8): fail-closed garbage collection` |
| S2 scheduler | `fix(P8): serialize scheduler mutations with the tick lock` |
| S3 project registry | `fix(P8): quarantine corrupt project registry instead of overwriting` |
| S4 process registry | `feat(P8): bound and recover the process registry` |
| S5 schema | `feat(P8): schema versioning and explicit DDL bootstrap` |
| S6 FTS | `feat(P8): FTS integrity check and repair` |
| S7 lineage | `feat(P8): compaction checkpoint lineage` |

## Acceptance

- One regression test per audit bug (GC, scheduler, project registry, process registry).
- `python -m pytest tests/storage tests/runtime tests/capabilities -q` green.
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py` green.

## Risks

- GC is destructive: the fix must be provably "delete less", and tests must assert the
  protected directories survive a simulated ledger failure.
- Process adoption must never signal a pid it does not own: reconcile only by liveness check,
  never by killing on startup.
- DDL helpers must preserve the current schema exactly; compare a fresh DB against the old
  bootstrap's columns.

## Out of scope

- Cross-process process-supervisor daemons, PostgreSQL schema migration parity, WAL tuning.

# P10 — Operations and Release: Design

Status: planned
Parent: [HERMES_PARITY_PLAN.md](../HERMES_PARITY_PLAN.md)
Target parity: Hermes transactional updater with rollback and admission-based releases,
plus a built docs site.

## Why

This is the last gap: HEX's updater only *checks* for releases, its release workflow has a
suspected dead PyPI condition, and there is no docs site. Hermes has a
plan → snapshot → apply → restart → verify → report pipeline with rollback.

## Current state (verified)

- `hex update` (`hex_cli/commands/update.py`, 86 lines) queries the cloud backend
  (`check_updates` / `release_manifest`) and prints the result; it never downloads or applies.
  `install.sh` is the actual update path.
- `.github/workflows/release.yml:201-208`: the PyPI publish step's `if:` reads
  `env.HAVE_PYPI_TOKEN`, but that variable is set in the *same step's* `env:` block, so the
  condition is evaluated before it exists (suspected always-false). The workflow has no
  concurrency and no per-job timeouts.
- No docs site: `docs/` is a Markdown tree only (18 files plus design mockups).

## Slices

### S1 - Transactional updater (`harness_core/updater.py`)

A local, fully tested update engine with a journal, snapshots and rollback:

- **Manifest** (`manifest.json` in a source directory):
  `{"version": 1, "channel": "stable", "components": [{name, version, artifact, sha256, kind}]}`
  where `kind` is `tar.gz` or `zip` and `artifact` is a relative path in the source.
- **Install state** (`installed.json` in the state dir): per component `version`, `sha256`
  and the exact relative `files` it installed.
- **Journal** (`transactions/<txn>.json`): status per component (`applied`, `verified`,
  `rolled_back`, `failed`), timestamps, from/to versions.
- `TransactionalUpdater(install_root, source_dir, state_dir, verifier=None)`:
  - `plan()` → components whose manifest version/sha differ from the installed state.
  - `apply(plan, dry_run=False)`:
    1. **Pre-verify** every artifact digest before touching the install (a bad digest
       changes nothing).
    2. **Snapshot** the currently installed files of each component into
       `rollbacks/<txn>/<component>/`.
    3. Extract to a staging directory with member validation (no absolute paths, `..`,
       links or devices), then move files into place with `os.replace`.
    4. Remove files the old version owned that the new one does not (never untracked files).
    5. Write the journal + state atomically.
  - `verify(txn)` runs the verifier (default: every recorded file exists) and, on failure,
    rolls the transaction back automatically.
  - `rollback(txn)` restores the snapshot and the previous state entry.
  - `status()` reads the state and the newest transactions.
- `scripts/hex_update.py` CLI: `plan`, `apply [--dry-run]`, `verify T`, `rollback T`,
  `status`, with `--root`, `--source`, `--state-dir`, `--json`.
- The `hex update` cloud check stays as-is; the engine is what `install.sh`/the updater can
  call, and `hex update --apply` lands with the next CLI decomposition (the argparse builder
  is ratchet-capped, same as P4's `hex skill curate`).

### S2 - Release workflow hardening

- Move `HAVE_PYPI_TOKEN` to the `build-and-release` job `env:` so the step `if:` actually
  evaluates it (the dead-condition fix), keeping the tag/dispatch gate.
- Add `concurrency` (no overlapping releases) and `timeout-minutes` per job.
- Keep the existing test gate, native builds, smoke install contract and asset upload.
- Verify by parsing the YAML and asserting the structure (job env present, condition
  references it, timeouts and concurrency set).

### S3 - Docs site

- Add a `docs` extra (`mkdocs>=1.6,<2`), `mkdocs.yml` (`docs_dir: docs`, default theme,
  repo URL, search enabled), `site/` to `.gitignore`, and a CI `docs` job that builds the
  site and uploads it as an artifact.
- Verify locally with `mkdocs build` and show the generated `site/index.html`.

## Acceptance

- `python -m pytest tests/storage/test_updater.py -q` green (plan/apply/verify/rollback,
  digest mismatch leaves the tree untouched, traversal rejection, dry-run non-mutation).
- `python scripts/hex_update.py` end to end: plan → apply → verify → rollback restores the
  original tree hash.
- `release.yml` parses and the PyPI condition is now backed by job-level env.
- `mkdocs build` produces a site.
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py` green; the final
  phase log shows P1-P10 complete.

## Risks

- The updater mutates an install: every mutation must be journaled and reversible, and
  pre-verification must happen before the first write.
- Archive extraction is a traversal vector; member validation is mandatory.
- MkDocs may warn on links that point outside `docs/`; the build stays non-strict until the
  docs tree is normalized.

## Out of scope

- Remote artifact hosting and signed manifests (the cloud release manifest already exists;
  this engine consumes a local/source manifest).
- Replacing pip for Python package installation.

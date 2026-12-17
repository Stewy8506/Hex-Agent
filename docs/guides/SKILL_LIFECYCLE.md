# Skill Lifecycle: Usage, Curation, Backups and Hub

HEX skills are `SKILL.md` bundles under `<workspace>/.hex/skills` and
`$HEX_HOME/skills`. This guide covers keeping that library healthy.

## Usage telemetry

`SkillUsageStore` (`harness_core.skills.usage`) records per-skill counters and
a bounded event log in `$HEX_HOME/skill_usage.db`:

- `record(skill_id, event=...)` - one event plus aggregate counters.
- `stats(skill_id)` / `all_stats()` - counters, last use, archive flag.
- `mark_archived(skill_id, True|False)`.
- `events(skill_id)` - the newest 50 events per skill.

`SkillExecutionEngine(usage_store=...)` records `verified` or
`verification_failed` automatically when it runs a skill's verification hook.

## Curator

`SkillCurator` (`harness_core.skills.curator`) plans lifecycle transitions from
evidence:

| Action | When |
| :--- | :--- |
| `mark_stale` | unused for `stale_after_days` (default 30) |
| `archive` | unused for `archive_after_days` (default 90) |
| `reactivate` | used again after being archived |
| `consolidate` | duplicates (same description + trigger) - the most used/newest is kept |

Archiving **moves** a bundle into `.archive/` (never deletes), writes a
`SUPERSEDED_BY` pointer for duplicates, and updates the usage DB. Archived
bundles are hidden from the retriever.

A dry run is structurally incapable of mutation: `apply(dry_run=True)` returns
the plan before any mutator, state file or backup runs.

## Backups and rollback

`SkillBackupManager` (`harness_core.skills.backups`) snapshots bundles under
`$HEX_HOME/skill_backups/<timestamp>-<reason>/` with a manifest of per-skill
tree digests:

- `snapshot(dirs, reason=...)` - refuses symlinked bundles.
- `restore(id, skills_root=..., overwrite=False)` - verifies every digest first.
- `prune(keep=10)`.

After a restore, `SkillCurator.mark_restored(ids)` clears the archive state and
removes the superseded archive copy (only when the active copy exists).

## Hub

`SkillHub` (`harness_core.skills.hub`) manages a pinned index
(`{"version": 1, "skills": [{name, description, source, sha256, tags}]}`):

- `load_index(path_or_https_url)` / `save_index(index)`.
- `install(name, index, dest_root)` - verifies the digest, extracts `.tar.gz`
  safely (rejects absolute paths, `..`, links and devices), runs the
  SkillSpector gate (non-ALLOW is refused), and never overwrites.
- `publish(skill_dir, index_path)` - archives the bundle next to the index and
  records its sha256.

## CLI

The `hex skill curate` subcommand arrives with the P7 CLI work; until then use
the script:

```bash
python scripts/skill_curate.py plan
python scripts/skill_curate.py apply --dry-run
python scripts/skill_curate.py apply
python scripts/skill_curate.py rollback --snapshot <id> --force
python scripts/skill_curate.py status
```

Options: `--root`, `--usage-db`, `--backup-dir`, `--stale-after`,
`--archive-after`, `--no-consolidate`.

## Trust boundary

Skill bundles are data, but verification hooks execute commands and hub
archives can contain code. Installs are digest-pinned and gated; backups refuse
symlinks; archive actions are reversible. Review a skill's `SKILL.md` before
running its hooks.

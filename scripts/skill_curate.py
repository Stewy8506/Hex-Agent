#!/usr/bin/env python3
"""Skill lifecycle CLI: plan, apply, rollback and status.

The ``hex skill curate`` subcommand lands with the P7 CLI surface work (the
argparse builder is ratchet-capped), so this script exposes the same
operations today:

    python scripts/skill_curate.py plan
    python scripts/skill_curate.py apply --dry-run
    python scripts/skill_curate.py apply
    python scripts/skill_curate.py rollback --snapshot <id>
    python scripts/skill_curate.py status
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from harness_core.cognition.soul import get_hex_home
from harness_core.skills.backups import SkillBackupManager
from harness_core.skills.curator import CuratorConfig, SkillCurator
from harness_core.skills.usage import SkillUsageStore


def _build(args: argparse.Namespace) -> tuple[SkillCurator, SkillUsageStore]:
    home = get_hex_home()
    root = Path(args.root) if args.root else Path.cwd() / ".hex" / "skills"
    usage = SkillUsageStore(Path(args.usage_db) if args.usage_db else home / "skill_usage.db")
    backups = SkillBackupManager(Path(args.backup_dir) if args.backup_dir else home / "skill_backups")
    config = CuratorConfig(
        stale_after_days=args.stale_after,
        archive_after_days=args.archive_after,
        consolidate=not args.no_consolidate,
    )
    return SkillCurator(root, usage, backups, config), usage


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Plan and apply skill lifecycle transitions.")
    parser.add_argument("command", choices=["plan", "apply", "rollback", "status"])
    parser.add_argument("--root", help="Skills root (default: ./.hex/skills)")
    parser.add_argument("--usage-db", help="Usage database path (default: $HEX_HOME/skill_usage.db)")
    parser.add_argument("--backup-dir", help="Backup directory (default: $HEX_HOME/skill_backups)")
    parser.add_argument("--stale-after", type=int, default=30, help="Days before a skill is marked stale")
    parser.add_argument("--archive-after", type=int, default=90, help="Days before a skill is archived")
    parser.add_argument("--no-consolidate", action="store_true", help="Disable duplicate consolidation")
    parser.add_argument("--dry-run", action="store_true", help="Show what apply would do without changing anything")
    parser.add_argument("--snapshot", help="Backup snapshot id for rollback")
    parser.add_argument("--force", action="store_true", help="Allow rollback to overwrite existing skills")
    args = parser.parse_args(argv)

    curator, usage = _build(args)
    try:
        if args.command == "plan":
            print(json.dumps([vars(action) for action in curator.plan()], indent=2))
        elif args.command == "apply":
            report = curator.apply(dry_run=args.dry_run)
            print(json.dumps(report.to_dict(), indent=2))
        elif args.command == "rollback":
            if not args.snapshot:
                parser.error("rollback requires --snapshot")
            restored = curator.backup_manager.restore(
                args.snapshot, skills_root=curator.skills_root, overwrite=args.force
            )
            curator.mark_restored(restored)
            print(f"restored: {', '.join(restored)}")
        else:
            print(
                json.dumps(
                    {
                        "skillsRoot": str(curator.skills_root),
                        "usage": [vars(stats) for stats in usage.all_stats()],
                        "backups": [item.get("id") for item in curator.backup_manager.list()],
                    },
                    indent=2,
                )
            )
        return 0
    except (OSError, ValueError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        usage.close()


if __name__ == "__main__":
    raise SystemExit(main())

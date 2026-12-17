#!/usr/bin/env python3
"""Transactional update CLI for HEX file-bundle components.

The `hex update` command checks the cloud release manifest; this script is the
local engine that can actually apply, verify and roll back an update from a
source directory containing manifest.json and its artifacts.

    python scripts/hex_update.py plan
    python scripts/hex_update.py apply --dry-run
    python scripts/hex_update.py apply
    python scripts/hex_update.py verify <transaction-id>
    python scripts/hex_update.py rollback <transaction-id>
    python scripts/hex_update.py status
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from harness_core.updater import TransactionalUpdater, UpdateError


def _updater(args: argparse.Namespace) -> TransactionalUpdater:
    root = Path(args.root) if args.root else Path.home() / ".hex"
    source = Path(args.source) if args.source else root / "updates"
    state = Path(args.state_dir) if args.state_dir else root / "update_state"
    return TransactionalUpdater(root, source, state)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Plan, apply, verify or roll back HEX component updates.")
    parser.add_argument("command", choices=["plan", "apply", "verify", "rollback", "status"])
    parser.add_argument("transaction_id", nargs="?", help="Transaction id for verify/rollback")
    parser.add_argument("--root", help="Install root (default: ~/.hex)")
    parser.add_argument("--source", help="Directory with manifest.json and artifacts (default: <root>/updates)")
    parser.add_argument("--state-dir", help="State/journal directory (default: <root>/update_state)")
    parser.add_argument("--dry-run", action="store_true", help="Show what apply would do")
    parser.add_argument("--json", action="store_true", help="Emit JSON")
    args = parser.parse_args(argv)

    updater = _updater(args)
    try:
        if args.command == "plan":
            result = [
                {
                    "name": component.name,
                    "from": current.version if current else None,
                    "to": component.version,
                }
                for component, current in updater.plan()
            ]
        elif args.command == "apply":
            result = updater.apply(dry_run=args.dry_run)
        elif args.command == "verify":
            if not args.transaction_id:
                parser.error("verify requires a transaction id")
            result = updater.verify(args.transaction_id)
        elif args.command == "rollback":
            if not args.transaction_id:
                parser.error("rollback requires a transaction id")
            result = updater.rollback(args.transaction_id)
        else:
            result = updater.status()
    except UpdateError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json or not isinstance(result, list):
        print(json.dumps(result, indent=2))
    else:
        for item in result:
            print(f"{item['name']}: {item['from']} -> {item['to']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

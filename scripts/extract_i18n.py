#!/usr/bin/env python3
"""Report i18n keys used by the source and missing from the English catalog.

    python scripts/extract_i18n.py
    python scripts/extract_i18n.py --json
    python scripts/extract_i18n.py --check   # exit 1 when a used key is missing
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "harness_core" / "locales" / "en.json"
SCAN_DIRS = (
    "agent",
    "capabilities",
    "cloud",
    "cognition",
    "gateways",
    "harness_core",
    "hex_cli",
    "hex_platform",
    "lsp",
    "models",
    "providers",
    "runtime",
    "skill_engine",
    "storage",
    "tools",
)
TRANSLATOR_NAMES = frozenset({"t", "_t", "_i18n_t"})


def used_keys(scan_dirs: tuple[str, ...] | None = None, root: Path | None = None) -> set[str]:
    """Collect literal keys passed to the translator from the first-party source."""
    keys: set[str] = set()
    for directory in scan_dirs or SCAN_DIRS:
        base = (root or ROOT) / directory
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not node.args:
                    continue
                name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                if name not in TRANSLATOR_NAMES:
                    continue
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    keys.add(first.value)
    return keys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report i18n key usage against the en catalog.")
    parser.add_argument("--json", action="store_true", help="Emit JSON")
    parser.add_argument("--check", action="store_true", help="Exit 1 when a used key is missing")
    args = parser.parse_args(argv)

    catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
    used = used_keys()
    missing = sorted(used - set(catalog))
    unused = sorted(set(catalog) - used)

    if args.json:
        print(json.dumps({"used": len(used), "catalog": len(catalog), "missing": missing, "unused": unused}, indent=2))
    else:
        print(f"used keys: {len(used)}  catalog keys: {len(catalog)}")
        for key in missing:
            print(f"missing from en.json: {key}")
        for key in unused:
            print(f"unused in source: {key}")
    return 1 if (args.check and missing) else 0


if __name__ == "__main__":
    sys.exit(main())

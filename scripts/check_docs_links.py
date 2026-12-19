#!/usr/bin/env python3
"""Check relative Markdown links in the documentation.

    python scripts/check_docs_links.py
    python scripts/check_docs_links.py --json

By default a link must resolve on disk. With the docs directory set (the
default), links inside ``docs/`` must also stay inside it, because MkDocs
cannot serve targets outside its ``docs_dir``.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
SKIP_PREFIXES = ("http://", "https://", "mailto:", "tel:", "#")
SKIP_DIRS = frozenset({"node_modules", ".venv", "site", "__pycache__", ".git"})


def iter_markdown(root: Path):
    for path in sorted(root.rglob("*.md")):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        yield path


def links_in(path: Path) -> list[tuple[int, str]]:
    """Relative link targets per line, ignoring fenced code blocks."""
    links: list[tuple[int, str]] = []
    in_fence = False
    text = path.read_text(encoding="utf-8", errors="replace")
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for match in LINK_RE.finditer(line):
            links.append((lineno, match.group(1)))
    return links


def check(paths: list[Path], docs_dir: Path | None = None) -> list[str]:
    problems: list[str] = []
    for path in paths:
        resolved_path = path.resolve()
        for lineno, target in links_in(path):
            if target.startswith(SKIP_PREFIXES):
                continue
            clean = target.split("#", 1)[0]
            if not clean:
                continue
            resolved = (path.parent / clean).resolve()
            try:
                location = f"{path.relative_to(ROOT)}:{lineno}"
            except ValueError:
                location = f"{path}:{lineno}"
            if not resolved.exists():
                problems.append(f"{location}: broken link {target!r}")
                continue
            if (
                docs_dir is not None
                and resolved_path.is_relative_to(docs_dir)
                and not resolved.is_relative_to(docs_dir)
            ):
                problems.append(f"{location}: link leaves the MkDocs docs dir: {target!r}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check relative Markdown links in the docs.")
    parser.add_argument("--json", action="store_true", help="Emit JSON")
    parser.add_argument("--docs-dir", default="docs", help="Docs root for the MkDocs containment check")
    parser.add_argument("--no-containment", action="store_true", help="Only check that links resolve")
    args = parser.parse_args(argv)

    docs_dir = None if args.no_containment else (ROOT / args.docs_dir).resolve()
    paths = list(iter_markdown(ROOT / "docs")) + [ROOT / "README.md"]
    problems = check(paths, docs_dir)

    if args.json:
        print(json.dumps({"ok": not problems, "problems": problems}, indent=2))
    else:
        for problem in problems:
            print(problem)
        print(f"docs links: {'ok' if not problems else f'{len(problems)} problem(s)'}")
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Plugin boundary lint for HEX.

Two directions are checked with AST analysis:

1. Core -> plugin: first-party source must never import plugin namespaces
   (``hex_plugin*``, ``hex_provider_plugin*``, ``harness_core.extensions.plugins*``).
2. Plugin -> core: plugin code may only import the public plugin API surface;
   any other ``harness_core`` import is a violation.

Usage:
    python scripts/boundary_lint.py
    python scripts/boundary_lint.py --plugin-root ~/.hex/extensions/acme
    python scripts/boundary_lint.py --json
"""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
from typing import Iterator

CORE_DIRS = (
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

PLUGIN_NAMESPACE_PREFIXES = (
    "hex_plugin",
    "hex_provider_plugin",
    "harness_core.extensions.plugins",
)

PUBLIC_PLUGIN_API = frozenset(
    {
        "harness_core.extensions.plugin_api",
        "harness_core.extensions.manifest",
        "harness_core.extensions.catalog",
        "harness_core.providers.profile",
        "harness_core.providers.registry",
    }
)


def _iter_python(root: Path) -> Iterator[Path]:
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        yield path


def _parse(path: Path) -> ast.AST | None:
    try:
        return ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
    except SyntaxError:
        return None


def _imported_modules(tree: ast.AST) -> Iterator[tuple[int, str]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative import inside the plugin package
                continue
            if node.module:
                yield node.lineno, node.module


def _matches(module: str, prefixes: frozenset[str] | tuple[str, ...]) -> bool:
    return any(module == prefix or module.startswith(prefix + ".") for prefix in prefixes)


def _is_plugin_namespace(module: str) -> bool:
    """Plugin namespaces use both dot and underscore suffixes (hex_plugin_foo)."""
    return any(
        module == prefix or module.startswith(prefix + ".") or module.startswith(prefix + "_")
        for prefix in PLUGIN_NAMESPACE_PREFIXES
    )


def lint_core(repo_root: Path) -> list[str]:
    """Return violations where first-party core imports a plugin namespace."""
    violations: list[str] = []
    for directory in CORE_DIRS:
        base = repo_root / directory
        if not base.is_dir():
            continue
        for path in _iter_python(base):
            tree = _parse(path)
            if tree is None:
                violations.append(f"{path.relative_to(repo_root)}: cannot parse")
                continue
            for lineno, module in _imported_modules(tree):
                if _is_plugin_namespace(module):
                    violations.append(
                        f"{path.relative_to(repo_root)}:{lineno}: core imports plugin namespace '{module}'"
                    )
    return violations


def lint_plugin(plugin_root: Path) -> list[str]:
    """Return violations where a plugin imports a private core module."""
    violations: list[str] = []
    for path in _iter_python(plugin_root):
        tree = _parse(path)
        if tree is None:
            violations.append(f"{path.relative_to(plugin_root)}: cannot parse")
            continue
        for lineno, module in _imported_modules(tree):
            if not module.startswith("harness_core"):
                continue
            if _matches(module, PUBLIC_PLUGIN_API):
                continue
            violations.append(
                f"{path.relative_to(plugin_root)}:{lineno}: plugin imports private core module '{module}'"
            )
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lint the HEX plugin boundary in both directions.")
    parser.add_argument(
        "--repo-root",
        default=str(Path(__file__).resolve().parent.parent),
        help="HEX checkout to scan for core -> plugin imports",
    )
    parser.add_argument(
        "--plugin-root",
        action="append",
        default=[],
        help="Plugin directory to scan for plugin -> core imports (repeatable)",
    )
    parser.add_argument("--json", action="store_true", help="Emit a JSON summary")
    args = parser.parse_args(argv)

    violations = lint_core(Path(args.repo_root))
    for plugin_root in args.plugin_root:
        violations.extend(lint_plugin(Path(plugin_root)))

    if args.json:
        print(json.dumps({"ok": not violations, "violations": violations}, indent=2))
    else:
        for violation in violations:
            print(violation)
        print(f"boundary lint: {'ok' if not violations else f'{len(violations)} violation(s)'}")
    return 0 if not violations else 1


if __name__ == "__main__":
    raise SystemExit(main())

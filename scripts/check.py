#!/usr/bin/env python3
"""Offline-capable code-health ratchet and lint gate for HEX Harness."""

from __future__ import annotations

import argparse
import ast
import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_FILE_LINES = 2000
MAX_FUNC_LINES = 300
EXCLUDED_DIRS = frozenset({
    "benchmarks",
    "vendor",
    ".venv",
    "venv",
    ".hex",
    ".harness_data",
    ".freebuff",
    "tests",
    "migrations",
    "optional-skills",
    "data",
    "build",
    "dist",
    "target",
    ".git",
    "__pycache__",
})


@dataclass(frozen=True)
class Finding:
    rule: str
    path: str
    line: int
    message: str


def _iter_source_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(repo_root.rglob("*.py")):
        rel = path.relative_to(repo_root)
        if any(part in EXCLUDED_DIRS or part.startswith(".") for part in rel.parts):
            continue
        files.append(path)
    return files


def scan_repo(repo_root: Path) -> dict[str, Any]:
    """Collect structural and AST metrics across source Python files."""
    file_caps: dict[str, int] = {}
    func_caps: dict[str, int] = {}
    silent_pass_caps: dict[str, int] = {}
    subproc_no_timeout_caps: dict[str, int] = {}
    bare_excepts: list[Finding] = []
    urlopen_no_timeouts: list[Finding] = []
    syntax_errors: list[Finding] = []

    for path in _iter_source_files(repo_root):
        rel_str = path.relative_to(repo_root).as_posix()
        src = path.read_text(encoding="utf-8", errors="replace")
        line_count = len(src.splitlines())
        if line_count > MAX_FILE_LINES:
            file_caps[rel_str] = line_count

        try:
            tree = ast.parse(src, filename=rel_str)
        except SyntaxError as exc:
            syntax_errors.append(Finding("SYNTAX", rel_str, exc.lineno or 1, str(exc)))
            continue

        silent_count = 0
        subproc_count = 0
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.end_lineno:
                length = node.end_lineno - node.lineno + 1
                if length > MAX_FUNC_LINES:
                    func_caps[f"{rel_str}::{node.name}"] = length
            elif isinstance(node, ast.ExceptHandler):
                if node.type is None:
                    bare_excepts.append(
                        Finding("BARE_EXCEPT", rel_str, node.lineno, "Use an explicit exception type")
                    )
                if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                    silent_count += 1
            elif isinstance(node, ast.Call):
                fn = node.func
                if (
                    isinstance(fn, ast.Attribute)
                    and fn.attr == "urlopen"
                    and not any(k.arg == "timeout" for k in node.keywords)
                ):
                    urlopen_no_timeouts.append(
                        Finding("URLOPEN_TIMEOUT", rel_str, node.lineno, "Pass timeout= to urlopen()")
                    )
                elif (
                    isinstance(fn, ast.Attribute)
                    and isinstance(fn.value, ast.Name)
                    and fn.value.id == "subprocess"
                    and fn.attr == "run"
                    and not any(k.arg == "timeout" for k in node.keywords)
                ):
                    subproc_count += 1

        if silent_count:
            silent_pass_caps[rel_str] = silent_count
        if subproc_count:
            subproc_no_timeout_caps[rel_str] = subproc_count

    return {
        "max_file_lines": MAX_FILE_LINES,
        "max_func_lines": MAX_FUNC_LINES,
        "file_caps": dict(sorted(file_caps.items())),
        "func_caps": dict(sorted(func_caps.items())),
        "silent_pass_caps": dict(sorted(silent_pass_caps.items())),
        "subproc_no_timeout_caps": dict(sorted(subproc_no_timeout_caps.items())),
        "_immediate": syntax_errors + bare_excepts + urlopen_no_timeouts,
    }


def check_repo(repo_root: Path, baseline: dict[str, Any]) -> list[Finding]:
    """Compare live source metrics against the non-regression baseline."""
    scanned = scan_repo(repo_root)
    findings: list[Finding] = list(scanned["_immediate"])

    base_files: dict[str, int] = baseline.get("file_caps") or {}
    for rel_str, lines in scanned["file_caps"].items():
        cap = int(base_files.get(rel_str, MAX_FILE_LINES))
        if lines > cap:
            findings.append(
                Finding(
                    "FILE_LINES",
                    rel_str,
                    lines,
                    f"{lines} lines exceeds cap {cap} (max {MAX_FILE_LINES} for new/refactored files)",
                )
            )

    base_funcs: dict[str, int] = baseline.get("func_caps") or {}
    for key, length in scanned["func_caps"].items():
        cap = int(base_funcs.get(key, MAX_FUNC_LINES))
        if length > cap:
            rel_str, func_name = key.split("::", 1)
            findings.append(
                Finding(
                    "FUNC_LINES",
                    rel_str,
                    length,
                    f"{func_name} is {length} lines (cap {cap}, target <= {MAX_FUNC_LINES})",
                )
            )

    base_silent: dict[str, int] = baseline.get("silent_pass_caps") or {}
    for rel_str, count in scanned["silent_pass_caps"].items():
        cap = int(base_silent.get(rel_str, 0))
        if count > cap:
            findings.append(
                Finding(
                    "SILENT_EXCEPT_PASS",
                    rel_str,
                    0,
                    f"{count} `except: pass` blocks exceeds baseline cap {cap}",
                )
            )

    base_subproc: dict[str, int] = baseline.get("subproc_no_timeout_caps") or {}
    for rel_str, count in scanned["subproc_no_timeout_caps"].items():
        cap = int(base_subproc.get(rel_str, 0))
        if count > cap:
            findings.append(
                Finding(
                    "SUBPROCESS_TIMEOUT",
                    rel_str,
                    0,
                    f"{count} `subprocess.run` calls without timeout= exceeds baseline cap {cap}",
                )
            )

    return findings


def run_ruff(repo_root: Path, *, require: bool = False) -> tuple[int, str]:
    ruff_bin = shutil.which("ruff")
    if not ruff_bin:
        cand = Path(sys.executable).parent / "ruff"
        if cand.is_file():
            ruff_bin = str(cand)
    if not ruff_bin:
        return (1 if require else 0), "ruff not installed; skipped ruff pass"
    proc = subprocess.run(
        [ruff_bin, "check", "--select", "E722,S113", "."],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=120,
    )
    output = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, output.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="HEX code-health ratchet & lint gate")
    parser.add_argument("--repo-root", default=None, help="Repository root to inspect")
    parser.add_argument("--baseline", default=None, help="Baseline JSON path")
    parser.add_argument("--write-baseline", action="store_true", help="Write baseline JSON and exit")
    parser.add_argument("--with-ruff", action="store_true", help="Run ruff if available")
    parser.add_argument("--require-ruff", action="store_true", help="Fail if ruff is missing or fails")
    parser.add_argument("--json", action="store_true", help="Emit JSON summary")
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root).resolve() if args.repo_root else Path(__file__).resolve().parent.parent
    baseline_path = (
        Path(args.baseline).resolve()
        if args.baseline
        else repo_root / "scripts" / "code_health_baseline.json"
    )

    if args.write_baseline:
        data = scan_repo(repo_root)
        data.pop("_immediate", None)
        baseline_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"Wrote baseline to {baseline_path}")
        return 0

    baseline = json.loads(baseline_path.read_text(encoding="utf-8")) if baseline_path.is_file() else {}
    findings = check_repo(repo_root, baseline)

    ruff_rc = 0
    ruff_out = ""
    if args.with_ruff or args.require_ruff:
        ruff_rc, ruff_out = run_ruff(repo_root, require=args.require_ruff)

    if args.json:
        print(
            json.dumps(
                {
                    "ok": not findings and ruff_rc == 0,
                    "findings": [
                        {"rule": f.rule, "path": f.path, "line": f.line, "message": f.message}
                        for f in findings
                    ],
                    "ruff_rc": ruff_rc,
                    "ruff_output": ruff_out,
                },
                indent=2,
            )
        )
    else:
        for f in findings:
            loc = f"{f.path}:{f.line}" if f.line else f.path
            print(f"[{f.rule}] {loc}: {f.message}", file=sys.stderr)
        if ruff_out:
            print(ruff_out, file=sys.stderr if ruff_rc else sys.stdout)

    return 0 if (not findings and ruff_rc == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())

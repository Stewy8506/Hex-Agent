#!/usr/bin/env python3
"""Per-file isolated pytest runner for HEX.

Each test file runs in its own fresh ``python -m pytest <file>`` subprocess so
module-level state cannot leak between files. The runner adds parallelism, a
per-file timeout with process-group kill, optional retries, deterministic
environment variables, sharding for CI, and a machine-readable summary.

Usage:
    python scripts/run_tests.py                     # run tests/ with 4 workers
    python scripts/run_tests.py tests/core -j 8     # a subtree with 8 workers
    python scripts/run_tests.py tests -j 4 --shard 1/2
    python scripts/run_tests.py tests/core/test_react_loop.py -k retry
    python scripts/run_tests.py tests -- --tb=short -x   # flags after -- go to pytest
    python scripts/run_tests.py tests --json > summary.json
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class FileResult:
    """Outcome of running one test file."""

    path: str
    status: str  # PASS, FAIL, TIMEOUT, SKIP, ERROR
    returncode: int | None
    duration_s: float
    detail: str = ""


def discover_test_files(paths: list[str]) -> list[Path]:
    """Expand directories into ``test_*.py`` files, keeping explicit files."""
    files: list[Path] = []
    for raw in paths:
        candidate = Path(raw)
        if candidate.is_file():
            if candidate.suffix == ".py":
                files.append(candidate)
            continue
        if candidate.is_dir():
            files.extend(sorted(candidate.rglob("test_*.py")))
            continue
        raise FileNotFoundError(f"No such test path: {raw}")
    return files


def select_shard(files: list[Path], shard: str | None) -> list[Path]:
    """Return one deterministic slice ``I/N`` of *files* for CI sharding."""
    if not shard:
        return files
    try:
        index_str, total_str = shard.split("/", 1)
        index, total = int(index_str), int(total_str)
    except ValueError as exc:
        raise ValueError(f"Invalid --shard {shard!r}; expected I/N") from exc
    if total < 1 or not 1 <= index <= total:
        raise ValueError(f"Invalid --shard {shard!r}; expected 1 <= I <= N")
    return files[index - 1 :: total]


def _tail(text: str, limit: int = 4000) -> str:
    text = (text or "").strip()
    return text[-limit:] if len(text) > limit else text


def _child_env() -> dict[str, str]:
    """Deterministic child environment (mirrors CI expectations)."""
    env = dict(os.environ)
    env.update(
        {
            "TZ": "UTC",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONHASHSEED": "0",
            "HEX_TESTING": "1",
        }
    )
    return env


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill the child and everything it spawned."""
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except ProcessLookupError:
            return
    proc.kill()


def run_test_file(
    path: Path,
    passthrough: list[str] | None = None,
    timeout: float = 300.0,
    retries: int = 0,
) -> FileResult:
    """Run one test file in a fresh subprocess and classify the outcome."""
    cmd = [sys.executable, "-m", "pytest", str(path), *(passthrough or [])]
    attempts = max(0, retries) + 1
    last = FileResult(str(path), "ERROR", None, 0.0, "no attempt ran")
    for attempt in range(attempts):
        started = time.monotonic()
        proc = subprocess.Popen(
            cmd,
            cwd=str(REPO_ROOT),
            env=_child_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        try:
            output, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            output, _ = proc.communicate()
            last = FileResult(
                str(path),
                "TIMEOUT",
                None,
                time.monotonic() - started,
                _tail(output),
            )
            return last
        duration = time.monotonic() - started
        returncode = proc.returncode
        if returncode == 0:
            return FileResult(str(path), "PASS", 0, duration)
        if returncode == 5:  # pytest: no tests collected
            return FileResult(str(path), "SKIP", 5, duration)
        last = FileResult(str(path), "FAIL", returncode, duration, _tail(output))
        if attempt + 1 < attempts:
            continue
    return last


def _print_summary(results: list[FileResult], total_duration: float) -> None:
    counts = Counter(result.status for result in results)
    print("\n=== summary ===")
    print(f"files: {len(results)}  " + "  ".join(f"{status}: {counts[status]}" for status in sorted(counts)))
    print(f"duration: {total_duration:.1f}s")
    failures = [result for result in results if result.status in ("FAIL", "TIMEOUT", "ERROR")]
    if failures:
        print("\n=== failed files ===")
        for result in failures:
            print(f"\n--- {result.path} ({result.status}, rc={result.returncode}) ---")
            if result.detail:
                print(result.detail)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    passthrough: list[str] = []
    if "--" in argv:
        split = argv.index("--")
        argv, passthrough = argv[:split], argv[split + 1 :]

    parser = argparse.ArgumentParser(
        description="Run each HEX test file in an isolated pytest subprocess.",
        epilog="Anything after -- is passed to every pytest invocation.",
    )
    parser.add_argument("paths", nargs="*", default=["tests"], help="Test files or directories (default: tests)")
    parser.add_argument("-j", "--jobs", type=int, default=min(4, os.cpu_count() or 1), help="Parallel workers")
    parser.add_argument("--timeout", type=float, default=300.0, help="Per-file timeout in seconds")
    parser.add_argument("--retries", type=int, default=0, help="Retries for failing (not timed-out) files")
    parser.add_argument("--shard", default=None, metavar="I/N", help="Run only shard I of N")
    parser.add_argument("--json", action="store_true", help="Emit a JSON summary on stdout")
    args = parser.parse_args(argv)

    try:
        files = select_shard(discover_test_files(args.paths or ["tests"]), args.shard)
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not files:
        print("error: no test files found", file=sys.stderr)
        return 2

    started = time.monotonic()
    results: list[FileResult] = []
    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        futures = {pool.submit(run_test_file, path, passthrough, args.timeout, args.retries): path for path in files}
        for future in as_completed(futures):
            result = future.result()
            results.append(result)
            if not args.json:
                print(f"{result.status:7s} {result.duration_s:7.2f}s  {result.path}", flush=True)
    total_duration = time.monotonic() - started

    order = {str(path): index for index, path in enumerate(files)}
    results.sort(key=lambda result: order.get(result.path, 0))
    failures = [result for result in results if result.status in ("FAIL", "TIMEOUT", "ERROR")]

    if args.json:
        counts = Counter(result.status for result in results)
        print(
            json.dumps(
                {
                    "ok": not failures,
                    "duration_s": round(total_duration, 3),
                    "counts": dict(sorted(counts.items())),
                    "results": [asdict(result) for result in results],
                },
                indent=2,
            )
        )
    else:
        _print_summary(results, total_duration)

    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())

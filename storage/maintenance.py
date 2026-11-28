"""Safe disk inspection and derived build-artifact cleanup for HEX."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from harness_core.storage.gc import _get_dir_size_bytes, format_bytes

_BUILD_PROCESS_NAMES = ("cargo", "rustc", "pytest", "mypy", "ruff", "npm", "pnpm", "yarn", "bun")


def _count_files(dir_path: Path) -> int:
    total = 0
    try:
        for _, _, files in os.walk(dir_path, followlinks=False):
            total += len(files)
    except (OSError, PermissionError):
        pass
    return total


def _file_size_or_zero(path: Path) -> int:
    try:
        return path.stat().st_size if path.is_file() else 0
    except OSError:
        return 0


def _git_tracked_count(workspace_root: Path, rel_path: str) -> int:
    if not (workspace_root / ".git").exists():
        return 0
    try:
        proc = subprocess.run(
            ["git", "-C", str(workspace_root), "ls-files", "--", rel_path],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if proc.returncode != 0:
            return 0
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        return len(lines)
    except Exception:
        return 0


def _matching_build_processes(workspace_root: Path, cache_path: Path) -> list[str]:
    """Return active build processes referencing this workspace or cache path."""
    if os.name == "nt":
        return []
    ws_str = str(workspace_root)
    cache_str = str(cache_path)
    matches: list[str] = []
    try:
        proc = subprocess.run(
            ["ps", "-eo", "pid,args"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if proc.returncode != 0:
            return []
        for raw_line in proc.stdout.splitlines()[1:]:
            line = raw_line.strip()
            if not line:
                continue
            low = line.lower()
            if "rust-analyzer" in low:
                continue
            if not any(tok in low for tok in _BUILD_PROCESS_NAMES):
                continue
            if ws_str in line or cache_str in line:
                matches.append(line[:120])
    except Exception:
        return []
    return matches


def _discover_build_caches(workspace_root: Path, max_depth: int = 2) -> list[dict[str, Any]]:
    """Find safe derived build/cache directories within *workspace_root*."""
    root = workspace_root.resolve()
    if not root.is_dir():
        return []

    candidates: list[tuple[Path, str, str]] = []
    skip_walk = {".git", ".hex", "node_modules", ".venv", "venv", "target", ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", ".next"}

    def _walk(current: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            entries = sorted(os.scandir(current), key=lambda e: e.name)
        except (OSError, PermissionError):
            return

        names = {e.name for e in entries}
        # Cargo target/
        if "target" in names and "Cargo.toml" in names:
            p = current / "target"
            if p.is_dir() and not p.is_symlink():
                rel = p.relative_to(root).as_posix()
                candidates.append((p, "cargo_target", f"Cargo build target ({rel}/)"))
        # Python caches
        for py_cache, label in (
            (".pytest_cache", "Pytest cache"),
            (".mypy_cache", "Mypy cache"),
            (".ruff_cache", "Ruff cache"),
        ):
            if py_cache in names:
                p = current / py_cache
                if p.is_dir() and not p.is_symlink():
                    rel = p.relative_to(root).as_posix()
                    candidates.append((p, "python_cache", f"{label} ({rel}/)"))
        # Node/web build outputs next to package.json
        if "package.json" in names:
            for node_dir in (".next", "dist"):
                if node_dir in names:
                    p = current / node_dir
                    if p.is_dir() and not p.is_symlink():
                        rel = p.relative_to(root).as_posix()
                        candidates.append((p, "node_build", f"Node build output ({rel}/)"))

        if depth < max_depth:
            for entry in entries:
                if entry.name in skip_walk or entry.name.startswith("."):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    _walk(Path(entry.path), depth + 1)

    _walk(root, 0)

    out: list[dict[str, Any]] = []
    seen_paths: set[Path] = set()
    for path, kind, label in candidates:
        resolved = path.resolve()
        if resolved in seen_paths or not resolved.is_relative_to(root):
            continue
        seen_paths.add(resolved)
        rel = path.relative_to(root).as_posix()
        byte_size = _get_dir_size_bytes(resolved)
        tracked = _git_tracked_count(root, rel)
        active_procs = _matching_build_processes(root, resolved)
        out.append({
            "id": rel,
            "label": label,
            "kind": kind,
            "path": str(resolved),
            "bytes": byte_size,
            "sizeHuman": format_bytes(byte_size),
            "gitTrackedFiles": tracked,
            "safeToClean": tracked == 0 and len(active_procs) == 0,
            "activeProcesses": active_procs,
        })
    out.sort(key=lambda item: (-int(item["bytes"]), item["id"]))
    return out


def inspect_storage_and_caches(
    data_dir: Path,
    workspace_root: Path,
    *,
    max_depth: int = 2,
) -> dict[str, Any]:
    """Inspect `.hex/data` storage footprint, free disk space, and project build caches."""
    t0 = time.perf_counter()
    data_root = Path(data_dir).resolve()
    ws_root = Path(workspace_root).resolve()

    ledger_bytes = (
        _file_size_or_zero(data_root / "ledger.db")
        + _file_size_or_zero(data_root / "ledger.db-wal")
        + _file_size_or_zero(data_root / "ledger.db-shm")
    )
    workspaces_bytes = _get_dir_size_bytes(data_root / "active_workspaces")
    snapshots_bytes = _get_dir_size_bytes(data_root / "cow_snapshots")
    cas_bytes = _get_dir_size_bytes(data_root / "cas") + _get_dir_size_bytes(data_root / "cas_artifacts")
    sessions_bytes = _get_dir_size_bytes(data_root / "acp_sessions")
    total_hex_bytes = ledger_bytes + workspaces_bytes + snapshots_bytes + cas_bytes + sessions_bytes

    anchor = ws_root if ws_root.exists() else (data_root if data_root.exists() else Path.home())
    usage = shutil.disk_usage(anchor)

    caches = _discover_build_caches(ws_root, max_depth=max_depth)
    total_cache_bytes = sum(int(item["bytes"]) for item in caches)

    return {
        "dataDir": str(data_root),
        "workspaceRoot": str(ws_root),
        "ledgerDbBytes": ledger_bytes,
        "workspacesBytes": workspaces_bytes,
        "snapshotsBytes": snapshots_bytes,
        "casBytes": cas_bytes,
        "sessionsBytes": sessions_bytes,
        "totalHexBytes": total_hex_bytes,
        "totalHexHuman": format_bytes(total_hex_bytes),
        "diskFreeBytes": int(usage.free),
        "diskFreeHuman": format_bytes(int(usage.free)),
        "diskTotalBytes": int(usage.total),
        "buildCaches": caches,
        "totalBuildCacheBytes": total_cache_bytes,
        "totalBuildCacheHuman": format_bytes(total_cache_bytes),
        "durationMs": int((time.perf_counter() - t0) * 1000),
    }


def clean_build_artifacts(
    workspace_root: Path,
    *,
    targets: list[str] | None = None,
    dry_run: bool = True,
    force: bool = False,
) -> dict[str, Any]:
    """Safely remove whitelisted derived build/cache directories in *workspace_root*."""
    t0 = time.perf_counter()
    ws_root = Path(workspace_root).resolve()
    caches = _discover_build_caches(ws_root)

    by_key: dict[str, dict[str, Any]] = {}
    for item in caches:
        by_key[item["id"]] = item
        by_key[item["path"]] = item

    selected: list[dict[str, Any]] = []
    errors: list[str] = []
    warnings: list[str] = []

    if targets:
        seen_ids: set[str] = set()
        for raw in targets:
            norm = str(raw).strip().rstrip("/")
            if not norm:
                continue
            match = by_key.get(norm)
            if match is None:
                errors.append(f"Refusing target '{raw}': not a recognized derived build cache in {ws_root}")
                continue
            if match["id"] not in seen_ids:
                seen_ids.add(match["id"])
                selected.append(match)
    else:
        selected = list(caches)

    anchor = ws_root if ws_root.exists() else Path.home()
    free_before = int(shutil.disk_usage(anchor).free)

    cleaned: list[str] = []
    files_removed = 0
    logical_bytes = 0

    for item in selected:
        target_path = Path(item["path"]).resolve()
        if not target_path.is_relative_to(ws_root) or target_path == ws_root:
            errors.append(f"Refusing target '{item['id']}': outside workspace boundary")
            continue
        tracked = int(item.get("gitTrackedFiles", 0))
        if tracked > 0:
            errors.append(f"Refusing to remove {item['id']}/: contains {tracked} git-tracked file(s)")
            continue
        active = item.get("activeProcesses") or []
        if active and not force:
            errors.append(f"Skipping {item['id']}/: active build process detected ({active[0]})")
            continue
        if active and force:
            warnings.append(f"Cleaned {item['id']}/ while active process detected ({active[0]})")

        f_count = _count_files(target_path)
        item_bytes = int(item["bytes"])
        if dry_run:
            cleaned.append(item["id"])
            files_removed += f_count
            logical_bytes += item_bytes
        else:
            try:
                shutil.rmtree(target_path)
                cleaned.append(item["id"])
                files_removed += f_count
                logical_bytes += item_bytes
            except Exception as exc:
                errors.append(f"Failed removing {item['id']}/: {exc}")

    free_after = int(shutil.disk_usage(anchor).free)
    physical_reclaimed = max(0, free_after - free_before) if not dry_run else 0

    return {
        "dryRun": dry_run,
        "targetsCleaned": cleaned,
        "filesRemoved": files_removed,
        "logicalBytesReclaimed": logical_bytes,
        "logicalReclaimedHuman": format_bytes(logical_bytes),
        "physicalBytesReclaimed": physical_reclaimed,
        "physicalReclaimedHuman": format_bytes(physical_reclaimed),
        "diskFreeAfterBytes": free_after,
        "diskFreeAfterHuman": format_bytes(free_after),
        "warnings": warnings,
        "errors": errors,
        "durationMs": int((time.perf_counter() - t0) * 1000),
    }

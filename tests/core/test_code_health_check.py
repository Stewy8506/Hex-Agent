"""Regression tests for scripts/check.py code-health ratchet and AST guards."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.check import check_repo, main, scan_repo


def test_real_repository_passes_code_health_ratchet() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    assert main(["--repo-root", str(repo_root)]) == 0


def test_ratchet_blocks_unlisted_large_files_bare_excepts_timeouts_and_silent_passes(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "good.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    baseline = scan_repo(tmp_path)
    baseline.pop("_immediate", None)
    assert check_repo(tmp_path, baseline) == []

    # 1. Bare except is forbidden everywhere.
    (tmp_path / "pkg" / "bad_except.py").write_text(
        "def f():\n    try:\n        return 1\n    except:\n        return 2\n",
        encoding="utf-8",
    )
    rules = {f.rule for f in check_repo(tmp_path, baseline)}
    assert "BARE_EXCEPT" in rules
    (tmp_path / "pkg" / "bad_except.py").unlink()

    # 2. urlopen without timeout is forbidden everywhere.
    (tmp_path / "pkg" / "bad_http.py").write_text(
        "import urllib.request\ndef f():\n    return urllib.request.urlopen('https://example.invalid')\n",
        encoding="utf-8",
    )
    rules = {f.rule for f in check_repo(tmp_path, baseline)}
    assert "URLOPEN_TIMEOUT" in rules
    (tmp_path / "pkg" / "bad_http.py").unlink()

    # 3. New except: pass above cap (0 for unlisted file) is rejected.
    (tmp_path / "pkg" / "bad_silent.py").write_text(
        "def f():\n    try:\n        return 1\n    except ValueError:\n        pass\n",
        encoding="utf-8",
    )
    rules = {f.rule for f in check_repo(tmp_path, baseline)}
    assert "SILENT_EXCEPT_PASS" in rules
    (tmp_path / "pkg" / "bad_silent.py").unlink()

    # 4. File > 2000 lines and function > 300 lines are rejected.
    body = "def giant():\n" + "".join("    x = 1\n" for _ in range(305)) + "    return x\n"
    pad = "".join(f"CONST_{i} = {i}\n" for i in range(1750))
    (tmp_path / "pkg" / "too_big.py").write_text(body + pad, encoding="utf-8")
    findings = check_repo(tmp_path, baseline)
    rules = {f.rule for f in findings}
    assert {"FILE_LINES", "FUNC_LINES"} <= rules
    assert json.dumps([f.rule for f in findings])

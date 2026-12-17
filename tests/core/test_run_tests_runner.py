"""Behaviour tests for the isolated per-file runner in scripts/run_tests.py."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from scripts.run_tests import discover_test_files, main, run_test_file, select_shard


def _write(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def test_discover_expands_directories_and_keeps_explicit_files(tmp_path: Path) -> None:
    a = _write(tmp_path / "pkg" / "test_a.py", "def test_a():\n    assert True\n")
    b = _write(tmp_path / "pkg" / "nested" / "test_b.py", "def test_b():\n    assert True\n")
    _write(tmp_path / "pkg" / "helper.py", "x = 1\n")
    found = discover_test_files([str(tmp_path / "pkg"), str(a)])
    assert set(found) == {a, b}


def test_discover_rejects_missing_path(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        discover_test_files([str(tmp_path / "nope")])


def test_select_shard_partitions_without_overlap() -> None:
    files = [Path(f"test_{i}.py") for i in range(7)]
    shards = [select_shard(files, f"{i}/3") for i in (1, 2, 3)]
    assert [len(shard) for shard in shards] == [3, 2, 2]
    flattened = [item for shard in shards for item in shard]
    assert sorted(flattened) == sorted(files)
    assert len(set(flattened)) == len(files)
    assert select_shard(files, None) == files


def test_select_shard_rejects_bad_spec() -> None:
    with pytest.raises(ValueError):
        select_shard([Path("a.py")], "0/2")
    with pytest.raises(ValueError):
        select_shard([Path("a.py")], "x")


def test_run_test_file_passes(tmp_path: Path) -> None:
    target = _write(tmp_path / "test_ok.py", "def test_ok():\n    assert True\n")
    result = run_test_file(target, timeout=60)
    assert result.status == "PASS"
    assert result.returncode == 0


def test_run_test_file_fails_and_reports_output(tmp_path: Path) -> None:
    target = _write(tmp_path / "test_bad.py", "def test_bad():\n    assert False, 'boom-marker'\n")
    result = run_test_file(target, timeout=60)
    assert result.status == "FAIL"
    assert result.returncode not in (0, 5)
    assert "boom-marker" in result.detail


def test_run_test_file_retries_flaky_file(tmp_path: Path) -> None:
    counter = tmp_path / "attempts"
    target = _write(
        tmp_path / "test_flaky.py",
        f"""\
from pathlib import Path

_COUNTER = Path({str(counter)!r})
_ATTEMPT = int(_COUNTER.read_text()) if _COUNTER.exists() else 0
_COUNTER.write_text(str(_ATTEMPT + 1))


def test_flaky():
    assert _ATTEMPT >= 1
""",
    )
    assert run_test_file(target, timeout=60).status == "FAIL"
    counter.unlink()
    assert run_test_file(target, timeout=60, retries=1).status == "PASS"


def test_run_test_file_times_out_and_kills(tmp_path: Path) -> None:
    target = _write(tmp_path / "test_slow.py", "import time\n\ndef test_slow():\n    time.sleep(30)\n")
    started = time.monotonic()
    result = run_test_file(target, timeout=1)
    assert result.status == "TIMEOUT"
    assert result.returncode is None
    assert time.monotonic() - started < 25


def test_main_json_summary_and_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(tmp_path / "test_ok.py", "def test_ok():\n    assert True\n")
    assert main([str(tmp_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["counts"] == {"PASS": 1}


def test_main_reports_failures(tmp_path: Path) -> None:
    _write(tmp_path / "test_bad.py", "def test_bad():\n    assert False\n")
    assert main([str(tmp_path), "--json"]) == 1


def test_main_passthrough_reaches_pytest(tmp_path: Path) -> None:
    _write(
        tmp_path / "test_selected.py",
        "def test_one():\n    assert True\n\ndef test_two():\n    assert False\n",
    )
    assert main([str(tmp_path), "--", "-k", "test_one"]) == 0

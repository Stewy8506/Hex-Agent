"""Tests for storage breakdown and safe build-artifact cleanup."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness_core.client.acp import ACPServer
from harness_core.storage.maintenance import clean_build_artifacts, inspect_storage_and_caches


class TestMaintenanceCleanup(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ws = self.root / "repo"
        self.ws.mkdir(parents=True)
        self.data_dir = self.ws / ".hex" / "data"
        self.data_dir.mkdir(parents=True)
        (self.data_dir / "ledger.db").write_bytes(b"sqlite-bytes" * 10)
        (self.data_dir / "cow_snapshots").mkdir()
        (self.data_dir / "cas").mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_inspect_and_clean_cargo_target_dry_run_and_execute(self) -> None:
        (self.ws / "Cargo.toml").write_text('[package]\nname = "demo"\nversion = "0.1.0"\n')
        target_dir = self.ws / "target" / "debug"
        target_dir.mkdir(parents=True)
        (target_dir / "artifact.bin").write_bytes(b"x" * 2048)

        info = inspect_storage_and_caches(self.data_dir, self.ws)
        self.assertGreaterEqual(info["ledgerDbBytes"], 120)
        self.assertEqual(len(info["buildCaches"]), 1)
        cache = info["buildCaches"][0]
        self.assertEqual(cache["id"], "target")
        self.assertEqual(cache["kind"], "cargo_target")
        self.assertEqual(cache["gitTrackedFiles"], 0)
        self.assertTrue(cache["safeToClean"])

        dry = clean_build_artifacts(self.ws, targets=["target"], dry_run=True)
        self.assertTrue(dry["dryRun"])
        self.assertEqual(dry["targetsCleaned"], ["target"])
        self.assertEqual(dry["filesRemoved"], 1)
        self.assertTrue((self.ws / "target").exists())

        executed = clean_build_artifacts(self.ws, targets=["target"], dry_run=False)
        self.assertFalse(executed["dryRun"])
        self.assertEqual(executed["targetsCleaned"], ["target"])
        self.assertEqual(executed["filesRemoved"], 1)
        self.assertEqual(executed["errors"], [])
        self.assertFalse((self.ws / "target").exists())

    def test_refuses_git_tracked_and_out_of_workspace_targets(self) -> None:
        subprocess.run(["git", "-C", str(self.ws), "init", "-q"], check=True)
        (self.ws / "Cargo.toml").write_text('[package]\nname = "demo"\n')
        (self.ws / "target").mkdir()
        tracked = self.ws / "target" / "keep.txt"
        tracked.write_text("tracked")
        subprocess.run(["git", "-C", str(self.ws), "add", "target/keep.txt"], check=True)

        info = inspect_storage_and_caches(self.data_dir, self.ws)
        self.assertEqual(info["buildCaches"][0]["gitTrackedFiles"], 1)
        self.assertFalse(info["buildCaches"][0]["safeToClean"])

        res = clean_build_artifacts(self.ws, targets=["target"], dry_run=False)
        self.assertEqual(res["targetsCleaned"], [])
        self.assertTrue(any("git-tracked" in e for e in res["errors"]))
        self.assertTrue(tracked.exists())

        outside = clean_build_artifacts(self.ws, targets=["../../etc"], dry_run=False)
        self.assertTrue(any("not a recognized" in e for e in outside["errors"]))

    def test_skips_when_active_build_process_detected(self) -> None:
        (self.ws / "Cargo.toml").write_text('[package]\nname = "demo"\n')
        (self.ws / "target").mkdir()
        (self.ws / "target" / "a.bin").write_bytes(b"123")
        with patch("harness_core.storage.maintenance._matching_build_processes", return_value=["1234 cargo build"]):
            res = clean_build_artifacts(self.ws, targets=["target"], dry_run=False, force=False)
        self.assertEqual(res["targetsCleaned"], [])
        self.assertTrue(any("active build process" in e for e in res["errors"]))
        self.assertTrue((self.ws / "target").exists())

    def test_acp_maintenance_rpc_handlers(self) -> None:
        (self.ws / "Cargo.toml").write_text('[package]\nname = "demo"\n')
        (self.ws / "target").mkdir()
        (self.ws / "target" / "bin").write_bytes(b"z" * 100)
        srv = ACPServer(workspace_root=self.ws)

        resp_scan = json.loads(json.dumps(srv.handle_request({
            "jsonrpc": "2.0", "id": 1, "method": "maintenance/storageBreakdown", "params": {},
        })))
        self.assertIn("result", resp_scan)
        self.assertEqual(resp_scan["result"]["buildCaches"][0]["id"], "target")

        # gcRun requires confirm=true
        resp_gc_err = srv.handle_request({
            "jsonrpc": "2.0", "id": 2, "method": "maintenance/gcRun", "params": {},
        })
        self.assertEqual(resp_gc_err["error"]["code"], -32602)

        resp_gc_ok = srv.handle_request({
            "jsonrpc": "2.0", "id": 3, "method": "maintenance/gcRun", "params": {"confirm": True},
        })
        self.assertFalse(resp_gc_ok["result"]["dryRun"])

        # cleanArtifacts requires confirm=true when dryRun=false
        resp_clean_err = srv.handle_request({
            "jsonrpc": "2.0", "id": 4, "method": "maintenance/cleanArtifacts", "params": {"dryRun": False},
        })
        self.assertEqual(resp_clean_err["error"]["code"], -32602)

        resp_clean_ok = srv.handle_request({
            "jsonrpc": "2.0", "id": 5, "method": "maintenance/cleanArtifacts", "params": {"dryRun": False, "confirm": True, "targets": ["target"]},
        })
        self.assertEqual(resp_clean_ok["result"]["targetsCleaned"], ["target"])
        self.assertFalse((self.ws / "target").exists())


if __name__ == "__main__":
    unittest.main()

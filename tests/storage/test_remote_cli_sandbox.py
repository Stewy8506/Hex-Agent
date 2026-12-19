"""Tests for the cloud sandbox backend (RemoteCliSandbox)."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest
from harness_core.storage.sandbox import RemoteCliSandbox, get_default_sandbox, remote_sandbox_from_preset

FAKE_LAUNCHER = """#!/usr/bin/env bash
# Stand-in for a vendor sandbox CLI: runs the command locally.
exec "$@"
"""


@pytest.mark.platforms("darwin", "linux")
class TestRemoteCliSandbox(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        launcher = self.tmp / "fake-cloud"
        launcher.write_text(FAKE_LAUNCHER, encoding="utf-8")
        launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
        self.launcher = str(launcher)
        self.workspace = self.tmp / "workspace"
        self.workspace.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _sandbox(self, **kwargs) -> RemoteCliSandbox:
        return RemoteCliSandbox([self.launcher], **kwargs)

    def test_execute_round_trip(self) -> None:
        result = self._sandbox().execute(["echo", "hello"], cwd=self.workspace)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.stdout.strip(), "hello")
        self.assertEqual(result.sandbox_backend, "remote_cli")

    def test_argv_is_launcher_plus_command(self) -> None:
        argv = self._sandbox().build_argv(["echo", "a b; rm -rf /"], self.workspace)
        self.assertEqual(argv[:2], [self.launcher, "echo"])
        self.assertEqual(argv[-1], "a b; rm -rf /")

    def test_no_shell_interpretation(self) -> None:
        result = self._sandbox().execute(["printf", "%s", "a&&b"], cwd=self.workspace)
        self.assertEqual(result.stdout, "a&&b")

    def test_allowed_root_is_enforced(self) -> None:
        sandbox = self._sandbox(allowed_root=self.workspace)
        with self.assertRaises(PermissionError):
            sandbox.execute(["true"], cwd=self.tmp)

    def test_timeout_kills_the_launcher(self) -> None:
        result = self._sandbox().execute(["sleep", "5"], cwd=self.workspace, timeout=0.5)
        self.assertTrue(result.timed_out)

    def test_from_env_and_factory_selection(self) -> None:
        with patch.dict(
            os.environ,
            {"HEX_CLOUD_SANDBOX_CMD": self.launcher, "HEX_SANDBOX_BACKEND": "remote"},
        ):
            self.assertTrue(RemoteCliSandbox.is_available())
            sandbox = RemoteCliSandbox.from_env(allowed_root=self.workspace)
            self.assertEqual(sandbox.launcher, [self.launcher])
            selected = get_default_sandbox(workspace_dir=self.workspace)
        self.assertIsInstance(selected, RemoteCliSandbox)

    def test_missing_launcher_env_raises(self) -> None:
        with patch.dict(os.environ, {"HEX_CLOUD_SANDBOX_CMD": ""}):
            with self.assertRaises(ValueError):
                RemoteCliSandbox.from_env()


class TestCloudSandboxPresets(unittest.TestCase):
    """Vendor presets select the launcher from user-provided environment vars."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        launcher = self.tmp / "fake-cloud"
        launcher.write_text(FAKE_LAUNCHER, encoding="utf-8")
        launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
        self.launcher = str(launcher)
        self.workspace = self.tmp / "workspace"
        self.workspace.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_preset_reads_its_env(self) -> None:
        with patch.dict(os.environ, {"HEX_DAYTONA_SANDBOX_CMD": self.launcher}):
            sandbox = remote_sandbox_from_preset("daytona")
        self.assertEqual(sandbox.launcher, [self.launcher])

    def test_preset_falls_back_to_generic_env(self) -> None:
        with patch.dict(
            os.environ, {"HEX_MODAL_SANDBOX_CMD": "", "HEX_CLOUD_SANDBOX_CMD": self.launcher}
        ):
            sandbox = remote_sandbox_from_preset("modal")
        self.assertEqual(sandbox.launcher, [self.launcher])

    def test_unknown_preset_raises(self) -> None:
        with self.assertRaises(ValueError):
            remote_sandbox_from_preset("aws")

    def test_missing_env_raises(self) -> None:
        with patch.dict(
            os.environ, {"HEX_VERCEL_SANDBOX_CMD": "", "HEX_CLOUD_SANDBOX_CMD": ""}
        ):
            with self.assertRaises(ValueError):
                remote_sandbox_from_preset("vercel")

    def test_factory_selects_and_runs_a_preset(self) -> None:
        with patch.dict(
            os.environ,
            {"HEX_SANDBOX_BACKEND": "daytona", "HEX_DAYTONA_SANDBOX_CMD": self.launcher},
        ):
            sandbox = get_default_sandbox(workspace_dir=self.workspace)
        self.assertIsInstance(sandbox, RemoteCliSandbox)
        result = sandbox.execute(["echo", "preset"], cwd=self.workspace)
        self.assertEqual(result.stdout.strip(), "preset")




"""Tests for the SSH remote execution sandbox."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest
from harness_core.storage.sandbox import SSHSandbox, get_default_sandbox

FAKE_SSH = """#!/usr/bin/env bash
while [ "$1" != "--" ]; do shift; done
shift
exec bash -c "$1"
"""


@pytest.mark.platforms("darwin", "linux")
class TestSSHSandbox(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        fake_ssh = self.bin / "ssh"
        fake_ssh.write_text(FAKE_SSH, encoding="utf-8")
        fake_ssh.chmod(fake_ssh.stat().st_mode | stat.S_IEXEC)
        self.workspace = self.tmp / "workspace"
        self.workspace.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _sandbox(self, **kwargs) -> SSHSandbox:
        return SSHSandbox(host="fakehost", ssh_binary=str(self.bin / "ssh"), **kwargs)

    def test_execute_round_trip(self) -> None:
        result = self._sandbox().execute(["echo", "hello"], cwd=self.workspace)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.stdout.strip(), "hello")
        self.assertEqual(result.sandbox_backend, "ssh")

    def test_argv_is_quoted_and_non_interactive(self) -> None:
        argv = self._sandbox(user="deploy", port=2222).build_ssh_command(
            ["echo", "a b; rm -rf /"], cwd=self.workspace
        )
        self.assertIn("BatchMode=yes", argv)
        self.assertIn("StrictHostKeyChecking=accept-new", argv)
        self.assertEqual(argv[argv.index("-p") + 1], "2222")
        self.assertIn("deploy@fakehost", argv)
        remote = argv[-1]
        self.assertIn("'a b; rm -rf /'", remote)

    def test_remote_root_mapping(self) -> None:
        remote_root = self.tmp / "remote"
        (remote_root / "workspace").mkdir(parents=True)
        sandbox = self._sandbox(remote_root=remote_root, allowed_root=self.tmp)
        result = sandbox.execute(["pwd"], cwd=self.workspace)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(Path(result.stdout.strip()).resolve(), (remote_root / "workspace").resolve())

    def test_cwd_outside_allowed_root_rejected(self) -> None:
        sandbox = self._sandbox(allowed_root=self.workspace)
        with self.assertRaises(PermissionError):
            sandbox.execute(["true"], cwd=self.tmp)

    def test_timeout_kills_remote_command(self) -> None:
        result = self._sandbox().execute(["sleep", "5"], cwd=self.workspace, timeout=0.5)
        self.assertTrue(result.timed_out)

    def test_env_is_forwarded_but_secrets_are_not(self) -> None:
        result = self._sandbox().execute(
            ["sh", "-c", "printf '%s|%s' \"$HEX_MARKER\" \"$OPENAI_API_KEY\""],
            cwd=self.workspace,
            env={"HEX_MARKER": "abc", "OPENAI_API_KEY": "sk-secret"},
        )
        self.assertEqual(result.stdout, "abc|")

    def test_from_env(self) -> None:
        with patch.dict(
            os.environ,
            {
                "HEX_SSH_HOST": "host.example",
                "HEX_SSH_USER": "me",
                "HEX_SSH_PORT": "2200",
                "HEX_SSH_ROOT": "/srv/hex",
            },
        ):
            sandbox = SSHSandbox.from_env()
        self.assertEqual(sandbox.host, "host.example")
        self.assertEqual(sandbox.user, "me")
        self.assertEqual(sandbox.port, 2200)
        self.assertEqual(sandbox.remote_root, Path("/srv/hex").resolve())

    def test_get_default_sandbox_selects_ssh_when_configured(self) -> None:
        with patch.dict(os.environ, {"HEX_SSH_HOST": "fakehost"}), patch.object(
            SSHSandbox, "is_available", return_value=True
        ):
            sandbox = get_default_sandbox(workspace_dir=self.workspace)
        self.assertIsInstance(sandbox, SSHSandbox)

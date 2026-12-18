"""Platform guards in the install scripts."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestInstallScriptPlatforms(unittest.TestCase):
    def test_termux_is_refused_with_guidance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "PREFIX": "/data/data/com.termux/files/usr", "HOME": tmp}
            result = subprocess.run(
                ["bash", str(REPO_ROOT / "install.sh")],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
        self.assertEqual(result.returncode, 1)
        self.assertIn("Termux", result.stderr)
        self.assertIn("pipx", result.stderr)
        self.assertIn("PLATFORMS", result.stderr)

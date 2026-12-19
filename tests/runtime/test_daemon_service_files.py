"""Tests for daemon service descriptor generation and status detection."""

from __future__ import annotations

import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from harness_core.runtime.daemon import DaemonConfig, DaemonInstaller


def _installer(**overrides) -> DaemonInstaller:
    base = dict(
        service_name="ai.hex.test",
        python_path="/usr/bin/python3",
        hex_args=["schedule", "run-due"],
        interval_seconds=120,
    )
    base.update(overrides)
    return DaemonInstaller(DaemonConfig(**base))


class TestServiceDescriptors(unittest.TestCase):
    def test_launchd_plist(self) -> None:
        plist = _installer().generate_launchd_plist()
        self.assertIn("<string>ai.hex.test</string>", plist)
        self.assertIn("<string>schedule</string>", plist)
        self.assertIn("<integer>120</integer>", plist)
        self.assertIn("HEX_DATA_DIR", plist)
        self.assertIn("<key>RunAtLoad</key>", plist)
        self.assertIn("<true/>", plist)
        self.assertNotIn("KeepAlive", plist)
        # A plist is XML: it must parse.
        ET.fromstring(plist)

    def test_launchd_keep_alive_and_working_dir(self) -> None:
        plist = _installer(keep_alive=True, working_dir="/tmp/ws").generate_launchd_plist()
        self.assertIn("<key>KeepAlive</key>", plist)
        self.assertIn("<key>WorkingDirectory</key>", plist)
        ET.fromstring(plist)

    def test_launchd_escapes_special_characters(self) -> None:
        plist = _installer(working_dir="/tmp/a & b <c>").generate_launchd_plist()
        ET.fromstring(plist)  # must stay well-formed XML

    def test_systemd_unit_user_and_system(self) -> None:
        user_unit = _installer().generate_systemd_unit(user=True)
        self.assertIn("Type=oneshot", user_unit)
        self.assertIn("ExecStart=/usr/bin/python3 -m harness_core.client.cli schedule run-due", user_unit)
        self.assertIn("WantedBy=default.target", user_unit)
        self.assertNotIn("Restart=always", user_unit)
        self.assertIn("WantedBy=multi-user.target", _installer().generate_systemd_unit(user=False))

    def test_systemd_unit_includes_config_dir_when_set(self) -> None:
        unit = _installer(config_dir="/tmp/cfg").generate_systemd_unit()
        self.assertIn('Environment="HEX_CONFIG=/tmp/cfg"', unit)

    def test_systemd_timer(self) -> None:
        timer = _installer().generate_systemd_timer()
        self.assertIn("OnBootSec=120", timer)
        self.assertIn("OnUnitActiveSec=120", timer)
        self.assertIn("Persistent=true", timer)
        self.assertIn("WantedBy=timers.target", timer)
        self.assertIn("Unit=ai.hex.test.service", timer)

    def test_windows_task_xml(self) -> None:
        xml = _installer().generate_task_scheduler_xml()
        root = ET.fromstring(xml)  # well-formed
        self.assertIn("schedule run-due", xml)
        self.assertIn("PT120S", xml)  # 120 seconds as an ISO-8601 duration
        self.assertTrue(root.tag.endswith("Task"))


class TestInstallAndStatus(unittest.TestCase):
    def test_install_launchd_dry_run_and_real(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "agent" / "ai.hex.test.plist"
            installer = _installer()
            preview = installer.install_launchd(target_path=target, dry_run=True)
            self.assertEqual(preview["status"], "dry_run")
            self.assertIn("<string>ai.hex.test</string>", preview["content"])
            self.assertFalse(target.exists())

            result = installer.install_launchd(target_path=target, dry_run=False)
            self.assertEqual(result["status"], "installed")
            self.assertTrue(target.is_file())
            self.assertEqual(target.stat().st_mode & 0o777, 0o644)

    def test_status_when_not_installed(self) -> None:
        with patch("harness_core.runtime.daemon.platform.system", return_value="Darwin"):
            status = _installer().get_daemon_status()
        self.assertEqual(status["platform"], "launchd")
        self.assertFalse(status["installed"])
        self.assertIsNone(status["service_path"])

    def test_status_detects_installed_plist(self) -> None:
        with patch("harness_core.runtime.daemon.platform.system", return_value="Darwin"):
            installer = _installer()
            service = Path.home() / "Library" / "LaunchAgents" / "ai.hex.test.plist"
            service.parent.mkdir(parents=True, exist_ok=True)
            service.write_text("<plist/>", encoding="utf-8")
            try:
                status = installer.get_daemon_status()
            finally:
                service.unlink()
        self.assertTrue(status["installed"])
        self.assertEqual(status["service_path"], str(service))

    def test_status_detects_systemd_user_unit(self) -> None:
        with patch("harness_core.runtime.daemon.platform.system", return_value="Linux"):
            installer = _installer()
            unit = Path.home() / ".config" / "systemd" / "user" / "ai.hex.test.service"
            unit.parent.mkdir(parents=True, exist_ok=True)
            unit.write_text("[Service]\n", encoding="utf-8")
            try:
                status = installer.get_daemon_status()
            finally:
                unit.unlink()
        self.assertEqual(status["platform"], "systemd")
        self.assertTrue(status["installed"])

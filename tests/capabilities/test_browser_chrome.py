"""Real-Chrome end-to-end tests for the browser launcher (skipped without Chrome)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from harness_core.capabilities.browser_cdp import (
    CDPBrowserSession,
    CDPError,
    find_chrome_binary,
    launch_chrome,
)

CHROME = find_chrome_binary()


def _launch(**kwargs):
    """Launch Chrome, retrying once: startup is timing-sensitive under load."""
    try:
        return launch_chrome(**kwargs)
    except CDPError:
        return launch_chrome(**kwargs)


class TestChromeLauncher(unittest.TestCase):
    def test_missing_binary_raises(self) -> None:
        with self.assertRaises(CDPError):
            launch_chrome(binary="/nonexistent/chrome", timeout=1)

    @unittest.skipUnless(CHROME, "Chrome/Chromium is not installed")
    def test_real_chrome_round_trip(self) -> None:
        chrome = _launch(timeout=90)
        try:
            session = CDPBrowserSession(chrome.endpoint, timeout=10)
            session.connect()
            try:
                nav = session.navigate(
                    "data:text/html,<title>Hello HEX</title><body><h1 id='x'>hi</h1></body>"
                )
                self.assertTrue(nav.ok, nav.error)
                self.assertEqual(nav.title, "Hello HEX")
                evaluated = session.evaluate("document.getElementById('x').textContent")
                self.assertTrue(evaluated.ok, evaluated.error)
                self.assertEqual(evaluated.content, "hi")
                with tempfile.TemporaryDirectory() as tmp:
                    shot = session.screenshot(Path(tmp) / "shot.png")
                    self.assertTrue(shot.ok, shot.error)
                    self.assertGreater(Path(shot.screenshot_path).stat().st_size, 0)
            finally:
                session.close()
        finally:
            chrome.close()

    @unittest.skipUnless(CHROME, "Chrome/Chromium is not installed")
    def test_profile_directory_persists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile"
            chrome = launch_chrome(profile_dir=profile, timeout=30)
            try:
                self.assertTrue(profile.is_dir())
            finally:
                chrome.close()
            # An explicit profile is never deleted on close.
            self.assertTrue(profile.is_dir())

"""Tests for voice configuration, speech text cleanup and TTS providers."""

from __future__ import annotations

import io
import unittest
from unittest.mock import patch

from harness_core.capabilities.voice import (
    LinuxTTSProvider,
    MacOSTTSProvider,
    VoiceConfig,
    clean_text_for_speech,
    probe_audio_hardware,
)


class TestVoiceConfig(unittest.TestCase):
    def test_speech_rate_is_clamped(self) -> None:
        self.assertEqual(VoiceConfig(speech_rate=10).speech_rate, 80)
        self.assertEqual(VoiceConfig(speech_rate=9999).speech_rate, 400)
        self.assertEqual(VoiceConfig(speech_rate=190).speech_rate, 190)

    def test_round_trip(self) -> None:
        config = VoiceConfig(tts_enabled=False, voice_name="Samantha", speech_rate=220, muted=True, backend="macos_say")
        restored = VoiceConfig.from_dict(config.to_dict())
        self.assertEqual(restored, config)

    def test_from_dict_defaults(self) -> None:
        defaults = VoiceConfig.from_dict({})
        self.assertTrue(defaults.tts_enabled)
        self.assertEqual(defaults.speech_rate, 190)
        self.assertEqual(defaults.backend, "auto")


class TestCleanTextForSpeech(unittest.TestCase):
    def test_empty_input(self) -> None:
        self.assertEqual(clean_text_for_speech(""), "")

    def test_markdown_is_spoken_naturally(self) -> None:
        raw = (
            "\x1b[31m# Heading\x1b[0m\n"
            "- item one\n"
            "Use `pytest` to run [the tests](https://example.com/ci).\n"
            "```python\nprint('hidden')\n```\n"
            "![logo](https://example.com/logo.png) See https://example.com for more **bold** text."
        )
        cleaned = clean_text_for_speech(raw)
        self.assertNotIn("\x1b", cleaned)
        self.assertNotIn("```", cleaned)
        self.assertNotIn("https://", cleaned)
        self.assertNotIn("logo", cleaned)
        self.assertIn("code snippet omitted", cleaned)
        self.assertIn("pytest", cleaned)
        self.assertIn("the tests", cleaned)
        self.assertIn("bold", cleaned)
        self.assertNotIn("#", cleaned)
        self.assertNotIn("- item", cleaned)

    def test_truncation_prefers_a_word_boundary(self) -> None:
        text = "word " * 200
        cleaned = clean_text_for_speech(text, max_chars=50)
        self.assertLessEqual(len(cleaned), 53)
        self.assertTrue(cleaned.endswith("..."))
        self.assertFalse(cleaned.rstrip(".").endswith(" "))

    def test_truncation_without_spaces_hard_cuts(self) -> None:
        cleaned = clean_text_for_speech("x" * 100, max_chars=20)
        self.assertEqual(cleaned, "x" * 20 + "...")


class _RecordingStdin(io.StringIO):
    def close(self) -> None:  # keep the buffer readable after the provider closes it
        return None


class _FakeProcess:
    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode
        self.stdin = _RecordingStdin()
        self.terminated = False

    def wait(self) -> int:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True


class TestLinuxTTS(unittest.TestCase):
    def test_binary_preference(self) -> None:
        provider = LinuxTTSProvider()
        with patch("harness_core.capabilities.voice.shutil.which", side_effect=lambda name: f"/usr/bin/{name}" if name == "espeak" else None):
            self.assertEqual(provider._find_binary(), "/usr/bin/espeak")
        with patch("harness_core.capabilities.voice.shutil.which", return_value=None):
            self.assertIsNone(provider._find_binary())

    def test_is_available_requires_linux_and_binary(self) -> None:
        provider = LinuxTTSProvider()
        with patch("harness_core.capabilities.voice.platform.system", return_value="Linux"), patch.object(provider, "_find_binary", return_value="/usr/bin/espeak"):
            self.assertTrue(provider.is_available())
        with patch("harness_core.capabilities.voice.platform.system", return_value="Darwin"), patch.object(provider, "_find_binary", return_value="/usr/bin/espeak"):
            self.assertFalse(provider.is_available())

    def test_speak_espeak(self) -> None:
        provider = LinuxTTSProvider()
        fake = _FakeProcess()
        with patch.object(provider, "_find_binary", return_value="/usr/bin/espeak-ng"), patch(
            "harness_core.capabilities.voice.subprocess.Popen", return_value=fake
        ) as popen:
            self.assertTrue(provider.speak("hello", VoiceConfig(speech_rate=200, voice_name="en")))
        cmd = popen.call_args.args[0]
        self.assertIn("-s", cmd)
        self.assertIn("200", cmd)
        self.assertIn("-v", cmd)

    def test_speak_festival_feeds_stdin(self) -> None:
        provider = LinuxTTSProvider()
        fake = _FakeProcess()
        with patch.object(provider, "_find_binary", return_value="/usr/bin/festival"), patch(
            "harness_core.capabilities.voice.subprocess.Popen", return_value=fake
        ):
            self.assertTrue(provider.speak("hello", VoiceConfig()))
        self.assertEqual(fake.stdin.getvalue(), "hello")

    def test_speak_edge_cases(self) -> None:
        provider = LinuxTTSProvider()
        self.assertTrue(provider.speak("   ", VoiceConfig()))
        with patch.object(provider, "_find_binary", return_value=None):
            self.assertFalse(provider.speak("hello", VoiceConfig()))
        with patch.object(provider, "_find_binary", return_value="/usr/bin/espeak"), patch(
            "harness_core.capabilities.voice.subprocess.Popen", side_effect=OSError("no exec")
        ):
            self.assertFalse(provider.speak("hello", VoiceConfig()))
        with patch.object(provider, "_find_binary", return_value="/usr/bin/espeak"), patch(
            "harness_core.capabilities.voice.subprocess.Popen", return_value=_FakeProcess(returncode=1)
        ):
            self.assertFalse(provider.speak("hello", VoiceConfig()))

    def test_stop_terminates_the_current_process(self) -> None:
        provider = LinuxTTSProvider()
        fake = _FakeProcess()
        provider._current_process = fake
        provider.stop()
        self.assertTrue(fake.terminated)
        self.assertIsNone(provider._current_process)


class TestMacOSTTS(unittest.TestCase):
    def test_availability(self) -> None:
        provider = MacOSTTSProvider()
        with patch("harness_core.capabilities.voice.platform.system", return_value="Darwin"), patch(
            "harness_core.capabilities.voice.shutil.which", return_value="/usr/bin/say"
        ):
            self.assertTrue(provider.is_available())
        with patch("harness_core.capabilities.voice.platform.system", return_value="Linux"):
            self.assertFalse(provider.is_available())


class TestProbe(unittest.TestCase):
    def test_probe_returns_a_report(self) -> None:
        report = probe_audio_hardware()
        self.assertIsInstance(report, dict)
        self.assertTrue(report)

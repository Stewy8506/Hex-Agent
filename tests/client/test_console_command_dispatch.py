"""Tests for the HEX console slash-command dispatch and simple handlers."""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace

from harness_core.client.terminal.console_commands import HexConsoleCommandsMixin


class _DispatchConsole(HexConsoleCommandsMixin):
    """Host whose command handlers are all replaced by recorders."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []
        for name in dir(HexConsoleCommandsMixin):
            if name.startswith("_cmd_"):
                setattr(self, name, self._recorder(name))

    def _recorder(self, name: str):
        def record(*args, **kwargs):
            self.calls.append((name, args))

        return record

    def render_welcome_splash(self) -> str:
        return "SPLASH"


class _HandlerConsole(HexConsoleCommandsMixin):
    """Plain host for exercising the real simple handlers."""

    def __init__(self, orchestrator=None) -> None:
        self.mode = "agent"
        self.orchestrator = orchestrator
        self.workspace_root = "."


class _FakeSoul:
    def __init__(self) -> None:
        self.renamed: list[tuple[str, str]] = []

    def get_active_name(self, workspace_root=None) -> str:
        return "HEX"

    def rename_identity(self, name: str, scope: str = "global") -> None:
        self.renamed.append((name, scope))


class TestSlashDispatch(unittest.TestCase):
    def setUp(self) -> None:
        self.console = _DispatchConsole()

    def test_quit_terminates(self) -> None:
        with redirect_stdout(io.StringIO()):
            self.assertTrue(self.console.handle_slash_command("/quit"))
            self.assertTrue(self.console.handle_slash_command("/exit"))

    def test_everything_else_continues(self) -> None:
        with redirect_stdout(io.StringIO()):
            self.assertFalse(self.console.handle_slash_command("/help"))

    def test_aliases_dispatch_to_the_same_handler(self) -> None:
        aliases = {
            "/h": "_cmd_help",
            "/?": "_cmd_help",
            "/m": "_cmd_mode",
            "/ask": "_cmd_mode",
            "/tasks": "_cmd_status",
            "/mem": "_cmd_memory",
            "/comp": "_cmd_compressor",
            "/antigravity": "_cmd_quota",
            "/graph": "_cmd_blast",
            "/lessons": "_cmd_reflect",
            "/subagent": "_cmd_subagents",
            "/proc": "_cmd_ps",
            "/loop": "_cmd_react",
            "/undo": "_cmd_rewind",
            "/leases": "_cmd_lease",
            "/compact": "_cmd_compress",
            "/repl": "_cmd_kernel",
            "/clear": "_cmd_clear",
            "/synthesize": "_cmd_learn",
            "/scan-skill": "_cmd_scan",
            "/thinking": "_cmd_reasoning",
            "/identity": "_cmd_rename",
        }
        with redirect_stdout(io.StringIO()):
            for command, handler in aliases.items():
                self.console.calls.clear()
                self.console.handle_slash_command(command)
                self.assertEqual([name for name, _ in self.console.calls], [handler], command)

    def test_argument_is_passed_through_maxsplit(self) -> None:
        self.console.handle_slash_command("/search foo bar")
        self.assertEqual(self.console.calls, [("_cmd_search", ("foo bar",))])

    def test_unknown_command_reports(self) -> None:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            self.assertFalse(self.console.handle_slash_command("/nope"))
        self.assertIn("Unknown command", buffer.getvalue())
        self.assertEqual(self.console.calls, [])

    def test_banner_prints_splash(self) -> None:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            self.console.handle_slash_command("/banner")
        self.assertIn("SPLASH", buffer.getvalue())


class TestSimpleHandlers(unittest.TestCase):
    def test_mode_cycles_and_validates(self) -> None:
        console = _HandlerConsole()
        console.mode = "agent"
        with redirect_stdout(io.StringIO()):
            console._cmd_mode("")
            self.assertEqual(console.mode, "code")
            console._cmd_mode("")
            self.assertEqual(console.mode, "plan")
            console._cmd_mode("ask")  # alias
            self.assertEqual(console.mode, "plan")
            console._cmd_mode("agent")
            self.assertEqual(console.mode, "agent")
            console._cmd_mode("bogus")
            self.assertEqual(console.mode, "agent")

    def test_rename_with_soul_manager(self) -> None:
        soul = _FakeSoul()
        console = _HandlerConsole(orchestrator=SimpleNamespace(soul_manager=soul))
        with redirect_stdout(io.StringIO()):
            console._cmd_rename("Aurora")
            self.assertEqual(soul.renamed, [("Aurora", "global")])
            console._cmd_rename("")

    def test_rename_without_soul_manager(self) -> None:
        console = _HandlerConsole(orchestrator=SimpleNamespace())
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            console._cmd_rename("Aurora")
        self.assertIn("Soul manager not available", buffer.getvalue())

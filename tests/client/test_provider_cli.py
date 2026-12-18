"""Tests for the ``hex provider`` CLI and its ratchet-neutral extraction."""

from __future__ import annotations

import io
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from unittest.mock import patch

from harness_core.client.cli import build_parser
from harness_core.client.provider_cli import run_provider_command


class TestProviderCli(unittest.TestCase):
    def test_parser_registers_provider_commands(self) -> None:
        args = build_parser().parse_args(["provider", "list"])
        self.assertEqual(args.cmd, "provider")
        self.assertEqual(args.provider_cmd, "list")

    def test_update_parser_still_registered(self) -> None:
        args = build_parser().parse_args(["update", "--json"])
        self.assertEqual(args.cmd, "update")
        self.assertTrue(args.json)

    def test_list_output(self) -> None:
        buf = io.StringIO()
        with patch("harness_core.providers.cloud_provider.fetch_available_models", return_value=[]):
            with redirect_stdout(buf):
                self.assertEqual(run_provider_command(Namespace(provider_cmd="list")), 0)
        self.assertIn("openrouter", buf.getvalue())
        self.assertIn("nous", buf.getvalue())

    def test_show_known_and_unknown(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(
                run_provider_command(Namespace(provider_cmd="show", provider_id="openrouter")), 0
            )
        self.assertIn('"id": "openrouter"', buf.getvalue())
        self.assertIn('"baseUrl": "https://openrouter.ai/api/v1"', buf.getvalue())

        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(run_provider_command(Namespace(provider_cmd="show", provider_id="nope")), 1)
        self.assertIn("unknown provider", buf.getvalue())

    def test_doctor(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(run_provider_command(Namespace(provider_cmd="doctor")), 0)
        self.assertIn("providers:", buf.getvalue())

    def test_ops_dispatch_routes_both_commands(self) -> None:
        from harness_core.client.ops_cli import dispatch_ops_command

        update_args = build_parser().parse_args(["update", "--json"])
        with patch("harness_core.client.commands.update.run_update_command", return_value=7) as run:
            self.assertEqual(dispatch_ops_command(update_args), 7)
            run.assert_called_once_with(update_args)

        provider_args = build_parser().parse_args(["provider", "list"])
        with patch("harness_core.client.provider_cli.run_provider_command", return_value=3) as run:
            self.assertEqual(dispatch_ops_command(provider_args), 3)
            run.assert_called_once_with(provider_args)

"""Tests for Discord gateway access control and interaction dispatch."""

from __future__ import annotations

import unittest

from harness_core.capabilities.gateways.discord_bot import (
    DiscordBotGateway,
    DiscordConfig,
    MockDiscordTransport,
)


def _gateway(**config_overrides) -> DiscordBotGateway:
    fields = {
        "bot_token": "",
        "allowed_user_ids": {"u1"},
        "allowed_guild_ids": {"g1"},
        "allowed_channel_ids": {"c1"},
    }
    fields.update(config_overrides)
    config = DiscordConfig(**fields)
    return DiscordBotGateway(orchestrator=None, config=config, transport=MockDiscordTransport())


class TestDiscordAccess(unittest.TestCase):
    def test_authorized_operator(self) -> None:
        ok, reason = _gateway().check_access("u1", "g1", "c1")
        self.assertTrue(ok)
        self.assertEqual(reason, "Authorized")

    def test_unauthorized_user(self) -> None:
        self.assertEqual(_gateway().check_access("stranger", "g1", "c1"), (False, "Unauthorized operator"))

    def test_unauthorized_guild(self) -> None:
        self.assertEqual(_gateway().check_access("u1", "g9", "c1"), (False, "Unauthorized guild"))

    def test_unauthorized_channel(self) -> None:
        self.assertEqual(_gateway().check_access("u1", "g1", "c9"), (False, "Unauthorized channel"))

    def test_empty_allowlists_are_open_for_guild_and_channel(self) -> None:
        gateway = _gateway(allowed_guild_ids=set(), allowed_channel_ids=set())
        ok, _ = gateway.check_access("u1", "any-guild", "any-channel")
        self.assertTrue(ok)


class TestDiscordInteractions(unittest.TestCase):
    def test_ping_answers_pong(self) -> None:
        self.assertEqual(_gateway().handle_interaction({"type": 1}), {"type": 1})

    def test_unknown_interaction_type_is_reported(self) -> None:
        response = _gateway().handle_interaction({"type": 99})
        self.assertEqual(response["type"], 4)
        self.assertIn("Unsupported interaction type", response["data"]["content"])
        self.assertEqual(response["data"]["flags"], 64)

    def test_ingress_mode_is_send_only(self) -> None:
        self.assertEqual(_gateway().ingress_mode, "send_only")

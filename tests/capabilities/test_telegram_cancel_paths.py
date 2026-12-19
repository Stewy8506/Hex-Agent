"""Tests for Telegram gateway command paths (/cancel and access control)."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from harness_core.capabilities.gateways.telegram_bot import (
    MockTelegramTransport,
    TelegramBotGateway,
    TelegramConfig,
)


def _gateway(orchestrator) -> TelegramBotGateway:
    return TelegramBotGateway(
        orchestrator=orchestrator,
        config=TelegramConfig(allowed_user_ids={"u1"}, allowed_chat_ids=set()),
        transport=MockTelegramTransport(),
    )


def _message(text: str, user: str = "u1") -> dict:
    return {"from": {"id": user}, "chat": {"id": 10}, "text": text}


class TestTelegramCancel(unittest.TestCase):
    def test_cancel_without_task_id_prompts(self) -> None:
        for orchestrator in (None, MagicMock()):
            result = _gateway(orchestrator).handle_message(_message("/cancel"))
            self.assertEqual(result["reason"], "missing_task_id")
            self.assertIn("/cancel <task_id>", result["text"])

    def test_cancel_with_task_id_and_no_orchestrator(self) -> None:
        result = _gateway(None).handle_message(_message("/cancel tsk_1"))
        self.assertEqual(result["reason"], "no_orchestrator")

    def test_cancel_task_success(self) -> None:
        orchestrator = MagicMock()
        result = _gateway(orchestrator).handle_message(_message("/cancel tsk_1"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["action"], "cancel")
        self.assertEqual(result["task_id"], "tsk_1")
        self.assertIn("tsk_1", result["text"])
        orchestrator.cancel_task.assert_called_once()
        self.assertEqual(orchestrator.cancel_task.call_args.args[0], "tsk_1")
        self.assertEqual(orchestrator.cancel_task.call_args.kwargs["actor"], "tg:u1")

    def test_cancel_task_failure_is_reported_in_the_card(self) -> None:
        orchestrator = MagicMock()
        orchestrator.cancel_task.side_effect = RuntimeError("task is terminal")
        result = _gateway(orchestrator).handle_message(_message("/cancel tsk_1"))
        self.assertIn("task is terminal", result["text"])
        self.assertIn("Failed to cancel", result["text"])

    def test_unauthorized_user_is_refused(self) -> None:
        result = _gateway(None).handle_message(_message("/status", user="stranger"))
        self.assertFalse(result["ok"])

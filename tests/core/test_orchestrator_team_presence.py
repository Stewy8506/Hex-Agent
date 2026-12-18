"""HarnessOrchestrator team-presence hook wiring for task transitions."""

from __future__ import annotations

import unittest

from harness_core.core.orchestrator import HarnessOrchestrator


class HarnessOrchestratorTeamPresenceTests(unittest.TestCase):
    def _orchestrator(self) -> HarnessOrchestrator:
        return object.__new__(HarnessOrchestrator)

    def test_hook_receives_transitions_and_survives_failures(self) -> None:
        orchestrator = self._orchestrator()
        calls: list[tuple[str, str]] = []
        orchestrator.team_presence_hook = lambda task_id, state: calls.append((task_id, state))

        orchestrator._notify_team_state("task_1", "RUNNING")
        orchestrator._notify_team_state("task_2", "SUCCEEDED")

        self.assertEqual(calls, [("task_1", "RUNNING"), ("task_2", "SUCCEEDED")])

        def exploding_hook(_task_id: str, _state: str) -> None:
            raise RuntimeError("peer state fan-out failed")

        orchestrator.team_presence_hook = exploding_hook
        orchestrator._notify_team_state("task_3", "FAILED")
        self.assertEqual(calls, [("task_1", "RUNNING"), ("task_2", "SUCCEEDED")])

    def test_missing_hook_is_a_no_op(self) -> None:
        orchestrator = self._orchestrator()
        orchestrator.team_presence_hook = None
        orchestrator._notify_team_state("task_1", "RUNNING")


if __name__ == "__main__":
    unittest.main()

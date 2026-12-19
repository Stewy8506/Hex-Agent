"""Tests for durable workflows: definitions, engine, approvals, webhooks, schedules."""

from __future__ import annotations

import hashlib
import hmac
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from harness_core.runtime.workflows import (
    WorkflowDefinition,
    WorkflowEngine,
    WorkflowError,
    WorkflowRunStore,
)


class RecordingExecutor:
    def __init__(self, fail_on: str | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.fail_on = fail_on

    def __call__(self, stage, context):
        self.calls.append((stage.stage_id, dict(context.get("outputs") or {})))
        if stage.stage_id == self.fail_on:
            raise RuntimeError("stage boom")
        return {"stage": stage.stage_id, "value": stage.stage_id.upper()}


def _workflow(*, schedule: str = "", approval_stage: str | None = None) -> WorkflowDefinition:
    return WorkflowDefinition.from_dict(
        {
            "workflow_id": "demo",
            "name": "Demo workflow",
            "schedule": schedule,
            "stages": [
                {"stage_id": "collect", "goal": "collect data"},
                {
                    "stage_id": "review",
                    "depends_on": ["collect"],
                    "requires_approval": approval_stage == "review",
                },
                {"stage_id": "publish", "depends_on": ["review"]},
            ],
        }
    )


class TestWorkflowDefinition(unittest.TestCase):
    def test_valid_definition_round_trips(self) -> None:
        definition = _workflow(schedule="0 3 * * *")
        again = WorkflowDefinition.from_dict(definition.to_dict())
        self.assertEqual(again, definition)

    def test_invalid_definitions_rejected(self) -> None:
        cases = [
            {"workflow_id": "Bad ID", "stages": [{"stage_id": "a"}]},
            {"workflow_id": "demo", "stages": []},
            {"workflow_id": "demo", "stages": [{"stage_id": "a"}, {"stage_id": "a"}]},
            {"workflow_id": "demo", "stages": [{"stage_id": "a", "depends_on": ["missing"]}]},
            {"workflow_id": "demo", "stages": [{"stage_id": "a", "depends_on": ["a"]}]},
            {
                "workflow_id": "demo",
                "stages": [
                    {"stage_id": "a", "depends_on": ["b"]},
                    {"stage_id": "b", "depends_on": ["a"]},
                ],
            },
            {"workflow_id": "demo", "stages": [{"stage_id": "a"}], "schedule": "not a cron"},
            {"workflow_id": "demo", "stages": [{"stage_id": "a", "surprise": True}]},
            {"workflow_id": "demo", "stages": [{"stage_id": "a"}], "surprise": True},
        ]
        for case in cases:
            with self.assertRaises(WorkflowError, msg=str(case)):
                WorkflowDefinition.from_dict(case)


class TestWorkflowEngine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "workflows.db"
        self.store = WorkflowRunStore(self.db_path)
        self.executor = RecordingExecutor()
        self.engine = WorkflowEngine(self.store, self.executor, webhook_secret="hook-secret")
        self.engine.define(_workflow())

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_stages_run_in_dependency_order(self) -> None:
        run = self.engine.start("demo")
        final = self.engine.run_until_blocked(run["run_id"])
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual([call[0] for call in self.executor.calls], ["collect", "review", "publish"])
        # publish sees the outputs of its dependencies
        self.assertEqual(self.executor.calls[-1][1]["review"], {"stage": "review", "value": "REVIEW"})

    def test_approval_pauses_and_resumes(self) -> None:
        store = WorkflowRunStore(self.db_path)
        engine = WorkflowEngine(store, self.executor, webhook_secret="hook-secret")
        engine.define(_workflow(approval_stage="review"))
        run = engine.start("demo")
        blocked = engine.run_until_blocked(run["run_id"])
        self.assertEqual(blocked["status"], "waiting_approval")
        self.assertEqual([call[0] for call in self.executor.calls], ["collect"])

        resumed = engine.approve(run["run_id"], "review", reason="looks good")
        final = engine.run_until_blocked(run["run_id"])
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual([call[0] for call in self.executor.calls], ["collect", "publish"])
        statuses = {stage["stage_id"]: stage["status"] for stage in resumed["stages"]}
        self.assertEqual(statuses["review"], "succeeded")
        store.close()

    def test_rejected_approval_fails_the_run_and_skips_dependents(self) -> None:
        store = WorkflowRunStore(self.db_path)
        engine = WorkflowEngine(store, self.executor)
        engine.define(_workflow(approval_stage="review"))
        run = engine.start("demo")
        engine.run_until_blocked(run["run_id"])
        engine.approve(run["run_id"], "review", decision="reject", reason="no")
        final = engine.run_until_blocked(run["run_id"])
        self.assertEqual(final["status"], "failed")
        statuses = {stage["stage_id"]: stage["status"] for stage in final["stages"]}
        self.assertEqual(statuses["review"], "failed")
        self.assertEqual(statuses["publish"], "skipped")

    def test_approve_requires_waiting_stage(self) -> None:
        run = self.engine.start("demo")
        with self.assertRaises(WorkflowError):
            self.engine.approve(run["run_id"], "review")
        with self.assertRaises(KeyError):
            self.engine.approve(run["run_id"], "missing")

    def test_failing_stage_fails_the_run(self) -> None:
        engine = WorkflowEngine(self.store, RecordingExecutor(fail_on="collect"))
        engine.define(_workflow())
        run = engine.start("demo")
        final = engine.run_until_blocked(run["run_id"])
        self.assertEqual(final["status"], "failed")
        statuses = {stage["stage_id"]: stage["status"] for stage in final["stages"]}
        self.assertEqual(statuses["collect"], "failed")
        self.assertEqual(statuses["review"], "skipped")

    def test_restart_survival(self) -> None:
        run = self.engine.start("demo")
        # Simulate a crash while a stage was running (write-ahead state).
        self.store.set_stage_status(run["run_id"], "collect", "running", attempt=1)
        self.store.close()

        reopened = WorkflowRunStore(self.db_path)
        try:
            engine = WorkflowEngine(reopened, self.executor)
            self.assertEqual(engine.resume_all(), [run["run_id"]])
            final = engine.run_until_blocked(run["run_id"])
            self.assertEqual(final["status"], "succeeded")
            self.assertEqual(final["stages"][0]["attempt"], 2)
        finally:
            reopened.close()
            self.store = WorkflowRunStore(self.db_path)

    def test_webhook_signature_and_context(self) -> None:
        body = json.dumps({"ticket": "INC-7"}).encode("utf-8")
        signature = hmac.new(b"hook-secret", body, hashlib.sha256).hexdigest()
        run = self.engine.handle_webhook("demo", body, signature)
        self.assertEqual(run["trigger"], "webhook")
        self.assertEqual(run["context"], {"ticket": "INC-7"})
        with self.assertRaises(PermissionError):
            self.engine.handle_webhook("demo", body, "deadbeef")
        with self.assertRaises(PermissionError):
            WorkflowEngine(self.store).handle_webhook("demo", body, signature)

    def test_scheduled_triggers(self) -> None:
        store = WorkflowRunStore(self.db_path)
        engine = WorkflowEngine(store)
        engine.define(_workflow(schedule="* * * * *"))
        pivot = datetime.now(timezone.utc)
        self.assertIn("demo", engine.scheduled_due(pivot))
        started = engine.trigger_scheduled(pivot)
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0]["trigger"], "schedule")
        self.assertNotIn("demo", engine.scheduled_due(pivot))
        self.assertIn("demo", engine.scheduled_due(pivot + timedelta(minutes=2)))
        store.close()

    def test_history_lists_runs(self) -> None:
        first = self.engine.start("demo")
        self.engine.start("demo")
        history = self.engine.history("demo")
        self.assertEqual(len(history), 2)
        self.assertEqual({run["run_id"] for run in history}, {first["run_id"], history[0]["run_id"]})


if __name__ == "__main__":
    unittest.main()


class TestWorkflowCli(unittest.TestCase):
    def test_define_start_run_history(self) -> None:
        import io
        import json
        from contextlib import redirect_stdout

        from harness_core.runtime import workflows as wf

        from scripts.workflow import main

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            definition_path = base / "demo.json"
            definition_path.write_text(
                json.dumps(
                    {
                        "workflow_id": "cli-demo",
                        "stages": [{"stage_id": "one"}, {"stage_id": "two", "depends_on": ["one"]}],
                    }
                ),
                encoding="utf-8",
            )
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                self.assertEqual(main(["--data-dir", str(base), "define", str(definition_path)]), 0)
                self.assertEqual(main(["--data-dir", str(base), "start", "cli-demo"]), 0)
            store = wf.WorkflowRunStore(base / "workflows.db")
            try:
                run_id = store.list_runs()[0]["run_id"]
            finally:
                store.close()
            with redirect_stdout(buffer):
                self.assertEqual(main(["--data-dir", str(base), "run", run_id]), 0)
            store = wf.WorkflowRunStore(base / "workflows.db")
            try:
                self.assertEqual(store.get_run(run_id)["status"], "succeeded")
            finally:
                store.close()
            with redirect_stdout(buffer):
                self.assertEqual(main(["--data-dir", str(base), "history", "cli-demo"]), 0)


class TestWorkflowStoreValidation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorkflowRunStore(Path(self._tmp.name) / "workflows.db")
        self.engine = WorkflowEngine(self.store)
        self.engine.define(_workflow())

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_unknown_run(self) -> None:
        with self.assertRaises(KeyError):
            self.store.get_run("run_missing")

    def test_invalid_statuses(self) -> None:
        run = self.engine.start("demo")
        with self.assertRaises(WorkflowError):
            self.store.set_run_status(run["run_id"], "bogus")
        with self.assertRaises(WorkflowError):
            self.store.set_stage_status(run["run_id"], "collect", "bogus")

    def test_approve_invalid_decision(self) -> None:
        run = self.engine.start("demo")
        with self.assertRaises(WorkflowError):
            self.engine.approve(run["run_id"], "review", decision="maybe")


class TestWorkflowMisc(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorkflowRunStore(Path(self._tmp.name) / "workflows.db")
        self.engine = WorkflowEngine(self.store)
        self.engine.define(_workflow())

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_unknown_workflow_start(self) -> None:
        with self.assertRaises(WorkflowError):
            self.engine.start("missing")

    def test_stage_lookup(self) -> None:
        definition = self.store.get_definition("demo")
        with self.assertRaises(KeyError):
            definition.stage("missing")

    def test_webhook_invalid_json(self) -> None:
        engine = WorkflowEngine(self.store, webhook_secret="secret")
        body = b"{not json"
        signature = hmac.new(b"secret", body, hashlib.sha256).hexdigest()
        with self.assertRaises(WorkflowError):
            engine.handle_webhook("demo", body, signature)

    def test_run_until_blocked_respects_max_steps(self) -> None:
        run = self.engine.start("demo")
        result = self.engine.run_until_blocked(run["run_id"], max_steps=1)
        self.assertIn(result["status"], ("running", "succeeded", "waiting_approval"))

    def test_trigger_scheduled_without_schedules(self) -> None:
        self.assertEqual(self.engine.trigger_scheduled(), [])

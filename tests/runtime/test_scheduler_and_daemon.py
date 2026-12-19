"""Comprehensive unit and integration tests for TaskScheduler, CronParser, and DaemonInstaller.

Tests cover:
- 5-field cron parsing (wildcards, steps, ranges, lists, step-ranges, invalid expressions)
- Cron matching and next_run_after evaluation across boundaries
- ScheduledJob serialization and defaults
- TaskScheduler persistence, job registry management, due job calculation
- Due job execution via orchestrator, state transitions, and webhook failure alerts
- DaemonInstaller plist and systemd unit generation, dry-run safety, and status inspection
- CLI commands: 'hex schedule' (add, list, remove, run-due) and 'hex daemon' (install, status)
"""

from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from harness_core.capabilities.webhooks import WebhookConfig, WebhookNotifier
from harness_core.client.cli import main
from harness_core.runtime.daemon import DaemonConfig, DaemonInstaller
from harness_core.runtime.scheduler import CronParser, ScheduledJob, TaskScheduler, _tick_lock


class TestCronParser(unittest.TestCase):
    """Unit tests for pure Python 5-field CronParser."""

    def test_cron_every_minute(self):
        p = CronParser("* * * * *")
        self.assertTrue(p.is_valid())
        dt = datetime(2026, 11, 2, 14, 35, 10, tzinfo=timezone.utc)
        self.assertTrue(p.matches(dt))
        next_dt = p.next_run_after(dt)
        self.assertEqual(next_dt, datetime(2026, 11, 2, 14, 36, 0, tzinfo=timezone.utc))

    def test_cron_step_minute(self):
        p = CronParser("*/15 * * * *")
        self.assertTrue(p.is_valid())
        # Matches at minute 0, 15, 30, 45
        self.assertTrue(p.matches(datetime(2026, 11, 2, 10, 0, tzinfo=timezone.utc)))
        self.assertTrue(p.matches(datetime(2026, 11, 2, 10, 30, tzinfo=timezone.utc)))
        self.assertFalse(p.matches(datetime(2026, 11, 2, 10, 10, tzinfo=timezone.utc)))

        base = datetime(2026, 11, 2, 10, 14, 59, tzinfo=timezone.utc)
        nxt = p.next_run_after(base)
        self.assertEqual(nxt.minute, 15)

    def test_cron_specific_time_daily(self):
        p = CronParser("0 2 * * *")
        self.assertTrue(p.is_valid())
        dt_match = datetime(2026, 11, 2, 2, 0, tzinfo=timezone.utc)
        self.assertTrue(p.matches(dt_match))
        dt_no_match = datetime(2026, 11, 2, 2, 1, tzinfo=timezone.utc)
        self.assertFalse(p.matches(dt_no_match))

        # Next run after 02:00 should be tomorrow at 02:00
        nxt = p.next_run_after(dt_match)
        self.assertEqual(nxt, datetime(2026, 11, 3, 2, 0, tzinfo=timezone.utc))

    def test_cron_weekday_range_and_lists(self):
        # Mon-Fri at 09:00
        p = CronParser("0 9 * * 1-5")
        self.assertTrue(p.is_valid())
        # 2026-11-02 is Monday (dow=1)
        mon = datetime(2026, 11, 2, 9, 0, tzinfo=timezone.utc)
        self.assertTrue(p.matches(mon))
        # 2026-11-07 is Saturday (dow=6)
        sat = datetime(2026, 11, 7, 9, 0, tzinfo=timezone.utc)
        self.assertFalse(p.matches(sat))

        # Next run after Friday 09:00 is Monday 09:00
        fri = datetime(2026, 11, 6, 9, 0, tzinfo=timezone.utc)
        nxt = p.next_run_after(fri)
        self.assertEqual(nxt, datetime(2026, 11, 9, 9, 0, tzinfo=timezone.utc))

    def test_cron_sunday_zero_and_seven(self):
        # 0 and 7 are both Sunday
        p0 = CronParser("0 12 * * 0")
        p7 = CronParser("0 12 * * 7")
        self.assertTrue(p0.is_valid())
        self.assertTrue(p7.is_valid())

        # 2026-11-08 is a Sunday
        sun = datetime(2026, 11, 8, 12, 0, tzinfo=timezone.utc)
        self.assertTrue(p0.matches(sun))
        self.assertTrue(p7.matches(sun))

    def test_cron_step_range_and_complex_lists(self):
        # minute 1-10/2: 1, 3, 5, 7, 9
        p = CronParser("1-10/2 10 1,15 * *")
        self.assertTrue(p.is_valid())
        self.assertTrue(p.matches(datetime(2026, 11, 1, 10, 1, tzinfo=timezone.utc)))
        self.assertTrue(p.matches(datetime(2026, 11, 1, 10, 9, tzinfo=timezone.utc)))
        self.assertFalse(p.matches(datetime(2026, 11, 1, 10, 2, tzinfo=timezone.utc)))
        self.assertFalse(p.matches(datetime(2026, 11, 2, 10, 1, tzinfo=timezone.utc)))

    def test_invalid_cron_expressions(self):
        invalid_expressions = [
            "",
            "   ",
            "* * * *",  # 4 fields
            "* * * * * *",  # 6 fields
            "60 * * * *",  # minute out of range (0-59)
            "* 24 * * *",  # hour out of range (0-23)
            "* * 32 * *",  # day out of range (1-31)
            "* * * 13 *",  # month out of range (1-12)
            "* * * * 8",  # dow out of range (0-7)
            "*/0 * * * *",  # step is zero
            "10-5 * * * *",  # reversed range
            "foo * * * *",  # non-numeric
            "*/-5 * * * *",  # negative step
        ]
        for expr in invalid_expressions:
            p = CronParser(expr)
            self.assertFalse(p.is_valid(), f"Expected '{expr}' to be invalid")
            with self.assertRaises(ValueError):
                p.next_run_after(datetime.now(timezone.utc))

    def test_vixie_dom_dow_or_when_both_restricted(self):
        # B43: "0 0 13 * 5" runs on the 13th OR any Friday (Vixie OR).
        p = CronParser("0 0 13 * 5")
        self.assertTrue(p.is_valid())
        fri_not_13 = datetime(2026, 11, 6, 0, 0, tzinfo=timezone.utc)  # Friday, day 6
        self.assertTrue(p.matches(fri_not_13))
        thirteenth_not_fri = datetime(2026, 10, 13, 0, 0, tzinfo=timezone.utc)  # Tuesday, day 13
        self.assertTrue(p.matches(thirteenth_not_fri))
        neither = datetime(2026, 11, 3, 0, 0, tzinfo=timezone.utc)  # Tuesday, day 3
        self.assertFalse(p.matches(neither))

    def test_vixie_or_next_run_picks_earlier_dow(self):
        p = CronParser("0 0 13 * 5")
        base = datetime(2026, 11, 3, 0, 0, tzinfo=timezone.utc)  # Tuesday
        nxt = p.next_run_after(base)
        # Friday the 6th arrives before the 13th; AND semantics would skip to the 13th.
        self.assertEqual(nxt, datetime(2026, 11, 6, 0, 0, tzinfo=timezone.utc))

    def test_vixie_dom_only_when_dow_star(self):
        p = CronParser("0 0 13 * *")
        self.assertTrue(p.matches(datetime(2026, 11, 13, 0, 0, tzinfo=timezone.utc)))
        self.assertFalse(p.matches(datetime(2026, 11, 6, 0, 0, tzinfo=timezone.utc)))

    def test_vixie_dow_only_when_dom_star(self):
        p = CronParser("0 0 * * 5")
        self.assertTrue(p.matches(datetime(2026, 11, 6, 0, 0, tzinfo=timezone.utc)))
        self.assertFalse(p.matches(datetime(2026, 11, 3, 0, 0, tzinfo=timezone.utc)))


class TestScheduledJob(unittest.TestCase):
    """Unit tests for ScheduledJob serialization and defaults."""

    def test_job_defaults_and_roundtrip(self):
        job = ScheduledJob(
            cron_expr="0 3 * * *",
            goal="Run security audit",
            project_id="cve_monitor",
        )
        self.assertTrue(job.job_id.startswith("job_"))
        self.assertTrue(job.enabled)
        self.assertIsNotNone(job.created_at)

        data = job.to_dict()
        self.assertEqual(data["cron_expr"], "0 3 * * *")
        self.assertEqual(data["goal"], "Run security audit")
        self.assertEqual(data["project_id"], "cve_monitor")

        reconstructed = ScheduledJob.from_dict(data)
        self.assertEqual(reconstructed.job_id, job.job_id)
        self.assertEqual(reconstructed.cron_expr, job.cron_expr)
        self.assertEqual(reconstructed.goal, job.goal)
        self.assertEqual(reconstructed.project_id, job.project_id)
        self.assertEqual(reconstructed.enabled, job.enabled)


class TestTaskScheduler(unittest.TestCase):
    """Integration and unit tests for TaskScheduler."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="hex_test_scheduler_")
        self.storage_path = Path(self.tmp_dir) / "schedules.json"
        self.scheduler = TaskScheduler(storage_path=self.storage_path)

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_add_and_list_jobs(self):
        self.assertEqual(len(self.scheduler.list_jobs()), 0)

        job1 = self.scheduler.add_job("0 3 * * *", "Nightly cleanup", project_id="p1")
        self.assertTrue(job1.job_id.startswith("job_"))
        self.assertIsNotNone(job1.next_run)

        job2 = self.scheduler.add_job("*/10 * * * *", "Poll webhook", project_id="p2")
        self.assertTrue(job2.job_id.startswith("job_"))

        jobs = self.scheduler.list_jobs()
        self.assertEqual(len(jobs), 2)
        self.assertEqual([j.goal for j in jobs], ["Nightly cleanup", "Poll webhook"])

        # Verify atomic persistence to disk
        self.assertTrue(self.storage_path.is_file())
        with open(self.storage_path, encoding="utf-8") as f:
            disk_data = json.load(f)
            self.assertEqual(len(disk_data), 2)

    def test_add_invalid_job_raises(self):
        with self.assertRaises(ValueError):
            self.scheduler.add_job("invalid_cron", "Should fail")

    def test_remove_job(self):
        job1 = self.scheduler.add_job("0 0 * * *", "Job 1")
        job2 = self.scheduler.add_job("0 1 * * *", "Job 2")
        self.assertEqual(len(self.scheduler.list_jobs()), 2)

        self.assertTrue(self.scheduler.remove_job(job1.job_id))
        self.assertEqual(len(self.scheduler.list_jobs()), 1)
        self.assertEqual(self.scheduler.list_jobs()[0].job_id, job2.job_id)

        # Removing non-existent job returns False
        self.assertFalse(self.scheduler.remove_job("job_nonexistent"))

    def test_get_due_jobs(self):
        # Job due in past
        j1 = ScheduledJob(
            cron_expr="* * * * *",
            goal="Due job",
            next_run="2026-11-01T00:00:00+00:00",
            enabled=True,
        )
        # Job due in future
        j2 = ScheduledJob(
            cron_expr="* * * * *",
            goal="Future job",
            next_run="2026-11-05T00:00:00+00:00",
            enabled=True,
        )
        # Job disabled
        j3 = ScheduledJob(
            cron_expr="* * * * *",
            goal="Disabled job",
            next_run="2026-11-01T00:00:00+00:00",
            enabled=False,
        )
        self.scheduler.save_jobs([j1, j2, j3])

        eval_time = datetime(2026, 11, 2, 12, 0, 0, tzinfo=timezone.utc)
        due = self.scheduler.get_due_jobs(now=eval_time)
        self.assertEqual(len(due), 1)
        self.assertEqual(due[0].goal, "Due job")

    def test_execute_due_jobs_happy_path(self):
        job = ScheduledJob(
            cron_expr="*/5 * * * *",
            goal="Execute healthcheck",
            next_run="2026-11-01T10:00:00+00:00",
        )
        self.scheduler.save_jobs([job])

        mock_orch = MagicMock()
        mock_orch.submit_and_run.return_value = {
            "task_id": "tsk_12345",
            "status": "COMPLETED",
        }

        mock_notifier = MagicMock(spec=WebhookNotifier)

        now = datetime(2026, 11, 1, 10, 0, 0, tzinfo=timezone.utc)
        results = self.scheduler.execute_due_jobs(mock_orch, notifier=mock_notifier, now=now)

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["task_result"]["status"], "COMPLETED")
        self.assertIsNone(results[0]["error"])

        # Orchestrator called once
        mock_orch.submit_and_run.assert_called_once()
        # Notifier alert NOT dispatched on success
        mock_notifier.send_alert.assert_not_called()

        # Job state updated on disk
        updated_jobs = self.scheduler.list_jobs()
        self.assertEqual(len(updated_jobs), 1)
        self.assertIsNotNone(updated_jobs[0].last_run)
        # next_run advanced
        next_dt = datetime.fromisoformat(updated_jobs[0].next_run)
        self.assertGreater(next_dt, now)

    def test_execute_due_jobs_failure_sends_alert(self):
        job = ScheduledJob(
            cron_expr="0 1 * * *",
            goal="Fail task goal",
            next_run="2026-11-01T01:00:00+00:00",
        )
        self.scheduler.save_jobs([job])

        mock_orch = MagicMock()
        mock_orch.submit_and_run.return_value = {
            "task_id": "tsk_failed",
            "status": "FAILED",
            "terminal_reason": "Out of memory in sandbox",
        }

        mock_notifier = MagicMock(spec=WebhookNotifier)

        now = datetime(2026, 11, 1, 1, 0, 0, tzinfo=timezone.utc)
        results = self.scheduler.execute_due_jobs(mock_orch, notifier=mock_notifier, now=now)

        self.assertEqual(len(results), 1)
        self.assertIn("Out of memory", results[0]["error"])

        # Alert sent via notifier
        mock_notifier.send_alert.assert_called_once()
        alert_args = mock_notifier.send_alert.call_args[1]
        self.assertIn(job.job_id, alert_args["title"])
        self.assertIn("Out of memory", alert_args["message"])

        # Next run still advanced despite failure to prevent retry loops
        updated_jobs = self.scheduler.list_jobs()
        self.assertGreater(datetime.fromisoformat(updated_jobs[0].next_run), now)


class TestSchedulerTickLocking(unittest.TestCase):
    """B38: inter-process tick lock, durable claim-before-execute, catch-up."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="hex_test_sched_lock_")
        self.storage_path = Path(self.tmp_dir) / "schedules.json"
        self.scheduler = TaskScheduler(storage_path=self.storage_path)
        self.lock_path = self.storage_path.with_name(self.storage_path.name + ".lock")

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_concurrent_tick_is_skipped(self):
        job = ScheduledJob(cron_expr="* * * * *", goal="g", next_run="2026-11-01T00:00:00+00:00")
        self.scheduler.save_jobs([job])
        mock_orch = MagicMock()
        now = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)
        # A second tick holding the lock must make execute_due_jobs skip entirely.
        with _tick_lock(self.lock_path) as acquired:
            self.assertTrue(acquired)
            results = self.scheduler.execute_due_jobs(mock_orch, now=now)
        self.assertEqual(results, [])
        mock_orch.submit_and_run.assert_not_called()
        # Skipped tick leaves the job untouched (still due for the next free tick).
        self.assertEqual(self.scheduler.list_jobs()[0].next_run, "2026-11-01T00:00:00+00:00")

    def test_crash_after_claim_does_not_refire(self):
        class SimulatedCrash(BaseException):
            pass

        job = ScheduledJob(cron_expr="*/5 * * * *", goal="g", next_run="2026-11-01T10:00:00+00:00")
        self.scheduler.save_jobs([job])
        now = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)
        mock_orch = MagicMock()

        def crash(req, auto_execute=True):
            # The claim must already be durable on disk before execution begins.
            on_disk = self.scheduler.list_jobs()[0]
            assert datetime.fromisoformat(on_disk.next_run) > now, "claim not persisted before run"
            raise SimulatedCrash()

        mock_orch.submit_and_run.side_effect = crash
        with self.assertRaises(SimulatedCrash):
            self.scheduler.execute_due_jobs(mock_orch, now=now)

        after = self.scheduler.list_jobs()[0]
        self.assertGreater(datetime.fromisoformat(after.next_run), now)
        # A subsequent tick at the same time must not refire the claimed occurrence.
        mock_orch2 = MagicMock()
        self.assertEqual(self.scheduler.execute_due_jobs(mock_orch2, now=now), [])
        mock_orch2.submit_and_run.assert_not_called()

    def test_catch_up_coalesces_missed_intervals(self):
        job = ScheduledJob(cron_expr="* * * * *", goal="g", next_run="2026-11-01T00:00:00+00:00")
        self.scheduler.save_jobs([job])
        now = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)  # ~1.5 days overdue
        mock_orch = MagicMock()
        mock_orch.submit_and_run.return_value = {"status": "COMPLETED"}
        results = self.scheduler.execute_due_jobs(mock_orch, now=now)
        self.assertEqual(len(results), 1)  # one catch-up fire, not one per missed minute
        mock_orch.submit_and_run.assert_called_once()
        nxt = datetime.fromisoformat(self.scheduler.list_jobs()[0].next_run)
        self.assertEqual(nxt, datetime(2026, 11, 2, 12, 1, tzinfo=timezone.utc))

    def test_corrupt_next_run_repaired_not_perpetually_due(self):
        job = ScheduledJob(cron_expr="*/5 * * * *", goal="g", next_run="not-a-timestamp")
        self.scheduler.save_jobs([job])
        now = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)
        mock_orch = MagicMock()
        mock_orch.submit_and_run.return_value = {"status": "COMPLETED"}
        results = self.scheduler.execute_due_jobs(mock_orch, now=now)
        self.assertEqual(len(results), 1)
        nxt = datetime.fromisoformat(self.scheduler.list_jobs()[0].next_run)  # repaired to valid
        self.assertGreater(nxt, now)
        mock_orch2 = MagicMock()
        self.assertEqual(self.scheduler.execute_due_jobs(mock_orch2, now=now), [])
        mock_orch2.submit_and_run.assert_not_called()


class TestDaemonInstaller(unittest.TestCase):
    """Unit tests for macOS LaunchAgent plist and Linux systemd unit generation."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="hex_test_daemon_")
        self.cfg = DaemonConfig(
            service_name="ai.hex.testdaemon",
            description="Test HEX Daemon Service",
            python_path="/usr/bin/python3",
            hex_args=["schedule", "run-due"],
            data_dir=os.path.join(self.tmp_dir, "data"),
            config_dir=os.path.join(self.tmp_dir, "config"),
            interval_seconds=120,
            log_dir=os.path.join(self.tmp_dir, "logs"),
        )
        self.installer = DaemonInstaller(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_generate_launchd_plist(self):
        plist = self.installer.generate_launchd_plist()
        self.assertIn("<!DOCTYPE plist PUBLIC", plist)
        self.assertIn("<key>Label</key>", plist)
        self.assertIn("<string>ai.hex.testdaemon</string>", plist)
        self.assertIn("<string>/usr/bin/python3</string>", plist)
        self.assertIn("<string>run-due</string>", plist)
        self.assertIn("<key>StartInterval</key>", plist)
        self.assertIn("<integer>120</integer>", plist)
        self.assertIn("<key>HEX_DATA_DIR</key>", plist)
        self.assertIn("<key>HEX_CONFIG</key>", plist)
        self.assertIn("daemon.stdout.log", plist)
        self.assertIn("daemon.stderr.log", plist)

    def test_install_launchd_dry_run(self):
        res = self.installer.install_launchd(dry_run=True)
        self.assertEqual(res["status"], "dry_run")
        self.assertEqual(res["platform"], "launchd")
        self.assertIn("ai.hex.testdaemon", res["content"])

    def test_install_launchd_real_write(self):
        target = Path(self.tmp_dir) / "ai.hex.testdaemon.plist"
        res = self.installer.install_launchd(target_path=target, dry_run=False)
        self.assertEqual(res["status"], "installed")
        self.assertTrue(target.is_file())
        content = target.read_text(encoding="utf-8")
        self.assertIn("ai.hex.testdaemon", content)

    def test_generate_systemd_unit_user_and_system(self):
        unit_user = self.installer.generate_systemd_unit(user=True)
        self.assertIn("[Unit]", unit_user)
        self.assertIn("Description=Test HEX Daemon Service", unit_user)
        self.assertIn("ExecStart=/usr/bin/python3 -m harness_core.client.cli schedule run-due", unit_user)
        self.assertIn('Environment="HEX_DATA_DIR=', unit_user)
        self.assertIn("WantedBy=default.target", unit_user)

        unit_sys = self.installer.generate_systemd_unit(user=False)
        self.assertIn("WantedBy=multi-user.target", unit_sys)

    def test_install_systemd_dry_run(self):
        res = self.installer.install_systemd(user=True, dry_run=True)
        self.assertEqual(res["status"], "dry_run")
        self.assertEqual(res["platform"], "systemd")
        self.assertIn("ExecStart=", res["content"])

    def test_install_systemd_real_write(self):
        target = Path(self.tmp_dir) / "ai.hex.testdaemon.service"
        res = self.installer.install_systemd(user=True, target_path=target, dry_run=False)
        self.assertEqual(res["status"], "installed")
        self.assertTrue(target.is_file())
        content = target.read_text(encoding="utf-8")
        self.assertIn("Description=Test HEX Daemon Service", content)

    def test_get_daemon_status(self):
        status = self.installer.get_daemon_status()
        self.assertIn("platform", status)
        self.assertIn("installed", status)
        self.assertIn("active", status)

    # --- B39: one-shot interval contracts (no keep-alive/restart loops) ---

    def test_launchd_one_shot_has_no_keep_alive(self):
        plist = self.installer.generate_launchd_plist()
        # KeepAlive restarts a one-shot immediately on exit; StartInterval must
        # drive the cadence instead.
        self.assertNotIn("<key>KeepAlive</key>", plist)
        self.assertIn("<key>StartInterval</key>", plist)
        self.assertIn("<integer>120</integer>", plist)

    def test_launchd_keep_alive_is_opt_in_for_persistent_services(self):
        cfg = DaemonConfig(service_name="ai.hex.persistent", keep_alive=True)
        plist = DaemonInstaller(cfg).generate_launchd_plist()
        self.assertIn("<key>KeepAlive</key>", plist)
        self.assertIn("<true/>", plist)

    def test_systemd_one_shot_has_no_restart_loop(self):
        unit = self.installer.generate_systemd_unit(user=True)
        self.assertIn("Type=oneshot", unit)
        self.assertNotIn("Restart=always", unit)
        self.assertNotIn("RestartSec=", unit)
        self.assertNotIn("Type=simple", unit)

    def test_systemd_timer_drives_interval(self):
        timer = self.installer.generate_systemd_timer()
        self.assertIn("[Timer]", timer)
        self.assertIn("Unit=ai.hex.testdaemon.service", timer)
        self.assertIn("OnBootSec=120", timer)
        self.assertIn("OnUnitActiveSec=120", timer)
        self.assertIn("Persistent=true", timer)
        self.assertIn("WantedBy=timers.target", timer)

    def test_install_systemd_dry_run_includes_timer(self):
        res = self.installer.install_systemd(user=True, dry_run=True)
        self.assertIn("timer_path", res)
        self.assertIn("timer_content", res)
        self.assertTrue(res["timer_path"].endswith(".timer"))
        self.assertIn("OnUnitActiveSec=120", res["timer_content"])

    def test_install_systemd_writes_service_and_timer(self):
        target = Path(self.tmp_dir) / "ai.hex.testdaemon.service"
        res = self.installer.install_systemd(user=True, target_path=target, dry_run=False)
        self.assertEqual(res["status"], "installed")
        self.assertTrue(target.is_file())
        timer_target = target.with_suffix(".timer")
        self.assertTrue(timer_target.is_file())
        self.assertIn("OnUnitActiveSec=120", timer_target.read_text(encoding="utf-8"))
        self.assertEqual(res["timer_path"], str(timer_target))

    # --- B39: Windows Task Scheduler backend ---

    def test_generate_task_scheduler_xml(self):
        xml = self.installer.generate_task_scheduler_xml()
        self.assertIn("<Task version=\"1.2\"", xml)
        self.assertIn("<TimeTrigger>", xml)
        self.assertIn("<Repetition>", xml)
        self.assertIn("<Interval>PT120S</Interval>", xml)
        self.assertIn("<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>", xml)
        self.assertIn("<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>", xml)
        self.assertIn("<Command>/usr/bin/python3</Command>", xml)
        self.assertIn("schedule run-due", xml)
        self.assertIn("--data-dir", xml)

    def test_task_scheduler_xml_escapes_special_chars(self):
        cfg = DaemonConfig(
            service_name="ai.hex.amp",
            description="A & B <test>",
            python_path="C:\\Python\\python.exe",
            data_dir="C:\\Users\\a&b\\data",
        )
        xml = DaemonInstaller(cfg).generate_task_scheduler_xml()
        self.assertIn("A &amp; B &lt;test&gt;", xml)
        self.assertNotIn("A & B <test>", xml)

    def test_install_windows_task_dry_run(self):
        res = self.installer.install_windows_task(dry_run=True)
        self.assertEqual(res["status"], "dry_run")
        self.assertEqual(res["platform"], "schtasks")
        self.assertEqual(res["task_name"], "ai.hex.testdaemon")
        self.assertIn("<Task version=\"1.2\"", res["content"])

    def test_windows_status_is_platform_aware(self):
        with patch("harness_core.runtime.daemon.platform.system", return_value="Windows"), \
             patch("harness_core.runtime.daemon.subprocess.run") as run:
            run.return_value = MagicMock(
                returncode=0,
                stdout="Status: Ready\nScheduled Task State: Enabled\n",
                stderr="",
            )
            status = self.installer.get_daemon_status()
        self.assertEqual(status["platform"], "schtasks")
        self.assertTrue(status["installed"])
        self.assertTrue(status["active"])
        self.assertEqual(status["task_name"], "ai.hex.testdaemon")

    def test_windows_status_disabled_is_not_active(self):
        with patch("harness_core.runtime.daemon.platform.system", return_value="Windows"), \
             patch("harness_core.runtime.daemon.subprocess.run") as run:
            run.return_value = MagicMock(
                returncode=0,
                stdout="Scheduled Task State: Disabled\n",
                stderr="",
            )
            status = self.installer.get_daemon_status()
        self.assertTrue(status["installed"])
        self.assertFalse(status["active"])

    def test_uninstall_windows_deletes_task(self):
        with patch("harness_core.runtime.daemon.platform.system", return_value="Windows"), \
             patch("harness_core.runtime.daemon.subprocess.run") as run:
            run.side_effect = [
                MagicMock(returncode=0, stdout="Status: Ready\n", stderr=""),
                MagicMock(returncode=0, stdout="SUCCESS", stderr=""),
            ]
            res = self.installer.uninstall_daemon()
        self.assertEqual(res["status"], "uninstalled")
        self.assertEqual(res["platform"], "schtasks")
        self.assertTrue(res["removed"])
        delete_cmd = run.call_args_list[1][0][0]
        self.assertEqual(delete_cmd[:2], ["schtasks", "/Delete"])
        self.assertIn("/F", delete_cmd)

    def test_uninstall_windows_dry_run(self):
        with patch("harness_core.runtime.daemon.platform.system", return_value="Windows"), \
             patch("harness_core.runtime.daemon.subprocess.run") as run:
            run.return_value = MagicMock(returncode=0, stdout="Status: Ready\n", stderr="")
            res = self.installer.uninstall_daemon(dry_run=True)
        self.assertEqual(res["status"], "dry_run")
        self.assertEqual(res["platform"], "schtasks")
        self.assertTrue(res["removed"])


class TestCliScheduleAndDaemon(unittest.TestCase):
    """Integration tests for CLI 'hex schedule' and 'hex daemon' subcommands."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="hex_test_cli_")
        self.storage_path = Path(self.tmp_dir) / "schedules.json"
        self.data_dir = Path(self.tmp_dir) / "data"

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_cli_schedule_add_and_list(self):
        # 1. Add job
        out = io.StringIO()
        with patch("sys.stdout", out):
            code = main([
                "--data-dir", str(self.data_dir),
                "schedule",
                "add",
                "0 2 * * *",
                "--goal", "Nightly CVE check",
                "--project", "sec_ops",
                "--storage-path", str(self.storage_path),
            ])
        self.assertEqual(code, 0)
        resp = json.loads(out.getvalue())
        self.assertEqual(resp["status"], "added")
        self.assertEqual(resp["goal"], "Nightly CVE check")
        job_id = resp["job_id"]

        # 2. List jobs
        out_list = io.StringIO()
        with patch("sys.stdout", out_list):
            code_list = main([
                "--data-dir", str(self.data_dir),
                "schedule",
                "list",
                "--storage-path", str(self.storage_path),
            ])
        self.assertEqual(code_list, 0)
        jobs = json.loads(out_list.getvalue())
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["job_id"], job_id)

        # 3. Remove job
        out_rm = io.StringIO()
        with patch("sys.stdout", out_rm):
            code_rm = main([
                "--data-dir", str(self.data_dir),
                "schedule",
                "remove",
                job_id,
                "--storage-path", str(self.storage_path),
            ])
        self.assertEqual(code_rm, 0)
        rm_resp = json.loads(out_rm.getvalue())
        self.assertEqual(rm_resp["status"], "removed")

    def test_cli_schedule_run_due(self):
        # Add a job that is already due
        scheduler = TaskScheduler(storage_path=self.storage_path)
        job = ScheduledJob(
            cron_expr="* * * * *",
            goal="Test run due goal",
            next_run="2026-11-01T00:00:00+00:00",
        )
        scheduler.save_jobs([job])

        out = io.StringIO()
        with patch("sys.stdout", out), patch("harness_core.core.orchestrator.HarnessOrchestrator") as mock_orch_cls:
            mock_orch = MagicMock()
            mock_orch.submit_and_run.return_value = {
                "task_id": "tsk_cli_test",
                "status": "COMPLETED",
            }
            mock_orch_cls.return_value = mock_orch

            code = main([
                "--data-dir", str(self.data_dir),
                "schedule",
                "run-due",
                "--once",
                "--storage-path", str(self.storage_path),
            ])

        self.assertEqual(code, 0)
        resp = json.loads(out.getvalue())
        self.assertEqual(resp["status"], "completed")
        self.assertEqual(resp["executed_count"], 1)

    def test_cli_daemon_install_dry_run(self):
        out = io.StringIO()
        with patch("sys.stdout", out):
            code = main([
                "--data-dir", str(self.data_dir),
                "daemon",
                "install",
                "--dry-run",
            ])
        self.assertEqual(code, 0)
        resp = json.loads(out.getvalue())
        self.assertEqual(resp["status"], "dry_run")
        self.assertIn("content", resp)

    def test_cli_daemon_status(self):
        out = io.StringIO()
        with patch("sys.stdout", out):
            code = main([
                "--data-dir", str(self.data_dir),
                "daemon",
                "status",
            ])
        self.assertEqual(code, 0)
        resp = json.loads(out.getvalue())
        self.assertIn("platform", resp)
        self.assertIn("installed", resp)

    def test_cli_daemon_install_schtasks_dry_run(self):
        out = io.StringIO()
        with patch("sys.stdout", out):
            code = main([
                "--data-dir", str(self.data_dir),
                "daemon",
                "install",
                "--schtasks",
                "--dry-run",
            ])
        self.assertEqual(code, 0)
        resp = json.loads(out.getvalue())
        self.assertEqual(resp["status"], "dry_run")
        self.assertEqual(resp["platform"], "schtasks")
        self.assertIn("<Task version=\"1.2\"", resp["content"])

    def test_cli_daemon_install_auto_detects_windows(self):
        out = io.StringIO()
        with patch("platform.system", return_value="Windows"), patch("sys.stdout", out):
            code = main([
                "--data-dir", str(self.data_dir),
                "daemon",
                "install",
                "--dry-run",
            ])
        self.assertEqual(code, 0)
        resp = json.loads(out.getvalue())
        self.assertEqual(resp["platform"], "schtasks")
        self.assertIn("content", resp)


if __name__ == "__main__":
    unittest.main()


class TestSchedulerMutationLocking(unittest.TestCase):
    """Mutations must share the tick lock so a concurrent tick cannot clobber them."""

    def setUp(self) -> None:
        self.tmp_path = Path(tempfile.mkdtemp())

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_path, ignore_errors=True)

    def test_add_and_remove_take_the_tick_lock(self) -> None:
        from contextlib import contextmanager

        scheduler = TaskScheduler(self.tmp_path / "schedules.json")
        entered: list[Path] = []

        @contextmanager
        def recording_lock(lock_path):
            entered.append(Path(lock_path))
            yield True

        with patch("harness_core.runtime.scheduler._tick_lock", recording_lock):
            job = scheduler.add_job("*/5 * * * *", "goal")
            self.assertTrue(scheduler.remove_job(job.job_id))

        self.assertEqual(len(entered), 2)
        self.assertEqual(entered[0], self.tmp_path / "schedules.json.lock")

    def test_mutation_times_out_when_lock_is_held(self) -> None:
        from contextlib import contextmanager

        scheduler = TaskScheduler(self.tmp_path / "schedules.json", lock_timeout=0.05)

        @contextmanager
        def busy_lock(lock_path):
            yield False

        with patch("harness_core.runtime.scheduler._tick_lock", busy_lock):
            with self.assertRaises(TimeoutError):
                scheduler.add_job("*/5 * * * *", "goal")


class TestSchedulerPaths(unittest.TestCase):
    """Due-job selection and tick-skip branches."""

    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp()
        self.scheduler = TaskScheduler(Path(self._tmp) / "schedules.json")

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_disabled_job_is_not_due(self) -> None:
        self.scheduler.add_job("* * * * *", "goal")
        jobs = self.scheduler.load_jobs()
        jobs[0].enabled = False
        self.scheduler.save_jobs(jobs)
        self.assertEqual(self.scheduler.get_due_jobs(), [])

    def test_invalid_next_run_is_treated_as_due(self) -> None:
        job = self.scheduler.add_job("* * * * *", "goal")
        jobs = self.scheduler.load_jobs()
        jobs[0].next_run = "not-a-timestamp"
        self.scheduler.save_jobs(jobs)
        self.assertEqual([item.job_id for item in self.scheduler.get_due_jobs()], [job.job_id])

    def test_compute_next_run_falls_back_on_invalid_cron(self) -> None:
        broken = ScheduledJob(cron_expr="not a cron", goal="x")
        self.assertTrue(self.scheduler._compute_next_run(broken, datetime.now(timezone.utc)))

    def test_execute_due_jobs_skips_when_lock_is_held(self) -> None:
        from contextlib import contextmanager

        @contextmanager
        def busy(lock_path):
            yield False

        with patch("harness_core.runtime.scheduler._tick_lock", busy):
            self.assertEqual(self.scheduler.execute_due_jobs(MagicMock()), [])

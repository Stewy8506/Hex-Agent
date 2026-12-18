"""Unit and integration tests for PTY ProcessRegistry and CircularOutputBuffer."""

import ctypes
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from ctypes import wintypes
from pathlib import Path
from unittest.mock import patch

from harness_core.runtime.process_registry import (
    CircularOutputBuffer,
    ProcessRegistry,
    ProcessSession,
    ProcessStatus,
    get_process_registry,
    reset_process_registry,
    strip_ansi,
)
from harness_core.runtime.windows_job import WindowsJob, _WindowsProcess, spawn_windows_process


class TestCircularOutputBuffer(unittest.TestCase):
    """Test suite for CircularOutputBuffer ring buffer operations."""

    def test_buffer_rollover_and_cumulative_chars(self) -> None:
        buf = CircularOutputBuffer(max_chars=100)
        buf.append("a" * 60)
        self.assertEqual(buf.total_chars, 60)

        buf.append("b" * 60)
        self.assertEqual(buf.total_chars, 120)

        # Buffer should be trimmed to the last 100 characters (20 'a's and 60 'b's? Wait: 40 'a's and 60 'b's)
        slice_text, total, has_more = buf.read(offset=0, limit=200)
        self.assertEqual(len(slice_text), 100)
        self.assertEqual(total, 120)
        self.assertFalse(has_more)
        self.assertEqual(slice_text, "a" * 40 + "b" * 60)

    def test_buffer_read_slices(self) -> None:
        buf = CircularOutputBuffer(max_chars=50)
        buf.append("0123456789")

        # Read first 5 chars
        slice_text, total, has_more = buf.read(offset=0, limit=5)
        self.assertEqual(slice_text, "01234")
        self.assertEqual(total, 10)
        self.assertTrue(has_more)

        # Read next 5 chars
        slice_text, total, has_more = buf.read(offset=5, limit=5)
        self.assertEqual(slice_text, "56789")
        self.assertEqual(total, 10)
        self.assertFalse(has_more)

        # Read beyond end
        slice_text, total, has_more = buf.read(offset=10, limit=5)
        self.assertEqual(slice_text, "")
        self.assertFalse(has_more)

    def test_get_tail_and_strip_ansi(self) -> None:
        buf = CircularOutputBuffer(max_chars=100)
        text_with_ansi = "\x1b[31mError:\x1b[0m disk full"
        buf.append(text_with_ansi)

        raw_tail = buf.get_tail(50)
        self.assertIn("\x1b[31m", raw_tail)

        clean_tail = buf.get_tail(50, strip_ansi=True)
        self.assertEqual(clean_tail, "Error: disk full")

    def test_clear_buffer(self) -> None:
        buf = CircularOutputBuffer(max_chars=50)
        buf.append("hello world")
        self.assertEqual(buf.total_chars, 11)

        buf.clear()
        self.assertEqual(buf.total_chars, 0)
        slice_text, total, _ = buf.read(0, 100)
        self.assertEqual(slice_text, "")
        self.assertEqual(total, 0)


class TestProcessRegistry(unittest.TestCase):
    """Test suite for ProcessRegistry process supervision and lifecycle."""

    def setUp(self) -> None:
        reset_process_registry()
        self.registry = ProcessRegistry()

    def tearDown(self) -> None:
        self.registry.cleanup_all()
        self.registry.close()
        reset_process_registry()

    def test_fast_exiting_command_pty(self) -> None:
        """Verify fast-exiting command terminates with status completed and exit code 0."""
        session = self.registry.spawn('echo "hello from pty"', use_pty=True)
        self.assertTrue(session.id.startswith("proc_"))

        result = self.registry.wait(session.id, timeout=5.0)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["exit_code"], 0)

        output_res = self.registry.read_output(session.id)
        self.assertIn("hello from pty", output_res["output"])
        self.assertEqual(output_res["status"], "completed")

    def test_fast_exiting_command_pipe(self) -> None:
        """Verify fast-exiting command runs cleanly in pipe fallback mode."""
        session = self.registry.spawn('echo "hello from pipe"', use_pty=False)
        self.assertFalse(session.pty_enabled)

        result = self.registry.wait(session.id, timeout=5.0)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["exit_code"], 0)

        output_res = self.registry.read_output(session.id)
        self.assertIn("hello from pipe", output_res["output"])

    def test_failing_command(self) -> None:
        """Verify failing command updates status to failed and preserves nonzero exit code."""
        session = self.registry.spawn("exit 42", use_pty=True)
        result = self.registry.wait(session.id, timeout=5.0)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["exit_code"], 42)

    def test_streaming_background_command(self) -> None:
        """Verify background process streams output incrementally into ring buffer."""
        cmd = f'"{sys.executable}" -u -c "import time; print(\'chunk_one\'); time.sleep(0.3); print(\'chunk_two\')"'
        session = self.registry.spawn(cmd, use_pty=True)

        # Wait briefly for first chunk
        time.sleep(0.2)
        out1 = self.registry.read_output(session.id)
        self.assertIn("chunk_one", out1["output"])

        # Wait for process completion
        result = self.registry.wait(session.id, timeout=5.0)
        self.assertEqual(result["status"], "completed")

        out2 = self.registry.read_output(session.id)
        self.assertIn("chunk_two", out2["output"])

    def test_kill_process_graceful_and_force(self) -> None:
        """Verify killing running process sets status to killed and terminates child tree."""
        # Spawn long-running process
        cmd = f'"{sys.executable}" -c "import time; time.sleep(60)"'
        session = self.registry.spawn(cmd, use_pty=True)
        self.assertEqual(session.status, ProcessStatus.RUNNING)

        kill_res = self.registry.kill(session.id, force=False)
        self.assertEqual(kill_res["status"], "killed")

        poll_res = self.registry.poll(session.id)
        self.assertEqual(poll_res["status"], "killed")

        # Force kill on already killed should be safe and idempotent
        kill_force = self.registry.kill(session.id, force=True)
        self.assertEqual(kill_force["status"], "killed")

    def test_list_processes_and_filtering(self) -> None:
        """Verify list_processes lists tracked sessions and applies status filter."""
        s1 = self.registry.spawn('echo "p1"', use_pty=False)
        s2 = self.registry.spawn(f'"{sys.executable}" -c "import time; time.sleep(30)"', use_pty=False)

        self.registry.wait(s1.id, timeout=3.0)

        all_procs = self.registry.list_processes()
        self.assertEqual(len(all_procs), 2)

        completed = self.registry.list_processes(status_filter="completed")
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0]["id"], s1.id)

        running = self.registry.list_processes(status_filter="running")
        self.assertEqual(len(running), 1)
        self.assertEqual(running[0]["id"], s2.id)

        self.registry.kill(s2.id, force=True)

    def test_cleanup_all(self) -> None:
        """Verify cleanup_all terminates all running processes safely."""
        s1 = self.registry.spawn(f'"{sys.executable}" -c "import time; time.sleep(30)"')
        s2 = self.registry.spawn(f'"{sys.executable}" -c "import time; time.sleep(30)"')

        self.registry.cleanup_all()

        p1 = self.registry.poll(s1.id)
        p2 = self.registry.poll(s2.id)
        self.assertEqual(p1["status"], "killed")
        self.assertEqual(p2["status"], "killed")

    def test_singleton_registry(self) -> None:
        """Verify get_process_registry returns singleton instance and reset works."""
        r1 = get_process_registry()
        r2 = get_process_registry()
        self.assertIs(r1, r2)

        reset_process_registry()
        r3 = get_process_registry()
        self.assertIsNot(r1, r3)
        reset_process_registry()

    def test_invalid_spawn_parameters(self) -> None:
        """Verify invalid commands and nonexistent paths raise appropriate errors."""
        with self.assertRaises(ValueError):
            self.registry.spawn("")

        with self.assertRaises(NotADirectoryError):
            self.registry.spawn('echo "hi"', cwd="/path/does/not/exist/hex_pty_test")

        with self.assertRaises(KeyError):
            self.registry.get("proc_nonexistent")


@unittest.skipUnless(sys.platform == "win32", "Windows Job Object integration")
class TestWindowsProcessTrees(unittest.TestCase):
    def _check_tree_shutdown(self, action):
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        api.OpenProcess.restype = wintypes.HANDLE
        api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        api.WaitForSingleObject.restype = wintypes.DWORD
        api.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        handles = []
        registry = ProcessRegistry()
        session = None
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            pids = root / "pids.json"
            exit_flag = root / "exit.flag"
            script = root / "parent.py"
            child_code = (
                "import json, os, subprocess, sys, time; from pathlib import Path; "
                "leaf = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                f"Path({str(pids)!r}).write_text(json.dumps([os.getpid(), leaf.pid])); "
                "time.sleep(60)"
            )
            script.write_text(
                "import subprocess, sys, time\nfrom pathlib import Path\n"
                f"subprocess.Popen([sys.executable, '-c', {child_code!r}])\n"
                f"while not Path({str(exit_flag)!r}).exists():\n    time.sleep(0.01)\n",
                encoding="utf-8",
            )
            try:
                session = registry.spawn(subprocess.list2cmdline([sys.executable, str(script)]), use_pty=False)
                deadline = time.monotonic() + 5
                while not pids.exists() and time.monotonic() < deadline:
                    threading.Event().wait(0.01)
                self.assertTrue(pids.exists(), "Descendants did not start")
                for pid in json.loads(pids.read_text()):
                    handle = api.OpenProcess(0x100001, False, pid)
                    self.assertTrue(handle)
                    handles.append(handle)
                action(registry, session, exit_flag)
                for handle in handles:
                    self.assertEqual(api.WaitForSingleObject(handle, 3000), 0, "Descendant survived tree teardown")
                self.assertIsNotNone(session.process.poll())
                self.assertIsNone(session.process._hex_job._handle)
                registry.close()
                self.assertTrue(session.process._handle.closed)
            finally:
                for handle in handles:
                    api.TerminateProcess(handle, 1)
                    api.WaitForSingleObject(handle, 3000)
                    api.CloseHandle(handle)
                if session and session.process.poll() is None:
                    session.process.kill()
                    session.process.wait(timeout=3)
                registry.close()

    def test_graceful_and_force_kill_stop_descendants(self):
        for force in (False, True):
            with self.subTest(force=force):
                def kill(registry, session, exit_flag):
                    result = registry.kill(session.id, force=force)
                    self.assertEqual(result["status"], "killed")
                    self.assertEqual(registry.kill(session.id, force=True)["status"], "killed")
                self._check_tree_shutdown(kill)

    def test_cleanup_stops_descendants(self):
        self._check_tree_shutdown(lambda registry, session, flag: registry.cleanup_all())

    def test_parent_exit_reaps_descendants_and_closes_pipes(self):
        def finish(registry, session, flag):
            flag.write_text("exit")
            self.assertEqual(registry.wait(session.id, timeout=5)["status"], "completed")
            self.assertTrue(session.process.stdout.closed)
        self._check_tree_shutdown(finish)

    def test_native_handle_close_waits_for_concurrent_waiters(self):
        process = spawn_windows_process([sys.executable, "-c", "import time; time.sleep(0.2)"])
        results = []
        errors = []

        def wait():
            try:
                results.append(process.wait(timeout=3))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=wait) for _ in range(8)]
        for thread in threads:
            thread.start()
        try:
            process.close_handle()
            for thread in threads:
                thread.join(timeout=3)
                self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(results, [0] * 8)
            self.assertTrue(process._handle.closed)
            self.assertEqual(process.poll(), 0)
            self.assertEqual(process.wait(), 0)
        finally:
            process.wait(timeout=3)
            process._hex_job.close()
            process.close_handle()

    def test_job_assignment_failure_never_runs_unowned_command(self):
        processes = []
        popen = _WindowsProcess

        def capture(*args, **kwargs):
            process = popen(*args, **kwargs)
            processes.append(process)
            return process

        with tempfile.TemporaryDirectory() as root:
            marker = Path(root) / "executed.txt"
            command = [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).write_text('unsafe')"]
            with patch.object(WindowsJob, "assign", side_effect=OSError("job assignment denied")), patch("harness_core.runtime.windows_job._WindowsProcess", side_effect=capture):
                with self.assertRaisesRegex(OSError, "job assignment denied"):
                    spawn_windows_process(command, stdout=subprocess.PIPE)
            self.assertFalse(marker.exists())
            self.assertEqual(len(processes), 1)
            self.assertIsNotNone(processes[0].poll())
            self.assertTrue(processes[0].stdout.closed)


if __name__ == "__main__":
    unittest.main()


class TestProcessRegistryRetention(unittest.TestCase):
    """Bounded retention and checkpoint recovery for background processes."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _insert_finished(self, registry: ProcessRegistry, count: int) -> None:
        for i in range(count):
            session = ProcessSession(id=f"p{i}", command="true", cwd=".")
            session.mark_finished(0)
            with registry._lock:
                registry._evict_finished_locked()
                registry._processes[session.id] = session

    def test_retention_caps_finished_sessions(self) -> None:
        registry = ProcessRegistry(checkpoint_path=None)
        self._insert_finished(registry, 100)
        self.assertLessEqual(len(registry._processes), ProcessRegistry.MAX_RETAINED_SESSIONS)

    def test_running_sessions_are_never_evicted(self) -> None:
        registry = ProcessRegistry(checkpoint_path=None)
        running = ProcessSession(id="live", command="sleep", cwd=".")
        with registry._lock:
            registry._processes[running.id] = running
        self._insert_finished(registry, 100)
        self.assertIn("live", registry._processes)

    def test_prune_finished_keeps_running(self) -> None:
        registry = ProcessRegistry(checkpoint_path=None)
        self._insert_finished(registry, 3)
        running = ProcessSession(id="live", command="sleep", cwd=".")
        with registry._lock:
            registry._processes[running.id] = running
        self.assertEqual(registry.prune_finished(), 3)
        self.assertEqual(registry.stats()["running"], 1)
        self.assertEqual(registry.stats()["total"], 1)

    def test_recovery_marks_dead_pids_failed_and_keeps_live_ones(self) -> None:
        dead = subprocess.Popen(["true"])
        dead.wait()
        checkpoint = self.tmp / "processes.json"
        ProcessRegistry(checkpoint_path=checkpoint)._write_checkpoint(
            [
                {"id": "dead", "pid": dead.pid, "status": "running"},
                {"id": "live", "pid": os.getpid(), "status": "running"},
            ]
        )
        recovered = ProcessRegistry(checkpoint_path=checkpoint).recover_checkpoint()
        by_id = {entry["id"]: entry for entry in recovered}
        self.assertFalse(by_id["dead"]["alive"])
        self.assertEqual(by_id["dead"]["status"], "failed")
        self.assertTrue(by_id["live"]["alive"])
        self.assertEqual(by_id["live"]["status"], "running")

    def test_spawn_writes_checkpoint(self) -> None:
        checkpoint = self.tmp / "processes.json"
        registry = ProcessRegistry(checkpoint_path=checkpoint)
        try:
            session = registry.spawn("echo hello", use_pty=False)
            deadline = time.time() + 5
            while session.status == ProcessStatus.RUNNING and time.time() < deadline:
                registry.poll(session.id)
                time.sleep(0.01)
            data = json.loads(checkpoint.read_text(encoding="utf-8"))
            self.assertEqual([entry["id"] for entry in data["sessions"]], [session.id])
        finally:
            registry.cleanup_all()


class TestProcessRegistryEnvironment(unittest.TestCase):
    """Background processes never inherit credentials and argv mode skips the shell."""

    def setUp(self) -> None:
        self.registry = ProcessRegistry(checkpoint_path=None)

    def tearDown(self) -> None:
        self.registry.cleanup_all()

    def _wait(self, session_id: str, timeout: float = 5.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.registry.poll(session_id)["status"] != "running":
                return
            time.sleep(0.01)

    def test_spawn_sanitizes_environment(self) -> None:
        session = self.registry.spawn(
            command="env probe",
            argv=["sh", "-c", "printf '%s|%s' \"$HEX_MARKER\" \"$OPENAI_API_KEY\""],
            env={"HEX_MARKER": "abc", "OPENAI_API_KEY": "sk-secret"},
            use_pty=False,
        )
        self._wait(session.id)
        self.assertEqual(self.registry.read_output(session.id, offset=0, limit=2000)["output"], "abc|")

    def test_argv_mode_does_not_invoke_a_shell(self) -> None:
        session = self.registry.spawn(command="printf probe", argv=["printf", "%s", "a&&b"], use_pty=False)
        self._wait(session.id)
        self.assertEqual(self.registry.read_output(session.id, offset=0, limit=2000)["output"], "a&&b")

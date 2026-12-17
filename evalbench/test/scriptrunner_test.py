"""Tests for run_script: the exit code, and the timeout that kills the script."""

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from util import scriptrunner
from util.config import get_script_timeout
from util.scriptrunner import TIMEOUT_RETURN_CODE, run_script


class TestScriptTimeoutConfig(unittest.TestCase):

    def test_unset_uses_the_default(self):
        self.assertIsNone(get_script_timeout({}))
        self.assertEqual(get_script_timeout({}, 1800.0), 1800.0)

    def test_reads_the_same_formats_as_eval_case_timeout(self):
        self.assertEqual(get_script_timeout({"script_timeout": 90}), 90.0)
        self.assertEqual(
            get_script_timeout({"script_timeout": "30m"}, 3600.0), 1800.0)

    def test_clamps_to_max_seconds(self):
        self.assertEqual(
            get_script_timeout(
                {"script_timeout": "2h"}, default=1800.0, max_seconds=1800.0),
            1800.0)
        self.assertEqual(
            get_script_timeout(
                {"script_timeout": "5m"}, default=1800.0, max_seconds=1800.0),
            300.0)

    def test_rejects_zero_non_finite_and_invalid_duration(self):
        for bad in (
            0, "0s", "-5", "soon", "inf", "nan",
            float("inf"), float("nan"), True, False, [10],
        ):
            with self.assertRaises(ValueError, msg=bad):
                get_script_timeout({"script_timeout": bad})


class TestRunScript(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def _script(self, body: str) -> str:
        path = os.path.join(self.dir, "script.sh")
        with open(path, "w", encoding="utf-8") as f:
            f.write(body)
        return path

    def _log(self, label: str) -> str:
        path = os.path.join(self.dir, f"{label}_execution.log")
        with open(path, encoding="utf-8") as f:
            return f.read()

    def test_returns_the_exit_code_and_logs_the_output(self):
        script = self._script("echo hello\nexit 3\n")
        self.assertEqual(run_script(script, self.dir, "setup"), 3)
        self.assertIn("hello", self._log("setup"))

    def test_a_script_that_finishes_in_time_is_not_killed(self):
        script = self._script("echo done\n")
        self.assertEqual(
            run_script(script, self.dir, "setup", timeout_seconds=30), 0)
        self.assertNotIn("timed out", self._log("setup"))

    def test_timeout_kills_the_script_and_its_child_processes(self):
        # The child writes a line every 0.1s. It also holds the output pipe,
        # so run_script returns only after the child is gone too.
        script = self._script(
            '( while true; do echo x >> "$1/beat"; sleep 0.1; done ) &\n'
            "sleep 300\n")
        start = time.monotonic()
        code = run_script(script, self.dir, "setup", timeout_seconds=1)
        self.assertEqual(code, TIMEOUT_RETURN_CODE)
        self.assertLess(time.monotonic() - start, 30)
        self.assertIn("timed out after 1s", self._log("setup"))

        beat = os.path.join(self.dir, "beat")
        size = os.path.getsize(beat)
        time.sleep(0.5)
        self.assertEqual(
            os.path.getsize(beat), size, "The child process still runs.")

    def test_timeout_kills_a_script_that_ignores_sigterm(self):
        # `trap '' TERM` makes bash and its children ignore SIGTERM, so only
        # the SIGKILL after the grace period stops them.
        script = self._script("trap '' TERM\nsleep 300\n")
        start = time.monotonic()
        with patch.object(scriptrunner, "_KILL_GRACE_SECONDS", 0.5):
            code = run_script(script, self.dir, "setup", timeout_seconds=1)
        self.assertEqual(code, TIMEOUT_RETURN_CODE)
        self.assertLess(time.monotonic() - start, 30)

    def test_timeout_reports_timeout_when_script_traps_sigterm_and_exits_zero(
        self,
    ):
        # A script that traps SIGTERM and exits 0 immediately must still report
        # TIMEOUT_RETURN_CODE (never 0) because timed_out is set before SIGTERM.
        script = self._script("trap 'exit 0' TERM\nsleep 300 &\nwait\n")
        code = run_script(script, self.dir, "setup", timeout_seconds=0.5)
        self.assertEqual(code, TIMEOUT_RETURN_CODE)
        self.assertIn("timed out", self._log("setup"))

    def test_kill_on_timeout_skips_signaling_after_finished(self):
        state_lock = threading.Lock()
        state = {"finished": True, "timed_out": False}
        finished = threading.Event()
        finished.set()
        fake_process = unittest.mock.MagicMock()

        with patch.object(scriptrunner, "_signal_script") as signal_mock:
            scriptrunner._kill_on_timeout(
                fake_process, state_lock, state, finished
            )

        signal_mock.assert_not_called()
        self.assertFalse(state["timed_out"])

    def test_non_utf8_output_is_replaced_without_failing(self):
        script = self._script("printf '\\xff\\xfehello\\n'\n")
        code = run_script(script, self.dir, "setup", timeout_seconds=10)
        self.assertEqual(code, 0)
        log_text = self._log("setup")
        self.assertIn("hello", log_text)
        self.assertIn("\ufffd", log_text)

    def test_stdout_exception_escalates_to_sigkill_reaps_and_closes_pipe(self):
        # A script that ignores SIGTERM and emits one line triggers an
        # exception in the stdout loop; cleanup must escalate to SIGKILL,
        # reap the process, and close process.stdout.
        script = self._script("trap '' TERM\necho first\nsleep 300\n")
        captured = []
        real_popen = subprocess.Popen

        def spy_popen(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            captured.append(proc)
            return proc

        def fail_on_first(data):
            if "first" in data:
                raise RuntimeError("boom")
            return len(data)

        with (
            patch.object(scriptrunner, "_KILL_GRACE_SECONDS", 0.3),
            patch.object(scriptrunner.subprocess, "Popen", side_effect=spy_popen),
            patch.object(sys.stdout, "write", side_effect=fail_on_first),
        ):
            code = run_script(script, self.dir, "setup", timeout_seconds=30)

        self.assertEqual(code, -1)
        self.assertEqual(len(captured), 1)
        proc = captured[0]
        self.assertIsNotNone(proc.returncode)
        self.assertTrue(proc.stdout.closed)


if __name__ == "__main__":
    unittest.main()

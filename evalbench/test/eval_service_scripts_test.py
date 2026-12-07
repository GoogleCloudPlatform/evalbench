"""Tests for the set-up and tear-down scripts that the Eval RPC runs."""

import asyncio
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import grpc

import eval_service
from util.context import rpc_id_var

_SESSION_ID = "session1"


async def _no_requests():
    return
    yield  # Unreachable. Makes this function an async generator.


class TestEvalScripts(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.session_dir = os.path.join(self.dir, _SESSION_ID)
        self.config = {}
        self.context = MagicMock()
        self.orchestrator = MagicMock()
        self.orchestrator.process.return_value = (
            "job1", "10s", None, None, None)
        self.get_orchestrator = MagicMock(return_value=self.orchestrator)
        patchers = [
            patch.object(eval_service, "SESSION_RESOURCES_PATH", self.dir),
            patch.object(
                eval_service.SESSIONMANAGER, "get_session", return_value={}),
            patch.object(
                eval_service, "load_session_configs",
                return_value=(self.config, [], {}, {})),
            patch.object(
                eval_service, "get_orchestrator", self.get_orchestrator),
            patch.object(eval_service, "get_reporters", return_value=[]),
            patch.object(eval_service, "_process_results", return_value={}),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _script(self, name: str, body: str) -> str:
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(body)
        return path

    def _ran(self, marker: str) -> bool:
        return os.path.exists(os.path.join(self.session_dir, marker))

    async def _eval(self):
        rpc_id_var.set(_SESSION_ID)
        return await eval_service.EvalServicer().Eval(
            _no_requests(), self.context)

    async def test_event_loop_stays_responsive_while_scripts_run(self):
        self.config["set_up_script"] = self._script(
            "setup.sh", 'sleep 1\ntouch "$1/setup_ran"\n')
        self.config["tear_down_script"] = self._script(
            "teardown.sh", 'touch "$1/teardown_ran"\n')
        ticks = 0

        async def heartbeat():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.05)
                ticks += 1

        beat = asyncio.create_task(heartbeat())
        response = await self._eval()
        beat.cancel()

        self.assertEqual(response.response, "job1")
        self.assertTrue(self._ran("setup_ran"))
        self.assertTrue(self._ran("teardown_ran"))
        self.orchestrator.evaluate.assert_called_once()
        # The set-up script sleeps for 1s: about 20 ticks on a free loop. A
        # loop that the script blocks gives 0 ticks in that time.
        self.assertGreaterEqual(ticks, 10)

    def _assert_eval_did_not_run(self, response, reason: str):
        self.context.set_code.assert_called_once_with(
            grpc.StatusCode.FAILED_PRECONDITION)
        details = self.context.set_details.call_args.args[0]
        self.assertIn("set_up_script", details)
        self.assertIn(reason, details)
        self.assertEqual(response.response, "")
        self.get_orchestrator.assert_not_called()

    async def test_failed_set_up_script_stops_the_eval(self):
        self.config["set_up_script"] = self._script(
            "setup.sh", "echo broken\nexit 3\n")
        response = await self._eval()
        self._assert_eval_did_not_run(response, "failed with return code 3")

    async def test_set_up_script_that_times_out_stops_the_eval(self):
        self.config["script_timeout"] = "1s"
        self.config["set_up_script"] = self._script("setup.sh", "sleep 300\n")
        response = await self._eval()
        self._assert_eval_did_not_run(response, "timed out after 1s")

    async def test_failed_tear_down_script_does_not_fail_the_eval(self):
        self.config["tear_down_script"] = self._script(
            "teardown.sh", "exit 3\n")
        response = await self._eval()
        self.assertEqual(response.response, "job1")
        self.context.set_code.assert_not_called()


if __name__ == "__main__":
    unittest.main()

"""Tests for the set-up and tear-down scripts that the Eval RPC runs."""

import asyncio
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import grpc
import yaml

import eval_service
from evalproto import eval_config_pb2
from util.context import rpc_id_var

_SESSION_ID = "eval_script_session_0123456789ab"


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
                eval_service.SESSIONMANAGER,
                "acquire_execution_lock",
                return_value={},
            ),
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
        # The server runs only scripts that are inside the session directory.
        os.makedirs(self.session_dir, exist_ok=True)
        path = os.path.join(self.session_dir, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(body)
        return path

    def _ran(self, marker: str) -> bool:
        return os.path.exists(os.path.join(self.session_dir, marker))

    async def _eval(self):
        rpc_id_var.set(_SESSION_ID)
        return await eval_service.EvalServicer().Eval(
            _no_requests(), self.context)

    def _configure_scripts(self):
        self.config["set_up_script"] = self._script("setup.sh", "exit 0\n")
        self.config["tear_down_script"] = self._script("teardown.sh", "exit 0\n")

    async def test_teardown_once_on_success_and_mapped_errors(self):
        self._configure_scripts()
        status = grpc.StatusCode
        dea = eval_service.gcp_data_engineering_agent
        for error, code in (
            (None, None),
            (eval_service.EmptyEvalResultError, status.FAILED_PRECONDITION),
            (eval_service.ReportingConfigError, status.INVALID_ARGUMENT),
            (eval_service.ReportingError, status.INTERNAL),
            (eval_service.class_loader.CustomClassNotPermittedError, status.PERMISSION_DENIED),
            (eval_service.secretauth.SecretNotPermittedError, status.PERMISSION_DENIED),
            (dea.LocalModelEnvNotPermittedError, status.PERMISSION_DENIED),
            (eval_service.InvalidContainerModelError, status.INVALID_ARGUMENT),
            (dea.InvalidDeaConfigError, status.INVALID_ARGUMENT),
            (dea.InvalidDeaConfigTypeError, status.INVALID_ARGUMENT),
            (eval_service.mcp_tools.McpToolsNotPermittedError, status.PERMISSION_DENIED),
            (eval_service.mcp_tools.McpToolsInvalidConfigError, status.INVALID_ARGUMENT),
            (eval_service.SessionPathConfinementError, status.INVALID_ARGUMENT),
            (eval_service.ConfinedFileTooLargeError, status.INVALID_ARGUMENT),
            (eval_service.SessionConfinementContextError, status.INTERNAL),
            (eval_service.SlotWaitTimedOut, status.RESOURCE_EXHAUSTED),
        ):
            with self.subTest(error=error), patch.object(
                eval_service, "_run_tear_down_script_off_loop"
            ) as teardown:
                self.context.reset_mock()
                self.orchestrator.evaluate.side_effect = error("problem") if error else None
                response = await self._eval()
                if code is None:
                    self.assertEqual(response.response, "job1")
                    self.context.set_code.assert_not_called()
                else:
                    self.context.set_code.assert_called_once_with(code)
                    self.context.set_details.assert_called_once_with("problem")
                teardown.assert_awaited_once()

    async def test_teardown_only_runs_on_success_without_setup(self):
        self.config["tear_down_script"] = self._script("teardown.sh", "exit 0\n")
        with patch.object(eval_service, "_run_tear_down_script_off_loop") as teardown:
            self.orchestrator.evaluate.side_effect = RuntimeError("failed")
            with self.assertRaisesRegex(RuntimeError, "failed"):
                await self._eval()
            teardown.assert_not_awaited()
            self.orchestrator.evaluate.side_effect = None
            await self._eval()
            teardown.assert_awaited_once()

    async def test_teardown_exception_preserves_original_outcome(self):
        self._configure_scripts()
        original = RuntimeError("evaluation failed")
        with patch.object(eval_service, "_run_tear_down_script_off_loop",
                          side_effect=OSError("cleanup failed")) as teardown:
            self.orchestrator.evaluate.side_effect = original
            with self.assertRaises(RuntimeError) as raised:
                await self._eval()
            self.assertIs(raised.exception, original)
            teardown.assert_awaited_once()
            teardown.reset_mock()
            self.orchestrator.evaluate.side_effect = None
            self.assertEqual((await self._eval()).response, "job1")
            teardown.assert_awaited_once()

    async def test_cancel_defers_teardown_and_unlock_until_worker_finishes(self):
        self._configure_scripts()
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        resume = threading.Event()
        unlocked = asyncio.Event()
        order = []

        def evaluate(dataset):
            loop.call_soon_threadsafe(started.set)
            resume.wait(timeout=10)
            order.append("stopped")
            raise RuntimeError("late worker failure")

        def release(*args, **kwargs):
            order.append("unlocked")
            unlocked.set()

        self.orchestrator.evaluate.side_effect = evaluate
        with (
            patch.object(eval_service, "_CANCEL_GRACE_SECONDS", 0),
            patch.object(eval_service.SESSIONMANAGER, "release_execution_lock", side_effect=release),
            patch.object(eval_service, "_run_tear_down_script_off_loop",
                         side_effect=lambda *a, **kw: order.append("teardown")),
        ):
            rpc = asyncio.create_task(self._eval())
            try:
                await asyncio.wait_for(started.wait(), 5)
                rpc.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(rpc, 2)
                self.assertEqual(order, [])
            finally:
                resume.set()
            await asyncio.wait_for(unlocked.wait(), 5)
            self.assertEqual(order, ["stopped", "teardown", "unlocked"])

    async def test_cancel_during_reporting_waits_before_teardown(self):
        self._configure_scripts()
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        resume = threading.Event()
        order = []

        def report(*args):
            loop.call_soon_threadsafe(started.set)
            resume.wait(timeout=10)
            order.append("reported")

        with (
            patch.object(eval_service, "_process_results", side_effect=report),
            patch.object(eval_service, "_run_tear_down_script_off_loop",
                         side_effect=lambda *a, **kw: order.append("teardown")),
        ):
            rpc = asyncio.create_task(self._eval())
            try:
                await asyncio.wait_for(started.wait(), 5)
                rpc.cancel()
                await asyncio.sleep(0)
            finally:
                resume.set()
            with self.assertRaises(asyncio.CancelledError):
                await rpc
            self.assertEqual(order, ["reported", "teardown"])

    async def test_cancel_while_setup_is_queued_starts_neither_script(self):
        from util.eval_executor import EvalExecutor

        self._configure_scripts()
        pool = EvalExecutor("queued-setup", max_workers=1)
        self.addCleanup(pool.shutdown)
        resume = threading.Event()
        held = pool.run(resume.wait, 10)
        queued = asyncio.Event()
        submit = pool.run

        def enqueue(*args):
            future = submit(*args)
            queued.set()
            return future

        with (
            patch.object(eval_service, "get_eval_executor", return_value=pool),
            patch.object(pool, "run", side_effect=enqueue),
            patch.object(eval_service, "run_script") as script,
        ):
            rpc = asyncio.create_task(self._eval())
            try:
                await asyncio.wait_for(queued.wait(), 5)
                rpc.cancel()
                await asyncio.sleep(0)
            finally:
                resume.set()
            await held
            with self.assertRaises(asyncio.CancelledError):
                await rpc
            script.assert_not_called()
            self.get_orchestrator.assert_not_called()

    async def test_expired_session_does_not_run_a_replacement_script(self):
        self._configure_scripts()
        session = eval_service.SESSIONMANAGER.acquire_execution_lock.return_value
        self.orchestrator.evaluate.side_effect = lambda _: session.update(tombstone=True)
        with patch.object(eval_service, "_run_tear_down_script") as teardown:
            await self._eval()
            teardown.assert_not_called()

    async def test_cancel_during_setup_waits_for_setup_result(self):
        self._configure_scripts()
        for return_code in (0, 1, eval_service.TIMEOUT_RETURN_CODE):
            started = asyncio.Event()
            resume = asyncio.Event()

            async def setup(*args, **kwargs):
                started.set()
                await resume.wait()
                return return_code

            with (
                self.subTest(return_code=return_code),
                patch.object(eval_service, "_run_script_off_loop", side_effect=setup),
                patch.object(eval_service, "_run_tear_down_script_off_loop") as teardown,
            ):
                rpc = asyncio.create_task(self._eval())
                await asyncio.wait_for(started.wait(), 5)
                rpc.cancel()
                resume.set()
                with self.assertRaises(asyncio.CancelledError):
                    await rpc
                self.get_orchestrator.assert_not_called()
                self.assertEqual(teardown.await_count, int(return_code == 0))

    async def test_repeated_cancel_during_teardown_preserves_lock_and_cancellation(self):
        self._configure_scripts()
        started = asyncio.Event()
        resume = asyncio.Event()
        unlocked = asyncio.Event()

        async def teardown(*args, **kwargs):
            started.set()
            await resume.wait()
            raise OSError("cleanup failed")

        with (
            patch.object(eval_service, "_run_tear_down_script_off_loop", side_effect=teardown) as run,
            patch.object(eval_service.SESSIONMANAGER, "release_execution_lock",
                         side_effect=lambda *a, **kw: unlocked.set()) as release,
        ):
            rpc = asyncio.create_task(self._eval())
            await asyncio.wait_for(started.wait(), 5)
            rpc.cancel("first")
            await asyncio.sleep(0)
            rpc.cancel("second")
            self.assertFalse(unlocked.is_set())
            resume.set()
            with self.assertRaises(asyncio.CancelledError) as raised:
                await rpc
            self.assertEqual(raised.exception.args, ("first",))
            await asyncio.wait_for(unlocked.wait(), 5)
            run.assert_awaited_once()
            release.assert_called_once()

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
        self.config["tear_down_script"] = self._script(
            "teardown.sh", 'touch "$1/teardown_ran"\n')
        response = await self._eval()
        self._assert_eval_did_not_run(response, "failed with return code 3")
        self.assertFalse(self._ran("teardown_ran"))

    async def test_plugin_failure_after_setup_runs_teardown_without_scores(self):
        self.config["set_up_script"] = self._script("setup.sh", "exit 0\n")
        self.config["tear_down_script"] = self._script(
            "teardown.sh", 'touch "$1/teardown_ran"\n')
        reason = "agy_cli setup.skills[0]: Plugin installation failed (exit 1)"
        self.orchestrator.evaluate.side_effect = eval_service.AgentSetupError(reason)

        response = await self._eval()

        self.context.set_code.assert_called_once_with(grpc.StatusCode.FAILED_PRECONDITION)
        self.context.set_details.assert_called_once_with(reason)
        self.assertEqual(response.response, "")
        self.orchestrator.process.assert_not_called()
        self.assertTrue(self._ran("teardown_ran"))

    async def test_set_up_script_that_times_out_stops_the_eval(self):
        self.config["script_timeout"] = "1s"
        self.config["set_up_script"] = self._script("setup.sh", "sleep 300\n")
        self.config["tear_down_script"] = self._script(
            "teardown.sh", 'touch "$1/teardown_ran"\n')
        response = await self._eval()
        self._assert_eval_did_not_run(response, "timed out after 1s")
        self.assertFalse(self._ran("teardown_ran"))

    async def test_server_env_caps_client_script_timeout(self):
        self.config["script_timeout"] = "2h"
        self.config["set_up_script"] = self._script("setup.sh", "sleep 300\n")
        with patch.dict(
            os.environ, {eval_service.SCRIPT_TIMEOUT_ENV: "1"}, clear=False
        ):
            response = await self._eval()
        self._assert_eval_did_not_run(response, "timed out after 1s")

    async def test_server_env_sets_default_when_config_omits_timeout(self):
        self.config["set_up_script"] = self._script("setup.sh", "sleep 300\n")
        with patch.dict(
            os.environ, {eval_service.SCRIPT_TIMEOUT_ENV: "1"}, clear=False
        ):
            response = await self._eval()
        self._assert_eval_did_not_run(response, "timed out after 1s")

    def test_server_script_timeout_env_default_and_validation(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(eval_service.SCRIPT_TIMEOUT_ENV, None)
            self.assertEqual(
                eval_service.server_script_timeout_seconds(), 1800.0)
        for bad in ("0", "-5", "abc", "inf", "nan"):
            with patch.dict(
                os.environ, {eval_service.SCRIPT_TIMEOUT_ENV: bad}, clear=False
            ):
                with self.assertRaises(ValueError, msg=bad):
                    eval_service.server_script_timeout_seconds()
                with self.assertRaises(ValueError, msg=bad):
                    eval_service.EvalServicer()

    async def test_failed_tear_down_script_does_not_fail_the_eval(self):
        self.config["tear_down_script"] = self._script(
            "teardown.sh", "exit 3\n")
        response = await self._eval()
        self.assertEqual(response.response, "job1")
        self.context.set_code.assert_not_called()

    async def test_tear_down_script_that_times_out_does_not_fail_the_eval(self):
        self.config["script_timeout"] = "1s"
        self.config["tear_down_script"] = self._script(
            "teardown.sh", "sleep 300\n")
        start = time.monotonic()
        response = await self._eval()
        self.assertLess(time.monotonic() - start, 30)
        self.assertEqual(response.response, "job1")
        self.context.set_code.assert_not_called()

    async def test_invalid_script_timeout_returns_invalid_argument(self):
        for bad in ("0s", "-5", "soon", "inf", True, [10]):
            with self.subTest(bad=bad):
                self.context.reset_mock()
                self.get_orchestrator.reset_mock()
                self.config["script_timeout"] = bad
                response = await self._eval()
                self.context.set_code.assert_called_once_with(
                    grpc.StatusCode.INVALID_ARGUMENT)
                self.assertEqual(response.response, "")
                self.get_orchestrator.assert_not_called()

                req = eval_config_pb2.EvalConfigRequest(
                    yaml_config=yaml.safe_dump(
                        {"script_timeout": bad}).encode("utf-8"),
                )
                with self.assertRaises(eval_service._InvalidEvalConfigError):
                    eval_service._apply_eval_config(req, _SESSION_ID)

    async def test_containerized_eval_runs_scripts_on_container_executor(self):
        from container.pool_router import SlotWaitTimedOut
        from util.eval_executor import EvalExecutor

        self.orchestrator.incomplete_reason = None
        self.config["orchestrator"] = "agent"
        self.config["containerization"] = True
        self.config["set_up_script"] = self._script(
            "setup.sh", 'touch "$1/setup_ran"\n')
        self.config["tear_down_script"] = self._script(
            "teardown.sh", 'touch "$1/teardown_ran"\n')

        container_pool = EvalExecutor("test-container-scripts", max_workers=2)
        self.addCleanup(container_pool.shutdown)
        in_process_pool = MagicMock()
        in_process_pool.run.side_effect = AssertionError(
            "Containerized eval must not queue scripts on get_eval_executor()"
        )

        with (
            patch.object(
                eval_service, "is_containerization_allowed", return_value=True
            ),
            patch.object(
                eval_service, "max_slot_wait_from_env", return_value=None
            ),
            patch.object(
                eval_service, "get_container_eval_executor",
                return_value=container_pool,
            ),
            patch.object(
                eval_service, "get_eval_executor",
                return_value=in_process_pool,
            ),
        ):
            response = await self._eval()
            self.assertEqual(response.response, "job1")
            self.assertTrue(self._ran("setup_ran"))
            self.assertTrue(self._ran("teardown_ran"))

            # SlotWaitTimedOut teardown also uses the container executor.
            os.remove(os.path.join(self.session_dir, "teardown_ran"))
            self.orchestrator.evaluate.side_effect = SlotWaitTimedOut("full")
            self.context.reset_mock()
            await self._eval()
            self.context.set_code.assert_called_once_with(
                grpc.StatusCode.RESOURCE_EXHAUSTED
            )
            self.assertTrue(self._ran("teardown_ran"))
            in_process_pool.run.assert_not_called()


if __name__ == "__main__":
    unittest.main()

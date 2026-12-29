"""Tests for incomplete and cancelled Eval RPCs."""

import asyncio
import os
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

import grpc
import yaml
from mcp import types as mcp_types

import eval_service
import evaluator
from container.cancellation import cancellation_scope
from evalproto import eval_request_pb2
from evaluator.orchestrator import Orchestrator
from generators.models.mcp_tools import (
    McpToolsError,
    McpToolsInvalidConfigError,
    McpToolsNotPermittedError,
)
from reporting.report import STORETYPE
from util.context import rpc_id_var
from util.eval_executor import EvalExecutor

_SESSION_ID = "eval_incomplete_session_01234567"
_REASON = "1 of 2 endpoint(s) failed and have no result row."


async def _no_requests():
    return
    yield  # Unreachable. Makes this function an async generator.


class _Stub:
    """An orchestrator with one job to report.

    It has no `incomplete_reason` and no `fails_rpc_when_incomplete`.
    """

    def evaluate(self, dataset):
        pass

    def process(self):
        return ("job1", "10s", None, None, None)


def _stub(**attributes):
    """Returns a stub orchestrator whose class has these attributes."""
    return type("_StubWithAttributes", (_Stub,), attributes)()


class _StubOfBaseClass(_Stub, Orchestrator):
    """A stub that takes `fails_rpc_when_incomplete` from the real base class."""

    def __init__(self):
        self.incomplete_reason = _REASON


class _EvalRpcFixture:
    """The session, the scripts and the call of an in-process Eval RPC."""

    def _set_up_session(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.session_dir = os.path.join(self.dir, _SESSION_ID)
        # The server runs only scripts that are inside the session directory.
        os.makedirs(self.session_dir)
        self.config = {
            "tear_down_script": self._script(
                "teardown.sh", 'touch "$1/teardown_ran"\n'),
        }
        self.context = MagicMock()
        self._patch(
            patch.object(eval_service, "SESSION_RESOURCES_PATH", self.dir))
        self._patch(patch.object(
            eval_service.SESSIONMANAGER,
            "acquire_execution_lock",
            return_value={},
        ))
        self._patch(patch.object(
            eval_service, "load_session_configs",
            return_value=(self.config, [], {}, {})))

    def _patch(self, patcher):
        patched = patcher.start()
        self.addCleanup(patcher.stop)
        return patched

    def _script(self, name: str, body: str) -> str:
        path = os.path.join(self.session_dir, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(body)
        return path

    def _ran(self, marker: str) -> bool:
        return os.path.exists(os.path.join(self.session_dir, marker))

    async def _eval(self):
        token = rpc_id_var.set(_SESSION_ID)
        try:
            return await eval_service.EvalServicer().Eval(
                _no_requests(), self.context)
        finally:
            rpc_id_var.reset(token)


class TestQueuedReporting(_EvalRpcFixture, unittest.IsolatedAsyncioTestCase):

    async def test_cancel_before_reporting_skips_publish_and_removes_tempfiles(self):
        self._set_up_session()
        self.config["set_up_script"] = self._script("setup.sh", "exit 0\n")
        paths = [self._script(name, "[]") for name in ("results", "scores", "trials")]
        pool = EvalExecutor("queued-report", max_workers=1)
        self.addCleanup(pool.shutdown)
        self._patch(patch.object(eval_service, "get_eval_executor", return_value=pool))
        orchestrator = self._patch(patch.object(eval_service, "get_orchestrator")).return_value
        build_config = self._patch(patch.object(eval_service, "config_to_df"))
        resume = threading.Event()
        queued = asyncio.Event()

        def process():
            # Hold the only thread. Eval submits reporting before its next await.
            pool.run(resume.wait, 10)
            queued.set()
            return "job1", "10s", *paths

        orchestrator.process.side_effect = process
        rpc = asyncio.create_task(self._eval())
        try:
            await asyncio.wait_for(queued.wait(), 5)
            rpc.cancel()
            await asyncio.sleep(0)
        finally:
            resume.set()
        with self.assertRaises(asyncio.CancelledError):
            await rpc
        build_config.assert_not_called()
        for path in paths:
            self.assertFalse(os.path.exists(path))
        self.assertTrue(self._ran("teardown_ran"))


class TestStreamingCancellation(_EvalRpcFixture, unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self._set_up_session()
        self.config["set_up_script"] = self._script("setup.sh", "exit 0\n")
        eval_service.SESSIONMANAGER.acquire_execution_lock.return_value = {
            "streaming_eval": True
        }
        # A second thread lets premature cleanup run while the worker waits.
        pool = EvalExecutor("test-stream", max_workers=2)
        self.addCleanup(pool.shutdown)
        self._patch(patch.object(eval_service, "get_eval_executor", return_value=pool))
        self.orchestrator = self._patch(patch.object(
            eval_service, "get_streaming_orchestrator")).return_value

    async def test_stream_error_drains_active_item_before_teardown_and_unlock(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        resume = threading.Event()
        order = []
        original = RuntimeError("request stream failed")

        def evaluate_item(item):
            loop.call_soon_threadsafe(started.set)
            if resume.wait(timeout=10):
                order.append("worker stopped")

        async def requests():
            yield eval_request_pb2.EvalInputRequest()
            await asyncio.wait_for(started.wait(), 5)
            loop.call_soon(resume.set)
            raise original

        self.orchestrator.evaluate_item.side_effect = evaluate_item
        self.orchestrator.cleanup.side_effect = lambda: order.append("cleanup")
        self._patch(patch.object(eval_service, "_run_tear_down_script_off_loop",
                                 side_effect=lambda *a, **kw: order.append("teardown")))
        self._patch(patch.object(eval_service.SESSIONMANAGER, "release_execution_lock",
                                 side_effect=lambda *a, **kw: order.append("unlock")))
        token = rpc_id_var.set(_SESSION_ID)
        try:
            with self.assertRaises(RuntimeError) as raised:
                await eval_service.EvalServicer().Eval(requests(), self.context)
        finally:
            resume.set()
            rpc_id_var.reset(token)
        self.assertIs(raised.exception, original)
        self.assertEqual(order, ["worker stopped", "cleanup", "teardown", "unlock"])

    async def test_cancellation_drains_workers_before_off_loop_cleanup(self):
        loop = asyncio.get_running_loop()
        loop_thread = threading.current_thread()
        started = asyncio.Event()
        order = []

        def evaluate_item(item):
            with cancellation_scope(_SESSION_ID) as cancelled:
                loop.call_soon_threadsafe(started.set)
                if cancelled.wait(timeout=10):
                    order.append("worker stopped")

        def cleanup():
            self.assertIsNot(threading.current_thread(), loop_thread)
            order.append("cleanup")

        async def requests():
            yield eval_request_pb2.EvalInputRequest()

        self.orchestrator.evaluate_item.side_effect = evaluate_item
        self.orchestrator.cleanup.side_effect = cleanup
        token = rpc_id_var.set(_SESSION_ID)
        try:
            rpc = asyncio.create_task(eval_service.EvalServicer().Eval(
                requests(), self.context))
            await asyncio.wait_for(started.wait(), timeout=5)
            rpc.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await rpc
        finally:
            rpc_id_var.reset(token)
        self.assertEqual(order, ["worker stopped", "cleanup"])
        self.assertTrue(self._ran("teardown_ran"))


class TestIncompleteEvalRpc(_EvalRpcFixture, unittest.IsolatedAsyncioTestCase):
    """What the RPC does with `incomplete_reason` of an in-process run."""

    def setUp(self):
        self._set_up_session()
        self.orchestrator = _stub()
        self._patch(patch.object(
            eval_service, "get_orchestrator",
            side_effect=lambda *args, **kwargs: self.orchestrator))
        self.process_results = self._patch(patch.object(
            eval_service, "_process_results",
            return_value={"total": 2, "scores": {"mcp_tool_metrics": 1}}))

    async def test_opted_in_orchestrator_fails_the_rpc_after_reporting_and_tear_down(
        self,
    ):
        self.orchestrator = _stub(
            fails_rpc_when_incomplete=True, incomplete_reason=_REASON)
        # What had been done when the RPC got its status.
        done = {}
        self.context.set_code.side_effect = lambda code: done.update(
            reported=self.process_results.called,
            torn_down=self._ran("teardown_ran"),
        )

        response = await self._eval()

        self.context.set_code.assert_called_once_with(grpc.StatusCode.INTERNAL)
        self.context.set_details.assert_called_once_with(
            f"Job job1 is incomplete. {_REASON}")
        self.assertEqual(done, {"reported": True, "torn_down": True})
        self.process_results.assert_called_once()
        self.assertEqual(self.process_results.call_args.args[1], "job1")
        # A caller cannot take the job id of a failed run for a result.
        self.assertEqual(response.response, "")
        self.assertEqual(response.session_id, _SESSION_ID)

    async def test_incomplete_run_returns_no_summary(self):
        self.config["summary_in_response"] = True
        self.orchestrator = _stub(
            fails_rpc_when_incomplete=True, incomplete_reason=_REASON)

        response = await self._eval()

        self.context.set_code.assert_called_once_with(grpc.StatusCode.INTERNAL)
        # No pass rate to read from a run that failed.
        self.assertEqual(response.response, "")

    async def test_complete_run_of_an_opted_in_orchestrator_returns_its_job_id(
        self,
    ):
        for name, orchestrator in (
            ("no reason", _stub(
                fails_rpc_when_incomplete=True, incomplete_reason=None)),
            ("empty reason", _stub(
                fails_rpc_when_incomplete=True, incomplete_reason="")),
            ("no reason attribute", _stub(fails_rpc_when_incomplete=True)),
            ("neither attribute", _stub()),
        ):
            with self.subTest(name):
                self.context.reset_mock()
                self.orchestrator = orchestrator

                response = await self._eval()

                self.assertEqual(response.response, "job1")
                self.context.set_code.assert_not_called()

    async def test_orchestrator_that_did_not_opt_in_keeps_its_rpc_result(self):
        mock_orchestrator = MagicMock()
        mock_orchestrator.process.return_value = (
            "job1", "10s", None, None, None)
        mock_orchestrator.incomplete_reason = _REASON
        for name, orchestrator in (
            ("no flag", _stub(incomplete_reason=_REASON)),
            ("flag of the base class", _StubOfBaseClass()),
            ("flag is False", _stub(
                fails_rpc_when_incomplete=False, incomplete_reason=_REASON)),
            # Only True opts in: a mock attribute or a typo'd value does not.
            ("flag is 1", _stub(
                fails_rpc_when_incomplete=1, incomplete_reason=_REASON)),
            ("flag is a string", _stub(
                fails_rpc_when_incomplete="true", incomplete_reason=_REASON)),
            ("mock orchestrator", mock_orchestrator),
        ):
            with self.subTest(name):
                self.context.reset_mock()
                self.orchestrator = orchestrator

                response = await self._eval()

                self.assertEqual(response.response, "job1")
                self.context.set_code.assert_not_called()

    async def test_error_from_evaluate_reports_nothing(self):
        # An MCP readability run raises when every endpoint fails.
        self.orchestrator = _stub(
            fails_rpc_when_incomplete=True, incomplete_reason=None)
        self.orchestrator.evaluate = MagicMock(
            side_effect=McpToolsError("HTTP 503 from endpoint"))

        with self.assertRaises(McpToolsError):
            await self._eval()

        self.process_results.assert_not_called()
        self.context.set_code.assert_not_called()

    async def test_rejection_from_evaluate_keeps_its_status_and_runs_tear_down(
        self,
    ):
        self.config["set_up_script"] = self._script("setup.sh", "exit 0\n")
        for error, code in (
            (McpToolsNotPermittedError("stdio tool sources are not permitted"),
             grpc.StatusCode.PERMISSION_DENIED),
            (McpToolsInvalidConfigError("tools_source.type is required"),
             grpc.StatusCode.INVALID_ARGUMENT),
        ):
            with self.subTest(code=code):
                self.context.reset_mock()
                if self._ran("teardown_ran"):
                    os.remove(os.path.join(self.session_dir, "teardown_ran"))
                self.orchestrator = _stub(
                    fails_rpc_when_incomplete=True, incomplete_reason=None)
                self.orchestrator.evaluate = MagicMock(side_effect=error)

                response = await self._eval()

                self.context.set_code.assert_called_once_with(code)
                self.context.set_details.assert_called_once_with(str(error))
                self.assertEqual(response.response, "")
                self.assertTrue(self._ran("teardown_ran"))
                self.process_results.assert_not_called()


class _Tools:
    """A tools generator that fails for the products a test names."""

    def __init__(self):
        self.errors = {}

    def fetch_tools(self, endpoint):
        error = self.errors.get(endpoint["product_name"])
        if error is not None:
            raise error
        tool = mcp_types.Tool(
            name="list_things", description="d", inputSchema={"type": "object"})
        return [tool], "man page"


class _Reporter:
    """Keeps the tables that it is asked to store."""

    def __init__(self):
        self.stored = {}

    def store(self, df, store_type):
        self.stored[store_type] = df


class TestMcpReadabilityEvalRpc(
    _EvalRpcFixture, unittest.IsolatedAsyncioTestCase
):
    """The real orchestrator and the real result processing, through the RPC.

    Only the tools generator and the reporter are fakes, so these tests fail if
    the orchestrator and the RPC do not agree on `fails_rpc_when_incomplete`.
    """

    def setUp(self):
        self._set_up_session()
        endpoints = [
            {
                "product_name": name,
                "endpoint_type": "PROD",
                "tools_source": {
                    "type": "http",
                    "url": f"https://{name.lower()}.example.com/mcp",
                },
            }
            for name in ("Good", "Bad")
        ]
        self.config.update({
            "orchestrator": "mcp_readability",
            "endpoints_config": self._script(
                "endpoints.yaml", yaml.safe_dump({"endpoints": endpoints})),
            "tools_generator_config": self._script(
                "tools_generator.yaml",
                yaml.safe_dump({"generator": "mcp_tools", "timeout": 10})),
            "scorers": {"mcp_tool_metrics": {}},
            "reporting": {"csv": {"output_directory": self.dir}},
        })
        self.tools = _Tools()
        self.orchestrators = []
        self._patch(patch.object(
            eval_service, "get_orchestrator", self._orchestrator))
        self.reporter = _Reporter()
        self._patch(patch.object(
            eval_service, "get_reporters", return_value=[self.reporter]))

    def _orchestrator(self, *args, **kwargs):
        orchestrator = evaluator.get_orchestrator(*args, **kwargs)
        orchestrator.tools_generator = self.tools
        self.orchestrators.append(orchestrator)
        return orchestrator

    async def test_partial_run_is_stored_and_then_fails_the_rpc(self):
        self.tools.errors["Bad"] = McpToolsError("HTTP 503 from endpoint")

        response = await self._eval()

        orchestrator, = self.orchestrators
        evals = self.reporter.stored[STORETYPE.EVALS]
        self.assertEqual(
            evals["mcp_readability_product_name"].tolist(), ["Good"])
        scores = self.reporter.stored[STORETYPE.SCORES]
        self.assertEqual(
            list(zip(scores["id"], scores["comparator"], scores["score"])),
            [("Bad", "mcp_tool_metrics", 0), ("Good", "mcp_tool_metrics", 100)])
        self.assertEqual(
            scores["comparison_error"].fillna("").tolist(),
            ["McpToolsError: HTTP 503 from endpoint", ""])
        summary = self.reporter.stored[STORETYPE.SUMMARY]
        metrics = summary[summary["metric_name"] == "mcp_tool_metrics"].iloc[0]
        self.assertEqual(int(metrics["correct_results_count"]), 1)
        self.assertEqual(int(metrics["total_results_count"]), 2)
        self.assertTrue(self._ran("teardown_ran"))
        self.context.set_code.assert_called_once_with(grpc.StatusCode.INTERNAL)
        self.context.set_details.assert_called_once_with(
            f"Job {orchestrator.job_id} is incomplete. "
            "1 of 2 endpoint(s) failed and have no result row "
            "(McpToolsError: 1). "
            "First: Bad: McpToolsError: HTTP 503 from endpoint")
        self.assertEqual(response.response, "")

    async def test_run_where_every_endpoint_succeeds_returns_its_job_id(self):
        response = await self._eval()

        orchestrator, = self.orchestrators
        self.assertEqual(response.response, orchestrator.job_id)
        self.context.set_code.assert_not_called()
        self.assertEqual(
            self.reporter.stored[STORETYPE.EVALS][
                "mcp_readability_product_name"].tolist(),
            ["Bad", "Good"])
        self.assertTrue(self._ran("teardown_ran"))

    async def test_run_where_every_endpoint_fails_stores_nothing(self):
        self.tools.errors["Bad"] = McpToolsError("HTTP 503 from endpoint")
        self.tools.errors["Good"] = McpToolsError("HTTP 500 from endpoint")

        with self.assertRaises(McpToolsError) as raised:
            await self._eval()

        # The first endpoint in report order.
        self.assertIs(raised.exception, self.tools.errors["Bad"])
        self.assertEqual(self.reporter.stored, {})
        self.context.set_code.assert_not_called()

    async def test_rejected_endpoint_next_to_a_good_one_keeps_its_status(self):
        self.tools.errors["Bad"] = McpToolsNotPermittedError(
            "stdio tool sources are not permitted")

        response = await self._eval()

        self.context.set_code.assert_called_once_with(
            grpc.StatusCode.PERMISSION_DENIED)
        self.assertEqual(self.reporter.stored, {})
        self.assertEqual(response.response, "")


if __name__ == "__main__":
    unittest.main()

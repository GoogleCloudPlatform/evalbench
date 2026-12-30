"""Tests that worker thread pools inherit the RPC and session context."""

import contextvars
import datetime
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

from evaluator.dataagentevaluator import DataAgentEvaluator
from evaluator.dataagentorchestrator import DataAgentOrchestrator
from evaluator import interactorchestrator, oneshotorchestrator
from evaluator.interactorchestrator import InteractOrchestrator
from evaluator.mcp_readability.orchestrator import McpReadabilityOrchestrator
from evaluator.oneshotorchestrator import OneShotOrchestrator
from scorers.dataset_quality.scorer import DatasetQualityScorer
from util.context import confined_session_dir_var, rpc_id_var
from util.safepath import (
    ConfinedFileTooLargeError,
    SessionConfinementContextError,
    SessionPathConfinementError,
)


_SESSION_ID = "worker_context_session_012345678"


class WorkerContextPropagationTest(unittest.TestCase):

    def test_orchestrators_propagate_rpc_id_var_to_worker_threads(self):
        cases = (
            (
                "OneShotOrchestrator",
                OneShotOrchestrator,
                lambda: ([], [], []),
            ),
            (
                "InteractOrchestrator",
                InteractOrchestrator,
                lambda: ([], []),
            ),
            (
                "DataAgentOrchestrator",
                DataAgentOrchestrator,
                lambda: ([], []),
            ),
        )
        for name, orch_cls, return_factory in cases:
            with self.subTest(orchestrator=name):
                observed = []
                caller_tid = threading.get_ident()
                orch = orch_cls(
                    config={"model_config": "m.yaml"},
                    db_configs={"postgres": [{"database_name": "db1"}]},
                    setup_config={},
                    report_progress=False,
                )

                def _fake_eval_sub_dataset(*_args, **_kwargs):
                    observed.append(
                        (threading.get_ident(), rpc_id_var.get(None))
                    )
                    return return_factory()

                orch.evaluate_sub_dataset = _fake_eval_sub_dataset
                item = SimpleNamespace(
                    id=1,
                    dialects=["postgres"],
                    database="db1",
                    query_type="dql",
                )
                item.copy = lambda: item
                item.copy_for_dialect = lambda _dialect: item
                dataset = [item]

                def _run():
                    rpc_id_var.set(_SESSION_ID)
                    orch.evaluate(dataset)

                contextvars.Context().run(_run)
                self.assertEqual(len(observed), 1)
                worker_tid, worker_session_id = observed[0]
                self.assertNotEqual(worker_tid, caller_tid)
                self.assertEqual(worker_session_id, _SESSION_ID)

    def test_mcp_readability_workers_inherit_confined_session(self):
        with tempfile.TemporaryDirectory() as session_dir:
            token = confined_session_dir_var.set(session_dir)
            try:
                orchestrator = object.__new__(McpReadabilityOrchestrator)
                orchestrator.endpoint_runners = 2
                orchestrator.report_progress = False
                endpoints = [{"product_name": name} for name in ("one", "two")]
                with (
                    patch.object(orchestrator, "_filtered_endpoints", return_value=endpoints),
                    patch.object(
                        orchestrator,
                        "_check_endpoint",
                        side_effect=lambda _: (
                            (threading.get_ident(), confined_session_dir_var.get()), []
                        ),
                    ),
                ):
                    orchestrator.evaluate()
            finally:
                confined_session_dir_var.reset(token)

        self.assertEqual(len(orchestrator.rows), len(endpoints))
        for worker_tid, worker_session_dir in orchestrator.rows:
            self.assertNotEqual(worker_tid, threading.get_ident())
            self.assertEqual(worker_session_dir, session_dir)

    def test_dataset_quality_workers_inherit_confined_session(self):
        with tempfile.TemporaryDirectory() as session_dir:
            token = confined_session_dir_var.set(session_dir)
            try:
                quality = object.__new__(DatasetQualityScorer)
                quality.scorers = [Mock(), Mock()]
                for scorer in quality.scorers:
                    scorer.run.side_effect = lambda _: (
                        threading.get_ident(), confined_session_dir_var.get()
                    )
                contributions = quality._run_scorers(object())
            finally:
                confined_session_dir_var.reset(token)

        self.assertEqual(set(contributions), set(quality.scorers))
        for worker_tid, worker_session_dir in contributions.values():
            self.assertNotEqual(worker_tid, threading.get_ident())
            self.assertEqual(worker_session_dir, session_dir)

    def test_oneshot_propagates_yaml_errors_and_stops_progress_reporter(self):
        item = Mock(id=1, dialects=["sqlite"], database="db1", query_type="dql")
        item.copy.return_value = item
        item.copy_for_dialect.return_value = item
        for error in (
            ConfinedFileTooLargeError,
            SessionConfinementContextError,
            SessionPathConfinementError,
        ):
            reporter = Mock()
            with (
                self.subTest(error=error.__name__),
                patch.object(oneshotorchestrator.databases, "get_database"),
                patch.object(oneshotorchestrator.prompts, "get_generator"),
                patch.object(oneshotorchestrator.models, "get_generator", side_effect=error),
                patch.object(
                    oneshotorchestrator,
                    "setup_progress_reporting",
                    return_value=(reporter.thread, reporter.state, reporter.finished, None, None),
                ),
                patch.object(oneshotorchestrator, "cleanup_progress_reporting", reporter.cleanup),
            ):
                orch = OneShotOrchestrator(
                    {"model_config": "model.yaml"}, {"sqlite": [{}]}, {}, report_progress=True
                )
                with self.assertRaises(error):
                    orch.evaluate([item])
            self.assertEqual(reporter.mock_calls, [
                call.finished.set(),
                call.thread.join(),
                call.cleanup(reporter.state, None, None),
            ])

    def test_progress_manager_uses_spawn_only_when_needed(self):
        for cls in (OneShotOrchestrator, DataAgentOrchestrator, InteractOrchestrator):
            module = cls.__module__
            orch = cls({}, {}, {})
            with (
                self.subTest(orchestrator=cls.__name__),
                patch(f"{module}.get_context") as get_context,
                patch(f"{module}.setup_progress_reporting", return_value=(None,) * 5),
            ):
                orch.evaluate([])
                get_context.assert_not_called()
                orch.report_progress = True
                orch.evaluate([])
                get_context.assert_called_once_with("spawn")
                get_context.return_value.Manager.assert_called_once_with()

    def test_interact_stops_reporter_when_db_setup_fails(self):
        reporter = Mock()
        item = Mock(id=1, dialects=["sqlite"], database="db1", query_type="dql")
        item.copy.return_value = item
        error = SessionPathConfinementError("Invalid setup path")
        orch = InteractOrchestrator(
            {"model_config": "model.yaml"}, {"sqlite": [{}]}, {"setup_directory": "setup"}
        )
        orch.report_progress = True
        with (
            patch.object(interactorchestrator, "get_context"),
            patch.object(interactorchestrator.databases, "get_database"),
            patch.object(interactorchestrator.prompts, "get_generator"),
            patch.object(interactorchestrator.models, "get_generator"),
            patch.object(interactorchestrator, "build_db_queue", side_effect=error),
            patch.object(
                interactorchestrator, "setup_progress_reporting",
                return_value=(reporter.thread, reporter.state, reporter.finished, None, None),
            ),
            patch.object(interactorchestrator, "cleanup_progress_reporting", reporter.cleanup),
        ):
            with self.assertRaises(SessionPathConfinementError) as raised:
                orch.evaluate([item])
        self.assertIs(raised.exception, error)
        self.assertEqual(reporter.mock_calls, [
            call.finished.set(),
            call.thread.join(),
            call.cleanup(reporter.state, None, None),
        ])

    def test_empty_data_agent_run_preserves_job_metadata(self):
        for outputs, scores in (([], []), ([{}], []), ([], [{}])):
            with self.subTest(outputs=outputs, scores=scores):
                orch = DataAgentOrchestrator({}, {}, {})
                orch.total_eval_outputs = outputs
                orch.total_scoring_results = scores
                self.assertEqual(orch.process(), (orch.job_id, orch.run_time, None, None, None))

    def test_data_agent_evaluator_propagates_rpc_id_var_to_worker_threads(self):
        observed = []
        caller_tid = threading.get_ident()
        evaluator = DataAgentEvaluator(config={})

        def _fake_interact_loop(*_args, **_kwargs):
            observed.append((threading.get_ident(), rpc_id_var.get(None)))

        evaluator.interact_loop = _fake_interact_loop
        prompt_generator = MagicMock()
        model_generator = MagicMock()
        dataset = [
            SimpleNamespace(
                id=1,
                eval_id="e1",
                dialect="postgres",
                database="db1",
                nl_prompt="hi",
                gold_sql="",
                query_type="dql",
                tags=[],
                payload={},
            )
        ]

        def _run():
            rpc_id_var.set(_SESSION_ID)
            with (
                patch("evaluator.dataagentevaluator.dataagentvirtualuser.DataAgentVUser"),
                patch("evaluator.dataagentevaluator.mprunner.MPRunner"),
                patch(
                    "evaluator.dataagentevaluator.EvalInteractOutput",
                    side_effect=lambda _item: {},
                ),
            ):
                evaluator.evaluate(
                    dataset=dataset,
                    db_queue=None,
                    prompt_generator=prompt_generator,
                    model_generator=model_generator,
                    job_id="job-1",
                    run_time=datetime.datetime.now(datetime.timezone.utc),
                    progress_reporting=None,
                    global_models={},
                    core_db=None,
                )

        contextvars.Context().run(_run)
        self.assertEqual(len(observed), 1)
        worker_tid, worker_session_id = observed[0]
        self.assertNotEqual(worker_tid, caller_tid)
        self.assertEqual(worker_session_id, _SESSION_ID)


if __name__ == "__main__":
    unittest.main()

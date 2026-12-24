"""Tests that worker thread pools inherit rpc_id_var via copy_context()."""

import contextvars
import datetime
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

from evaluator.dataagentevaluator import DataAgentEvaluator
from evaluator.dataagentorchestrator import DataAgentOrchestrator
from evaluator import oneshotorchestrator
from evaluator.interactorchestrator import InteractOrchestrator
from evaluator.oneshotorchestrator import OneShotOrchestrator
from util.context import rpc_id_var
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

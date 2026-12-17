"""Tests that worker thread pools inherit rpc_id_var via copy_context()."""

import contextvars
import datetime
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from evaluator.dataagentevaluator import DataAgentEvaluator
from evaluator.dataagentorchestrator import DataAgentOrchestrator
from evaluator.interactorchestrator import InteractOrchestrator
from evaluator.oneshotorchestrator import OneShotOrchestrator
from util.context import rpc_id_var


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

import time
from queue import Queue
from unittest.mock import MagicMock, patch
from util.rate_limit import rate_limit, ResourceExhaustedError
from work.sqlexecwork import SQLExecWork
from evaluator.evaluator import Evaluator
from concurrent.futures import Future
import unittest


class TestExecutionBugs(unittest.TestCase):

    def test_sqlexecwork_handles_empty_query_safely(self):
        db = MagicMock()
        db_queue = Queue()
        eval_result = {
            "sql_generator_error": None,
            "generated_sql": "   ",
            "query_type": "dql",
            "eval_query": [],
            "golden_sql": "",
            "preprocess_sql": []
        }
        config = {
            "prompt_generator": "NOOPGenerator",
            "dialect": "sqlite"
        }

        work = SQLExecWork(db, config, eval_result, db_queue)

        # Should not raise "list index out of range"
        result = work.run()

        self.assertIsNone(result.get("generated_result"))
        self.assertEqual(
            result.get("generated_error"),
            "list index out of range (empty query)")


class TestStability(unittest.TestCase):

    def test_rate_limit_guaranteed_release(self):
        semaphore = MagicMock()
        execution_method = MagicMock(side_effect=Exception("Execution failed"))

        # When execution_method raises an exception, the semaphore MUST still
        # be released.
        with self.assertRaises(Exception) as cm:
            rate_limit(
                query=("SELECT 1",),
                execution_method=execution_method,
                execs_per_minute=60,
                semaphore=semaphore,
                max_attempts=1
            )

        self.assertEqual(str(cm.exception), "Execution failed")
        semaphore.release.assert_called_once()

    @patch("util.rate_limit.time.sleep")
    def test_rate_limit_retries_without_execs_per_minute(self, mock_sleep):
        semaphore = MagicMock()
        execution_method = MagicMock(
            side_effect=[ResourceExhaustedError("429"), "SELECT 1"]
        )

        result = rate_limit(
            query=("prompt",),
            execution_method=execution_method,
            execs_per_minute=None,
            semaphore=semaphore,
            max_attempts=3,
        )

        self.assertEqual(result, "SELECT 1")
        self.assertEqual(execution_method.call_count, 2)
        semaphore.acquire.assert_not_called()
        mock_sleep.assert_called_once_with(10)

    @patch("util.rate_limit.time.sleep")
    def test_rate_limit_epm_zero_bool_and_float(self, mock_sleep):
        sem = MagicMock()
        for epm in (0, False):
            sem.reset_mock()
            mock_sleep.reset_mock()
            out = rate_limit((), lambda: "ok", epm, sem, max_attempts=2)
            self.assertEqual(out, "ok")
            sem.acquire.assert_not_called()
            mock_sleep.assert_not_called()

        sem.reset_mock()
        mock_sleep.reset_mock()
        out = rate_limit((), lambda: "ok", 30.0, sem, max_attempts=2)
        self.assertEqual(out, "ok")
        sem.acquire.assert_called_once()
        mock_sleep.assert_called_once_with(2.0)

    @patch("util.rate_limit.time.sleep")
    def test_rate_limit_raises_after_exhausting_retries_without_qpm(self, mock_sleep):
        semaphore = MagicMock()
        execution_method = MagicMock(
            side_effect=ResourceExhaustedError("429")
        )

        with self.assertRaises(ResourceExhaustedError) as cm:
            rate_limit(
                query=("prompt",),
                execution_method=execution_method,
                execs_per_minute=None,
                semaphore=semaphore,
                max_attempts=2,
            )

        self.assertEqual(str(cm.exception), "429")
        self.assertEqual(execution_method.call_count, 2)
        semaphore.acquire.assert_not_called()
        semaphore.release.assert_not_called()
        mock_sleep.assert_called_once_with(10)

    @patch("util.rate_limit.time.sleep")
    def test_rate_limit_raises_after_exhausting_retries_with_qpm(self, mock_sleep):
        semaphore = MagicMock()
        execution_method = MagicMock(
            side_effect=ResourceExhaustedError("429")
        )

        with self.assertRaises(ResourceExhaustedError) as cm:
            rate_limit(
                query=("prompt",),
                execution_method=execution_method,
                execs_per_minute=60,
                semaphore=semaphore,
                max_attempts=2,
            )

        self.assertEqual(str(cm.exception), "429")
        self.assertEqual(execution_method.call_count, 2)
        semaphore.acquire.assert_called_once()
        semaphore.release.assert_called_once()
        # Only the retry backoff sleep (10s) runs; trailing pacing sleep (1s) is skipped
        mock_sleep.assert_called_once_with(10)

    def test_sqlexecwork_guaranteed_queue_return(self):
        db = MagicMock()
        db_queue = Queue()
        eval_result = {
            "sql_generator_error": "Some error",
            "query_type": "dql"}

        work = SQLExecWork(db, {}, eval_result, db_queue)

        # Mock _run_inner to raise an exception
        work._run_inner = MagicMock(side_effect=RuntimeError("Inner crash"))

        with self.assertRaises(RuntimeError):
            work.run()

        # The DB object MUST have been returned to the queue despite the crash
        self.assertEqual(db_queue.get_nowait(), db)


class TestEvaluatorRobustness(unittest.TestCase):

    def setUp(self):
        self.config = {
            "runners": {
                "prompt_runners": 1,
                "sqlgen_runners": 1,
                "sqlexec_runners": 1,
                "scoring_runners": 1},
            "max_executions_per_minute": 60}

    @patch('concurrent.futures.wait')
    @patch('mp.mprunner.MPRunner')
    def test_evaluator_handles_as_completed_timeout(
            self, mock_mprunner_class, mock_wait):
        self.evaluator = Evaluator(self.config)
        self.evaluator.task_timeout_seconds = 0.01

        mock_runner = MagicMock()
        mock_mprunner_class.return_value = mock_runner

        mock_future = Future()
        mock_runner.futures = [mock_future]
        mock_runner.execute_work = lambda x: mock_runner.futures.append(
            mock_future)

        mock_wait.return_value = (set(), set([mock_future]))

        progress_reporting = {
            "prompt_i": MagicMock(),
            "gen_i": MagicMock(),
            "exec_i": MagicMock(),
            "score_i": MagicMock(),
            "total": 10,
            "lock": MagicMock()}

        mock_item = MagicMock()
        mock_item.id = "test_id"
        mock_item.dialects = ["sql"]
        mock_item.database = "fake"
        mock_item.query_type = "dql"

        q = Queue()
        q.put(MagicMock())

        with self.assertLogs('root', level='ERROR') as cm:
            self.evaluator.evaluate(
                dataset=[mock_item],
                db_queue=q,
                prompt_generator=MagicMock(),
                model_generator=MagicMock(),
                job_id="test",
                run_time=MagicMock(),
                progress_reporting=progress_reporting,
                global_models={}
            )

        self.assertTrue(any(
            "Abandoning 1 hung futures after 0.01s timeout" in output for output in cm.output))

    @patch('concurrent.futures.wait')
    @patch('mp.mprunner.MPRunner')
    def test_evaluator_handles_future_exception(
            self, mock_mprunner_class, mock_wait):
        self.evaluator = Evaluator(self.config)

        mock_runner = MagicMock()
        mock_mprunner_class.return_value = mock_runner

        mock_future = Future()
        mock_future.set_exception(Exception("Worker crashed"))

        mock_runner.futures = []

        def append_future(work):
            mock_runner.futures.append(mock_future)

        mock_runner.execute_work = append_future

        def side_effect(uncompleted, *args, **kwargs):
            return (set(uncompleted), set())

        mock_wait.side_effect = side_effect

        progress_reporting = {
            "prompt_i": MagicMock(),
            "gen_i": MagicMock(),
            "exec_i": MagicMock(),
            "score_i": MagicMock(),
            "total": 10,
            "lock": MagicMock()}

        mock_item = MagicMock()
        mock_item.id = "test_id"
        mock_item.dialects = ["sql"]
        mock_item.database = "fake"
        mock_item.query_type = "dql"

        q = Queue()
        q.put(MagicMock())

        with self.assertLogs('root', level='ERROR') as cm:
            self.evaluator.evaluate(
                dataset=[mock_item],
                db_queue=q,
                prompt_generator=MagicMock(),
                model_generator=MagicMock(),
                job_id="test",
                run_time=MagicMock(),
                progress_reporting=progress_reporting,
                global_models={}
            )

        self.assertTrue(
            any("Promptgen future error: Worker crashed" in output for output in cm.output))


if __name__ == '__main__':
    unittest.main()

import datetime
from queue import Queue
import tempfile
import unittest

from databases.sqlite import SQLiteDB
from dataset.evalinput import EvalInputRequest
from evaluator.evaluator import Evaluator
from generators.models.generator import QueryGenerator
from generators.prompts import SQLGenBasePromptGenerator
from util.rate_limit import ResourceExhaustedError


class _FakeModel(QueryGenerator):
    """Fakes only the model call, so generate() is the real one."""

    def __init__(self, reply):
        super().__init__({"max_attempts": 1})
        self.name = "fake_model"
        self.reply = reply

    def generate_internal(self, prompt):
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


class TestExecutableSql(unittest.TestCase):

    def _score(self, reply):
        """Runs one item through the evaluator on a real SQLite table."""
        item = EvalInputRequest(
            id="1",
            query_type="dql",
            database="db_users",
            nl_prompt="List the users",
            dialects=["sqlite"],
            golden_sql=["SELECT id FROM users"],
            eval_query=[],
            setup_sql=[],
            cleanup_sql=[],
            tags=[],
            other={},
        )
        config = {
            "prompt_generator": "SQLGenBasePromptGenerator",
            "scorers": {"executable_sql": None},
        }
        with tempfile.TemporaryDirectory() as tmp:
            db = SQLiteDB({
                "database_path": tmp,
                "database_name": "db_users",
                "db_type": "sqlite",
                "max_executions_per_minute": 1000,
            })
            db.batch_execute(["CREATE TABLE users (id INTEGER);"])
            db_queue = Queue()
            db_queue.put(db)
            _, scores, _ = Evaluator(config).evaluate(
                dataset=[item],
                db_queue=db_queue,
                prompt_generator=SQLGenBasePromptGenerator(db, config),
                model_generator=_FakeModel(reply),
                job_id="job1",
                run_time=datetime.datetime.now(),
                progress_reporting=None,
                global_models={},
            )
        self.assertEqual(1, len(scores))
        self.assertIsNone(scores[0]["comparison_error"])
        return scores[0]["score"]

    def test_no_query_scores_0(self):
        replies = {
            "rate limited": ResourceExhaustedError(Exception("quota")),
            "empty reply": "",
            "blank reply": " \n",
        }
        for name, reply in replies.items():
            with self.subTest(name):
                self.assertEqual(0, self._score(reply))

    def test_query_that_ran_scores_100(self):
        # The table is empty, so the query runs and returns no rows.
        self.assertEqual(100, self._score("SELECT id FROM users"))

    def test_query_that_failed_scores_0(self):
        self.assertEqual(0, self._score("SELECT nope FROM users"))


if __name__ == "__main__":
    unittest.main()

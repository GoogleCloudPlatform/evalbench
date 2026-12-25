import datetime
from queue import Queue
import tempfile
import unittest

from databases.sqlite import SQLiteDB
from dataset.evalinput import EvalInputRequest
from evaluator.evaluator import Evaluator
from generators.models.generator import QueryGenerator
from generators.prompts import SQLGenBasePromptGenerator
from scorers.recallmatcher import RecallMatcher

ERROR_LOG = "Golden or generated query had an error."


class _CannedModel(QueryGenerator):
    """Replies with one fixed query, so no model is called."""

    def __init__(self, sql):
        super().__init__({})
        self.name = "canned_model"
        self.sql = sql

    def generate_internal(self, prompt):
        return self.sql


class TestRecallMatcher(unittest.TestCase):
    def test_reordered_duplicate_rows_score_as_the_same_set(self):
        golden = [{"fruit": "apple"}, {"fruit": "apple"}, {"fruit": "banana"}]
        generated = [{"fruit": "banana"}, None, {"fruit": "apple"}, {"fruit": "apple"}]

        for score_type in ("precision", "recall"):
            with self.subTest(score_type=score_type):
                matcher = RecallMatcher({"score_type": score_type})
                score, _ = matcher.compare(
                    None, None, None, golden, None, None, None, generated, None, None
                )
                self.assertEqual(score, 100)

    def test_partial_matches_use_distinct_row_counts(self):
        golden = [{"fruit": "apple"}, {"fruit": "banana"}, {"fruit": "banana"}]
        generated = [
            {"fruit": "apple"},
            {"fruit": "apple"},
            {"fruit": "cherry"},
            {"fruit": "date"},
        ]
        result = RecallMatcher({}).compute_precision_recall(golden, generated)

        self.assertEqual(result, {
            "precision": 1 / 2,
            "recall": 1 / 3,
            "orig_golden_size": 3,
            "orig_generated_size": 4,
            "dedup_golden_size": 2,
            "dedup_generated_size": 3,
        })

    def test_empty_result_sets_keep_existing_scores(self):
        matcher = RecallMatcher({})
        empty = matcher.compute_precision_recall([], [None])
        self.assertEqual((empty["precision"], empty["recall"]), (1, 1))

        missing = matcher.compute_precision_recall([{"fruit": "apple"}], [])
        self.assertEqual((missing["precision"], missing["recall"]), (0, 0))

    def test_query_error_scores_0(self):
        apple = [{"fruit": "apple"}]
        # A failed query leaves None or no rows, or its rows if only the eval query failed.
        cases = {
            "generated failed, None": ([], None, None, "no such column"),
            "generated failed, no rows": ([], None, [], "no such column"),
            "generated failed, same rows": (apple, None, apple, "eval query failed"),
            "golden failed, None": (None, "no such table", [], None),
            "golden failed, no rows": ([], "no such table", [], None),
            "golden failed, same rows": (apple, "eval query failed", apple, None),
            "both failed": ([], "no such table", [], "no such column"),
        }
        for score_type in ("precision", "recall"):
            matcher = RecallMatcher({"score_type": score_type})
            for name, (golden, golden_error, generated, generated_error) in cases.items():
                with self.subTest(name, score_type=score_type):
                    result = matcher.compare(
                        None, None, None, golden, None, golden_error,
                        None, generated, None, generated_error,
                    )
                    self.assertEqual(result, (0, ERROR_LOG))

    def test_empty_results_without_error_score_100(self):
        for score_type in ("precision", "recall"):
            matcher = RecallMatcher({"score_type": score_type})
            # The reports read an empty string as "no error" too.
            for no_error in (None, ""):
                with self.subTest(score_type=score_type, no_error=no_error):
                    score, _ = matcher.compare(
                        None, None, None, [], None, no_error, None, [], None, no_error
                    )
                    self.assertEqual(score, 100)

    def _run_on_sqlite(self, golden_sql, generated_sql):
        """Runs one item through the evaluator and returns its recall_match row."""
        item = EvalInputRequest(
            id="1",
            query_type="dql",
            database="db_shop",
            nl_prompt="Which invoices are overdue?",
            dialects=["sqlite"],
            golden_sql=[golden_sql],
            eval_query=[],
            setup_sql=[],
            cleanup_sql=[],
            tags=[],
            other={},
        )
        config = {
            "prompt_generator": "SQLGenBasePromptGenerator",
            "scorers": {"recall_match": None},
        }
        with tempfile.TemporaryDirectory() as tmp:
            db = SQLiteDB({
                "db_type": "sqlite",
                "database_name": "db_shop",
                "database_path": tmp,
                "max_executions_per_minute": 1000,
            })
            db.batch_execute([
                "CREATE TABLE invoices (id INTEGER, overdue INTEGER);",
                "INSERT INTO invoices VALUES (1, 0);",
            ])
            db_queue = Queue()
            db_queue.put(db)
            _, scores, _ = Evaluator(config).evaluate(
                dataset=[item],
                db_queue=db_queue,
                prompt_generator=SQLGenBasePromptGenerator(db, config),
                model_generator=_CannedModel(generated_sql),
                job_id="job1",
                run_time=datetime.datetime.now(),
                progress_reporting=None,
                global_models={},
            )
        self.assertEqual(len(scores), 1)
        return scores[0]

    def test_failed_query_on_sqlite_scores_0(self):
        no_rows = "SELECT id FROM invoices WHERE overdue = 1"
        row = self._run_on_sqlite(no_rows, "SELECT id FROM invoices WHERE is_overdue = 1")
        self.assertIn("no such column", row["generated_error"])
        self.assertEqual((row["score"], row["comparison_logs"]), (0, ERROR_LOG))

        row = self._run_on_sqlite(no_rows, "SELECT id FROM invoices WHERE overdue > 0")
        self.assertIsNone(row["generated_error"])
        self.assertEqual(row["score"], 100)


if __name__ == "__main__":
    unittest.main()

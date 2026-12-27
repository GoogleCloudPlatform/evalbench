import queue
import tempfile
import unittest

from databases.sqlite import SQLiteDB
from scorers import score
from scorers.exactmatcher import ExactMatcher
from work.agentscorework import AgentScoreWork
from work.sqlexecwork import SQLExecWork

CONFIG = {"scorers": {"exact_match": None}, "prompt_generator": "NOOPGenerator"}


class TestExactMatcher(unittest.TestCase):

    def _compare(self, query_type, golden_eval, generated_eval):
        """Scores two DML or DDL statements, which return no rows themselves."""
        return ExactMatcher({}).compare(
            None, None, query_type, [], golden_eval, None, None, [], generated_eval, None
        )

    def test_dml_eval_query_finds_rows_on_one_side_only(self):
        for golden_eval, generated_eval in (([], [{"id": 2}]), ([{"id": 2}], [])):
            with self.subTest(golden_eval=golden_eval, generated_eval=generated_eval):
                result = self._compare("dml", golden_eval, generated_eval)
                self.assertEqual(result, (0, "Used eval_query to score."))

    def test_ddl_table_left_where_golden_leaves_none(self):
        result = self._compare("ddl", {}, {"orders": [{"name": "id", "type": "INTEGER"}]})
        self.assertEqual(result, (0, "Used eval_query to score."))

    def test_no_golden_eval_result_to_compare(self):
        for query_type, golden_eval, generated_eval in (
            ("dml", [], []),
            ("dml", None, None),
            ("dml", None, [{"id": 2}]),
            ("ddl", {}, {}),
        ):
            with self.subTest(golden_eval=golden_eval, generated_eval=generated_eval):
                result = self._compare(query_type, golden_eval, generated_eval)
                self.assertEqual(result, (100, ""))

    def test_delete_on_sqlite(self):
        golden = "DELETE FROM orders WHERE status = 'cancelled'"
        for generated, expected in (
            ("DELETE FROM orders WHERE id IN (2, 3)", 100),
            ("DELETE FROM orders WHERE id = 2", 0),
            ("DELETE FROM orders WHERE status = 'canceled'", 0),
        ):
            with self.subTest(generated=generated), tempfile.TemporaryDirectory() as tmp:
                db = SQLiteDB({
                    "database_path": tmp,
                    "database_name": "shop",
                    "db_type": "sqlite",
                    "max_executions_per_minute": 1000,
                })
                item = {
                    "id": 1,
                    "nl_prompt": "Delete the cancelled orders",
                    "query_type": "dml",
                    "golden_sql": [golden],
                    "generated_sql": generated,
                    "eval_query": ["SELECT id FROM orders WHERE status = 'cancelled'"],
                    "sql_generator_error": None,
                    "dialects": ["sqlite"],
                    "database": "shop",
                    "job_id": "job",
                }
                try:
                    for statement in (
                        "CREATE TABLE orders (id INTEGER, status TEXT)",
                        "INSERT INTO orders VALUES (1, 'paid'), (2, 'cancelled'), (3, 'cancelled')",
                    ):
                        _, _, error = db.execute(statement)
                        self.assertIsNone(error)
                    SQLExecWork(db, CONFIG, item, queue.Queue()).run()
                finally:
                    db.close_connections()

                rows = []
                score.compare(item, CONFIG, rows, None)
                self.assertIsNone(item["generated_error"])
                self.assertEqual(rows[0]["score"], expected)

    def test_agent_run_compares_trajectories(self):
        """Agent runs pass their whole output as eval_results and no golden one."""
        rows = []
        AgentScoreWork(CONFIG, {
            "eval_id": "1",
            "scenario": {"expected_trajectory": ["list_orders"]},
            "accumulated_tools": ["list_orders"],
        }, rows).run()
        self.assertEqual(rows[0]["score"], 100)

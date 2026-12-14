import unittest
from unittest.mock import MagicMock, patch

from google.api_core import exceptions

from databases.spanner import SpannerDB


def _make_stub_spanner_db(**db_config_overrides):
    db = SpannerDB.__new__(SpannerDB)
    db.query_timeout = 30
    db.execs_per_minute = None
    db.semaphore = None
    db.max_attempts = 1
    db.config = dict(db_config_overrides)
    db.database = MagicMock()
    return db


class SpannerSnapshotAndRetryTest(unittest.TestCase):

    def test_is_dml_query_handles_comments_hints_and_boundaries(self):
        self.assertFalse(SpannerDB._is_dml_query("SELECT 1"))
        self.assertFalse(SpannerDB._is_dml_query("GRAPH FinGraph MATCH (n) RETURN n"))
        self.assertFalse(SpannerDB._is_dml_query("SELECT UPDATED_AT FROM t"))
        self.assertFalse(SpannerDB._is_dml_query("UPDATED_AT"))
        self.assertTrue(SpannerDB._is_dml_query("INSERT INTO t VALUES (1)"))
        self.assertTrue(SpannerDB._is_dml_query("-- note\nUPDATE t SET a = 1"))
        self.assertTrue(SpannerDB._is_dml_query("/* block /* nested */ */ DELETE FROM t"))
        self.assertTrue(SpannerDB._is_dml_query("@{FORCE_INDEX=idx} UPDATE t SET a = 1"))
        self.assertTrue(SpannerDB._is_dml_query("\ufeff; DELETE FROM t"))
        self.assertTrue(SpannerDB._is_dml_query("WITH cte AS (SELECT 1) INSERT INTO t SELECT * FROM cte"))

    def test_read_only_dql_uses_snapshot_even_with_rollback_true(self):
        db = _make_stub_spanner_db()
        mock_res = MagicMock()
        mock_res.fields = [MagicMock(name="c")]
        mock_res.fields[0].name = "cnt"
        mock_res.__iter__.return_value = iter([[42]])
        snap = MagicMock()
        snap.execute_sql.return_value = mock_res
        db.database.snapshot.return_value.__enter__.return_value = snap

        result, eval_res, err = db._execute("SELECT COUNT(*) AS cnt FROM t", rollback=True)
        self.assertIsNone(err)
        self.assertEqual(result, [{"cnt": 42}])
        self.assertEqual(eval_res, [])
        db.database.snapshot.assert_called_once_with()
        db.database.run_in_transaction.assert_not_called()

    def test_dql_with_eval_query_uses_multi_use_snapshot(self):
        db = _make_stub_spanner_db()
        res1 = MagicMock()
        res1.fields = [MagicMock()]
        res1.fields[0].name = "a"
        res1.__iter__.return_value = iter([[1]])
        res2 = MagicMock()
        res2.fields = [MagicMock()]
        res2.fields[0].name = "b"
        res2.__iter__.return_value = iter([[2]])
        snap = MagicMock()
        snap.execute_sql.side_effect = [res1, res2]
        db.database.snapshot.return_value.__enter__.return_value = snap

        result, eval_res, err = db._execute(
            "SELECT 1 AS a", eval_query="SELECT 2 AS b", rollback=True
        )
        self.assertIsNone(err)
        self.assertEqual(result, [{"a": 1}])
        self.assertEqual(eval_res, [{"b": 2}])
        db.database.snapshot.assert_called_once_with(multi_use=True)

    @patch("databases.spanner.time.sleep")
    def test_retries_transient_503_on_snapshot_and_succeeds(self, mock_sleep):
        db = _make_stub_spanner_db(spanner_aborted_max_retries=2)
        mock_res = MagicMock()
        mock_res.fields = [MagicMock()]
        mock_res.fields[0].name = "v"
        mock_res.__iter__.return_value = iter([[7]])

        snap = MagicMock()
        snap.execute_sql.side_effect = [
            exceptions.ServiceUnavailable("503 Service Unavailable"),
            mock_res,
        ]
        db.database.snapshot.return_value.__enter__.return_value = snap

        result, _, err = db._execute("SELECT 7 AS v", rollback=True)
        self.assertIsNone(err)
        self.assertEqual(result, [{"v": 7}])
        self.assertEqual(snap.execute_sql.call_count, 2)
        mock_sleep.assert_called_once()

    @patch("databases.spanner.time.sleep")
    def test_does_not_retry_invalid_argument_with_aborted_phrase(self, mock_sleep):
        db = _make_stub_spanner_db(spanner_aborted_max_retries=2)
        snap = MagicMock()
        snap.execute_sql.side_effect = exceptions.InvalidArgument(
            "bad query: transaction was aborted"
        )
        db.database.snapshot.return_value.__enter__.return_value = snap

        _, _, err = db._execute("SELECT bad", rollback=True)
        self.assertIsNotNone(err)
        self.assertEqual(snap.execute_sql.call_count, 1)
        mock_sleep.assert_not_called()

    @patch("databases.spanner.time.sleep")
    def test_dml_rollback_false_does_not_retry_503(self, mock_sleep):
        db = _make_stub_spanner_db(spanner_aborted_max_retries=2)
        db.database.run_in_transaction.side_effect = exceptions.ServiceUnavailable(
            "503 Service Unavailable"
        )

        _, _, err = db._execute("INSERT INTO t VALUES (1)", rollback=False)
        self.assertIsNotNone(err)
        self.assertEqual(db.database.run_in_transaction.call_count, 1)
        mock_sleep.assert_not_called()

    def test_negative_max_retries_still_executes_once(self):
        db = _make_stub_spanner_db(spanner_aborted_max_retries=-3)
        mock_res = MagicMock()
        mock_res.fields = [MagicMock()]
        mock_res.fields[0].name = "x"
        mock_res.__iter__.return_value = iter([[9]])
        snap = MagicMock()
        snap.execute_sql.return_value = mock_res
        db.database.snapshot.return_value.__enter__.return_value = snap

        result, _, err = db._execute("SELECT 9 AS x")
        self.assertIsNone(err)
        self.assertEqual(result, [{"x": 9}])
        snap.execute_sql.assert_called_once()

    @patch("databases.spanner.time.sleep")
    def test_zero_max_retries_disables_abort_retries(self, mock_sleep):
        db = _make_stub_spanner_db(spanner_aborted_max_retries=0)
        snap = MagicMock()
        snap.execute_sql.side_effect = exceptions.Aborted(
            "409 Transaction was aborted"
        )
        db.database.snapshot.return_value.__enter__.return_value = snap

        _, _, err = db._execute("SELECT 1", rollback=True)
        self.assertIsNotNone(err)
        self.assertEqual(snap.execute_sql.call_count, 1)
        mock_sleep.assert_not_called()

    def test_extract_retry_delay_respects_server_delay_over_8s(self):
        err = "409 Transaction was aborted\nretry_delay {\n  seconds: 12\n  nanos: 500000000\n}"
        self.assertAlmostEqual(SpannerDB._extract_retry_delay_s(err), 12.5)
        self.assertGreaterEqual(SpannerDB._compute_backoff_s(err, 0), 12.5)


if __name__ == "__main__":
    unittest.main()

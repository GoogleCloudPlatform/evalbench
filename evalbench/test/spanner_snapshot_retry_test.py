import unittest
from unittest.mock import MagicMock, patch

from google.api_core import exceptions
from google.cloud.spanner_admin_database_v1.types import DatabaseDialect

from databases.spanner import SpannerDB


def _make_stub_spanner_db(**db_config_overrides):
    db = SpannerDB.__new__(SpannerDB)
    db.query_timeout = 30
    db.execs_per_minute = None
    db.semaphore = None
    db.max_attempts = 1
    db.instance_id = "test-inst"
    db.expected_dialect_str = "GOOGLESQL"
    db.dialect_enum = DatabaseDialect.GOOGLE_STANDARD_SQL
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
        self.assertTrue(SpannerDB._is_dml_query("# note\nDELETE FROM t"))
        self.assertTrue(SpannerDB._is_dml_query("/* block /* nested */ */ DELETE FROM t"))
        self.assertTrue(SpannerDB._is_dml_query("@{FORCE_INDEX=idx} UPDATE t SET a = 1"))
        self.assertTrue(SpannerDB._is_dml_query("\ufeff; DELETE FROM t"))
        self.assertTrue(SpannerDB._is_dml_query("WITH cte AS (SELECT 1) INSERT INTO t SELECT * FROM cte"))
        self.assertTrue(
            SpannerDB._is_dml_query(
                "WITH cte AS (INSERT INTO t VALUES (1) RETURNING *) SELECT * FROM cte",
                dialect="POSTGRESQL",
            )
        )
        self.assertTrue(
            SpannerDB._is_dml_query(
                "WITH cte AS (SELECT 1) @{FORCE_INDEX=idx} UPDATE t SET a = 1",
                dialect="GOOGLESQL",
            )
        )
        self.assertTrue(
            SpannerDB._is_dml_query(
                "WITH cte AS (SELECT 1), cte2(a) AS MATERIALIZED "
                "(DELETE FROM t RETURNING a) SELECT * FROM cte2",
                dialect="POSTGRESQL",
            )
        )
        self.assertTrue(
            SpannerDB._is_dml_query(
                "WITH cte AS (WITH inner_cte AS (DELETE FROM t RETURNING *) "
                "SELECT * FROM inner_cte) SELECT * FROM cte",
                dialect="POSTGRESQL",
            )
        )
        # Comments, string literals, quoted/unquoted column names, and escaped quotes inside WITH stay DQL
        self.assertFalse(
            SpannerDB._is_dml_query(
                "WITH cte AS (SELECT 1) -- (a) update check\nSELECT * FROM cte"
            )
        )
        self.assertFalse(
            SpannerDB._is_dml_query(
                "WITH cte AS (SELECT 1) # ) delete\nSELECT * FROM cte",
                dialect="GOOGLESQL",
            )
        )
        self.assertFalse(
            SpannerDB._is_dml_query(
                "WITH cte AS (SELECT 1) SELECT * FROM t WHERE note = ') delete'"
            )
        )
        self.assertFalse(
            SpannerDB._is_dml_query(
                "WITH cte AS (SELECT 1) SELECT * FROM t "
                "WHERE a = 'it\\'s' AND b = ') DELETE FROM t' AND c = 'a\\'b'",
                dialect="GOOGLESQL",
            )
        )
        self.assertFalse(
            SpannerDB._is_dml_query(
                "WITH cte AS (SELECT * FROM audit) SELECT COUNT(delete) FROM cte"
            )
        )
        self.assertFalse(
            SpannerDB._is_dml_query(
                "WITH cte AS (SELECT 1) SELECT * FROM t WHERE (update = TRUE)"
            )
        )
        self.assertFalse(
            SpannerDB._is_dml_query(
                "WITH cte AS (SELECT 1) /* outer /* inner */ ) DELETE FROM t */ SELECT * FROM cte",
                dialect="POSTGRESQL",
            )
        )
        self.assertFalse(
            SpannerDB._is_dml_query(
                "WITH cte AS (SELECT 1) SELECT * FROM t WHERE note = $$ ) delete $$",
                dialect="POSTGRESQL",
            )
        )
        self.assertFalse(
            SpannerDB._is_dml_query(
                "WITH cte AS (SELECT 1) SELECT 1 AS update FROM cte"
            )
        )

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

    def test_tx_logic_executes_dml_with_eval_query_and_rolls_back(self):
        db = _make_stub_spanner_db()
        mock_tx = MagicMock()
        mock_tx.execute_update.return_value = 3
        eval_res = MagicMock()
        eval_res.fields = [MagicMock()]
        eval_res.fields[0].name = "cnt"
        eval_res.__iter__.return_value = iter([[3]])
        mock_tx.execute_sql.return_value = eval_res

        raised_types = []

        def run_tx(fn):
            try:
                return fn(mock_tx)
            except Exception as exc:
                raised_types.append(type(exc).__name__)
                raise

        db.database.run_in_transaction.side_effect = run_tx

        result, eval_rows, err = db._execute(
            "UPDATE t SET a = 1", eval_query="SELECT COUNT(*) AS cnt FROM t", rollback=True
        )
        self.assertIsNone(err)
        self.assertEqual(result, [{"rows_affected": 3}])
        self.assertEqual(eval_rows, [{"cnt": 3}])
        self.assertEqual(raised_types, ["RollbackException"])
        mock_tx.execute_update.assert_called_once_with("UPDATE t SET a = 1", timeout=30)
        mock_tx.execute_sql.assert_called_once_with(
            "SELECT COUNT(*) AS cnt FROM t", timeout=30
        )

    @patch("databases.spanner.time.sleep")
    def test_tx_logic_retries_rollback_503_on_dml(self, mock_sleep):
        db = _make_stub_spanner_db(spanner_aborted_max_retries=2)
        mock_tx = MagicMock()
        mock_tx.rolled_back = False
        mock_tx.execute_update.side_effect = [
            exceptions.ServiceUnavailable("503 Service Unavailable"),
            1,
        ]
        db.database.run_in_transaction.side_effect = lambda fn: fn(mock_tx)

        result, _, err = db._execute("INSERT INTO t VALUES (1)", rollback=True)
        self.assertIsNone(err)
        self.assertEqual(result, [{"rows_affected": 1}])
        self.assertEqual(mock_tx.execute_update.call_count, 2)
        mock_tx.rollback.assert_called_once_with()
        mock_sleep.assert_called_once()

    def test_row_returning_dml_uses_execute_sql_in_rw_transaction(self):
        cases = [
            (
                "POSTGRESQL",
                "WITH cte AS (INSERT INTO t VALUES (1) RETURNING *) SELECT * FROM cte",
            ),
            (
                "POSTGRESQL",
                "INSERT INTO t VALUES (1) RETURNING id",
            ),
            (
                "GOOGLESQL",
                "DELETE FROM t WHERE id = 1 THEN RETURN id",
            ),
            (
                "GOOGLESQL",
                "WITH cte AS (SELECT 1) UPDATE t SET a = 1 THEN RETURN id",
            ),
        ]
        for dialect, query in cases:
            with self.subTest(dialect=dialect, query=query):
                db = _make_stub_spanner_db()
                db.expected_dialect_str = dialect
                mock_tx = MagicMock()
                mock_tx.rolled_back = False
                res = MagicMock()
                res.fields = [MagicMock()]
                res.fields[0].name = "id"
                res.__iter__.return_value = iter([[42]])
                mock_tx.execute_sql.return_value = res
                db.database.run_in_transaction.side_effect = lambda fn: fn(mock_tx)

                result, _, err = db._execute(query, rollback=True)
                self.assertIsNone(err)
                self.assertEqual(result, [{"id": 42}])
                db.database.run_in_transaction.assert_called_once()
                db.database.snapshot.assert_not_called()
                mock_tx.execute_sql.assert_called_once_with(query, timeout=30)
                mock_tx.execute_update.assert_not_called()

    def test_non_returning_dml_with_literals_or_case_uses_execute_update(self):
        cases = [
            ("POSTGRESQL", 'UPDATE t SET "returning" = 1'),
            ("POSTGRESQL", "UPDATE t SET a = 1 WHERE b = 'RETURNING'"),
            (
                "GOOGLESQL",
                "UPDATE t SET a = CASE WHEN b = 1 THEN 2 ELSE 3 END "
                "WHERE c = 'THEN RETURN'",
            ),
            (
                "GOOGLESQL",
                "WITH cte AS (SELECT 1) INSERT INTO t SELECT * FROM cte",
            ),
        ]
        for dialect, query in cases:
            with self.subTest(dialect=dialect, query=query):
                db = _make_stub_spanner_db()
                db.expected_dialect_str = dialect
                mock_tx = MagicMock()
                mock_tx.rolled_back = False
                mock_tx.execute_update.return_value = 2
                db.database.run_in_transaction.side_effect = lambda fn: fn(mock_tx)

                result, _, err = db._execute(query, rollback=True)
                self.assertIsNone(err)
                self.assertEqual(result, [{"rows_affected": 2}])
                mock_tx.execute_update.assert_called_once_with(query, timeout=30)
                mock_tx.execute_sql.assert_not_called()

    @patch("databases.spanner.time.sleep")
    def test_dml_aborted_retry_respects_max_retries_without_outer_multiplication(
        self, mock_sleep
    ):
        def make_realistic_run_in_transaction(tx_factory, internal_limit=10):
            def _run(fn):
                for _ in range(internal_limit):
                    tx = tx_factory()
                    try:
                        return fn(tx)
                    except exceptions.Aborted:
                        continue
                    except exceptions.GoogleAPICallError:
                        raise
                    except Exception:
                        tx.rollback()
                        raise
                raise exceptions.Aborted("409 Transaction was aborted")
            return _run

        # 1. spanner_aborted_max_retries=0 disables Aborted retries completely.
        db_zero = _make_stub_spanner_db(spanner_aborted_max_retries=0)
        attempts_zero = 0

        def make_tx_zero():
            nonlocal attempts_zero
            tx = MagicMock()
            tx.rolled_back = False

            def _exec_update(*args, **kwargs):
                nonlocal attempts_zero
                attempts_zero += 1
                raise exceptions.Aborted("409 Transaction was aborted")

            tx.execute_update.side_effect = _exec_update
            return tx

        db_zero.database.run_in_transaction.side_effect = (
            make_realistic_run_in_transaction(make_tx_zero)
        )
        result0, eval0, err0 = db_zero._execute("UPDATE t SET a = 1", rollback=True)
        self.assertEqual(result0, [])
        self.assertEqual(eval0, [])
        self.assertIsNotNone(err0)
        self.assertIn("409", err0)
        self.assertEqual(db_zero.database.run_in_transaction.call_count, 1)
        self.assertEqual(attempts_zero, 1)
        mock_sleep.assert_not_called()

        # 2. spanner_aborted_max_retries=2 retries twice internally and stops on 3rd abort.
        db_two = _make_stub_spanner_db(spanner_aborted_max_retries=2)
        attempts_two = 0

        def make_tx_two():
            nonlocal attempts_two
            tx = MagicMock()
            tx.rolled_back = False

            def _exec_update(*args, **kwargs):
                nonlocal attempts_two
                attempts_two += 1
                raise exceptions.Aborted("409 Transaction was aborted")

            tx.execute_update.side_effect = _exec_update
            return tx

        db_two.database.run_in_transaction.side_effect = (
            make_realistic_run_in_transaction(make_tx_two)
        )
        result2, eval2, err2 = db_two._execute("UPDATE t SET a = 1", rollback=True)
        self.assertEqual(result2, [])
        self.assertEqual(eval2, [])
        self.assertIsNotNone(err2)
        self.assertEqual(db_two.database.run_in_transaction.call_count, 1)
        self.assertEqual(attempts_two, 3)
        mock_sleep.assert_not_called()

        # 3. spanner_aborted_max_retries=2 succeeds on the 3rd attempt (2nd retry).
        db_ok = _make_stub_spanner_db(spanner_aborted_max_retries=2)
        attempts_ok = 0

        def make_tx_ok():
            nonlocal attempts_ok
            tx = MagicMock()
            tx.rolled_back = False

            def _exec_update(*args, **kwargs):
                nonlocal attempts_ok
                attempts_ok += 1
                if attempts_ok < 3:
                    raise exceptions.Aborted("409 Transaction was aborted")
                return 7

            tx.execute_update.side_effect = _exec_update
            return tx

        db_ok.database.run_in_transaction.side_effect = (
            make_realistic_run_in_transaction(make_tx_ok)
        )
        result_ok, _, err_ok = db_ok._execute("UPDATE t SET a = 1", rollback=True)
        self.assertIsNone(err_ok)
        self.assertEqual(result_ok, [{"rows_affected": 7}])
        self.assertEqual(db_ok.database.run_in_transaction.call_count, 1)
        self.assertEqual(attempts_ok, 3)
        mock_sleep.assert_not_called()

    @patch("databases.spanner.time.sleep")
    def test_dml_service_unavailable_rolls_back_transaction_before_retry(
        self, mock_sleep
    ):
        db = _make_stub_spanner_db(spanner_aborted_max_retries=2)
        tx_first = MagicMock()
        tx_first.rolled_back = False
        tx_first.execute_update.return_value = 1
        tx_first.execute_sql.side_effect = exceptions.ServiceUnavailable(
            "503 Service Unavailable"
        )

        tx_second = MagicMock()
        tx_second.rolled_back = False
        tx_second.execute_update.return_value = 1
        eval_res = MagicMock()
        eval_res.fields = [MagicMock()]
        eval_res.fields[0].name = "cnt"
        eval_res.__iter__.return_value = iter([[1]])
        tx_second.execute_sql.return_value = eval_res

        txs = iter([tx_first, tx_second])

        def realistic_run_in_transaction(fn):
            tx = next(txs)
            try:
                return fn(tx)
            except exceptions.GoogleAPICallError:
                # Real Session.run_in_transaction skips txn.rollback() here.
                raise
            except Exception:
                if tx.rolled_back:
                    raise ValueError("Transaction already rolled back.")
                tx.rolled_back = True
                tx.rollback()
                raise

        db.database.run_in_transaction.side_effect = realistic_run_in_transaction

        result, eval_rows, err = db._execute(
            "UPDATE t SET a = 1",
            eval_query="SELECT COUNT(*) AS cnt FROM t",
            rollback=True,
        )
        self.assertIsNone(err)
        self.assertEqual(result, [{"rows_affected": 1}])
        self.assertEqual(eval_rows, [{"cnt": 1}])
        tx_first.rollback.assert_called_once_with()
        tx_second.rollback.assert_called_once_with()
        mock_sleep.assert_called_once()

    def test_dml_plain_exception_does_not_double_rollback_in_run_in_transaction(self):
        db = _make_stub_spanner_db(spanner_aborted_max_retries=2)
        tx = MagicMock()
        tx.rolled_back = False
        tx.execute_update.side_effect = RuntimeError("unexpected client error")

        def realistic_run_in_transaction(fn):
            try:
                return fn(tx)
            except exceptions.GoogleAPICallError:
                raise
            except Exception:
                if tx.rolled_back:
                    raise ValueError("Transaction already rolled back.")
                tx.rolled_back = True
                tx.rollback()
                raise

        def mark_rolled_back():
            tx.rolled_back = True

        tx.rollback.side_effect = mark_rolled_back
        db.database.run_in_transaction.side_effect = realistic_run_in_transaction

        _, _, err = db._execute("UPDATE t SET a = 1", rollback=True)
        self.assertIsNotNone(err)
        self.assertIn("unexpected client error", err)
        tx.rollback.assert_called_once_with()

    @patch("databases.spanner.time.sleep")
    def test_invalid_argument_with_aborted_phrase_does_not_retry_on_dml_or_snapshot_eval(
        self, mock_sleep
    ):
        # 1. DML inside _tx_logic
        db = _make_stub_spanner_db(spanner_aborted_max_retries=2)
        mock_tx = MagicMock()
        mock_tx.execute_update.side_effect = exceptions.InvalidArgument(
            "invalid syntax: transaction was aborted"
        )
        db.database.run_in_transaction.side_effect = lambda fn: fn(mock_tx)

        _, _, err = db._execute("UPDATE t SET a = 1", rollback=True)
        self.assertIsNotNone(err)
        self.assertIn("transaction was aborted", err)
        self.assertEqual(mock_tx.execute_update.call_count, 1)
        mock_sleep.assert_not_called()

        # 2. Snapshot eval_query
        mock_sleep.reset_mock()
        db2 = _make_stub_spanner_db(spanner_aborted_max_retries=2)
        res1 = MagicMock()
        res1.fields = [MagicMock()]
        res1.fields[0].name = "a"
        res1.__iter__.return_value = iter([[1]])
        snap = MagicMock()
        snap.execute_sql.side_effect = [
            res1,
            exceptions.InvalidArgument("bad eval_query: transaction was aborted"),
        ]
        db2.database.snapshot.return_value.__enter__.return_value = snap

        result, _, err2 = db2._execute(
            "SELECT 1 AS a", eval_query="SELECT bad", rollback=True
        )
        self.assertEqual(result, [{"a": 1}])
        self.assertIsNotNone(err2)
        self.assertIn("transaction was aborted", err2)
        self.assertEqual(snap.execute_sql.call_count, 2)
        mock_sleep.assert_not_called()

    @patch("databases.spanner.time.sleep")
    def test_none_max_retries_defaults_to_two(self, mock_sleep):
        db = _make_stub_spanner_db(spanner_aborted_max_retries=None)
        snap = MagicMock()
        snap.execute_sql.side_effect = exceptions.Aborted("409 Transaction was aborted")
        db.database.snapshot.return_value.__enter__.return_value = snap

        _, _, err = db._execute("SELECT 1", rollback=True)
        self.assertIsNotNone(err)
        # 1 initial attempt + 2 default retries = 3 calls
        self.assertEqual(snap.execute_sql.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)

    @patch("databases.spanner.spanner.Client")
    def test_ensure_database_exists_passes_configured_dialect(self, mock_client_cls):
        db = _make_stub_spanner_db()
        db.instance_id = "my-instance"
        db.dialect_enum = DatabaseDialect.POSTGRESQL
        mock_instance = MagicMock()
        mock_database = MagicMock()
        mock_op = MagicMock()
        mock_database.create.return_value = mock_op
        mock_instance.database.return_value = mock_database
        mock_client_cls.return_value.instance.return_value = mock_instance

        db.ensure_database_exists("pg_eval_db")

        mock_client_cls.assert_called_once_with(disable_builtin_metrics=True)
        mock_client_cls.return_value.instance.assert_called_once_with("my-instance")
        mock_instance.database.assert_called_once_with(
            "pg_eval_db", database_dialect=DatabaseDialect.POSTGRESQL
        )
        mock_database.create.assert_called_once_with()
        mock_op.result.assert_called_once_with()

    def test_googlesql_with_escaped_quotes_routes_to_snapshot(self):
        db = _make_stub_spanner_db()
        mock_res = MagicMock()
        mock_res.fields = [MagicMock()]
        mock_res.fields[0].name = "ok"
        mock_res.__iter__.return_value = iter([[1]])
        snap = MagicMock()
        snap.execute_sql.return_value = mock_res
        db.database.snapshot.return_value.__enter__.return_value = snap

        query = (
            "WITH cte AS (SELECT 1) SELECT 1 AS ok FROM t "
            "WHERE a = 'it\\'s' AND b = ') DELETE FROM t' AND c = 'a\\'b'"
        )
        result, _, err = db._execute(query, rollback=True)
        self.assertIsNone(err)
        self.assertEqual(result, [{"ok": 1}])
        db.database.snapshot.assert_called_once_with()
        db.database.run_in_transaction.assert_not_called()

    def test_tx_logic_resets_result_across_internal_run_in_transaction_retries(self):
        db = _make_stub_spanner_db()
        mock_tx = MagicMock()
        # Attempt 1: execute_update succeeds (sets result), eval_query aborts.
        # Attempt 2 (internal retry by run_in_transaction): execute_update fails non-transiently.
        mock_tx.execute_update.side_effect = [
            5,
            exceptions.InvalidArgument("constraint violation"),
        ]
        mock_tx.execute_sql.side_effect = [
            exceptions.Aborted("409 Transaction was aborted")
        ]

        def run_tx_with_internal_retry(fn):
            try:
                return fn(mock_tx)
            except exceptions.Aborted:
                return fn(mock_tx)

        db.database.run_in_transaction.side_effect = run_tx_with_internal_retry

        result, eval_rows, err = db._execute(
            "UPDATE t SET a = 1", eval_query="SELECT * FROM t", rollback=True
        )
        self.assertEqual(result, [])
        self.assertEqual(eval_rows, [])
        self.assertIsNotNone(err)
        self.assertIn("constraint violation", err)


if __name__ == "__main__":
    unittest.main()

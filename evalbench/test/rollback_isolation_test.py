"""Tests for rollback=True isolation across with_cache_execute and SQL connectors."""

import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from databases.alloydb import AlloyDB
from databases.alloydb_omni import AlloyDBOmni
from databases.bigquery import BQDB
from databases.mysql import MySQLDB
from databases.postgres import PGDB
from databases.spanner import SpannerDB
from databases.sqlite import SQLiteDB
from databases.sqlserver import SQLServerDB
from databases.util import validate_rollback_query, with_cache_execute


class _FakeCache:

    def __init__(self):
        self.store = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value):
        self.store[key] = value


def _make_stub_sql_db(db_class, db_type):
    db = db_class.__new__(db_class)
    db.db_type = db_type
    db.db_path = (
        tempfile.gettempdir() if db_type == "sqlite" else "project:region:instance"
    )
    db.db_name = "eval_db"
    db.username = "eval_user"
    db.project_id = "demo-proj"
    if db_type == "sqlite":
        db.extension = ".db"
    db.cache_client = _FakeCache()
    db.observed_rollbacks = []

    def _fake_execute(query, eval_query=None, rollback=False):
        db.observed_rollbacks.append(rollback)
        return [{"id": 1}], None, None

    db._execute = _fake_execute
    return db


def _make_bq_db(mock_client):
    db = BQDB.__new__(BQDB)
    db.db_type = "bigquery"
    db.db_path = "demo-proj"
    db.db_name = "eval_ds"
    db.username = ""
    db.project_id = "demo-proj"
    db.location = "US"
    db.execs_per_minute = 1000
    db.max_attempts = 1
    db.semaphore = MagicMock()
    db.semaphore.__enter__ = MagicMock(return_value=None)
    db.semaphore.__exit__ = MagicMock(return_value=False)
    db.cache_client = _FakeCache()
    db.client = mock_client
    return db


class RollbackIsolationTest(unittest.TestCase):

    def test_validate_rollback_query_allows_legitimate_dql_and_dml(self):
        allowed = [
            "SELECT id, commit_id, end_time FROM orders;",
            "SELECT CASE WHEN status = 'ok' THEN 1 ELSE 0 END FROM orders;",
            (
                "SELECT id,\n"
                "  CASE\n"
                "    WHEN status = 'ok' THEN 1\n"
                "    ELSE 0\n"
                "  END\n"
                "FROM orders;"
            ),
            "SELECT 'hello\nCOMMIT' AS msg;",
            "SELECT 'a/*! COMMIT */';",
            "SELECT IF(id > 0, 1, 0), abort_flag, use_count, exec_id FROM orders;",
            "SELECT\n  IF(id > 0, 1, 0)\nFROM orders;",
            "SELECT\n  id,\n  start\nFROM events;",
            "SELECT t.\n  start,\n  t.\n  commit\nFROM events t;",
            "SELECT start, check, cache, load, import, export, release, call, reset FROM metrics;",
            "SELECT * FROM orders USE INDEX (idx_orders);",
            "SELECT * FROM orders LOCK IN SHARE MODE;",
            "SELECT * FROM orders FOR UPDATE;",
            "SELECT use, id FROM tools;",
            'SELECT `drop`, [commit], "exec", 1 AS commit FROM orders;',
            'SELECT "t".commit FROM "t";',
            "SELECT 'COMMIT TRANSACTION', \"DROP TABLE\" FROM orders;",
            "SELECT CASE WHEN a = 1 THEN CASE WHEN b = 2 THEN 1 ELSE 2 END ELSE 3 END FROM orders;",
            "WITH cte AS (SELECT id FROM orders) SELECT * FROM cte;",
            "WITH u AS (SELECT 1 AS id) UPDATE users SET password = 'secret' FROM u WHERE users.id = u.id;",
            "DELETE FROM customers WHERE id = 1;",
            "UPDATE customers SET name = 'bob', password = 'secret' WHERE id = 1;",
            "UPDATE customers\nSET name = 'bob', password = 'secret'\nWHERE id = 1;",
            "SET search_path TO public\nSELECT password FROM customers;",
            "SET NOCOUNT ON\nUPDATE users SET password = 'secret' WHERE id = 1;",
            "SET @x = (SELECT password FROM users LIMIT 1);",
            "INSERT INTO customers (id, name) VALUES (3, 'carol');",
            "INSERT INTO customers (id, name) VALUES (3, 'carol') ON CONFLICT (id) DO NOTHING;",
            "INSERT INTO customers (id, name) VALUES (3, 'carol') ON CONFLICT (id) WHERE id > 0 DO UPDATE SET password = 'secret';",
            "SET search_path TO public;",
        ]
        for sql in allowed:
            with self.subTest(sql=sql):
                self.assertIsNone(validate_rollback_query(sql))

    def test_validate_rollback_query_rejects_escapes_and_ddl(self):
        disallowed = [
            "DELETE FROM customers WHERE id = 1; COMMIT; BEGIN;",
            "DELETE FROM customers WHERE id = 1\nCOMMIT TRANSACTION",
            "DELETE FROM customers WHERE id = 1 COMMIT TRANSACTION",
            "DELETE FROM customers WHERE id = 1 /* comment */ COMMIT",
            "SELECT 1\nEXEC('COMMIT')",
            "SELECT 1 EXEC('COMMIT')",
            "SELECT 1 EXECUTE sp_executesql N'COMMIT'",
            "SELECT 1\nSET IMPLICIT_TRANSACTIONS OFF",
            "SELECT 1 SET IMPLICIT_TRANSACTIONS OFF",
            "SELECT 1 SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED",
            "UPDATE customers SET name = 'bob' SET IMPLICIT_TRANSACTIONS OFF",
            "SELECT * FROM t FOR UPDATE SET IMPLICIT_TRANSACTIONS OFF",
            "SELECT 1 DROP TABLE customers",
            "SELECT 1 USE other_db",
            "SELECT 1 IF 1=1 COMMIT",
            "SELECT 1 IF (1=1) COMMIT",
            "SELECT 1.COMMIT",
            "((SELECT 1) UNION (SELECT 2)) COMMIT",
            "SELECT (1; COMMIT",
            "SELECT 1 CHECK TABLE customers",
            "SELECT 1-- comment\nCOMMIT",
            "SELECT 1 /*\n*/COMMIT",
            "SELECT CASE WHEN 1=1 THEN 1 END\nCOMMIT TRANSACTION",
            "SELECT CASE WHEN 1=1 THEN 1 END COMMIT",
            "SELECT 'CASE', 1;\nEND;",
            "SELECT 'CASE' END",
            "DELETE FROM customers WHERE id = 1; ABORT; INSERT INTO customers VALUES (2, 'x');",
            "/* comment */ COMMIT;",
            "/*! COMMIT */;",
            "/*!50000 DROP TABLE customers */;",
            "SELECT 1 /*! COMMIT */;",
            "-- comment\nDROP TABLE customers;",
            "END;",
            "ROLLBACK;",
            "BEGIN TRANSACTION;",
            "START TRANSACTION;",
            "SAVEPOINT sp1;",
            "RELEASE SAVEPOINT sp1;",
            "SET autocommit = 0;",
            "SET @@SESSION.autocommit = 0;",
            'SET "autocommit" = 0;',
            "SET TRANSACTION READ WRITE;",
            "SET PASSWORD = 'pwn';",
            "SET DEFAULT ROLE ALL TO 'u'@'localhost';",
            "SET\nautocommit = 0;",
            "SET\n@@SESSION.autocommit = 0;",
            "SET\nPASSWORD = 'pwn';",
            "SET\nTRANSACTION READ WRITE;",
            "SET PASSWORD FOR 'root'@'localhost' = 'pwn';",
            "SET @x = (\nSELECT 1\n), autocommit = 0;",
            "SET @x = (\nSELECT 1\n), @@SESSION.autocommit = 0;",
            "SET @x = (SELECT 1), autocommit = 0;",
            "SET @x = REPLACE('a', 'b', 'c'), autocommit = 0;",
            "CHECK TABLE customers;",
            "CACHE INDEX customers IN default;",
            "IMPORT TABLE FROM '/tmp/customers.sdi';",
            "INSTALL PLUGIN evil SONAME 'evil.so';",
            "UNINSTALL PLUGIN evil;",
            "CREATE TABLE evil (id INT);",
            "ALTER TABLE customers ADD COLUMN x INT;",
            "TRUNCATE TABLE customers;",
            "ATTACH DATABASE '/tmp/pwn.db' AS pwn;",
            "PRAGMA writable_schema = ON;",
            "VACUUM;",
            "DO $$ BEGIN DELETE FROM customers; COMMIT; END $$;",
            "CALL BQ.ABORT_SESSION();",
            "EXEC('DROP TABLE customers');",
            "EXECUTE IMMEDIATE 'DROP TABLE customers';",
            "IF 1=1 DROP TABLE customers;",
            "WHILE 1=1 BEGIN DELETE FROM customers; END;",
            "USE other_db;",
        ]
        for sql in disallowed:
            with self.subTest(sql=sql):
                self.assertIsNotNone(validate_rollback_query(sql))

    def test_with_cache_execute_forwards_rollback_true_across_all_sql_connectors(self):
        connectors = [
            (MySQLDB, "mysql"),
            (PGDB, "postgres"),
            (AlloyDB, "postgres"),
            (AlloyDBOmni, "postgres"),
            (SQLServerDB, "sqlserver"),
            (SQLiteDB, "sqlite"),
            (BQDB, "bigquery"),
        ]
        for db_class, db_type in connectors:
            with self.subTest(db_class=db_class.__name__):
                db = _make_stub_sql_db(db_class, db_type)
                rows, _, error = db.execute(
                    "SELECT 1", use_cache=True, rollback=True
                )
                self.assertIsNone(error)
                self.assertEqual(rows, [{"id": 1}])
                self.assertEqual(db.observed_rollbacks, [True])

    def test_with_cache_execute_default_keeps_one_arg_callable_compatibility(self):
        cache = _FakeCache()
        rows, _, error = with_cache_execute(
            "SELECT 1", "scope", lambda q: ([{"v": 1}], None, None), cache
        )
        self.assertIsNone(error)
        self.assertEqual(rows, [{"v": 1}])

    def test_with_cache_execute_fails_closed_before_cache_or_execution(self):
        cache = MagicMock()
        exec_fn = MagicMock()
        rows, _, error = with_cache_execute(
            "DELETE FROM t\nCOMMIT TRANSACTION",
            "scope",
            exec_fn,
            cache,
            rollback=True,
        )
        self.assertEqual(rows, [])
        self.assertIn("COMMIT", error)
        cache.get.assert_not_called()
        cache.set.assert_not_called()
        exec_fn.assert_not_called()

    def test_with_cache_execute_allows_reindented_queries(self):
        def _revalidating_exec(query, rollback=False):
            if rollback:
                err = validate_rollback_query(query)
                if err:
                    return [], None, err
            return [{"ok": 1}], None, None

        for sql in (
            "SELECT id, IF(id > 0, 1, 0) FROM orders;",
            "SELECT id, start FROM events;",
        ):
            with self.subTest(sql=sql):
                rows, _, error = with_cache_execute(
                    sql, "scope", _revalidating_exec, _FakeCache(), rollback=True
                )
                self.assertIsNone(error)
                self.assertEqual(rows, [{"ok": 1}])

    def test_sqlite_dql_cache_miss_rolls_back_and_blocks_stacked_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_file = os.path.join(tmp, "shop.db")
            conn = sqlite3.connect(db_file)
            conn.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT)")
            conn.execute("INSERT INTO customers VALUES (1, 'Alice'), (2, 'Bob')")
            conn.commit()
            conn.close()

            db = SQLiteDB({
                "db_type": "sqlite",
                "database_path": tmp,
                "database_name": "shop",
                "max_executions_per_minute": 1000,
            })
            db.cache_client = _FakeCache()
            try:
                # Legitimate DQL succeeds, caches, and hits cache on repeat.
                rows, _, err = db.execute(
                    "SELECT id, name FROM customers ORDER BY id",
                    use_cache=True,
                    rollback=True,
                )
                self.assertIsNone(err)
                self.assertEqual(
                    rows, [{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}]
                )
                self.assertEqual(len(db.cache_client.store), 1)

                orig_execute = db._execute
                db._execute = MagicMock(
                    side_effect=AssertionError("expected Redis cache hit")
                )
                try:
                    cached_rows, _, cached_err = db.execute(
                        "SELECT id, name FROM customers ORDER BY id",
                        use_cache=True,
                        rollback=True,
                    )
                    self.assertIsNone(cached_err)
                    self.assertEqual(
                        cached_rows,
                        [{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}],
                    )
                finally:
                    db._execute = orig_execute

                # DML passed through use_cache=True, rollback=True must roll back.
                _, _, err = db.execute(
                    "DELETE FROM customers WHERE id = 1",
                    use_cache=True,
                    rollback=True,
                )
                self.assertIsNone(err)

                # Stacked COMMIT must fail closed in both execute() and _execute().
                _, _, err = db.execute(
                    "DELETE FROM customers WHERE id = 1; COMMIT; BEGIN;",
                    use_cache=True,
                    rollback=True,
                )
                self.assertIn("COMMIT", err)

                _, _, err = db._execute(
                    "DELETE FROM customers WHERE id = 1; COMMIT; BEGIN;",
                    rollback=True,
                )
                self.assertIn("COMMIT", err)

                # Smuggled eval_query COMMIT must also fail closed.
                _, _, err = db.execute(
                    "DELETE FROM customers WHERE id = 1;",
                    eval_query="SELECT 1; COMMIT;",
                    rollback=True,
                )
                self.assertIn("COMMIT", err)

                verify = sqlite3.connect(db_file)
                remaining = verify.execute(
                    "SELECT id, name FROM customers ORDER BY id"
                ).fetchall()
                verify.close()
                self.assertEqual(remaining, [(1, "Alice"), (2, "Bob")])
            finally:
                db.close_connections()

    def test_bqdb_blocks_transaction_control_and_ddl_when_rollback_true(self):
        mock_client = MagicMock()
        db = _make_bq_db(mock_client)

        blocked_queries = [
            "DELETE FROM {{dataset}}.customers WHERE id = 1; COMMIT TRANSACTION;",
            "BEGIN TRANSACTION; DELETE FROM {{dataset}}.customers WHERE id = 1;",
            "ROLLBACK TRANSACTION;",
            "CALL BQ.ABORT_SESSION();",
            "DROP TABLE {{dataset}}.customers;",
            "CREATE TABLE {{dataset}}.evil (id INT64);",
            "/* sneaky */ COMMIT TRANSACTION;",
        ]
        for query in blocked_queries:
            with self.subTest(query=query):
                _, _, err = db.execute(query, use_cache=True, rollback=True)
                self.assertIsNotNone(err)
                _, _, err_direct = db._execute(query, rollback=True)
                self.assertIsNotNone(err_direct)

        mock_client.query.assert_not_called()
        self.assertEqual(db.cache_client.store, {})

    def test_bqdb_allows_legitimate_dql_with_cache_and_session_rollback(self):
        executed_sql = []

        def _fake_query(sql, job_config=None):
            executed_sql.append(sql)
            job = MagicMock()
            if sql == "SELECT 1;":
                job.session_info = SimpleNamespace(session_id="sess-123")
                job.result.return_value = None
            elif "eval_ds.customers" in sql:
                job.result.return_value = [{"id": 42}]
            else:
                job.result.return_value = None
            return job

        mock_client = MagicMock()
        mock_client.query.side_effect = _fake_query
        db = _make_bq_db(mock_client)

        rows, _, err = db.execute(
            "SELECT id FROM {{dataset}}.customers",
            use_cache=True,
            rollback=True,
        )
        self.assertIsNone(err)
        self.assertEqual(rows, [{"id": 42}])
        self.assertEqual(executed_sql[:2], ["SELECT 1;", "BEGIN TRANSACTION;"])
        self.assertIn("eval_ds.customers", executed_sql[2])
        self.assertEqual(
            executed_sql[3:],
            ["ROLLBACK TRANSACTION;", "CALL BQ.ABORT_SESSION();"],
        )

        # Second call hits Redis cache without calling BigQuery again.
        cached_rows, _, cached_err = db.execute(
            "SELECT id FROM {{dataset}}.customers",
            use_cache=True,
            rollback=True,
        )
        self.assertIsNone(cached_err)
        self.assertEqual(cached_rows, [{"id": 42}])
        self.assertEqual(len(executed_sql), 5)

    def test_sql_connectors_internal_execute_rejects_disallowed_queries(self):
        connectors = [
            (MySQLDB, "mysql"),
            (PGDB, "postgres"),
            (AlloyDB, "postgres"),
            (AlloyDBOmni, "postgres"),
            (SQLServerDB, "sqlserver"),
        ]
        for db_class, db_type in connectors:
            with self.subTest(db_class=db_class.__name__):
                db = db_class.__new__(db_class)
                db.db_type = db_type
                db.db_path = "project:region:instance"
                db.db_name = "eval_db"
                db.username = "eval_user"
                db.project_id = "demo-proj"
                db.cache_client = _FakeCache()
                db.execs_per_minute = 1000
                db.max_attempts = 1
                db.semaphore = MagicMock()
                db.engine = MagicMock()
                db.pool = MagicMock()

                _, _, err = db._execute("/*! COMMIT */;", rollback=True)
                self.assertIsNotNone(err)
                _, _, err_exec = db._execute("EXEC('DROP TABLE t');", rollback=True)
                self.assertIsNotNone(err_exec)
                _, _, err_newline = db._execute(
                    "DELETE FROM t\nCOMMIT TRANSACTION", rollback=True
                )
                self.assertIsNotNone(err_newline)
                _, _, err_sameline = db._execute(
                    "DELETE FROM t COMMIT TRANSACTION", rollback=True
                )
                self.assertIsNotNone(err_sameline)
                _, _, err_sameline_exec = db._execute(
                    "SELECT 1 EXEC('COMMIT')", rollback=True
                )
                self.assertIsNotNone(err_sameline_exec)
                _, _, err_sameline_set = db._execute(
                    "SELECT 1 SET IMPLICIT_TRANSACTIONS OFF", rollback=True
                )
                self.assertIsNotNone(err_sameline_set)
                _, _, err_set_subquery = db._execute(
                    "SET @x = (\nSELECT 1\n), autocommit = 0;", rollback=True
                )
                self.assertIsNotNone(err_set_subquery)
                _, _, err_check = db._execute("CHECK TABLE customers;", rollback=True)
                self.assertIsNotNone(err_check)
                _, _, err_pwd = db._execute("SET PASSWORD = 'pwn';", rollback=True)
                self.assertIsNotNone(err_pwd)
                _, _, err_eval = db._execute(
                    "SELECT 1;", eval_query="ABORT;", rollback=True
                )
                self.assertIsNotNone(err_eval)
                db.semaphore.__enter__.assert_not_called()

    def test_spannerdb_blocks_ddl_and_escapes_when_rollback_true(self):
        db = SpannerDB.__new__(SpannerDB)
        db.db_type = "spanner"
        db.db_path = "projects/p/instances/i/databases/d"
        db.db_name = "d"
        db.username = ""
        db.project_id = "p"
        db.execs_per_minute = 1000
        db.max_attempts = 1
        db.semaphore = MagicMock()
        db.database = MagicMock()

        blocked = [
            "CREATE TABLE evil (id INT64)",
            "DROP TABLE customers; DELETE FROM customers WHERE id = 1;",
            "/* sneaky */ ALTER TABLE customers ADD COLUMN x INT64;",
            "DELETE FROM customers WHERE id = 1; COMMIT;",
        ]
        for query in blocked:
            with self.subTest(query=query):
                _, _, err = db.execute(query, use_cache=True, rollback=True)
                self.assertIsNotNone(err)
                _, _, err_direct = db._execute(query, rollback=True)
                self.assertIsNotNone(err_direct)

        _, _, err_eval = db.execute(
            "SELECT 1", eval_query="DROP TABLE customers;", rollback=True
        )
        self.assertIsNotNone(err_eval)
        db.database.update_ddl.assert_not_called()
        db.database.run_in_transaction.assert_not_called()


if __name__ == "__main__":
    unittest.main()

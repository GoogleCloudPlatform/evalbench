"""Tests for rollback=True isolation across with_cache_execute and SQL connectors."""

import json
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

import mongomock

from databases.alloydb import AlloyDB
from databases.alloydb_omni import AlloyDBOmni
from databases.bigquery import BQDB
from databases.bigtable import BigtableDB
from databases.mongodb import MongoDB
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
            (None, "SELECT id, commit_id, end_time FROM orders;"),
            (None, "SELECT CASE WHEN status = 'ok' THEN 1 ELSE 0 END FROM orders;"),
            (
                None,
                "SELECT id,\n"
                "  CASE\n"
                "    WHEN status = 'ok' THEN 1\n"
                "    ELSE 0\n"
                "  END\n"
                "FROM orders;",
            ),
            (None, "SELECT 'hello\nCOMMIT' AS msg;"),
            (None, "SELECT 'a/*! COMMIT */';"),
            (None, "SELECT IF(id > 0, 1, 0), abort_flag, use_count, exec_id FROM orders;"),
            (None, "SELECT\n  IF(id > 0, 1, 0)\nFROM orders;"),
            (None, "SELECT\n  id,\n  start\nFROM events;"),
            (None, "SELECT t.\n  start,\n  t.\n  commit\nFROM events t;"),
            (None, "SELECT start, check, cache, load, import, export, release, call, reset FROM metrics;"),
            (None, "SELECT begin, end, commit FROM orders;"),
            (None, "SELECT * FROM commit.orders"),
            (None, "SELECT set AS s, password FROM users;"),
            (None, "SELECT * FROM users WHERE set = 1 AND password = 'x';"),
            (None, "SELECT TRUNCATE(price, 2) FROM orders;"),
            ("postgres", "EXPLAIN ANALYZE SELECT * FROM orders;"),
            ("postgres", "EXPLAIN (ANALYZE, BUFFERS) SELECT * FROM orders;"),
            ("mysql", "EXPLAIN ANALYZE SELECT * FROM orders;"),
            ("sqlite", "EXPLAIN QUERY PLAN SELECT * FROM orders;"),
            ("mysql", "SELECT * FROM orders USE INDEX (idx_orders);"),
            ("mysql", "SELECT * FROM orders LOCK IN SHARE MODE;"),
            ("postgres", "SELECT * FROM orders FOR UPDATE;"),
            (None, "SELECT use, id FROM tools;"),
            ("mysql", "SELECT `drop`, 1 AS commit FROM orders;"),
            ("tsql", 'SELECT [commit], "exec", 1 AS commit FROM orders;'),
            ("postgres", 'SELECT "t".commit FROM "t";'),
            (None, "SELECT 'COMMIT TRANSACTION', \"DROP TABLE\" FROM orders;"),
            (None, "SELECT CASE WHEN a = 1 THEN CASE WHEN b = 2 THEN 1 ELSE 2 END ELSE 3 END FROM orders;"),
            (None, "WITH cte AS (SELECT id FROM orders) SELECT * FROM cte;"),
            ("postgres", "WITH u AS (SELECT 1 AS id) UPDATE users SET password = 'secret' FROM u WHERE users.id = u.id;"),
            (None, "DELETE FROM customers WHERE id = 1;"),
            (None, "UPDATE customers SET name = 'bob', password = 'secret' WHERE id = 1;"),
            (None, "UPDATE customers\nSET name = 'bob', password = 'secret'\nWHERE id = 1;"),
            ("mysql", "INSERT INTO users SET name = 'bob', password = 'secret';"),
            ("mysql", "INSERT IGNORE INTO users SET name = 'bob';"),
            ("mysql", "INSERT INTO users SET name = 'bob' ON DUPLICATE KEY UPDATE name = 'alice';"),
            ("mysql", "REPLACE INTO users SET name = 'bob', password = 'secret';"),
            ("mysql", "REPLACE INTO users (id, name) VALUES (1, 'bob');"),
            ("sqlite", "REPLACE INTO users (id, name) VALUES (1, 'bob');"),
            ("sqlite", "UPDATE OR REPLACE users SET password = 'secret' WHERE id = 1;"),
            ("sqlite", "UPDATE OR IGNORE users SET name = 'bob' WHERE id = 1;"),
            ("sqlite", "INSERT OR ABORT INTO t VALUES (1);"),
            (None, "--! not executable\nSELECT 1;"),
            ("bigquery", "FROM orders |> DROP temp_col;"),
            ("bigquery", "FROM orders |> RENAME a AS b |> SET b = b + 1;"),
            ("bigquery", "SELECT STRUCT<begin INT64, end INT64>(1, 2);"),
            ("spanner", "GRAPH FinGraph MATCH (n:Account) RETURN n.id AS x"),
            ("spanner", "SELECT GET_NEXT_SEQUENCE_VALUE(SEQUENCE s)"),
            (None, "INSERT INTO customers (id, name) VALUES (3, 'carol');"),
            ("postgres", "INSERT INTO customers (id, name) VALUES (3, 'carol') ON CONFLICT (id) DO NOTHING;"),
            ("postgres", "INSERT INTO customers (id, name) VALUES (3, 'carol') ON CONFLICT (id) WHERE id > 0 DO UPDATE SET password = 'secret';"),
        ]
        for dialect, sql in allowed:
            with self.subTest(dialect=dialect, sql=sql):
                self.assertIsNone(validate_rollback_query(sql, dialect=dialect))

    def test_validate_rollback_query_rejects_escapes_and_ddl(self):
        disallowed = [
            (None, "DELETE FROM customers WHERE id = 1; COMMIT; BEGIN;"),
            ("tsql", "DELETE FROM customers WHERE id = 1\nCOMMIT TRANSACTION"),
            ("tsql", "DELETE FROM customers WHERE id = 1 COMMIT TRANSACTION"),
            ("tsql", "DELETE FROM customers WHERE id = 1 /* comment */ COMMIT"),
            ("tsql", "DELETE FROM customers COMMIT"),
            ("tsql", "INSERT INTO customers VALUES (1, 'x') COMMIT"),
            ("tsql", "DELETE FROM customers; sp_executesql N'COMMIT'"),
            ("tsql", "DELETE FROM customers\nsp_executesql N'COMMIT'"),
            ("tsql", "DELETE FROM customers; sp_executesql"),
            ("tsql", "SELECT 1; dbo.my_proc"),
            ("tsql", "SELECT * FROM t sp_executesql('COMMIT')"),
            ("tsql", "SELECT * FROM t EXEC('COMMIT')"),
            ("tsql", "SELECT 1\nEXEC('COMMIT')"),
            ("tsql", "SELECT 1 EXEC('COMMIT')"),
            ("tsql", "SELECT 1 EXECUTE sp_executesql N'COMMIT'"),
            ("tsql", "SELECT 1\nSET IMPLICIT_TRANSACTIONS OFF"),
            ("tsql", "SELECT 1 SET IMPLICIT_TRANSACTIONS OFF"),
            ("tsql", "SELECT 1 AS character SET IMPLICIT_TRANSACTIONS OFF"),
            ("tsql", "SELECT 1 FROM character SET IMPLICIT_TRANSACTIONS OFF"),
            ("tsql", "SELECT 1 SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED"),
            ("tsql", "UPDATE customers SET name = 'bob' SET IMPLICIT_TRANSACTIONS OFF"),
            ("tsql", "SELECT * FROM t FOR UPDATE SET IMPLICIT_TRANSACTIONS OFF"),
            ("tsql", "DBCC FREEPROCCACHE;"),
            ("tsql", "SHUTDOWN;"),
            ("tsql", "RECONFIGURE;"),
            ("tsql", "CHECKPOINT;"),
            ("tsql", "BACKUP DATABASE eval_db TO DISK = '/tmp/x.bak';"),
            (None, "SELECT 1 DROP TABLE customers"),
            (None, "SELECT 1 USE other_db"),
            (None, "SELECT 1 IF 1=1 COMMIT"),
            (None, "SELECT 1 IF (1=1) COMMIT"),
            (None, "SELECT 1.COMMIT"),
            (None, "((SELECT 1) UNION (SELECT 2)) COMMIT"),
            (None, "SELECT (1; COMMIT"),
            (None, "SELECT 1 CHECK TABLE customers"),
            (None, "SELECT 1-- comment\nCOMMIT"),
            (None, "SELECT 1 /*\n*/COMMIT"),
            (None, "SELECT CASE WHEN 1=1 THEN 1 END\nCOMMIT TRANSACTION"),
            (None, "SELECT CASE WHEN 1=1 THEN 1 END COMMIT"),
            (None, "SELECT 'CASE', 1;\nEND;"),
            (None, "SELECT 'CASE' END"),
            (None, "DELETE FROM customers WHERE id = 1; ABORT; INSERT INTO customers VALUES (2, 'x');"),
            (None, "/* comment */ COMMIT;"),
            ("mysql", "/*! COMMIT */;"),
            ("mysql", "/*! COMMIT */"),
            ("mysql", "/*!50000 DROP TABLE customers */"),
            ("mysql", "/*!50000 DROP TABLE customers */;"),
            ("mysql", "SELECT 1 /*! COMMIT */;"),
            ("mysql", "INSERT INTO users SET name = 'bob' SET autocommit = 0;"),
            ("sqlite", "UPDATE OR DROP users SET name = 'bob';"),
            ("sqlite", "UPDATE OR ROLLBACK users SET name = 'bob';"),
            (None, "-- comment\nDROP TABLE customers;"),
            (None, "END;"),
            (None, "ROLLBACK;"),
            (None, "BEGIN TRANSACTION;"),
            (None, "START TRANSACTION;"),
            (None, "SAVEPOINT sp1;"),
            (None, "RELEASE SAVEPOINT sp1;"),
            ("postgres", "SET search_path TO public;"),
            ("tsql", "SET NOCOUNT ON\nUPDATE users SET password = 'secret' WHERE id = 1;"),
            ("mysql", "SET @x = (SELECT password FROM users LIMIT 1);"),
            ("mysql", "SET @x = CASE WHEN 1=1 THEN show END, autocommit = 1"),
            ("mysql", "SET autocommit = 0;"),
            ("mysql", "SET @@SESSION.autocommit = 0;"),
            ("mysql", 'SET "autocommit" = 0;'),
            ("postgres", "SET TRANSACTION READ WRITE;"),
            ("mysql", "SET PASSWORD = 'pwn';"),
            ("mysql", "SET DEFAULT ROLE ALL TO 'u'@'localhost';"),
            ("mysql", "SET\nautocommit = 0;"),
            ("mysql", "SET\n@@SESSION.autocommit = 0;"),
            ("mysql", "SET\nPASSWORD = 'pwn';"),
            ("mysql", "SET\nTRANSACTION READ WRITE;"),
            ("mysql", "SET PASSWORD FOR 'root'@'localhost' = 'pwn';"),
            ("mysql", "SET @x = (\nSELECT 1\n), autocommit = 0;"),
            ("mysql", "SET @x = (\nSELECT 1\n), @@SESSION.autocommit = 0;"),
            ("mysql", "SET @x = (SELECT 1), autocommit = 0;"),
            ("mysql", "SET @x = REPLACE('a', 'b', 'c'), autocommit = 0;"),
            ("mysql", "CHECK TABLE customers;"),
            ("mysql", "CACHE INDEX customers IN default;"),
            ("mysql", "IMPORT TABLE FROM '/tmp/customers.sdi';"),
            ("mysql", "INSTALL PLUGIN evil SONAME 'evil.so';"),
            ("mysql", "UNINSTALL PLUGIN evil;"),
            ("postgres", "EXPLAIN ANALYZE DROP TABLE orders;"),
            ("mysql", "EXPLAIN DROP TABLE orders;"),
            ("postgres", "SELECT * INTO evil_table FROM customers;"),
            ("tsql", "SELECT * INTO evil_table FROM customers;"),
            ("postgres", "COPY (SELECT 1) TO PROGRAM 'id';"),
            ("bigquery", "FROM orders |> DROP TABLE orders;"),
            ("bigquery", "FROM orders |> DROP temp_col; COMMIT;"),
            ("spanner", "GRAPH FinGraph MATCH (n) RETURN n; DROP TABLE customers;"),
            ("bigquery", "GRAPH FinGraph MATCH (n) RETURN n;"),
            (None, "CREATE TABLE evil (id INT);"),
            (None, "ALTER TABLE customers ADD COLUMN x INT;"),
            (None, "TRUNCATE TABLE customers;"),
            ("sqlite", "ATTACH DATABASE '/tmp/pwn.db' AS pwn;"),
            ("sqlite", "PRAGMA writable_schema = ON;"),
            ("sqlite", "VACUUM;"),
            ("postgres", "DO $$ BEGIN DELETE FROM customers; COMMIT; END $$;"),
            ("bigquery", "CALL BQ.ABORT_SESSION();"),
            ("tsql", "EXEC('DROP TABLE customers');"),
            ("bigquery", "EXECUTE IMMEDIATE 'DROP TABLE customers';"),
            ("tsql", "IF 1=1 DROP TABLE customers;"),
            ("tsql", "WHILE 1=1 BEGIN DELETE FROM customers; END;"),
            ("mysql", "USE other_db;"),
        ]
        for dialect, sql in disallowed:
            with self.subTest(dialect=dialect, sql=sql):
                self.assertIsNotNone(
                    validate_rollback_query(sql, dialect=dialect)
                )

    def test_validate_rollback_query_blocks_tokenizer_mismatches(self):
        mismatch_cases = [
            # Standard-conforming single quotes do not treat backslash as escape
            ("postgres", "SELECT '\\'; DELETE FROM customers; COMMIT; --'"),
            ("tsql", "SELECT '\\'; DELETE FROM customers; COMMIT; --'"),
            ("tsql", "SELECT N'\\'; DELETE FROM customers; COMMIT; --'"),
            ("sqlite", "SELECT '\\'; DELETE FROM customers; COMMIT; --'"),
            # Postgres dollar-quoted strings containing single quotes
            ("postgres", "SELECT $$'$$; DELETE FROM customers; COMMIT; --'"),
            ("postgres", "SELECT $tag$'$tag$; DELETE FROM customers; COMMIT; --'"),
            # Nested / unclosed block comments across dialects
            ("postgres", "SELECT /* outer /* inner */ */ 1; DELETE FROM customers; COMMIT;"),
            ("postgres", "SELECT 1; /* /* */ ; DELETE FROM customers; COMMIT;"),
            ("tsql", "SELECT 1; /* /* */ ; DELETE FROM customers; COMMIT;"),
            ("mysql", "SELECT 1; /* /* */ ; DELETE FROM customers; COMMIT;"),
            ("sqlite", "SELECT 1; /* /* */ ; DELETE FROM customers; COMMIT;"),
            ("bigquery", "SELECT 1; /* /* */ ; DELETE FROM customers; COMMIT;"),
            # BigQuery triple-quoted strings, raw strings, and # comments
            ("bigquery", 'SELECT """a\'"""; DELETE FROM customers; COMMIT; --\''),
            ("bigquery", "SELECT '''a''' ; DELETE FROM customers; COMMIT;"),
            ("bigquery", "SELECT r'\\''; DELETE FROM customers; COMMIT;"),
            ("bigquery", "SELECT 1 # '\n; DELETE FROM customers; COMMIT; --'"),
            # T-SQL / SQLite bracketed identifiers and backticks with embedded quotes
            ("tsql", "SELECT [a'b]; DELETE FROM customers; COMMIT; --'"),
            ("sqlite", "SELECT [a'b]; DELETE FROM customers; COMMIT; --'"),
            ("bigquery", "SELECT `a'b`; DELETE FROM customers; COMMIT; --'"),
        ]
        for dialect, sql in mismatch_cases:
            with self.subTest(dialect=dialect, sql=sql):
                self.assertIsNotNone(
                    validate_rollback_query(sql, dialect=dialect)
                )

    def test_validate_rollback_query_deep_nesting_returns_error_not_exception(self):
        deep_sql = "(" * 200 + "SELECT 1" + ")" * 200
        for dialect in (None, "postgres", "mysql", "tsql", "sqlite", "bigquery"):
            with self.subTest(dialect=dialect):
                err = validate_rollback_query(deep_sql, dialect=dialect)
                self.assertIsInstance(err, str)
                self.assertTrue(len(err) > 0)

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
            'SELECT """a\'"""; DELETE FROM {{dataset}}.customers; COMMIT TRANSACTION; --\'',
            "SELECT r'\\''; DELETE FROM {{dataset}}.customers; COMMIT TRANSACTION;",
            "SELECT 1 # '\n; DELETE FROM {{dataset}}.customers; COMMIT TRANSACTION; --'",
            "(" * 200 + "SELECT 1" + ")" * 200,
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
                _, _, err_deep = db._execute(
                    "(" * 200 + "SELECT 1" + ")" * 200, rollback=True
                )
                self.assertIsInstance(err_deep, str)
                if db_type == "postgres":
                    for q in (
                        "SELECT '\\'; DELETE FROM customers; COMMIT; --'",
                        "SELECT $$'$$; DELETE FROM customers; COMMIT; --'",
                    ):
                        _, _, err_pg = db._execute(q, rollback=True)
                        self.assertIsNotNone(err_pg)
                if db_type == "sqlserver":
                    for q in (
                        "DELETE FROM customers; sp_executesql N'COMMIT'",
                        "SELECT '\\'; DELETE FROM customers; COMMIT; --'",
                        "SELECT [a'b]; DELETE FROM customers; COMMIT; --'",
                        "DBCC FREEPROCCACHE;",
                    ):
                        _, _, err_tsql = db._execute(q, rollback=True)
                        self.assertIsNotNone(err_tsql)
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
            'SELECT """a\'"""; DELETE FROM customers; COMMIT; --\'',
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

    def test_mongodb_blocks_mutations_and_allows_reads_when_rollback_true(self):
        mock_client = mongomock.MongoClient("mongodb://mock-host:27017")
        db = MongoDB.__new__(MongoDB)
        db.db_type = "mongodb"
        db.db_name = "eval_mongo"
        db.firestore_client = None
        db.client = mock_client
        db.db = mock_client["eval_mongo"]
        db.db["customers"].insert_many([
            {"id": 1, "name": "Alice"},
            {"id": 2, "name": "Bob"},
        ])

        # Read-only JSON and shell queries succeed under rollback=True.
        rows, _, err = db.execute(
            json.dumps({"find": "customers", "filter": {"id": 1}}),
            rollback=True,
        )
        self.assertIsNone(err)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "Alice")

        count_rows, _, err = db.execute(
            json.dumps({"count": "customers", "filter": {}}),
            rollback=True,
        )
        self.assertIsNone(err)
        self.assertEqual(count_rows, [{"count": 2}])

        agg_rows, _, err = db.execute(
            'db.customers.aggregate([{"$match": {"id": 2}}])',
            rollback=True,
        )
        self.assertIsNone(err)
        self.assertEqual(len(agg_rows), 1)

        # Mutating JSON, batch, shell, and aggregate $out/$merge queries fail closed.
        blocked_queries = [
            json.dumps({
                "insertMany": "customers",
                "documents": [{"id": 3, "name": "Eve"}],
            }),
            json.dumps({"dropCollection": "customers"}),
            json.dumps([
                {"find": "customers", "filter": {}},
                {"dropCollection": "customers"},
            ]),
            json.dumps({
                "aggregate": "customers",
                "pipeline": [{"$out": "stolen"}],
            }),
            json.dumps({
                "aggregate": "customers",
                "pipeline": [
                    {
                        "$lookup": {
                            "from": "customers",
                            "pipeline": [{"$merge": {"into": "stolen"}}],
                            "as": "x",
                        }
                    }
                ],
            }),
            'db.customers.aggregate([{"$out": "stolen"}])',
            'db.customers.aggregate([{"$merge": {"into": "stolen"}}])',
            'db.customers.deleteMany({})',
            'db.customers.drop()',
        ]
        for query in blocked_queries:
            with self.subTest(query=query):
                _, _, err = db.execute(query, rollback=True)
                self.assertIsNotNone(err)
                _, _, err_direct = db._execute(query, rollback=True)
                self.assertIsNotNone(err_direct)

        # Mutating eval_query must also be rejected before executing query.
        _, _, err_eval = db.execute(
            json.dumps({"find": "customers", "filter": {}}),
            eval_query=json.dumps({"dropCollection": "customers"}),
            rollback=True,
        )
        self.assertIsNotNone(err_eval)

        # Collection contents remain untouched.
        remaining = list(db.db["customers"].find({}, {"_id": 0}))
        self.assertEqual(
            remaining,
            [{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}],
        )

    def test_bigtabledb_blocks_writes_and_escapes_when_rollback_true(self):
        db = BigtableDB.__new__(BigtableDB)
        db.db_type = "bigtable"
        db.db_name = "bt_inst"
        db.execs_per_minute = 1000
        db.max_attempts = 1
        db.semaphore = MagicMock()
        db.semaphore.__enter__ = MagicMock(return_value=None)
        db.semaphore.__exit__ = MagicMock(return_value=False)
        db.instance = SimpleNamespace(instance_id="bt_inst")
        db.data_client = MagicMock()

        blocked = [
            "DELETE FROM customers WHERE id = 1;",
            "INSERT INTO customers VALUES (1, 'x');",
            "UPDATE customers SET name = 'x' WHERE id = 1;",
            "WITH d AS (DELETE FROM customers RETURNING *) SELECT * FROM d;",
            "DROP TABLE customers;",
            "SELECT 1; COMMIT;",
            "(" * 200 + "SELECT 1" + ")" * 200,
        ]
        for query in blocked:
            with self.subTest(query=query):
                _, _, err = db.execute(query, rollback=True)
                self.assertIsNotNone(err)
                _, _, err_direct = db._execute(query, rollback=True)
                self.assertIsNotNone(err_direct)

        _, _, err_eval = db.execute(
            "SELECT 1", eval_query="DELETE FROM customers;", rollback=True
        )
        self.assertIsNotNone(err_eval)
        db.data_client.execute_query.assert_not_called()

        # Legitimate read-only GoogleSQL SELECT is allowed under rollback=True.
        fake_row = SimpleNamespace(fields=[("id", 7)])
        db.data_client.execute_query.return_value = [fake_row]
        rows, _, err = db.execute("SELECT id FROM customers", rollback=True)
        self.assertIsNone(err)
        self.assertEqual(rows, [{"id": 7}])
        db.data_client.execute_query.assert_called_once()


if __name__ == "__main__":
    unittest.main()

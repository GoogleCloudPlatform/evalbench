"""Tests for the database identity in the query cache key."""

import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import databases.alloydb as alloydb_mod
from databases.alloydb import AlloyDB
from databases.alloydb_omni import AlloyDBOmni
from databases.mysql import MySQLDB
from databases.postgres import PGDB
from databases.sqlite import SQLiteDB
from databases.sqlserver import SQLServerDB
from databases.util import with_cache_execute

_QUERY = "SELECT id FROM t"


class _FakeCache:

    def __init__(self):
        self.store = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value):
        self.store[key] = value


def _connector_db(db_class, cache, url, rows, **identity):
    """Returns a database object that does not connect to a server."""
    db = db_class.__new__(db_class)
    db.db_type = identity.get("db_type", "postgres")
    db.db_path = identity.get("db_path", "project:region:instance")
    db.db_name = identity.get("db_name", "db")
    db.username = identity.get("username", "user")
    db.cache_client = cache
    db.engine = SimpleNamespace(url=url)
    db._execute = lambda query, eval_query=None, rollback=False: (
        rows, None, None)
    return db


class QueryCacheKeyTest(unittest.TestCase):

    def test_connector_databases_do_not_share_cached_rows(self):
        cases = [
            (PGDB, "postgresql+pg8000://"),
            (MySQLDB, "mysql+pymysql://"),
            (SQLServerDB, "mssql+pytds://"),
        ]
        differences = [
            {"db_name": "other_db"},
            {"db_path": "project:region:other-instance"},
            {"username": "other_user"},
        ]
        for db_class, url in cases:
            for difference in differences:
                with self.subTest(db_class=db_class.__name__, **difference):
                    cache = _FakeCache()
                    first = _connector_db(db_class, cache, url, [{"id": 1}])
                    second = _connector_db(
                        db_class, cache, url, [{"id": 2}], **difference)

                    self.assertEqual(
                        first.execute(_QUERY, use_cache=True)[0], [{"id": 1}])
                    self.assertEqual(
                        second.execute(_QUERY, use_cache=True)[0], [{"id": 2}])

    def test_same_database_uses_the_cache(self):
        cache = _FakeCache()
        first = _connector_db(PGDB, cache, "postgresql+pg8000://", [{"id": 1}])
        second = _connector_db(PGDB, cache, "postgresql+pg8000://", [{"id": 2}])

        first.execute(_QUERY, use_cache=True)

        self.assertEqual(second.execute(_QUERY, use_cache=True)[0], [{"id": 1}])

    def test_sqlite_databases_with_the_same_name_do_not_share_rows(self):
        cache = _FakeCache()
        with tempfile.TemporaryDirectory() as tmp:
            results = []
            for directory, value in (("a", 1), ("b", 2)):
                db_path = os.path.join(tmp, directory)
                os.makedirs(db_path)
                conn = sqlite3.connect(os.path.join(db_path, "shop.db"))
                conn.execute("CREATE TABLE t (id INT)")
                conn.execute("INSERT INTO t VALUES (?)", (value,))
                conn.commit()
                conn.close()
                db = SQLiteDB({
                    "db_type": "sqlite",
                    "database_path": db_path,
                    "database_name": "shop",
                    "max_executions_per_minute": 1000,
                })
                db.cache_client = cache
                results.append(db.execute(_QUERY, use_cache=True)[0])

        self.assertEqual(results, [[{"id": 1}], [{"id": 2}]])

    def test_alloydb_omni_separates_hosts_and_ports(self):
        for difference in (
            {"host": "10.0.0.2"},
            {"port": 5433},
        ):
            with self.subTest(**difference):
                cache = _FakeCache()
                first = _connector_db(
                    AlloyDBOmni, cache, "postgresql+pg8000://", [{"id": 1}],
                    db_type="alloydb_omni", db_path="",
                )
                first.host = "10.0.0.1"
                first.port = 5432

                second = _connector_db(
                    AlloyDBOmni, cache, "postgresql+pg8000://", [{"id": 2}],
                    db_type="alloydb_omni", db_path="",
                )
                second.host = difference.get("host", "10.0.0.1")
                second.port = difference.get("port", 5432)

                self.assertEqual(
                    first.execute(_QUERY, use_cache=True)[0], [{"id": 1}])
                self.assertEqual(
                    second.execute(_QUERY, use_cache=True)[0], [{"id": 2}])

    def test_alloydb_separates_api_endpoints(self):
        cache = _FakeCache()
        created_connectors = {}

        def _fake_connector(alloydb_api_endpoint="alloydb.googleapis.com"):
            conn = MagicMock()
            conn.alloydb_api_endpoint = alloydb_api_endpoint
            created_connectors[alloydb_api_endpoint] = conn
            return conn

        base_cfg = {
            "db_type": "alloydb",
            "database_path": "projects/p/locations/r/clusters/c/instances/i",
            "database_name": "mydb",
            "user_name": "u",
            "password": "pw",
            "max_executions_per_minute": 1000,
        }
        if hasattr(alloydb_mod, "_CONNECTORS"):
            alloydb_mod._CONNECTORS.clear()
            self.addCleanup(alloydb_mod._CONNECTORS.clear)
        if hasattr(alloydb_mod, "_CONNECTOR"):
            alloydb_mod._CONNECTOR = None
            self.addCleanup(setattr, alloydb_mod, "_CONNECTOR", None)
        with (
            patch.object(
                alloydb_mod, "AlloyDBConnector", side_effect=_fake_connector
            ) as mock_connector_cls,
            patch.object(
                alloydb_mod.sqlalchemy, "create_engine"
            ) as mock_create_engine,
        ):
            staging = AlloyDB({
                **base_cfg,
                "api_endpoint": "https://staging-alloydb.sandbox.googleapis.com/",
            })
            staging_creator = mock_create_engine.call_args.kwargs["creator"]

            default_db = AlloyDB(dict(base_cfg))
            default_creator = mock_create_engine.call_args.kwargs["creator"]

            explicit_default = AlloyDB({
                **base_cfg,
                "api_endpoint": "https://alloydb.googleapis.com/",
            })
            explicit_creator = mock_create_engine.call_args.kwargs["creator"]

            staging_creator()
            default_creator()
            explicit_creator()

        self.assertEqual(mock_connector_cls.call_count, 2)
        self.assertEqual(
            set(created_connectors),
            {
                "staging-alloydb.sandbox.googleapis.com",
                "alloydb.googleapis.com",
            },
        )
        created_connectors[
            "staging-alloydb.sandbox.googleapis.com"
        ].connect.assert_called_once()
        self.assertEqual(
            created_connectors["alloydb.googleapis.com"].connect.call_count, 2
        )
        self.assertEqual(
            default_db._cache_scope(), explicit_default._cache_scope()
        )
        self.assertNotEqual(
            staging._cache_scope(), default_db._cache_scope()
        )

        staging.cache_client = cache
        staging._execute = lambda *args, **kwargs: ([{"id": 1}], None, None)
        default_db.cache_client = cache
        default_db._execute = lambda *args, **kwargs: ([{"id": 2}], None, None)
        self.assertEqual(staging.execute(_QUERY, use_cache=True)[0], [{"id": 1}])
        self.assertEqual(
            default_db.execute(_QUERY, use_cache=True)[0], [{"id": 2}]
        )

    def test_sqlite_cache_scope_normalizes_realpath(self):
        cache = _FakeCache()
        with tempfile.TemporaryDirectory() as tmp:
            real_dir = os.path.join(tmp, "real")
            os.makedirs(real_dir)
            conn = sqlite3.connect(os.path.join(real_dir, "shop.db"))
            conn.execute("CREATE TABLE t (id INT)")
            conn.execute("INSERT INTO t VALUES (1)")
            conn.commit()
            conn.close()

            link_dir = os.path.join(tmp, "link")
            os.symlink(real_dir, link_dir)
            non_canonical = os.path.join(real_dir, ".", "sub", "..")
            os.makedirs(os.path.join(real_dir, "sub"))

            db_real = SQLiteDB({
                "db_type": "sqlite",
                "database_path": real_dir,
                "database_name": "shop",
                "max_executions_per_minute": 1000,
            })
            db_link = SQLiteDB({
                "db_type": "sqlite",
                "database_path": link_dir,
                "database_name": "shop.db",
                "max_executions_per_minute": 1000,
            })
            db_rel = SQLiteDB({
                "db_type": "sqlite",
                "database_path": non_canonical,
                "database_name": "shop",
                "max_executions_per_minute": 1000,
            })
            self.assertEqual(db_real._cache_scope(), db_link._cache_scope())
            self.assertEqual(db_real._cache_scope(), db_rel._cache_scope())

            db_real.cache_client = cache
            db_link.cache_client = cache
            self.assertEqual(
                db_real.execute(_QUERY, use_cache=True)[0], [{"id": 1}])
            # Same underlying file via symlink hits the same cache entry.
            db_link._execute = lambda *args, **kwargs: ([{"id": 99}], None, None)
            self.assertEqual(
                db_link.execute(_QUERY, use_cache=True)[0], [{"id": 1}])

    def test_cache_key_delimits_query_and_scope_parts(self):
        cache = _FakeCache()
        first = with_cache_execute(
            "SELECT a", "b", lambda q: ([{"v": 1}], None, None), cache
        )[0]
        second = with_cache_execute(
            "SELECT ab", "", lambda q: ([{"v": 2}], None, None), cache
        )[0]
        self.assertEqual(first, [{"v": 1}])
        self.assertEqual(second, [{"v": 2}])

        pipe_cache = _FakeCache()
        db1 = _connector_db(
            PGDB, pipe_cache, "postgresql+pg8000://", [{"v": 1}],
            db_path="p|x", db_name="db",
        )
        db2 = _connector_db(
            PGDB, pipe_cache, "postgresql+pg8000://", [{"v": 2}],
            db_path="p", db_name="x|db",
        )
        self.assertEqual(db1.execute(_QUERY, use_cache=True)[0], [{"v": 1}])
        self.assertEqual(db2.execute(_QUERY, use_cache=True)[0], [{"v": 2}])


if __name__ == "__main__":
    unittest.main()

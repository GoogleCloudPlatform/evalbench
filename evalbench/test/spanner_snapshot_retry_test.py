"""Unit tests for SpannerDB read-only snapshot routing and Aborted retry."""

from unittest.mock import MagicMock

from databases.spanner import SpannerDB
from google.api_core import exceptions
import pytest


def _make_field(name: str):
    field = MagicMock()
    field.name = name
    return field


def _make_result_set(rows, field_names):
    rs = MagicMock()
    rs.fields = [_make_field(name) for name in field_names]
    rs.__iter__.return_value = iter(rows)
    return rs


def _make_db():
    db = SpannerDB.__new__(SpannerDB)
    db.query_timeout = 120
    db.execs_per_minute = None
    db.semaphore = None
    db.max_attempts = 1
    db.database = MagicMock()
    return db


@pytest.mark.parametrize(
    "query",
    [
        "SELECT 1 AS x",
        "WITH cte AS (SELECT 1 AS x) SELECT x FROM cte",
        "GRAPH FinGraph MATCH (n:Account) RETURN n.id AS x",
        "FROM accounts |> SELECT id AS x",
        "(SELECT 1 AS x) UNION ALL (SELECT 2 AS x)",
        "SELECT * FROM updates",
    ],
)
def test_read_only_queries_use_snapshot_even_with_rollback(query):
    db = _make_db()
    snapshot = MagicMock()
    snapshot.execute_sql.return_value = _make_result_set([(1,)], ["x"])
    db.database.snapshot.return_value.__enter__.return_value = snapshot

    result, eval_result, error = db.execute(query, rollback=True)

    assert error is None
    assert result == [{"x": 1}]
    assert eval_result == []
    db.database.snapshot.assert_called_once_with(multi_use=False)
    db.database.run_in_transaction.assert_not_called()


def test_read_only_query_with_eval_query_uses_multi_use_snapshot():
    db = _make_db()
    snapshot = MagicMock()
    snapshot.execute_sql.side_effect = [
        _make_result_set([(1,)], ["x"]),
        _make_result_set([(2,)], ["y"]),
    ]
    db.database.snapshot.return_value.__enter__.return_value = snapshot

    result, eval_result, error = db.execute(
        "SELECT 1 AS x", eval_query="SELECT 2 AS y", rollback=True
    )

    assert error is None
    assert result == [{"x": 1}]
    assert eval_result == [{"y": 2}]
    db.database.snapshot.assert_called_once_with(multi_use=True)
    db.database.run_in_transaction.assert_not_called()


@pytest.mark.parametrize(
    "query,expect_update",
    [
        ("INSERT INTO t (id) VALUES (1)", True),
        ("UPDATE t SET v = 1 WHERE id = 1", True),
        ("DELETE FROM t WHERE id = 1", True),
        ("SELECT * FROM t FOR UPDATE", False),
        ("SELECT GET_NEXT_SEQUENCE_VALUE(SEQUENCE s)", False),
        ("SELECT nextval('s')", False),
        ("-- leading comment\nSELECT 1 AS x", False),
    ],
)
def test_dml_and_non_read_only_queries_use_rw_transaction(query, expect_update):
    db = _make_db()
    tx = MagicMock()
    tx.execute_update.return_value = 1
    tx.execute_sql.return_value = _make_result_set([(1,)], ["x"])
    db.database.run_in_transaction.side_effect = lambda fn: fn(tx)

    result, _, error = db.execute(query, rollback=True)

    assert error is None
    db.database.run_in_transaction.assert_called_once()
    db.database.snapshot.assert_not_called()
    if expect_update:
        tx.execute_update.assert_called_once()
        assert result == [{"rows_affected": 1}]
    else:
        tx.execute_sql.assert_called_once()
        assert result == [{"x": 1}]


def test_tx_logic_reraises_aborted_for_sdk_retry_and_resets_state():
    db = _make_db()
    tx = MagicMock()
    tx.execute_update.return_value = 1
    tx.execute_sql.side_effect = [
        exceptions.Aborted("Transaction aborted"),
        _make_result_set([(42,)], ["cnt"]),
    ]

    attempts = 0

    def fake_run_in_transaction(fn):
        nonlocal attempts
        while True:
            attempts += 1
            try:
                return fn(tx)
            except exceptions.Aborted:
                if attempts >= 3:
                    raise

    db.database.run_in_transaction.side_effect = fake_run_in_transaction

    result, eval_result, error = db.execute(
        "UPDATE t SET v = 1 WHERE id = 1",
        eval_query="SELECT COUNT(*) AS cnt FROM t",
        rollback=True,
    )

    assert attempts == 2
    assert error is None
    assert result == [{"rows_affected": 1}]
    assert eval_result == [{"cnt": 42}]


def test_tx_logic_clears_partial_result_when_aborted_exhausts_retries():
    db = _make_db()
    tx = MagicMock()
    tx.execute_update.return_value = 1
    tx.execute_sql.side_effect = exceptions.Aborted("Transaction aborted")
    db.database.run_in_transaction.side_effect = lambda fn: fn(tx)

    result, eval_result, error = db.execute(
        "UPDATE t SET v = 1 WHERE id = 1",
        eval_query="SELECT COUNT(*) AS cnt FROM t",
        rollback=True,
    )

    assert result == []
    assert eval_result == []
    assert "Transaction aborted" in error


def test_tx_logic_triggers_rollback_on_non_aborted_error():
    db = _make_db()
    tx = MagicMock()
    tx.execute_update.side_effect = exceptions.ServiceUnavailable("503")
    raised = []

    def fake_run_in_transaction(fn):
        try:
            return fn(tx)
        except Exception as exc:
            raised.append(type(exc).__name__)
            raise

    db.database.run_in_transaction.side_effect = fake_run_in_transaction

    result, eval_result, error = db.execute(
        "UPDATE t SET v = 1 WHERE id = 1", rollback=True
    )

    assert raised == ["RollbackException"]
    assert result == []
    assert eval_result == []
    assert "503" in error

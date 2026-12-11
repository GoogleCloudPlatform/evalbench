import datetime
import json
import math
import os
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch

from google.api_core.exceptions import (
    BadGateway,
    Conflict,
    Forbidden,
    InternalServerError,
    NotFound,
    PreconditionFailed,
    RetryError,
    ServiceUnavailable,
    TooManyRequests,
)
from google.auth import exceptions as auth_exceptions
from google.cloud import bigquery
import numpy as np
import pandas as pd
from reporting.bqstore import (
    BigQueryReporter,
    _STREAMING_REQUEST_TIMEOUT_SECONDS,
    _STREAMING_RETRY_DELAYS,
    _STREAMING_TRANSPORT_RETRY,
    _TRUNCATION_SUFFIX,
    _all_missing_fields_in_schema,
    _coerce_json_value,
    _dataframe_to_json_rows,
    _fit_row_to_limit,
    _infer_schema,
    _is_transient_insert_error,
    _serialized_row_bytes,
    _split_aligned_batches,
    _split_dataframe,
)
from reporting.report import STORETYPE
import requests


class TestBigQueryReporterStreaming(unittest.TestCase):

    def setUp(self):
        self.run_time = datetime.datetime(2026, 11, 18, 3, 15, 0)
        self.mock_client_patcher = patch("reporting.bqstore.bigquery.Client")
        self.mock_bq_client_cls = self.mock_client_patcher.start()
        self.mock_client = MagicMock()
        self.mock_bq_client_cls.return_value = self.mock_client

        self.reporter = BigQueryReporter(
            {"gcp_project_id": "test-project", "dataset_id": "evalbench"},
            job_id="job-123",
            run_time=self.run_time,
        )

    def tearDown(self):
        self.mock_client_patcher.stop()

    def test_store_uses_streaming_insert_rows_json_and_zero_load_jobs(self):
        configs_schema = [
            bigquery.SchemaField("job_id", "STRING"),
            bigquery.SchemaField("run_time", "DATETIME"),
            bigquery.SchemaField("config", "STRING"),
            bigquery.SchemaField("value", "STRING"),
        ]
        table_obj = bigquery.Table(
            "test-project.evalbench.configs", schema=configs_schema
        )
        self.mock_client.get_table.return_value = table_obj
        self.mock_client.insert_rows_json.return_value = []

        df = pd.DataFrame([
            {
                "job_id": "job-123",
                "run_time": self.run_time,
                "config": "model_config.generator",
                "value": "agy_cli",
            },
            {
                "job_id": "job-123",
                "run_time": self.run_time,
                "config": "experiment_config.empty_val",
                "value": pd.NA,
            },
        ])

        self.reporter.store(df, STORETYPE.CONFIGS)

        self.mock_client.load_table_from_dataframe.assert_not_called()
        self.mock_client.insert_rows_json.assert_called_once()
        target_table, rows = self.mock_client.insert_rows_json.call_args[0]
        self.assertEqual(target_table, "test-project.evalbench.configs")
        self.assertEqual(
            rows,
            [
                {
                    "job_id": "job-123",
                    "run_time": "2026-11-18T03:15:00.000000",
                    "config": "model_config.generator",
                    "value": "agy_cli",
                },
                {
                    "job_id": "job-123",
                    "run_time": "2026-11-18T03:15:00.000000",
                    "config": "experiment_config.empty_val",
                },
            ],
        )

    def test_store_creates_missing_table_and_rounds_summary_integers(self):
        self.mock_client.get_table.side_effect = NotFound("Table not found")

        def _create_table(table_arg, exists_ok=False):
            return table_arg

        self.mock_client.create_table.side_effect = _create_table
        self.mock_client.insert_rows_json.return_value = []

        summary_df = pd.DataFrame([
            {
                "metric_name": "goal_completion",
                "metric_score": 100.0,
                "correct_results_count": 1.67,
                "total_results_count": 2,
                "extra_ratio": 0.75,
                "job_id": "job-123",
                "run_time": self.run_time,
            }
        ])

        self.reporter.store(summary_df, STORETYPE.SUMMARY)

        self.mock_client.create_table.assert_called_once()
        created_table = self.mock_client.create_table.call_args[0][0]
        schema_types = {f.name: f.field_type for f in created_table.schema}
        self.assertEqual(schema_types["metric_score"], "INTEGER")
        self.assertEqual(schema_types["correct_results_count"], "INTEGER")
        self.assertEqual(schema_types["total_results_count"], "INTEGER")
        self.assertEqual(schema_types["extra_ratio"], "STRING")
        self.assertEqual(schema_types["run_time"], "DATETIME")

        _, rows = self.mock_client.insert_rows_json.call_args[0]
        self.assertEqual(rows[0]["correct_results_count"], 2)
        self.assertEqual(rows[0]["metric_score"], 100)
        self.assertEqual(rows[0]["total_results_count"], 2)
        self.assertEqual(rows[0]["extra_ratio"], "0.75")

    def test_store_adds_missing_columns_to_existing_table_schema(self):
        existing_table = bigquery.Table(
            "test-project.evalbench.results",
            schema=[
                bigquery.SchemaField("job_id", "STRING"),
                bigquery.SchemaField("eval_id", "STRING"),
            ],
        )
        updated_table = bigquery.Table(
            "test-project.evalbench.results",
            schema=[
                bigquery.SchemaField("job_id", "STRING"),
                bigquery.SchemaField("eval_id", "STRING"),
                bigquery.SchemaField("accumulated_skills", "STRING"),
            ],
        )
        self.mock_client.get_table.side_effect = [existing_table, existing_table]
        self.mock_client.update_table.return_value = updated_table
        self.mock_client.insert_rows_json.return_value = []

        results_df = pd.DataFrame([
            {
                "job_id": "job-123",
                "eval_id": "scenario-1",
                "accumulated_skills": "['bigquery']",
            }
        ])

        self.reporter.store(results_df, STORETYPE.EVALS)

        self.mock_client.update_table.assert_called_once()
        patched_table = self.mock_client.update_table.call_args[0][0]
        self.assertEqual(
            [f.name for f in patched_table.schema],
            ["job_id", "eval_id", "accumulated_skills"],
        )
        _, rows = self.mock_client.insert_rows_json.call_args[0]
        self.assertEqual(rows[0]["accumulated_skills"], "['bigquery']")

    def test_store_handles_repeated_fields_and_float_nan_safely(self):
        scores_table = bigquery.Table(
            "test-project.evalbench.scores",
            schema=[
                bigquery.SchemaField("id", "STRING"),
                bigquery.SchemaField("comparator", "STRING"),
                bigquery.SchemaField("score", "FLOAT"),
                bigquery.SchemaField("dialects", "STRING", mode="REPEATED"),
                bigquery.SchemaField("job_id", "STRING"),
            ],
        )
        self.mock_client.get_table.return_value = scores_table
        self.mock_client.insert_rows_json.return_value = []

        scores_df = pd.DataFrame([
            {
                "id": "s1",
                "comparator": "goal_completion",
                "score": 95.5,
                "dialects": ["bigquery"],
                "job_id": "job-123",
            },
            {
                "id": "s2",
                "comparator": "goal_completion",
                "score": math.nan,
                "dialects": None,
                "job_id": "job-123",
            },
        ])

        self.reporter.store(scores_df, STORETYPE.SCORES)

        _, rows = self.mock_client.insert_rows_json.call_args[0]
        self.assertEqual(rows[0]["score"], 95.5)
        self.assertEqual(rows[0]["dialects"], ["bigquery"])
        self.assertNotIn("score", rows[1])
        self.assertNotIn("dialects", rows[1])

    @patch("reporting.bqstore.time.sleep")
    def test_store_delegates_transport_retry_and_retries_verified_schema_lag(
        self, mock_sleep
    ):
        # Verify the retry object passed to insert_rows_json matches real BQ
        # transport exceptions and is bounded to 120s.
        self.assertEqual(_STREAMING_TRANSPORT_RETRY._deadline, 120.0)
        predicate = _STREAMING_TRANSPORT_RETRY._predicate
        for retryable in (
            ServiceUnavailable("503"),
            BadGateway("502"),
            TooManyRequests("429"),
            InternalServerError("500"),
            Forbidden("403 rate", errors=[{"reason": "rateLimitExceeded"}]),
            requests.exceptions.Timeout("read timeout"),
            ConnectionError("reset"),
            auth_exceptions.TransportError("token refresh"),
        ):
            self.assertTrue(predicate(retryable), f"expected retryable: {retryable!r}")
        for non_retryable in (
            Forbidden("403 Access Denied"),
            requests.exceptions.SSLError("ssl"),
            NotFound("404"),
        ):
            self.assertFalse(
                predicate(non_retryable), f"expected non-retryable: {non_retryable!r}"
            )
        # Ensure SSLError stays non-retryable even on google-cloud-bigquery 3.40.1
        # where DEFAULT_RETRY._predicate returns True (SSLError subclasses ConnectionError).
        with patch.object(
            bigquery.retry.DEFAULT_RETRY, "_predicate", return_value=True
        ):
            self.assertFalse(predicate(requests.exceptions.SSLError("ssl")))

        table_obj = bigquery.Table(
            "test-project.evalbench.configs",
            schema=[
                bigquery.SchemaField("job_id", "STRING"),
                bigquery.SchemaField("config", "STRING"),
            ],
        )
        self.mock_client.get_table.return_value = table_obj
        self.mock_client.insert_rows_json.side_effect = [
            [{
                "index": 0,
                "errors": [{"reason": "invalid", "message": "no such field: config."}],
            }],
            [],
        ]

        df = pd.DataFrame([{"job_id": "job-123", "config": "k"}])
        self.reporter.store(df, STORETYPE.CONFIGS)
        self.assertEqual(self.mock_client.insert_rows_json.call_count, 2)
        self.assertIs(
            self.mock_client.insert_rows_json.call_args.kwargs["retry"],
            _STREAMING_TRANSPORT_RETRY,
        )
        self.assertEqual(
            self.mock_client.insert_rows_json.call_args.kwargs["timeout"],
            _STREAMING_REQUEST_TIMEOUT_SECONDS,
        )
        self.assertEqual(mock_sleep.call_count, 1)

        # RetryError (raised when DEFAULT_RETRY exhausts its deadline) must not
        # trigger another outer retry loop.
        mock_sleep.reset_mock()
        self.mock_client.insert_rows_json.side_effect = RetryError(
            "Timeout of 120.0s exceeded", ServiceUnavailable("503")
        )
        with self.assertRaises(RetryError):
            self.reporter.store(df, STORETYPE.CONFIGS)
        mock_sleep.assert_not_called()

        # Permanent 403 Forbidden (e.g. IAM deny or hard quotaExceeded) fails
        # immediately without sleeping or retrying.
        self.mock_client.insert_rows_json.side_effect = Forbidden(
            "403 Access Denied"
        )
        with self.assertRaises(Forbidden):
            self.reporter.store(df, STORETYPE.CONFIGS)
        mock_sleep.assert_not_called()

    @patch("reporting.bqstore.time.sleep")
    def test_store_fails_fast_on_permanent_no_such_field_errors(
        self, mock_sleep
    ):
        schema = [
            bigquery.SchemaField("job_id", "STRING"),
            bigquery.SchemaField(
                "meta",
                "RECORD",
                fields=[bigquery.SchemaField("tag", "STRING")],
            ),
            bigquery.SchemaField("extra", "STRING"),
        ]
        table_obj = bigquery.Table("test-project.evalbench.configs", schema=schema)
        self.mock_client.get_table.return_value = table_obj

        # Nested RECORD subfield missing: location="meta.extra" must not match
        # the unrelated top-level "extra" column.
        self.mock_client.insert_rows_json.return_value = [{
            "index": 0,
            "errors": [{
                "reason": "invalid",
                "location": "meta.extra",
                "message": "no such field: extra.",
            }],
        }]
        df = pd.DataFrame([{"job_id": "job-123", "meta": {"tag": "ok", "extra": 1}}])
        with self.assertRaisesRegex(RuntimeError, "absent from table schema"):
            self.reporter.store(df, STORETYPE.CONFIGS)
        self.assertEqual(self.mock_client.insert_rows_json.call_count, 1)
        mock_sleep.assert_not_called()

        # Unknown top-level field and unparseable "no such field." also return False.
        self.assertFalse(
            _all_missing_fields_in_schema(
                [{"index": 0, "errors": [{"message": "no such field: ghost."}]}],
                schema,
            )
        )
        self.assertFalse(
            _all_missing_fields_in_schema(
                [{"index": 0, "errors": [{"message": "no such field."}]}],
                schema,
            )
        )
        # Existing nested / array-indexed path is recognized as schema lag.
        self.assertTrue(
            _all_missing_fields_in_schema(
                [{
                    "index": 0,
                    "errors": [{
                        "location": "meta[0].tag",
                        "message": "no such field.",
                    }],
                }],
                schema,
            )
        )

    @patch("reporting.bqstore.time.sleep")
    def test_store_retries_multi_row_stopped_siblings_with_stable_row_ids(
        self, mock_sleep
    ):
        table_obj = bigquery.Table(
            "test-project.evalbench.configs",
            schema=[
                bigquery.SchemaField("job_id", "STRING"),
                bigquery.SchemaField("config", "STRING"),
            ],
        )
        self.mock_client.get_table.return_value = table_obj
        self.mock_client.insert_rows_json.side_effect = [
            [
                {
                    "index": 0,
                    "errors": [{
                        "reason": "invalid",
                        "message": "no such field: config.",
                    }],
                },
                {
                    "index": 1,
                    "errors": [{"reason": "stopped", "message": ""}],
                },
            ],
            [],
        ]

        df = pd.DataFrame([
            {"job_id": "job-123", "config": "k1"},
            {"job_id": "job-123", "config": "k2"},
        ])
        self.reporter.store(df, STORETYPE.CONFIGS)

        self.assertEqual(self.mock_client.insert_rows_json.call_count, 2)
        self.assertEqual(mock_sleep.call_count, 1)
        first_call = self.mock_client.insert_rows_json.call_args_list[0]
        second_call = self.mock_client.insert_rows_json.call_args_list[1]
        self.assertEqual(len(first_call.kwargs["row_ids"]), 2)
        self.assertEqual(
            first_call.kwargs["row_ids"], second_call.kwargs["row_ids"]
        )

    @patch("reporting.bqstore.time.sleep")
    def test_store_partial_transient_error_retries_only_failed_rows_without_get_table(
        self, mock_sleep
    ):
        table_obj = bigquery.Table(
            "test-project.evalbench.configs",
            schema=[
                bigquery.SchemaField("job_id", "STRING"),
                bigquery.SchemaField("config", "STRING"),
            ],
        )
        self.mock_client.get_table.return_value = table_obj
        self.mock_client.insert_rows_json.side_effect = [
            [{
                "index": 1,
                "errors": [{"reason": "backendError", "message": "try again"}],
            }],
            [],
        ]

        df = pd.DataFrame([
            {"job_id": "job-123", "config": "k0"},
            {"job_id": "job-123", "config": "k1"},
            {"job_id": "job-123", "config": "k2"},
        ])
        self.reporter.store(df, STORETYPE.CONFIGS)

        self.assertEqual(self.mock_client.insert_rows_json.call_count, 2)
        # Pure transient backendError must not trigger extra get_table RPCs.
        self.assertEqual(self.mock_client.get_table.call_count, 1)
        first_call = self.mock_client.insert_rows_json.call_args_list[0]
        second_call = self.mock_client.insert_rows_json.call_args_list[1]
        self.assertEqual(len(second_call.args[1]), 1)
        self.assertEqual(second_call.args[1][0]["config"], "k1")
        self.assertEqual(
            second_call.kwargs["row_ids"], [first_call.kwargs["row_ids"][1]]
        )

    @patch("reporting.bqstore.time.sleep")
    def test_store_permanent_row_error_with_stopped_sibling_fails_fast(
        self, mock_sleep
    ):
        table_obj = bigquery.Table(
            "test-project.evalbench.configs",
            schema=[
                bigquery.SchemaField("job_id", "STRING"),
                bigquery.SchemaField("config", "STRING"),
            ],
        )
        self.mock_client.get_table.return_value = table_obj
        self.mock_client.insert_rows_json.return_value = [
            {
                "index": 0,
                "errors": [{"reason": "invalid", "message": "bad integer"}],
            },
            {
                "index": 1,
                "errors": [{"reason": "stopped", "message": ""}],
            },
        ]

        df = pd.DataFrame([
            {"job_id": "job-123", "config": "k0"},
            {"job_id": "job-123", "config": "k1"},
        ])
        with self.assertRaises(RuntimeError):
            self.reporter.store(df, STORETYPE.CONFIGS)
        self.assertEqual(self.mock_client.insert_rows_json.call_count, 1)
        mock_sleep.assert_not_called()

    @patch("reporting.bqstore.time.sleep")
    def test_store_re_coerces_pending_rows_when_schema_changes_on_not_found(
        self, mock_sleep
    ):
        old_table = bigquery.Table(
            "test-project.evalbench.scores",
            schema=[
                bigquery.SchemaField("id", "STRING"),
                bigquery.SchemaField("metric_score", "STRING"),
            ],
        )
        recreated_table = bigquery.Table(
            "test-project.evalbench.scores",
            schema=[
                bigquery.SchemaField("id", "STRING"),
                bigquery.SchemaField("metric_score", "INTEGER"),
            ],
        )
        self.mock_client.get_table.side_effect = [old_table, recreated_table]
        self.mock_client.insert_rows_json.side_effect = [
            NotFound("Table was recreated"),
            [],
        ]

        df = pd.DataFrame([{"id": "s1", "metric_score": 95.6}])
        self.reporter.store(df, STORETYPE.SCORES)

        self.assertEqual(self.mock_client.insert_rows_json.call_count, 2)
        first_rows = self.mock_client.insert_rows_json.call_args_list[0].args[1]
        second_rows = self.mock_client.insert_rows_json.call_args_list[1].args[1]
        self.assertEqual(first_rows[0]["metric_score"], "95.6")
        self.assertEqual(second_rows[0]["metric_score"], 96)

    @patch("reporting.bqstore.time.sleep")
    def test_store_raises_not_found_after_exhausting_120s_retry_budget(
        self, mock_sleep
    ):
        self.assertGreaterEqual(sum(_STREAMING_RETRY_DELAYS), 120)
        table_obj = bigquery.Table(
            "test-project.evalbench.configs",
            schema=[bigquery.SchemaField("job_id", "STRING")],
        )
        self.mock_client.get_table.return_value = table_obj
        self.mock_client.insert_rows_json.side_effect = NotFound("missing")

        df = pd.DataFrame([{"job_id": "job-123"}])
        with self.assertRaises(NotFound):
            self.reporter.store(df, STORETYPE.CONFIGS)
        self.assertEqual(
            self.mock_client.insert_rows_json.call_count,
            len(_STREAMING_RETRY_DELAYS) + 1,
        )
        self.assertEqual(
            [c.args[0] for c in mock_sleep.call_args_list],
            list(_STREAMING_RETRY_DELAYS),
        )

    @patch("reporting.bqstore.time.sleep")
    def test_update_table_retries_multiple_concurrent_conflicts(self, mock_sleep):
        final_table = bigquery.Table(
            "test-project.evalbench.results",
            schema=[
                bigquery.SchemaField("job_id", "STRING"),
                bigquery.SchemaField("new_col", "STRING"),
            ],
        )
        # Return a fresh Table per get_table() call, matching BigQuery client
        # behavior (update_table mutates table_obj.schema on the local object).
        self.mock_client.get_table.side_effect = lambda _: bigquery.Table(
            "test-project.evalbench.results",
            schema=[bigquery.SchemaField("job_id", "STRING")],
        )
        self.mock_client.update_table.side_effect = [
            PreconditionFailed("etag mismatch 1"),
            Conflict("etag mismatch 2"),
            final_table,
        ]
        self.mock_client.insert_rows_json.return_value = []

        df = pd.DataFrame([{"job_id": "job-123", "new_col": "v"}])
        self.reporter.store(df, STORETYPE.EVALS)

        self.assertEqual(self.mock_client.update_table.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)

    def test_infer_schema_uses_pandas_gbq_for_full_df_mixed_and_numpy_types(self):
        df = pd.DataFrame({
            "mixed_obj": pd.Series([100, "N/A"], dtype="object"),
            "int_and_float": pd.Series([1, 2.5], dtype="object"),
            "numpy_int": pd.Series([np.int64(7), None], dtype="object"),
            "dialects": pd.Series([None, ["bigquery"]], dtype="object"),
        })
        fields = {f.name: f for f in _infer_schema(df, STORETYPE.EVALS)}
        self.assertEqual(fields["mixed_obj"].field_type, "STRING")
        self.assertEqual(fields["int_and_float"].field_type, "FLOAT")
        self.assertEqual(fields["numpy_int"].field_type, "INTEGER")
        self.assertEqual(fields["dialects"].mode, "REPEATED")
        self.assertEqual(fields["dialects"].field_type, "STRING")

        # All-null in chunk 0 but populated as REPEATED in chunk 1 must infer
        # REPEATED STRING across the whole DataFrame before chunking.
        self.reporter.chunk_size = 1
        self.mock_client.get_table.side_effect = NotFound("missing")
        self.mock_client.create_table.side_effect = (
            lambda table_arg, exists_ok=False: table_arg
        )
        self.mock_client.insert_rows_json.return_value = []
        multi_chunk_df = pd.DataFrame({
            "id": ["s1", "s2"],
            "dialects": pd.Series([None, ["bigquery"]], dtype="object"),
        })
        self.reporter.store(multi_chunk_df, STORETYPE.SCORES)
        created_table = self.mock_client.create_table.call_args[0][0]
        created_fields = {f.name: f for f in created_table.schema}
        self.assertEqual(created_fields["dialects"].mode, "REPEATED")
        self.assertEqual(created_fields["dialects"].field_type, "STRING")

    def test_dataframe_to_json_rows_serialization_edge_cases(self):
        schema = [
            bigquery.SchemaField("big_int", "INT64"),
            bigquery.SchemaField("big_int_str", "INT64"),
            bigquery.SchemaField("dt_offset", "DATETIME"),
            bigquery.SchemaField("dt_empty", "DATETIME"),
            bigquery.SchemaField("ts_empty", "TIMESTAMP"),
            bigquery.SchemaField("d_from_dt", "DATE"),
            bigquery.SchemaField("json_col", "JSON"),
            bigquery.SchemaField("json_str_col", "JSON"),
            bigquery.SchemaField("dict_str", "STRING"),
            bigquery.SchemaField("inf_float", "FLOAT"),
            bigquery.SchemaField(
                "meta",
                "RECORD",
                fields=[
                    bigquery.SchemaField("count", "INT64"),
                    bigquery.SchemaField("tag", "STRING"),
                ],
            ),
        ]
        big_int = 9007199254740993  # 2**53 + 1
        df = pd.DataFrame([
            {
                "big_int": big_int,
                "big_int_str": str(big_int),
                "dt_offset": "2026-11-18T03:15:00-07:00",
                "dt_empty": "",
                "ts_empty": "   ",
                "d_from_dt": self.run_time,
                "json_col": {"a": float("nan"), "b": 1},
                "json_str_col": '{"k": 2}',
                "dict_str": {"nested": "v"},
                "inf_float": float("inf"),
                "meta": {"COUNT": 42, "tag": "ok"},
            },
            {
                "big_int": 1,
                "big_int_str": "",
                "dt_offset": "2026-11-18 03:15:00",
                "dt_empty": None,
                "ts_empty": None,
                "d_from_dt": "",
                "json_col": None,
                "json_str_col": "   ",
                "dict_str": None,
                "inf_float": None,
                "meta": None,
            },
        ])

        rows = _dataframe_to_json_rows(df, schema)
        row = rows[0]
        self.assertEqual(row["big_int"], big_int)
        self.assertEqual(row["big_int_str"], str(big_int))
        self.assertEqual(row["dt_offset"], "2026-11-18T10:15:00.000000")
        self.assertNotIn("dt_empty", row)
        self.assertNotIn("ts_empty", row)
        self.assertEqual(row["d_from_dt"], "2026-11-18")
        self.assertEqual(json.loads(row["json_col"]), {"a": None, "b": 1})
        self.assertEqual(json.loads(row["json_str_col"]), {"k": 2})
        self.assertEqual(json.loads(row["dict_str"]), {"nested": "v"})
        self.assertNotIn("inf_float", row)
        self.assertEqual(row["meta"], {"count": 42, "tag": "ok"})
        # Naive DATETIME in the same column as a tz-offset string must not be shifted.
        self.assertEqual(rows[1]["dt_offset"], "2026-11-18T03:15:00.000000")
        self.assertNotIn("big_int_str", rows[1])
        self.assertNotIn("d_from_dt", rows[1])
        self.assertNotIn("json_str_col", rows[1])

    def test_split_aligned_batches_splits_by_byte_size(self):
        rows = [
            {"id": "1", "payload": "a" * 80},
            {"id": "2", "payload": "b" * 80},
            {"id": "3", "payload": "c" * 80},
        ]
        positions = [0, 1, 2]
        row_ids = ["id-1", "id-2", "id-3"]
        # Each row is ~103 JSON bytes + 64-byte insertAll wrapper (~167 bytes).
        batches = _split_aligned_batches(
            positions, rows, row_ids, max_rows=10, max_bytes=220
        )
        self.assertEqual(len(batches), 3)
        self.assertEqual([b[0] for b in batches], [[0], [1], [2]])
        self.assertEqual([b[1][0]["id"] for b in batches], ["1", "2", "3"])
        self.assertEqual([b[2] for b in batches], [["id-1"], ["id-2"], ["id-3"]])

    def test_float_rounding_is_limited_to_summary_and_scores_int_columns(self):
        schema = [
            bigquery.SchemaField("metric_score", "INTEGER"),
            bigquery.SchemaField("totallatencyms", "INTEGER"),
            bigquery.SchemaField("score", "INTEGER"),
            bigquery.SchemaField("nullable_count", "INTEGER"),
        ]
        df = pd.DataFrame([
            {
                "metric_score": 95.6,
                "totallatencyms": 12.4,
                "score": 88.7,
                "nullable_count": 5,
            },
            {
                "metric_score": 50.0,
                "totallatencyms": 10.0,
                "score": 40.0,
                "nullable_count": None,
            },
        ])
        scores_rows = _dataframe_to_json_rows(df, schema, STORETYPE.SCORES)
        self.assertEqual(scores_rows[0]["metric_score"], 96)
        self.assertEqual(scores_rows[0]["totallatencyms"], 12)
        # Non-allowlisted INTEGER column keeps its fractional float unrounded.
        self.assertEqual(scores_rows[0]["score"], 88.7)
        # Nullable pandas int widened to 5.0 converts losslessly to int 5.
        self.assertEqual(scores_rows[0]["nullable_count"], 5)
        self.assertIsInstance(scores_rows[0]["nullable_count"], int)

        # Even allowlisted names are NOT rounded outside SUMMARY/SCORES.
        evals_rows = _dataframe_to_json_rows(df, schema, STORETYPE.EVALS)
        self.assertEqual(evals_rows[0]["metric_score"], 95.6)
        self.assertEqual(evals_rows[0]["totallatencyms"], 12.4)
        self.assertEqual(evals_rows[0]["nullable_count"], 5)

    def test_oversized_single_row_truncates_strings_and_skips_unshrinkable_rows(
        self,
    ):
        schema = [
            bigquery.SchemaField("id", "STRING"),
            bigquery.SchemaField("conversation_history", "STRING"),
            bigquery.SchemaField("extra_log", "STRING"),
            bigquery.SchemaField("raw_json", "JSON"),
        ]
        table_obj = bigquery.Table("test-project.evalbench.results", schema=schema)
        self.mock_client.get_table.return_value = table_obj
        self.mock_client.insert_rows_json.return_value = []

        # Row 0: oversized STRING with quotes/emoji -> truncated to fit.
        # Row 1: oversized JSON (non-STRING) -> must NOT corrupt JSON; skipped.
        # Row 2: normal row -> still streamed after the skipped row.
        df = pd.DataFrame([
            {
                "id": "r-trunc",
                "conversation_history": '"🚀' * 200,
                "extra_log": "y" * 200,
                "raw_json": '{"ok": 1}',
            },
            {
                "id": "r-skip",
                "conversation_history": "short",
                "extra_log": "ok",
                "raw_json": json.dumps({"blob": "z" * 600}),
            },
            {
                "id": "r-ok",
                "conversation_history": "hello",
                "extra_log": "ok",
                "raw_json": '{"ok": 2}',
            },
        ])
        limit = 420
        # Truncatable STRING row alone succeeds without raising.
        with patch("reporting.bqstore._MAX_STREAMING_REQUEST_BYTES", limit):
            self.reporter.store(df.iloc[[0]], STORETYPE.EVALS)
        self.mock_client.insert_rows_json.reset_mock()

        # With an unshrinkable JSON row present, valid sibling rows are still
        # streamed and store() raises RuntimeError listing the skipped row.
        with patch("reporting.bqstore._MAX_STREAMING_REQUEST_BYTES", limit):
            with self.assertRaisesRegex(RuntimeError, "r-skip"):
                self.reporter.store(df, STORETYPE.EVALS)

        sent_rows = [
            row
            for call in self.mock_client.insert_rows_json.call_args_list
            for row in call.args[1]
        ]
        self.assertEqual([r["id"] for r in sent_rows], ["r-trunc", "r-ok"])
        self.assertLessEqual(_serialized_row_bytes(sent_rows[0]), limit)
        self.assertTrue(
            sent_rows[0]["conversation_history"].endswith(_TRUNCATION_SUFFIX)
        )
        self.assertEqual(sent_rows[0]["raw_json"], '{"ok": 1}')

        # Direct helper check: tiny limit smaller than suffix skips cleanly.
        self.assertIsNone(
            _fit_row_to_limit(
                {"id": "x", "conversation_history": "a" * 200},
                frozenset({"id", "conversation_history"}),
                max_bytes=80,
                table="p.d.t",
            )
        )

        # Skipping row 0 (oversized JSON) must keep pending_positions aligned
        # when row 1 hits NotFound and is re-coerced against a recreated schema.
        self.reporter._tables.clear()
        self.mock_client.reset_mock()
        old_scores = bigquery.Table(
            "test-project.evalbench.scores",
            schema=[
                bigquery.SchemaField("id", "STRING"),
                bigquery.SchemaField("metric_score", "STRING"),
                bigquery.SchemaField("raw_json", "JSON"),
            ],
        )
        new_scores = bigquery.Table(
            "test-project.evalbench.scores",
            schema=[
                bigquery.SchemaField("id", "STRING"),
                bigquery.SchemaField("metric_score", "INTEGER"),
                bigquery.SchemaField("raw_json", "JSON"),
            ],
        )
        self.mock_client.get_table.side_effect = [old_scores, new_scores]
        self.mock_client.insert_rows_json.side_effect = [
            NotFound("recreated"),
            [],
        ]
        scores_df = pd.DataFrame([
            {
                "id": "s-skip",
                "metric_score": 10.2,
                "raw_json": json.dumps({"blob": "z" * 600}),
            },
            {
                "id": "s-keep",
                "metric_score": 95.6,
                "raw_json": '{"ok": 1}',
            },
        ])
        with patch("reporting.bqstore._MAX_STREAMING_REQUEST_BYTES", 300):
            with self.assertRaisesRegex(RuntimeError, "s-skip"):
                self.reporter.store(scores_df, STORETYPE.SCORES)
        retry_rows = self.mock_client.insert_rows_json.call_args_list[1].args[1]
        self.assertEqual(len(retry_rows), 1)
        self.assertEqual(retry_rows[0]["id"], "s-keep")
        self.assertEqual(retry_rows[0]["metric_score"], 96)

    def test_store_writes_each_type_to_its_table(self):
        self.mock_client.insert_rows_json.return_value = []
        for store_type, table_name in (
            (STORETYPE.CONFIGS, "configs"),
            (STORETYPE.EVALS, "results"),
            (STORETYPE.SCORES, "scores"),
            (STORETYPE.SUMMARY, "summary"),
        ):
            self.mock_client.get_table.return_value = bigquery.Table(
                f"test-project.evalbench.{table_name}",
                schema=[bigquery.SchemaField("job_id", "STRING")],
            )
            self.mock_client.insert_rows_json.reset_mock()
            self.reporter.store(pd.DataFrame([{"job_id": "job-1"}]), store_type)
            self.mock_client.insert_rows_json.assert_called_once()
            self.assertEqual(
                self.mock_client.insert_rows_json.call_args.args[0],
                f"test-project.evalbench.{table_name}",
            )

    def test_suite_stats_of_the_summary_stay_numbers(self):
        self.mock_client.get_table.side_effect = NotFound("missing")
        self.mock_client.create_table.side_effect = (
            lambda table_arg, exists_ok=False: table_arg
        )
        self.mock_client.insert_rows_json.return_value = []

        summary_df = pd.DataFrame([
            {
                "metric_name": "goal_completion",
                "metric_score": 50.0,
                "pass_rate": 0.5,
                "interval_low": 0.0945,
                "flaky_scenarios": 1,
                "trial_median": float("nan"),
                "legacy_ratio": 0.25,
            },
            {
                "metric_name": "turn_count",
                "metric_score": 3.0,
                "pass_rate": float("nan"),
                "interval_low": float("nan"),
                "flaky_scenarios": None,
                "trial_median": 3.0,
                "legacy_ratio": 0.75,
            },
        ]).astype({"flaky_scenarios": "Int64"})

        self.reporter.store(summary_df, STORETYPE.SUMMARY)
        created_table = self.mock_client.create_table.call_args.args[0]
        schema_types = {f.name: f.field_type for f in created_table.schema}
        for column in ("pass_rate", "interval_low", "trial_median"):
            self.assertIn(schema_types[column], ("FLOAT", "FLOAT64"))
        self.assertIn(schema_types["flaky_scenarios"], ("INTEGER", "INT64"))
        self.assertIn(schema_types["metric_score"], ("INTEGER", "INT64"))
        self.assertEqual(schema_types["legacy_ratio"], "STRING")

        rows = self.mock_client.insert_rows_json.call_args.args[1]
        self.assertEqual(rows[0]["pass_rate"], 0.5)
        self.assertEqual(rows[0]["flaky_scenarios"], 1)
        self.assertEqual(rows[0]["metric_score"], 50)
        self.assertEqual(rows[0]["legacy_ratio"], "0.25")
        self.assertEqual(rows[1]["trial_median"], 3.0)

    def test_run_stats_go_to_the_run_stats_table_with_valid_column_names(self):
        self.mock_client.get_table.side_effect = NotFound("missing")
        self.mock_client.create_table.side_effect = (
            lambda table_arg, exists_ok=False: table_arg
        )
        self.mock_client.insert_rows_json.return_value = []

        self.reporter.store_run_stats(pd.DataFrame([
            {
                "scenario_id": "s1",
                "pass_rate": 0.5,
                "my-scorer.v2_pass_rate": 1.0,
                "3p_latency_max": 2.0,
            }
        ]))
        created_table = self.mock_client.create_table.call_args.args[0]
        self.assertEqual(
            [f.name for f in created_table.schema],
            ["scenario_id", "pass_rate", "my_scorer_v2_pass_rate", "_3p_latency_max"],
        )
        schema_types = {f.name: f.field_type for f in created_table.schema}
        self.assertIn(schema_types["pass_rate"], ("FLOAT", "FLOAT64"))

        table, rows = self.mock_client.insert_rows_json.call_args.args
        self.assertEqual(table, "test-project.evalbench.run_stats")
        self.assertEqual(
            rows,
            [{
                "scenario_id": "s1",
                "pass_rate": 0.5,
                "my_scorer_v2_pass_rate": 1.0,
                "_3p_latency_max": 2.0,
            }],
        )

    def test_empty_run_stats_are_not_loaded(self):
        self.reporter.store_run_stats(pd.DataFrame())
        self.reporter.store_run_stats(None)
        self.mock_client.create_dataset.assert_not_called()
        self.mock_client.insert_rows_json.assert_not_called()

    def test_bqstore_imports_without_pandas_gbq_private_module(self):
        env = dict(os.environ)
        repo_root = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..")
        )
        env["PYTHONPATH"] = (
            os.path.join(repo_root, "evalbench") + os.pathsep + repo_root
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; "
                "sys.modules['pandas_gbq'] = None; "
                "sys.modules['pandas_gbq.schema'] = None; "
                "sys.modules['pandas_gbq.schema.pandas_to_bigquery'] = None; "
                "import reporting.bqstore",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

    def test_empty_input_and_unsupported_store_type_and_helper_guards(self):
        self.reporter.store(None, STORETYPE.CONFIGS)
        self.reporter.store(pd.DataFrame(), STORETYPE.CONFIGS)
        self.mock_client.create_dataset.assert_not_called()

        with self.assertRaises(ValueError):
            self.reporter.store(pd.DataFrame([{"a": 1}]), "INVALID_TYPE")

        # Unparseable DATETIME returns raw value; "NaT" maps to None.
        dt_field = bigquery.SchemaField("dt", "DATETIME")
        self.assertEqual(_coerce_json_value("not-a-date", dt_field), "not-a-date")
        self.assertIsNone(_coerce_json_value("NaT", dt_field))

        # Empty error lists and row errors with no inner error entries are non-retryable.
        self.assertFalse(_is_transient_insert_error([]))
        self.assertFalse(_is_transient_insert_error([{"index": 0, "errors": []}]))

    @patch("reporting.bqstore.time.sleep")
    def test_schema_edge_paths_empty_create_race_exhaustion_and_multi_batch_refresh(
        self, mock_sleep
    ):
        # 1. create_table returning empty schema triggers fallback get_table().
        populated_table = bigquery.Table(
            "test-project.evalbench.configs",
            schema=[bigquery.SchemaField("job_id", "STRING")],
        )
        self.mock_client.get_table.side_effect = [
            NotFound("missing"),
            populated_table,
        ]
        self.mock_client.create_table.return_value = bigquery.Table(
            "test-project.evalbench.configs"
        )
        self.mock_client.insert_rows_json.return_value = []
        self.reporter.store(pd.DataFrame([{"job_id": "j1"}]), STORETYPE.CONFIGS)
        self.assertEqual(self.mock_client.get_table.call_count, 2)

        # 2. Another worker adds missing column before update_table -> no update_table call.
        self.reporter._tables.clear()
        self.mock_client.reset_mock()
        stale_table = bigquery.Table(
            "test-project.evalbench.results",
            schema=[bigquery.SchemaField("job_id", "STRING")],
        )
        already_updated = bigquery.Table(
            "test-project.evalbench.results",
            schema=[
                bigquery.SchemaField("job_id", "STRING"),
                bigquery.SchemaField("new_col", "STRING"),
            ],
        )
        self.mock_client.get_table.side_effect = [stale_table, already_updated]
        self.mock_client.insert_rows_json.return_value = []
        self.reporter.store(
            pd.DataFrame([{"job_id": "j1", "new_col": "v"}]), STORETYPE.EVALS
        )
        self.mock_client.update_table.assert_not_called()

        # 3. update_table exhausting all 5 conflict retries re-raises PreconditionFailed.
        self.reporter._tables.clear()
        self.mock_client.reset_mock()
        self.mock_client.get_table.side_effect = lambda _: bigquery.Table(
            "test-project.evalbench.results",
            schema=[bigquery.SchemaField("job_id", "STRING")],
        )
        self.mock_client.update_table.side_effect = PreconditionFailed("etag")
        with self.assertRaises(PreconditionFailed):
            self.reporter.store(
                pd.DataFrame([{"job_id": "j1", "new_col": "v"}]), STORETYPE.EVALS
            )
        self.assertEqual(self.mock_client.update_table.call_count, 5)

        # 4. Schema change during batch 1 of a multi-batch chunk re-coerces batch 2 too.
        self.reporter._tables.clear()
        self.mock_client.reset_mock()
        old_scores = bigquery.Table(
            "test-project.evalbench.scores",
            schema=[
                bigquery.SchemaField("id", "STRING"),
                bigquery.SchemaField("metric_score", "STRING"),
            ],
        )
        new_scores = bigquery.Table(
            "test-project.evalbench.scores",
            schema=[
                bigquery.SchemaField("id", "STRING"),
                bigquery.SchemaField("metric_score", "INTEGER"),
            ],
        )
        self.mock_client.get_table.side_effect = [old_scores, new_scores]
        self.mock_client.insert_rows_json.side_effect = [
            NotFound("recreated"),
            [],
            [],
        ]
        # Force 2 streaming batches within 1 DataFrame chunk via max_bytes patch.
        with patch("reporting.bqstore._MAX_STREAMING_REQUEST_BYTES", 140):
            self.reporter.store(
                pd.DataFrame([
                    {"id": "s1", "metric_score": 95.6},
                    {"id": "s2", "metric_score": 88.2},
                ]),
                STORETYPE.SCORES,
            )
        self.assertEqual(self.mock_client.insert_rows_json.call_count, 3)
        batch1_retry = self.mock_client.insert_rows_json.call_args_list[1].args[1]
        batch2_rows = self.mock_client.insert_rows_json.call_args_list[2].args[1]
        self.assertEqual(batch1_retry[0]["metric_score"], 96)
        self.assertEqual(batch2_rows[0]["metric_score"], 88)

    @patch("reporting.bqstore.time.sleep")
    def test_write_mode_load_fallback_and_validation(self, mock_sleep):
        with self.assertRaisesRegex(ValueError, "write_mode"):
            BigQueryReporter(
                {"gcp_project_id": "test-project", "write_mode": "invalid"},
                job_id="job-bad-mode",
                run_time=self.run_time,
            )

        load_reporter = BigQueryReporter(
            {
                "gcp_project_id": "test-project",
                "dataset_location": "EU",
                "chunk_size": 2,
                "write_mode": "load",
            },
            job_id="job-load",
            run_time=self.run_time,
        )
        self.assertEqual(load_reporter.write_mode, "load")
        self.assertEqual(self.reporter.write_mode, "streaming")

        mock_jobs = [MagicMock(), MagicMock(), MagicMock()]
        self.mock_client.load_table_from_dataframe.side_effect = [
            ServiceUnavailable("503 retry"),
            mock_jobs[0],
            mock_jobs[1],
            mock_jobs[2],
        ]
        # 3 rows with chunk_size=2 exercises multi-chunk loading, integer
        # rounding, and ±inf -> <NA> coercion on _SUMMARY_AND_SCORES_INT_COLS.
        summary_df = pd.DataFrame([
            {
                "metric_name": "goal_completion",
                "metric_score": "95.6",
                "correct_results_count": "N/A",
                "total_results_count": 2,
                "totalLatencyMs": "inf",
                "pass_rate": 0.5,
                "legacy_ratio": 10.0,
            },
            {
                "metric_name": "exact_match",
                "metric_score": float("inf"),
                "correct_results_count": float("-inf"),
                "total_results_count": 3,
                "totalLatencyMs": "-inf",
                "pass_rate": 0.25,
                "legacy_ratio": 20.5,
            },
            {
                "metric_name": "turn_count",
                "metric_score": "2.5",
                "correct_results_count": "1.0",
                "total_results_count": 4,
                "totalLatencyMs": 12.4,
                "pass_rate": 1.0,
                "legacy_ratio": float("nan"),
            },
        ])
        load_reporter.store(summary_df, STORETYPE.SUMMARY)
        load_reporter.store_run_stats(
            pd.DataFrame([{"scenario_id": "s1", "3p-score": 1.0}])
        )

        self.mock_client.insert_rows_json.assert_not_called()
        # Dataset is ensured once with configured location and exists_ok=True.
        self.mock_client.create_dataset.assert_called_once()
        created_ds = self.mock_client.create_dataset.call_args.args[0]
        self.assertEqual(created_ds.dataset_id, "evalbench")
        self.assertEqual(created_ds.location, "EU")
        self.assertTrue(
            self.mock_client.create_dataset.call_args.kwargs["exists_ok"]
        )

        # 1 transient failure + 2 summary chunks + 1 run_stats chunk = 4 calls.
        self.assertEqual(self.mock_client.load_table_from_dataframe.call_count, 4)
        self.assertEqual(mock_sleep.call_count, 1)
        for job in mock_jobs:
            job.result.assert_called_once()

        # Verify LoadJobConfig fields on the load calls.
        for call in self.mock_client.load_table_from_dataframe.call_args_list:
            job_config = call.kwargs["job_config"]
            self.assertTrue(job_config.autodetect)
            self.assertTrue(job_config.allow_quoted_newlines)
            self.assertEqual(
                job_config.schema_update_options,
                [
                    bigquery.SchemaUpdateOption.ALLOW_FIELD_ADDITION,
                    bigquery.SchemaUpdateOption.ALLOW_FIELD_RELAXATION,
                ],
            )
            self.assertEqual(
                job_config.write_disposition,
                bigquery.job.WriteDisposition.WRITE_APPEND,
            )

        chunk0 = self.mock_client.load_table_from_dataframe.call_args_list[1].args[0]
        chunk1 = self.mock_client.load_table_from_dataframe.call_args_list[2].args[0]
        self.assertEqual(len(chunk0), 2)
        self.assertEqual(len(chunk1), 1)
        self.assertEqual(chunk0["metric_score"].iloc[0], 96)
        self.assertTrue(pd.isna(chunk0["correct_results_count"].iloc[0]))
        self.assertEqual(chunk0["total_results_count"].iloc[0], 2)
        self.assertTrue(pd.isna(chunk0["totalLatencyMs"].iloc[0]))
        self.assertTrue(pd.isna(chunk0["metric_score"].iloc[1]))
        self.assertTrue(pd.isna(chunk0["correct_results_count"].iloc[1]))
        self.assertTrue(pd.isna(chunk0["totalLatencyMs"].iloc[1]))
        self.assertEqual(chunk0["pass_rate"].dtype, "float64")
        self.assertEqual(chunk0["legacy_ratio"].iloc[0], "10")
        self.assertEqual(chunk1["metric_score"].iloc[0], 2)
        self.assertEqual(chunk1["correct_results_count"].iloc[0], 1)
        self.assertEqual(chunk1["totalLatencyMs"].iloc[0], 12)
        self.assertTrue(pd.isna(chunk1["legacy_ratio"].iloc[0]))

        loaded_stats_call = self.mock_client.load_table_from_dataframe.call_args_list[3]
        self.assertEqual(
            loaded_stats_call.args[1], "test-project.evalbench.run_stats"
        )
        self.assertEqual(
            list(loaded_stats_call.args[0].columns), ["scenario_id", "_3p_score"]
        )

        # Retry exhaustion: 5 consecutive transient errors re-raise with backoff.
        self.mock_client.load_table_from_dataframe.reset_mock()
        mock_sleep.reset_mock()
        self.mock_client.load_table_from_dataframe.side_effect = (
            TooManyRequests("429 quota")
        )
        with self.assertRaises(TooManyRequests):
            load_reporter.store(
                pd.DataFrame([{"job_id": "j1"}]), STORETYPE.CONFIGS
            )
        self.assertEqual(self.mock_client.load_table_from_dataframe.call_count, 5)
        self.assertEqual(
            [c.args[0] for c in mock_sleep.call_args_list], [2, 4, 8, 16]
        )

    def test_coerce_json_value_recurses_into_record_and_repeated_struct(self):
        schema = [
            bigquery.SchemaField(
                "meta",
                "STRUCT",
                fields=[
                    bigquery.SchemaField("count", "INT64"),
                    bigquery.SchemaField("dt", "DATETIME"),
                    bigquery.SchemaField("day", "DATE"),
                    bigquery.SchemaField("payload", "JSON"),
                    bigquery.SchemaField("tags", "STRING", mode="REPEATED"),
                    bigquery.SchemaField("empty_int", "INT64"),
                ],
            ),
            bigquery.SchemaField(
                "items",
                "RECORD",
                mode="REPEATED",
                fields=[
                    bigquery.SchemaField("num", "INT64"),
                    bigquery.SchemaField("when", "DATETIME"),
                ],
            ),
        ]
        df = pd.DataFrame([
            {
                "meta": {
                    "COUNT": 42.0,
                    "dt": "2026-11-18T03:15:00-07:00",
                    "day": "2026-11-18T09:00:00",
                    "payload": {"k": 1},
                    "tags": ["a", None, "b"],
                    "empty_int": "  ",
                    "unknown_sub": 123,
                },
                "items": [
                    {"NUM": 7.0, "when": "2026-11-18 03:15:00"},
                    None,
                ],
            }
        ])
        rows = _dataframe_to_json_rows(df, schema, STORETYPE.EVALS)
        meta = rows[0]["meta"]
        self.assertEqual(meta["count"], 42)
        self.assertIsInstance(meta["count"], int)
        self.assertEqual(meta["dt"], "2026-11-18T10:15:00.000000")
        self.assertEqual(meta["day"], "2026-11-18")
        self.assertEqual(json.loads(meta["payload"]), {"k": 1})
        self.assertEqual(meta["tags"], ["a", "b"])
        self.assertNotIn("empty_int", meta)
        # Unknown subfield stays raw so BQ can report permanent missing field.
        self.assertEqual(meta["unknown_sub"], 123)
        self.assertEqual(
            rows[0]["items"],
            [{"num": 7, "when": "2026-11-18T03:15:00.000000"}],
        )

    def test_stringified_numbers_in_int64_columns(self):
        schema = [
            bigquery.SchemaField("metric_score", "INT64"),
            bigquery.SchemaField("other_int", "INT64"),
        ]
        big_int = 9007199254740993  # 2**53 + 1
        df = pd.DataFrame([
            {"metric_score": "95.6", "other_int": "95.6"},
            {"metric_score": "100.0", "other_int": f"{big_int}.0"},
            {"metric_score": "2.5", "other_int": str(big_int)},
            {"metric_score": "N/A", "other_int": "N/A"},
            {"metric_score": "NaN", "other_int": "inf"},
            {"metric_score": "1_000", "other_int": "1_000"},
            {"metric_score": "-0.0", "other_int": "1e99999999"},
        ])
        rows = _dataframe_to_json_rows(df, schema, STORETYPE.SUMMARY)
        self.assertEqual(rows[0]["metric_score"], 96)
        self.assertEqual(rows[0]["other_int"], "95.6")
        self.assertEqual(rows[1]["metric_score"], 100)
        self.assertEqual(rows[1]["other_int"], big_int)
        self.assertEqual(rows[2]["metric_score"], 2)
        self.assertEqual(rows[2]["other_int"], str(big_int))
        self.assertNotIn("metric_score", rows[3])
        self.assertEqual(rows[3]["other_int"], "N/A")
        self.assertNotIn("metric_score", rows[4])
        self.assertEqual(rows[4]["other_int"], "inf")
        self.assertNotIn("metric_score", rows[5])
        self.assertEqual(rows[5]["other_int"], "1_000")
        self.assertEqual(rows[6]["metric_score"], 0)
        self.assertEqual(rows[6]["other_int"], "1e99999999")

    @patch("reporting.bqstore.time.sleep")
    def test_schema_refresh_resplits_re_coerced_batch_by_byte_size(
        self, mock_sleep
    ):
        # Changing RECORD -> STRING escapes quotes, growing each row past half
        # of max_bytes so the combined 2-row batch must be re-split on retry.
        record_table = bigquery.Table(
            "test-project.evalbench.results",
            schema=[
                bigquery.SchemaField("id", "STRING"),
                bigquery.SchemaField(
                    "meta",
                    "RECORD",
                    fields=[
                        bigquery.SchemaField("a", "STRING"),
                        bigquery.SchemaField("b", "STRING"),
                    ],
                ),
            ],
        )
        string_table = bigquery.Table(
            "test-project.evalbench.results",
            schema=[
                bigquery.SchemaField("id", "STRING"),
                bigquery.SchemaField("meta", "STRING"),
            ],
        )
        self.mock_client.get_table.side_effect = [record_table, string_table]
        self.mock_client.insert_rows_json.side_effect = [
            NotFound("recreated"),
            [],
            [],
        ]
        df = pd.DataFrame([
            {"id": "r1", "meta": {"a": "x", "b": "y"}},
            {"id": "r2", "meta": {"a": "p", "b": "q"}},
        ])
        raw_pair = _dataframe_to_json_rows(df, record_table.schema, STORETYPE.EVALS)
        escaped_pair = _dataframe_to_json_rows(df, string_table.schema, STORETYPE.EVALS)
        raw_total = sum(_serialized_row_bytes(r) for r in raw_pair)
        escaped_total = sum(_serialized_row_bytes(r) for r in escaped_pair)
        self.assertGreater(escaped_total, raw_total)

        with patch("reporting.bqstore._MAX_STREAMING_REQUEST_BYTES", raw_total):
            self.reporter.store(df, STORETYPE.EVALS)

        calls = self.mock_client.insert_rows_json.call_args_list
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(calls[0].args[1]), 2)
        orig_ids = calls[0].kwargs["row_ids"]
        # Retried batch was split into 2 single-row requests keeping row_ids.
        self.assertEqual(len(calls[1].args[1]), 1)
        self.assertEqual(len(calls[2].args[1]), 1)
        self.assertEqual(calls[1].args[1][0]["id"], "r1")
        self.assertEqual(calls[2].args[1][0]["id"], "r2")
        self.assertEqual(calls[1].kwargs["row_ids"], [orig_ids[0]])
        self.assertEqual(calls[2].kwargs["row_ids"], [orig_ids[1]])

    @patch("reporting.bqstore.time.sleep")
    def test_queued_batch_resplits_by_byte_size_after_earlier_schema_change(
        self, mock_sleep
    ):
        # Batch 1 = [r0], queued batch 2 = [r1, r2] under RECORD schema.
        # After batch 1 hits NotFound and refreshes schema RECORD -> STRING,
        # re-coercing queued batch 2 grows [r1, r2] past max_bytes so it must
        # re-split into [r1] and [r2] before calling insert_rows_json.
        record_table = bigquery.Table(
            "test-project.evalbench.results",
            schema=[
                bigquery.SchemaField("id", "STRING"),
                bigquery.SchemaField(
                    "meta",
                    "RECORD",
                    fields=[
                        bigquery.SchemaField("a", "STRING"),
                        bigquery.SchemaField("b", "STRING"),
                    ],
                ),
            ],
        )
        string_table = bigquery.Table(
            "test-project.evalbench.results",
            schema=[
                bigquery.SchemaField("id", "STRING"),
                bigquery.SchemaField("meta", "STRING"),
            ],
        )
        self.mock_client.get_table.side_effect = [record_table, string_table]
        self.mock_client.insert_rows_json.side_effect = [
            NotFound("recreated"),
            [],
            [],
            [],
        ]
        df = pd.DataFrame([
            {"id": "r0-" + "z" * 40, "meta": {"a": "x", "b": "y"}},
            {"id": "r1", "meta": {"a": "x", "b": "y"}},
            {"id": "r2", "meta": {"a": "p", "b": "q"}},
        ])
        record_rows = _dataframe_to_json_rows(
            df, record_table.schema, STORETYPE.EVALS
        )
        string_rows = _dataframe_to_json_rows(
            df, string_table.schema, STORETYPE.EVALS
        )
        max_bytes = _serialized_row_bytes(record_rows[1]) + _serialized_row_bytes(
            record_rows[2]
        )
        self.assertGreater(
            _serialized_row_bytes(record_rows[0])
            + _serialized_row_bytes(record_rows[1]),
            max_bytes,
        )
        self.assertGreater(
            _serialized_row_bytes(string_rows[1])
            + _serialized_row_bytes(string_rows[2]),
            max_bytes,
        )

        with patch("reporting.bqstore._MAX_STREAMING_REQUEST_BYTES", max_bytes):
            self.reporter.store(df, STORETYPE.EVALS)

        calls = self.mock_client.insert_rows_json.call_args_list
        self.assertEqual(len(calls), 4)
        # Call 0 (NotFound) and Call 1 (retry) both sent [r0] with same row_id.
        self.assertEqual([r["id"] for r in calls[0].args[1]], [df["id"].iloc[0]])
        self.assertEqual([r["id"] for r in calls[1].args[1]], [df["id"].iloc[0]])
        self.assertEqual(
            calls[0].kwargs["row_ids"], calls[1].kwargs["row_ids"]
        )
        # Queued batch 2 ([r1, r2]) was re-coerced to STRING and re-split.
        self.assertEqual([r["id"] for r in calls[2].args[1]], ["r1"])
        self.assertEqual([r["id"] for r in calls[3].args[1]], ["r2"])
        self.assertIsInstance(calls[2].args[1][0]["meta"], str)
        self.assertIsInstance(calls[3].args[1][0]["meta"], str)
        for call in calls[1:]:
            self.assertLessEqual(
                sum(_serialized_row_bytes(r) for r in call.args[1]), max_bytes
            )

    @patch("reporting.bqstore.time.sleep")
    def test_no_such_field_schema_lag_resplits_re_coerced_batch_by_byte_size(
        self, mock_sleep
    ):
        record_table = bigquery.Table(
            "test-project.evalbench.results",
            schema=[
                bigquery.SchemaField("id", "STRING"),
                bigquery.SchemaField(
                    "meta",
                    "RECORD",
                    fields=[
                        bigquery.SchemaField("a", "STRING"),
                        bigquery.SchemaField("b", "STRING"),
                    ],
                ),
                bigquery.SchemaField("new_col", "STRING"),
            ],
        )
        string_table = bigquery.Table(
            "test-project.evalbench.results",
            schema=[
                bigquery.SchemaField("id", "STRING"),
                bigquery.SchemaField("meta", "STRING"),
                bigquery.SchemaField("new_col", "STRING"),
            ],
        )
        self.mock_client.get_table.side_effect = [record_table, string_table]
        self.mock_client.insert_rows_json.side_effect = [
            [
                {
                    "index": 0,
                    "errors": [{
                        "reason": "invalid",
                        "message": "no such field: new_col.",
                    }],
                },
                {
                    "index": 1,
                    "errors": [{"reason": "stopped", "message": ""}],
                },
            ],
            [],
            [],
        ]
        df = pd.DataFrame([
            {"id": "r1", "meta": {"a": "x", "b": "y"}, "new_col": "v1"},
            {"id": "r2", "meta": {"a": "p", "b": "q"}, "new_col": "v2"},
        ])
        raw_pair = _dataframe_to_json_rows(
            df, record_table.schema, STORETYPE.EVALS
        )
        escaped_pair = _dataframe_to_json_rows(
            df, string_table.schema, STORETYPE.EVALS
        )
        raw_total = sum(_serialized_row_bytes(r) for r in raw_pair)
        escaped_total = sum(_serialized_row_bytes(r) for r in escaped_pair)
        self.assertGreater(escaped_total, raw_total)

        with patch("reporting.bqstore._MAX_STREAMING_REQUEST_BYTES", raw_total):
            self.reporter.store(df, STORETYPE.EVALS)

        calls = self.mock_client.insert_rows_json.call_args_list
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(calls[0].args[1]), 2)
        orig_ids = calls[0].kwargs["row_ids"]
        self.assertEqual([r["id"] for r in calls[1].args[1]], ["r1"])
        self.assertEqual([r["id"] for r in calls[2].args[1]], ["r2"])
        self.assertEqual(calls[1].kwargs["row_ids"], [orig_ids[0]])
        self.assertEqual(calls[2].kwargs["row_ids"], [orig_ids[1]])
        self.assertIsInstance(calls[1].args[1][0]["meta"], str)
        self.assertIsInstance(calls[2].args[1][0]["meta"], str)

    def test_chunk_size_validation_and_max_rows_per_request_cap(self):
        for bad in (-1, 0, True, False, 1.5, "abc"):
            with self.assertRaises(ValueError, msg=f"chunk_size={bad!r}"):
                BigQueryReporter(
                    {"gcp_project_id": "test-project", "chunk_size": bad},
                    job_id="job-bad-chunk",
                    run_time=self.run_time,
                )
        with self.assertRaises(ValueError):
            list(_split_dataframe(pd.DataFrame([{"a": 1}]), -1))
        with self.assertRaises(ValueError):
            _split_aligned_batches([0], [{"a": 1}], ["id-0"], max_rows=0, max_bytes=1024)

        # Live _stream() caps per-request rows at _MAX_STREAMING_ROWS_PER_REQUEST
        # even when chunk_size is larger.
        large_chunk_reporter = BigQueryReporter(
            {"gcp_project_id": "test-project", "chunk_size": 10},
            job_id="job-cap",
            run_time=self.run_time,
        )
        table_obj = bigquery.Table(
            "test-project.evalbench.configs",
            schema=[bigquery.SchemaField("id", "STRING")],
        )
        self.mock_client.get_table.return_value = table_obj
        self.mock_client.insert_rows_json.return_value = []
        df = pd.DataFrame([{"id": str(i)} for i in range(5)])
        with patch("reporting.bqstore._MAX_STREAMING_ROWS_PER_REQUEST", 2):
            large_chunk_reporter.store(df, STORETYPE.CONFIGS)
        calls = self.mock_client.insert_rows_json.call_args_list
        self.assertEqual([len(c.args[1]) for c in calls], [2, 2, 1])
        self.assertEqual(
            [r["id"] for c in calls for r in c.args[1]],
            ["0", "1", "2", "3", "4"],
        )

    def test_skipped_oversized_row_error_message_scopes_to_table(self):
        table_obj = bigquery.Table(
            "test-project.evalbench.results",
            schema=[
                bigquery.SchemaField("id", "STRING"),
                bigquery.SchemaField("raw_json", "JSON"),
            ],
        )
        self.mock_client.get_table.return_value = table_obj
        df = pd.DataFrame([
            {"id": "big", "raw_json": json.dumps({"blob": "z" * 400})}
        ])
        with patch("reporting.bqstore._MAX_STREAMING_REQUEST_BYTES", 120):
            with self.assertRaisesRegex(
                RuntimeError, r"all other rows for this table were written"
            ):
                self.reporter.store(df, STORETYPE.EVALS)


if __name__ == "__main__":
    unittest.main()

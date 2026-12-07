import datetime
import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from eval_service import (
    EmptyEvalResultError,
    _build_reporters,
    _process_results,
    _should_fail_on_reporting_errors,
)
from reporting.report import STORETYPE


class BigQueryReporter(MagicMock):
    """Fake BigQuery reporter named for _store_reports diagnostics."""


class CsvReporter(MagicMock):
    """Fake CSV reporter named for _store_reports diagnostics."""


class TestEvalServiceProcessResultsReporting(unittest.TestCase):

    def _write_json_tempfile(self, payload) -> str:
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        return path

    def _basic_tempfiles(self) -> tuple[str, str]:
        results_tf = self._write_json_tempfile([
            {
                "id": "scenario-1",
                "prompt_id": "scenario-1",
                "generated_sql": "",
                "generated_error": None,
            }
        ])
        scores_tf = self._write_json_tempfile([
            {
                "id": "scenario-1",
                "prompt_id": "scenario-1",
                "comparator": "goal_completion",
                "score": 100,
                "generated_sql": "",
                "generated_error": None,
            }
        ])
        return results_tf, scores_tf

    def test_should_fail_on_reporting_errors_defaults_true_and_requires_summary(
        self,
    ):
        self.assertTrue(
            _should_fail_on_reporting_errors({}, has_summary=False)
        )
        self.assertTrue(
            _should_fail_on_reporting_errors({}, has_summary=True)
        )
        self.assertTrue(
            _should_fail_on_reporting_errors(
                {"ignore_reporting_errors": True}, has_summary=False
            )
        )
        self.assertFalse(
            _should_fail_on_reporting_errors(
                {"ignore_reporting_errors": True}, has_summary=True
            )
        )

    def test_reporter_failure_raises_by_default_after_flushing_all_tables_and_reporters(
        self,
    ):
        results_tf, scores_tf = self._basic_tempfiles()
        bq_reporter = BigQueryReporter()
        bq_reporter.store.side_effect = lambda df, st: (
            (_ for _ in ()).throw(RuntimeError("unshrinkable eval row"))
            if st == STORETYPE.EVALS
            else None
        )
        csv_reporter = CsvReporter()

        with self.assertRaisesRegex(RuntimeError, "unshrinkable eval row"):
            _process_results(
                reporters=[bq_reporter, csv_reporter],
                job_id="job-default-fail",
                run_time=datetime.datetime(2026, 11, 18, 3, 20, 0),
                results_tf=results_tf,
                scores_tf=scores_tf,
                multi_trial_scores_tf=None,
                config={
                    "orchestrator": "geminicli",
                    "scorers": {"goal_completion": {}},
                },
                model_config={"generator": "agy_cli"},
                db_configs=[],
            )

        # Even though EVALS failed on bq_reporter, CONFIGS/SCORES/SUMMARY still ran.
        self.assertEqual(
            [c.args[1] for c in bq_reporter.store.call_args_list],
            [
                STORETYPE.CONFIGS,
                STORETYPE.EVALS,
                STORETYPE.SCORES,
                STORETYPE.SUMMARY,
            ],
        )
        self.assertEqual(csv_reporter.store.call_count, 4)
        self.assertFalse(os.path.exists(results_tf))
        self.assertFalse(os.path.exists(scores_tf))

    def test_opt_in_best_effort_returns_summary_with_per_table_reporting_errors(
        self,
    ):
        results_tf, scores_tf = self._basic_tempfiles()
        bq_reporter = BigQueryReporter()
        bq_reporter.store.side_effect = RuntimeError(
            "403 Quota exceeded: load_job_per_table.long"
        )
        csv_reporter = CsvReporter()

        summary = _process_results(
            reporters=[bq_reporter, csv_reporter],
            job_id="job-abc",
            run_time=datetime.datetime(2026, 11, 18, 3, 20, 0),
            results_tf=results_tf,
            scores_tf=scores_tf,
            multi_trial_scores_tf=None,
            config={
                "orchestrator": "geminicli",
                "scorers": {"goal_completion": {}},
            },
            model_config={"generator": "agy_cli"},
            db_configs=[],
            fail_on_reporting_errors=False,
        )

        self.assertEqual(summary["total"], 1)
        self.assertEqual(summary["scores"]["goal_completion"], 1)
        self.assertEqual(csv_reporter.store.call_count, 4)
        self.assertEqual(
            [e["stage"] for e in summary["reporting_errors"]],
            ["configs", "evals", "scores", "summary"],
        )
        for entry in summary["reporting_errors"]:
            self.assertEqual(entry["reporter"], "BigQueryReporter")
            self.assertIn("load_job_per_table.long", entry["error"])
        self.assertFalse(os.path.exists(results_tf))
        self.assertFalse(os.path.exists(scores_tf))

    def test_single_table_failure_does_not_skip_remaining_tables_or_run_stats(
        self,
    ):
        results_tf, scores_tf = self._basic_tempfiles()
        bq_reporter = BigQueryReporter()
        bq_reporter.store.side_effect = lambda df, st: (
            (_ for _ in ()).throw(RuntimeError("row too large"))
            if st == STORETYPE.EVALS
            else None
        )
        mock_run_stats_df = MagicMock()

        with (
            patch(
                "eval_service.runstats.compute_run_stats",
                return_value=mock_run_stats_df,
            ) as mock_run_stats,
            patch(
                "eval_service.runstats.add_suite_stats",
                side_effect=lambda summary_df, *_: summary_df,
            ) as mock_add_suite_stats,
        ):
            summary = _process_results(
                reporters=[bq_reporter],
                job_id="job-table-iso",
                run_time=datetime.datetime(2026, 11, 18, 3, 20, 0),
                results_tf=results_tf,
                scores_tf=scores_tf,
                multi_trial_scores_tf=None,
                config={
                    "orchestrator": "geminicli",
                    "scorers": {"goal_completion": {}},
                },
                model_config={"generator": "agy_cli"},
                db_configs=[],
                expected_trials=3,
                fail_on_reporting_errors=False,
            )

        self.assertEqual(mock_run_stats.call_args.args[4], 3)
        self.assertIs(mock_add_suite_stats.call_args.args[2], mock_run_stats_df)
        self.assertEqual(bq_reporter.store.call_count, 4)
        bq_reporter.store_run_stats.assert_called_once_with(mock_run_stats_df)
        self.assertEqual(
            summary["reporting_errors"],
            [{
                "reporter": "BigQueryReporter",
                "stage": "evals",
                "error": "row too large",
            }],
        )

    def test_empty_results_still_unlinks_tempfiles_and_raises(self):
        results_tf = self._write_json_tempfile([])
        scores_tf = self._write_json_tempfile([])

        with self.assertRaises(EmptyEvalResultError):
            _process_results(
                reporters=[],
                job_id="job-empty",
                run_time=datetime.datetime(2026, 11, 18, 3, 20, 0),
                results_tf=results_tf,
                scores_tf=scores_tf,
                multi_trial_scores_tf=None,
                config={"scorers": {}},
                model_config={},
                db_configs=[],
            )

        self.assertFalse(os.path.exists(results_tf))
        self.assertFalse(os.path.exists(scores_tf))

    def test_unlink_oserror_does_not_skip_other_tempfiles_or_abort_reporting(
        self,
    ):
        results_tf, scores_tf = self._basic_tempfiles()
        multi_trial_tf = self._write_json_tempfile([])
        real_unlink = pathlib.Path.unlink

        def _flaky_unlink(path_obj, missing_ok=False):
            if str(path_obj) == results_tf:
                raise PermissionError("read-only temp file")
            return real_unlink(path_obj, missing_ok=missing_ok)

        try:
            csv_reporter = CsvReporter()
            with patch.object(pathlib.Path, "unlink", _flaky_unlink):
                summary = _process_results(
                    reporters=[csv_reporter],
                    job_id="job-unlink-err",
                    run_time=datetime.datetime(2026, 11, 18, 3, 20, 0),
                    results_tf=results_tf,
                    scores_tf=scores_tf,
                    multi_trial_scores_tf=multi_trial_tf,
                    config={
                        "orchestrator": "geminicli",
                        "scorers": {"goal_completion": {}},
                    },
                    model_config={"generator": "agy_cli"},
                    db_configs=[],
                )
            self.assertEqual(summary["total"], 1)
            self.assertEqual(csv_reporter.store.call_count, 4)
            self.assertFalse(os.path.exists(scores_tf))
            self.assertFalse(os.path.exists(multi_trial_tf))
        finally:
            if os.path.exists(results_tf):
                os.unlink(results_tf)

        # When try raises, an unlink OSError must not mask the original error.
        empty_res = self._write_json_tempfile([])
        empty_scores = self._write_json_tempfile([])

        def _flaky_unlink_empty(path_obj, missing_ok=False):
            if str(path_obj) == empty_res:
                raise PermissionError("read-only temp file")
            return real_unlink(path_obj, missing_ok=missing_ok)

        try:
            with patch.object(pathlib.Path, "unlink", _flaky_unlink_empty):
                with self.assertRaises(EmptyEvalResultError):
                    _process_results(
                        reporters=[],
                        job_id="job-unlink-mask",
                        run_time=datetime.datetime(2026, 11, 18, 3, 20, 0),
                        results_tf=empty_res,
                        scores_tf=empty_scores,
                        multi_trial_scores_tf=None,
                        config={"scorers": {}},
                        model_config={},
                        db_configs=[],
                    )
            self.assertFalse(os.path.exists(empty_scores))
        finally:
            if os.path.exists(empty_res):
                os.unlink(empty_res)

    @patch("eval_service.get_reporters")
    def test_reporter_init_failure_is_isolated_and_unlinks_tempfiles(
        self, mock_get_reporters
    ):
        results_tf, scores_tf = self._basic_tempfiles()
        csv_reporter = CsvReporter()

        def _get_reporters_side_effect(reporting_cfg, job_id, run_time):
            if "bigquery" in reporting_cfg:
                raise ValueError("GCP project ID not set")
            return [csv_reporter]

        mock_get_reporters.side_effect = _get_reporters_side_effect

        summary = _process_results(
            reporters=None,
            job_id="job-init-err",
            run_time=datetime.datetime(2026, 11, 18, 3, 20, 0),
            results_tf=results_tf,
            scores_tf=scores_tf,
            multi_trial_scores_tf=None,
            config={
                "orchestrator": "geminicli",
                "scorers": {"goal_completion": {}},
                "reporting": {"bigquery": {}, "csv": {"output_directory": "x"}},
            },
            model_config={"generator": "agy_cli"},
            db_configs=[],
            fail_on_reporting_errors=False,
        )

        self.assertEqual(summary["total"], 1)
        self.assertEqual(csv_reporter.store.call_count, 4)
        self.assertEqual(len(summary["reporting_errors"]), 1)
        self.assertEqual(summary["reporting_errors"][0]["reporter"], "bigquery")
        self.assertEqual(summary["reporting_errors"][0]["stage"], "init")
        self.assertIn("GCP project ID", summary["reporting_errors"][0]["error"])
        self.assertFalse(os.path.exists(results_tf))
        self.assertFalse(os.path.exists(scores_tf))

    @patch("eval_service.get_reporters")
    def test_partial_init_failure_raises_after_running_healthy_reporter(
        self, mock_get_reporters
    ):
        results_tf, scores_tf = self._basic_tempfiles()
        csv_reporter = CsvReporter()

        def _get_reporters_side_effect(reporting_cfg, job_id, run_time):
            if "bigquery" in reporting_cfg:
                raise ValueError("GCP project ID not set")
            return [csv_reporter]

        mock_get_reporters.side_effect = _get_reporters_side_effect

        with self.assertRaisesRegex(RuntimeError, "GCP project ID"):
            _process_results(
                reporters=None,
                job_id="job-partial-init-err",
                run_time=datetime.datetime(2026, 11, 18, 3, 20, 0),
                results_tf=results_tf,
                scores_tf=scores_tf,
                multi_trial_scores_tf=None,
                config={
                    "orchestrator": "geminicli",
                    "scorers": {"goal_completion": {}},
                    "reporting": {"bigquery": {}, "csv": {"output_directory": "x"}},
                },
                model_config={"generator": "agy_cli"},
                db_configs=[],
            )

        self.assertEqual(csv_reporter.store.call_count, 4)
        self.assertFalse(os.path.exists(results_tf))
        self.assertFalse(os.path.exists(scores_tf))

    def test_non_dict_reporting_config_records_error_and_fails_by_default(self):
        self.assertEqual(
            _build_reporters(None, "job-none", datetime.datetime.now()),
            ([], []),
        )
        self.assertEqual(
            _build_reporters({}, "job-empty", datetime.datetime.now()),
            ([], []),
        )
        for bad_cfg in (["bigquery"], [], "csv", 123):
            results_tf, scores_tf = self._basic_tempfiles()
            with self.assertRaisesRegex(RuntimeError, "expected a mapping"):
                _process_results(
                    reporters=None,
                    job_id="job-bad-cfg",
                    run_time=datetime.datetime(2026, 11, 18, 3, 20, 0),
                    results_tf=results_tf,
                    scores_tf=scores_tf,
                    multi_trial_scores_tf=None,
                    config={
                        "orchestrator": "geminicli",
                        "scorers": {"goal_completion": {}},
                        "reporting": bad_cfg,
                    },
                    model_config={"generator": "agy_cli"},
                    db_configs=[],
                )
            self.assertFalse(os.path.exists(results_tf))
            self.assertFalse(os.path.exists(scores_tf))

    def test_store_run_stats_failure_is_isolated_with_stage_label(self):
        results_tf, scores_tf = self._basic_tempfiles()
        failing_reporter = BigQueryReporter()
        failing_reporter.store_run_stats.side_effect = RuntimeError("disk full")
        healthy_reporter = CsvReporter()

        with (
            patch("eval_service.runstats.compute_run_stats") as mock_run_stats,
            patch(
                "eval_service.runstats.add_suite_stats",
                side_effect=lambda summary_df, *_: summary_df,
            ),
        ):
            mock_df = MagicMock()
            mock_run_stats.return_value = mock_df
            summary = _process_results(
                reporters=[failing_reporter, healthy_reporter],
                job_id="job-run-stats",
                run_time=datetime.datetime(2026, 11, 18, 3, 20, 0),
                results_tf=results_tf,
                scores_tf=scores_tf,
                multi_trial_scores_tf=None,
                config={
                    "orchestrator": "geminicli",
                    "scorers": {"goal_completion": {}},
                },
                model_config={"generator": "agy_cli"},
                db_configs=[],
                expected_trials=3,
                fail_on_reporting_errors=False,
            )

        failing_reporter.store_run_stats.assert_called_once_with(mock_df)
        healthy_reporter.store_run_stats.assert_called_once_with(mock_df)
        self.assertEqual(
            summary["reporting_errors"],
            [{
                "reporter": "BigQueryReporter",
                "stage": "run_stats",
                "error": "disk full",
            }],
        )

    def test_multi_trial_scores_and_latency_summary(self):
        results_tf = self._write_json_tempfile([
            {
                "id": "scenario-1",
                "prompt_id": "scenario-1",
                "generated_sql": "SELECT 1",
                "generated_error": None,
                "sql_generator_time": 1.5,
            }
        ])
        scores_tf = self._write_json_tempfile([
            {
                "id": "scenario-1",
                "prompt_id": "scenario-1",
                "comparator": "exact_match",
                "score": 100,
                "generated_sql": "SELECT 1",
                "generated_error": None,
            }
        ])
        multi_trial_tf = self._write_json_tempfile([
            {
                "id": "scenario-1",
                "prompt_id": "scenario-1",
                "comparator": "exact_match_consistency",
                "score": 100,
            }
        ])

        summary = _process_results(
            reporters=[],
            job_id="job-mt",
            run_time=datetime.datetime(2026, 11, 18, 3, 20, 0),
            results_tf=results_tf,
            scores_tf=scores_tf,
            multi_trial_scores_tf=multi_trial_tf,
            config={"scorers": {"exact_match": {}, "exact_match_consistency": {}}},
            model_config={"generator": "noop"},
            db_configs=[],
        )

        self.assertEqual(summary["scores"]["exact_match"], 1)
        self.assertEqual(summary["scores"]["exact_match_consistency"], 1)
        self.assertEqual(summary["generation_latency"], {"p50": 1.5, "p90": 1.5})
        self.assertNotIn("reporting_errors", summary)
        self.assertFalse(os.path.exists(results_tf))
        self.assertFalse(os.path.exists(scores_tf))
        self.assertFalse(os.path.exists(multi_trial_tf))


if __name__ == "__main__":
    unittest.main()

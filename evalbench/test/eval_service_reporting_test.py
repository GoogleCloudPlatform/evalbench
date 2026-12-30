import csv
import datetime
import json
import os
import pathlib
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import uuid

import grpc
import yaml

from eval_service import (
    EmptyEvalResultError,
    EvalServicer,
    ReportingConfigError,
    ReportingError,
    SessionManagerInterceptor,
    _build_reporters,
    _process_results,
    _should_fail_on_reporting_errors,
)
from evalproto import (
    eval_config_pb2,
    eval_connect_pb2,
    eval_request_pb2,
    eval_service_pb2_grpc,
)
from reporting.report import STORETYPE
from util import class_loader, get_SessionManager


def _write_json_tempfile(payload) -> str:
    fd, path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    return path


def _basic_tempfiles() -> tuple[str, str]:
    results_tf = _write_json_tempfile([
        {
            "id": "scenario-1",
            "prompt_id": "scenario-1",
            "generated_sql": "",
            "generated_error": None,
        }
    ])
    scores_tf = _write_json_tempfile([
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


async def _empty_stream():
    if False:
        yield None


class _FakeOrchestrator:
    """Minimal orchestrator stub returning real temp JSON files for RPC tests."""

    def __init__(self, job_id: str, *, multi_trial_scores_tf=None):
        self._job_id = job_id
        self._multi_trial_scores_tf = multi_trial_scores_tf

    def evaluate(self, dataset):
        return None

    def process(self):
        results_tf, scores_tf = _basic_tempfiles()
        run_time = datetime.datetime(2026, 11, 18, 3, 20, 0)
        return self._job_id, run_time, results_tf, scores_tf, self._multi_trial_scores_tf


class BigQueryReporter(MagicMock):
    """Fake BigQuery reporter named for _store_reports diagnostics."""


class CsvReporter(MagicMock):
    """Fake CSV reporter named for _store_reports diagnostics."""


class TestEvalServiceProcessResultsReporting(unittest.TestCase):

    def _write_json_tempfile(self, payload) -> str:
        return _write_json_tempfile(payload)

    def _basic_tempfiles(self) -> tuple[str, str]:
        return _basic_tempfiles()

    def test_should_fail_on_reporting_errors_defaults_true_and_requires_summary(
        self,
    ):
        self.assertTrue(
            _should_fail_on_reporting_errors({}, has_summary=False)
        )
        self.assertTrue(
            _should_fail_on_reporting_errors({}, has_summary=True)
        )
        with self.assertLogs("absl", level="WARNING") as logs:
            self.assertTrue(
                _should_fail_on_reporting_errors(
                    {"ignore_reporting_errors": True}, has_summary=False
                )
            )
        self.assertTrue(
            any("summary_in_response=true" in msg for msg in logs.output)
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

        with self.assertRaisesRegex(
            ReportingError, "unshrinkable eval row"
        ) as raised:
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
        self.assertNotIsInstance(raised.exception, ReportingConfigError)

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

        with self.assertRaisesRegex(
            ReportingError, "GCP project ID"
        ) as raised:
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
        self.assertNotIsInstance(raised.exception, ReportingConfigError)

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
            with self.assertRaisesRegex(
                ReportingConfigError, "expected a mapping"
            ):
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

        results_tf, scores_tf = self._basic_tempfiles()
        summary = _process_results(
            reporters=None,
            job_id="job-bad-cfg-opt-in",
            run_time=datetime.datetime(2026, 11, 18, 3, 20, 0),
            results_tf=results_tf,
            scores_tf=scores_tf,
            multi_trial_scores_tf=None,
            config={
                "orchestrator": "geminicli",
                "scorers": {"goal_completion": {}},
                "reporting": ["bigquery"],
            },
            model_config={"generator": "agy_cli"},
            db_configs=[],
            fail_on_reporting_errors=False,
        )
        self.assertEqual(summary["total"], 1)
        self.assertEqual(summary["scores"]["goal_completion"], 1)
        self.assertEqual(
            summary["reporting_errors"],
            [{
                "reporter": "reporting",
                "stage": "config",
                "error": "Invalid 'reporting' config: expected a mapping, got list",
            }],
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


class TestEvalServiceRpcReporting(unittest.IsolatedAsyncioTestCase):
    """End-to-end gRPC reporting error tests across Eval, Interact, and AgentInteract."""

    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        session_root = os.path.join(self.tmp, "sessions")
        for module in ("util.sessionmgr", "util.config", "eval_service"):
            self.enterContext(patch(f"{module}.SESSION_RESOURCES_PATH", session_root))
        self._models = {}
        for name, generator in (
            ("eval", "agy_cli"),
            ("noop", "noop_agent"),
            ("interact", "grpc_proxy"),
            ("agent", "agent_grpc_proxy"),
        ):
            self._models[f"{name}_model.yaml"] = f"generator: {generator}\n".encode()

        self.server = grpc.aio.server(
            interceptors=[SessionManagerInterceptor("SessionManagerInterceptor")]
        )
        eval_service_pb2_grpc.add_EvalServiceServicer_to_server(
            EvalServicer(), self.server
        )
        port = self.server.add_insecure_port("127.0.0.1:0")
        await self.server.start()
        self.channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
        self.stub = eval_service_pb2_grpc.EvalServiceStub(self.channel)

    async def asyncTearDown(self):
        await self.channel.close()
        await self.server.stop(grace=0)

    def _new_metadata(self):
        session_id = uuid.uuid4().hex
        self.addCleanup(get_SessionManager().delete_session, session_id)
        return [("client-rpc-id", session_id)]

    async def _configure(self, metadata, config, *, bidirectional: bool = False):
        if bidirectional:
            conn_resp = await self.stub.Connect(
                eval_connect_pb2.EvalConnectRequest(bidirectional_stream=True),
                metadata=metadata,
            )
            self.assertEqual(conn_resp.response, "ack")
        cfg_resp = await self.stub.EvalConfig(
            eval_config_pb2.EvalConfigRequest(
                yaml_config=yaml.safe_dump(config).encode("utf-8"),
                resources=[eval_config_pb2.Google3Resources(
                    address=config["model_config"],
                    content=self._models[config["model_config"]],
                )],
            ),
            metadata=metadata,
        )
        self.assertEqual(cfg_resp.response, "ack")

    def _failing_bq_and_healthy_csv(self):
        bq_reporter = BigQueryReporter()
        bq_reporter.store.side_effect = RuntimeError("403 Quota exceeded")
        csv_reporter = CsvReporter()

        def _fake_get_reporters(reporting_cfg, job_id, run_time):
            if "bigquery" in reporting_cfg:
                return [bq_reporter]
            if "csv" in reporting_cfg:
                return [csv_reporter]
            return []

        return bq_reporter, csv_reporter, _fake_get_reporters

    async def test_agent_reset_failure_reports_finished_trials_then_fails_eval(self):
        request = eval_request_pb2.EvalInputRequest(
            id=1, payload=json.dumps({"id": "a", "starting_prompt": "hello"}))
        for orchestrator, summary in (("agent", True), ("geminicli", False)):
            with self.subTest(orchestrator=orchestrator, summary=summary):
                metadata = self._new_metadata()
                output = pathlib.Path(self.tmp, orchestrator)
                await self._configure(metadata, {
                    "orchestrator": orchestrator,
                    "num_trials": 5,
                    "model_config": "noop_model.yaml",
                    "simulated_user_model_config": "noop_model.yaml",
                    "scorers": {"turn_count": {}},
                    "reporting": {"csv": {"output_directory": str(output)}},
                    "summary_in_response": summary,
                })
                with (
                    patch("evaluator.agentevaluator.TrialSnapshot.restore",
                          side_effect=[None, OSError("disk full: /private/path")]),
                    self.assertRaises(grpc.aio.AioRpcError) as raised,
                ):
                    await self.stub.Eval(iter([request]), metadata=metadata)

                job, = output.iterdir()
                self.assertEqual(raised.exception.code(), grpc.StatusCode.INTERNAL)
                self.assertEqual(
                    raised.exception.details(),
                    f"Job {job.name} is incomplete. The workspace reset failed "
                    "before trial 3 of 5. The remaining trials did not run.")
                for name, key in (("evals.csv", "eval_id"), ("scores.csv", "id")):
                    with (job / name).open(encoding="utf-8") as f:
                        self.assertEqual([row[key] for row in csv.DictReader(f)],
                                         ["a_trial_0", "a_trial_1"])
                with (job / "run_stats.csv").open(encoding="utf-8") as f:
                    stats, = csv.DictReader(f)
                self.assertEqual(stats["scored_trials"], "2")
                self.assertEqual(stats["unscored_trials"], "3")
                self.assertEqual(stats["status"], "ERROR")

    async def test_eval_rpc_default_reporting_failure_returns_internal(self):
        for summary_in_response in (False, True):
            with self.subTest(summary_in_response=summary_in_response):
                metadata = self._new_metadata()
                _, csv_reporter, fake_get_reporters = (
                    self._failing_bq_and_healthy_csv()
                )
                config = {
                    "orchestrator": "geminicli",
                    "model_config": "eval_model.yaml",
                    "scorers": {"goal_completion": {}},
                    "summary_in_response": summary_in_response,
                    "reporting": {
                        "bigquery": {},
                        "csv": {"output_directory": self.tmp},
                    },
                }
                await self._configure(metadata, config)

                with (
                    patch(
                        "eval_service.get_orchestrator",
                        return_value=_FakeOrchestrator("job-rpc-eval-fail"),
                    ),
                    patch(
                        "eval_service.get_reporters",
                        side_effect=fake_get_reporters,
                    ),
                ):
                    with self.assertRaises(grpc.aio.AioRpcError) as raised:
                        await self.stub.Eval(_empty_stream(), metadata=metadata)

                self.assertEqual(
                    raised.exception.code(), grpc.StatusCode.INTERNAL
                )
                self.assertIn("403 Quota exceeded", raised.exception.details())
                self.assertEqual(csv_reporter.store.call_count, 4)

    async def test_eval_rpc_ignore_reporting_errors_requires_summary_in_response(
        self,
    ):
        # Without summary_in_response, ignore_reporting_errors cannot surface
        # reporting_errors and still fails with terminal INTERNAL.
        metadata_no_summary = self._new_metadata()
        _, csv_no_summary, fake_get_reporters_1 = (
            self._failing_bq_and_healthy_csv()
        )
        await self._configure(
            metadata_no_summary,
            {
                "orchestrator": "geminicli",
                "model_config": "eval_model.yaml",
                "scorers": {"goal_completion": {}},
                "ignore_reporting_errors": True,
                "reporting": {
                    "bigquery": {},
                    "csv": {"output_directory": self.tmp},
                },
            },
        )
        with (
            patch(
                "eval_service.get_orchestrator",
                return_value=_FakeOrchestrator("job-rpc-no-summary"),
            ),
            patch(
                "eval_service.get_reporters",
                side_effect=fake_get_reporters_1,
            ),
        ):
            with self.assertRaises(grpc.aio.AioRpcError) as raised:
                await self.stub.Eval(
                    _empty_stream(), metadata=metadata_no_summary
                )
        self.assertEqual(raised.exception.code(), grpc.StatusCode.INTERNAL)
        self.assertEqual(csv_no_summary.store.call_count, 4)

        # With summary_in_response=True, ignore_reporting_errors returns OK
        # with reporting_errors embedded in the JSON summary.
        metadata_with_summary = self._new_metadata()
        _, csv_with_summary, fake_get_reporters_2 = (
            self._failing_bq_and_healthy_csv()
        )
        await self._configure(
            metadata_with_summary,
            {
                "orchestrator": "geminicli",
                "model_config": "eval_model.yaml",
                "scorers": {"goal_completion": {}},
                "summary_in_response": True,
                "ignore_reporting_errors": True,
                "reporting": {
                    "bigquery": {},
                    "csv": {"output_directory": self.tmp},
                },
            },
        )
        with (
            patch(
                "eval_service.get_orchestrator",
                return_value=_FakeOrchestrator("job-rpc-opt-in"),
            ),
            patch(
                "eval_service.get_reporters",
                side_effect=fake_get_reporters_2,
            ),
        ):
            resp = await self.stub.Eval(
                _empty_stream(), metadata=metadata_with_summary
            )
        payload = json.loads(resp.response)
        self.assertEqual(payload["job_id"], "job-rpc-opt-in")
        self.assertEqual(payload["summary"]["total"], 1)
        self.assertEqual(
            [e["stage"] for e in payload["summary"]["reporting_errors"]],
            ["configs", "evals", "scores", "summary"],
        )
        self.assertEqual(csv_with_summary.store.call_count, 4)

    async def test_eval_rpc_malformed_reporting_config_returns_invalid_argument(
        self,
    ):
        metadata = self._new_metadata()
        await self._configure(
            metadata,
            {
                "orchestrator": "geminicli",
                "model_config": "eval_model.yaml",
                "scorers": {"goal_completion": {}},
                "reporting": ["bigquery"],
            },
        )
        with patch(
            "eval_service.get_orchestrator",
            return_value=_FakeOrchestrator("job-rpc-bad-cfg"),
        ):
            with self.assertRaises(grpc.aio.AioRpcError) as raised:
                await self.stub.Eval(_empty_stream(), metadata=metadata)

        self.assertEqual(
            raised.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
        )
        self.assertIn("expected a mapping", raised.exception.details())

    async def test_interactive_rpcs_reject_disallowed_custom_classes(self):
        for rpc, name, stage in (
            (self.stub.Interact, "interact", "construction"),
            (self.stub.Interact, "interact", "evaluation"),
            (self.stub.AgentInteract, "agent", "construction"),
            (self.stub.AgentInteract, "agent", "evaluation"),
        ):
            with self.subTest(orchestrator=name, stage=stage):
                metadata = self._new_metadata()
                await self._configure(
                    metadata,
                    {"orchestrator": name, "model_config": f"{name}_model.yaml"},
                    bidirectional=True,
                )
                error = class_loader.CustomClassNotPermittedError("Class not permitted")
                with patch("eval_service.get_orchestrator") as factory:
                    if stage == "construction":
                        factory.side_effect = error
                    else:
                        factory.return_value.evaluate.side_effect = error
                    call = rpc(_empty_stream(), metadata=metadata, timeout=10)
                    with self.assertRaises(grpc.aio.AioRpcError) as raised:
                        await call.read()
                self.assertEqual(raised.exception.code(), grpc.StatusCode.PERMISSION_DENIED)
                self.assertEqual(raised.exception.details(), str(error))
                factory.return_value.process.assert_not_called()

    async def test_agent_interact_empty_run_returns_failed_precondition(self):
        metadata = self._new_metadata()
        await self._configure(
            metadata, {"orchestrator": "agent", "model_config": "agent_model.yaml"},
            bidirectional=True,
        )
        with patch("eval_service.get_orchestrator") as factory:
            factory.return_value.process.return_value = ("job-empty", datetime.datetime.now(), None, None, None)
            call = self.stub.AgentInteract(_empty_stream(), metadata=metadata, timeout=10)
            with self.assertRaises(grpc.aio.AioRpcError) as raised:
                await call.read()
        self.assertEqual(raised.exception.code(), grpc.StatusCode.FAILED_PRECONDITION)

    async def test_interact_empty_run_returns_failed_precondition(self):
        for name in ("interact", "dataagent"):
            with self.subTest(orchestrator=name):
                metadata = self._new_metadata()
                await self._configure(
                    metadata,
                    {"orchestrator": name, "model_config": "interact_model.yaml"},
                    bidirectional=True,
                )
                call = self.stub.Interact(_empty_stream(), metadata=metadata, timeout=10)
                with self.assertRaises(grpc.aio.AioRpcError) as raised:
                    await call.read()
                self.assertEqual(raised.exception.code(), grpc.StatusCode.FAILED_PRECONDITION)

    async def test_interact_includes_and_removes_multi_trial_scores(self):
        metadata = self._new_metadata()
        await self._configure(
            metadata,
            {
                "orchestrator": "interact",
                "model_config": "interact_model.yaml",
                "scorers": {"goal_completion": {}, "exact_match_consistency": {}},
            },
            bidirectional=True,
        )
        path = _write_json_tempfile([{
            "id": "scenario-1", "prompt_id": "scenario-1",
            "comparator": "exact_match_consistency", "score": 100,
        }])
        self.addCleanup(pathlib.Path(path).unlink, missing_ok=True)
        orchestrator = _FakeOrchestrator("job-multi", multi_trial_scores_tf=path)
        with patch("eval_service.get_orchestrator", return_value=orchestrator):
            messages = [msg async for msg in self.stub.Interact(
                _empty_stream(), metadata=metadata, timeout=10)]
        self.assertEqual(len(messages), 1)
        scores = json.loads(messages[0].payload)["summary"]["scores"]
        self.assertEqual(scores["goal_completion"], 1)
        self.assertEqual(scores["exact_match_consistency"], 1)
        self.assertFalse(os.path.exists(path))

    async def test_interact_worker_failure_skips_reporting(self):
        metadata = self._new_metadata()
        await self._configure(
            metadata,
            {"orchestrator": "interact", "model_config": "interact_model.yaml"},
            bidirectional=True,
        )
        orchestrator = MagicMock()
        orchestrator.evaluate.side_effect = EOFError("worker diagnostic")
        with patch("eval_service.get_orchestrator", return_value=orchestrator):
            call = self.stub.Interact(_empty_stream(), metadata=metadata, timeout=10)
            with self.assertRaises(grpc.aio.AioRpcError) as raised:
                await call.read()
        self.assertEqual(raised.exception.code(), grpc.StatusCode.INTERNAL)
        self.assertNotIn("worker diagnostic", raised.exception.details())
        orchestrator.process.assert_not_called()

    async def test_interact_rpc_reporting_codes_and_opt_in_summary(self):
        # 1. Default failure -> terminal INTERNAL + healthy CSV still flushed.
        metadata_fail = self._new_metadata()
        _, csv_fail, fake_get_reporters_1 = self._failing_bq_and_healthy_csv()
        await self._configure(
            metadata_fail,
            {
                "orchestrator": "interact",
                "model_config": "interact_model.yaml",
                "scorers": {"goal_completion": {}},
                "reporting": {
                    "bigquery": {},
                    "csv": {"output_directory": self.tmp},
                },
            },
            bidirectional=True,
        )
        with (
            patch(
                "eval_service.get_orchestrator",
                return_value=_FakeOrchestrator("job-interact-fail"),
            ),
            patch(
                "eval_service.get_reporters",
                side_effect=fake_get_reporters_1,
            ),
        ):
            call = self.stub.Interact(_empty_stream(), metadata=metadata_fail)
            with self.assertRaises(grpc.aio.AioRpcError) as raised:
                async for _ in call:
                    pass
        self.assertEqual(raised.exception.code(), grpc.StatusCode.INTERNAL)
        self.assertIn("403 Quota exceeded", raised.exception.details())
        self.assertEqual(csv_fail.store.call_count, 4)

        # 2. Malformed reporting config -> terminal INVALID_ARGUMENT.
        metadata_bad = self._new_metadata()
        await self._configure(
            metadata_bad,
            {
                "orchestrator": "interact",
                "model_config": "interact_model.yaml",
                "scorers": {"goal_completion": {}},
                "reporting": ["bigquery"],
            },
            bidirectional=True,
        )
        with patch(
            "eval_service.get_orchestrator",
            return_value=_FakeOrchestrator("job-interact-bad"),
        ):
            call = self.stub.Interact(_empty_stream(), metadata=metadata_bad)
            with self.assertRaises(grpc.aio.AioRpcError) as raised:
                async for _ in call:
                    pass
        self.assertEqual(
            raised.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
        )
        self.assertIn("expected a mapping", raised.exception.details())

        # 3. Opt-in ignore_reporting_errors -> final summary message with errors.
        metadata_opt_in = self._new_metadata()
        _, csv_opt_in, fake_get_reporters_2 = self._failing_bq_and_healthy_csv()
        await self._configure(
            metadata_opt_in,
            {
                "orchestrator": "interact",
                "model_config": "interact_model.yaml",
                "scorers": {"goal_completion": {}},
                "ignore_reporting_errors": True,
                "reporting": {
                    "bigquery": {},
                    "csv": {"output_directory": self.tmp},
                },
            },
            bidirectional=True,
        )
        with (
            patch(
                "eval_service.get_orchestrator",
                return_value=_FakeOrchestrator("job-interact-opt-in"),
            ),
            patch(
                "eval_service.get_reporters",
                side_effect=fake_get_reporters_2,
            ),
        ):
            messages = [
                msg
                async for msg in self.stub.Interact(
                    _empty_stream(), metadata=metadata_opt_in
                )
            ]
        self.assertEqual(len(messages), 1)
        payload = json.loads(messages[0].payload)
        self.assertEqual(payload["job_id"], "job-interact-opt-in")
        self.assertEqual(
            [e["stage"] for e in payload["summary"]["reporting_errors"]],
            ["configs", "evals", "scores", "summary"],
        )
        self.assertEqual(csv_opt_in.store.call_count, 4)

    async def test_agent_interact_rpc_reporting_codes_and_opt_in_summary(self):
        # 1. Default failure -> terminal INTERNAL + healthy CSV still flushed.
        metadata_fail = self._new_metadata()
        _, csv_fail, fake_get_reporters_1 = self._failing_bq_and_healthy_csv()
        await self._configure(
            metadata_fail,
            {
                "orchestrator": "agent",
                "model_config": "agent_model.yaml",
                "scorers": {"goal_completion": {}},
                "reporting": {
                    "bigquery": {},
                    "csv": {"output_directory": self.tmp},
                },
            },
            bidirectional=True,
        )
        with (
            patch(
                "eval_service.get_orchestrator",
                return_value=_FakeOrchestrator("job-agent-fail"),
            ),
            patch(
                "eval_service.get_reporters",
                side_effect=fake_get_reporters_1,
            ),
        ):
            call = self.stub.AgentInteract(
                _empty_stream(), metadata=metadata_fail
            )
            with self.assertRaises(grpc.aio.AioRpcError) as raised:
                async for _ in call:
                    pass
        self.assertEqual(raised.exception.code(), grpc.StatusCode.INTERNAL)
        self.assertIn("403 Quota exceeded", raised.exception.details())
        self.assertEqual(csv_fail.store.call_count, 4)

        # 2. Malformed reporting config -> terminal INVALID_ARGUMENT.
        metadata_bad = self._new_metadata()
        await self._configure(
            metadata_bad,
            {
                "orchestrator": "agent",
                "model_config": "agent_model.yaml",
                "scorers": {"goal_completion": {}},
                "reporting": ["bigquery"],
            },
            bidirectional=True,
        )
        with patch(
            "eval_service.get_orchestrator",
            return_value=_FakeOrchestrator("job-agent-bad"),
        ):
            call = self.stub.AgentInteract(
                _empty_stream(), metadata=metadata_bad
            )
            with self.assertRaises(grpc.aio.AioRpcError) as raised:
                async for _ in call:
                    pass
        self.assertEqual(
            raised.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
        )
        self.assertIn("expected a mapping", raised.exception.details())

        # 3. Opt-in ignore_reporting_errors -> final summary message with errors.
        metadata_opt_in = self._new_metadata()
        _, csv_opt_in, fake_get_reporters_2 = self._failing_bq_and_healthy_csv()
        await self._configure(
            metadata_opt_in,
            {
                "orchestrator": "agent",
                "model_config": "agent_model.yaml",
                "scorers": {"goal_completion": {}},
                "ignore_reporting_errors": True,
                "reporting": {
                    "bigquery": {},
                    "csv": {"output_directory": self.tmp},
                },
            },
            bidirectional=True,
        )
        with (
            patch(
                "eval_service.get_orchestrator",
                return_value=_FakeOrchestrator("job-agent-opt-in"),
            ),
            patch(
                "eval_service.get_reporters",
                side_effect=fake_get_reporters_2,
            ),
        ):
            messages = [
                msg
                async for msg in self.stub.AgentInteract(
                    _empty_stream(), metadata=metadata_opt_in
                )
            ]
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].correlation_id, "final_summary")
        self.assertEqual(
            messages[0].session_summary.job_id, "job-agent-opt-in"
        )
        summary = json.loads(messages[0].session_summary.summary_json)
        self.assertEqual(
            [e["stage"] for e in summary["reporting_errors"]],
            ["configs", "evals", "scores", "summary"],
        )
        self.assertEqual(csv_opt_in.store.call_count, 4)


if __name__ == "__main__":
    unittest.main()

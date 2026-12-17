import sys
import os
import unittest
from unittest.mock import call, patch, MagicMock

# Under PYTHONPATH=evalbench, evalbench.py is evaluated as the module "evalbench.evalbench"
# or just "evalbench" if we point to it directly. The most reliable way is:
from evalbench.evalbench import eval as evalbench_eval, run_suite, main


class TestEvalbench(unittest.TestCase):

    @patch('evalbench.evalbench.get_orchestrator')
    @patch('evalbench.evalbench.load_yaml_config')
    @patch('evalbench.evalbench.load_dataset_from_json')
    @patch('evalbench.evalbench.set_session_configs')
    @patch('evalbench.evalbench.load_session_configs')
    @patch('evalbench.evalbench.get_reporters')
    def test_eval_success(self, mock_get_reporters, mock_load_session, mock_set_session, mock_load_dataset, mock_load_yaml, mock_get_orch):
        mock_load_yaml.return_value = {"dummy": "config"}

        def mock_set_session_fn(session, parsed_config):
            session["dataset_config"] = "fake_ds.json"
        mock_set_session.side_effect = mock_set_session_fn

        mock_load_session.return_value = ({}, [{}], {}, {})

        mock_evaluator = MagicMock()
        mock_evaluator.incomplete_reason = None
        mock_evaluator.process.return_value = ("job123", "10s", None, None, None)
        mock_get_orch.return_value = mock_evaluator

        success = evalbench_eval("fake_config.yaml")

        self.assertTrue(success)
        mock_evaluator.evaluate.assert_called_once()
        mock_evaluator.process.assert_called_once()

    @patch('evalbench.evalbench.get_orchestrator')
    @patch('evalbench.evalbench.load_yaml_config')
    @patch('evalbench.evalbench.load_dataset_from_json')
    @patch('evalbench.evalbench.set_session_configs')
    @patch('evalbench.evalbench.load_session_configs')
    @patch('evalbench.evalbench.get_reporters')
    def test_eval_fails_if_the_job_is_incomplete(self, mock_get_reporters, mock_load_session, mock_set_session, mock_load_dataset, mock_load_yaml, mock_get_orch):
        """A job that stops before all trials ran stores its results and fails."""
        mock_load_yaml.return_value = {"dummy": "config"}

        def mock_set_session_fn(session, parsed_config):
            session["dataset_config"] = "fake_ds.json"
        mock_set_session.side_effect = mock_set_session_fn

        mock_load_session.return_value = ({}, [{}], {}, {})

        mock_evaluator = MagicMock()
        mock_evaluator.process.return_value = ("job123", "10s", None, None, None)
        mock_evaluator.incomplete_reason = "The reset before trial 1 failed."
        mock_get_orch.return_value = mock_evaluator

        success = evalbench_eval("fake_config.yaml")

        self.assertFalse(success)
        mock_evaluator.process.assert_called_once()

    @patch('evalbench.evalbench.get_orchestrator')
    @patch('evalbench.evalbench.load_yaml_config')
    def test_eval_error(self, mock_load_yaml, mock_get_orch):
        mock_load_yaml.side_effect = Exception("Config parse error")
        success = evalbench_eval("fake_config.yaml")
        self.assertFalse(success)

    @patch('evalbench.evalbench.eval')
    @patch('yaml.safe_load')
    @patch('builtins.open', new_callable=unittest.mock.mock_open)
    def test_run_suite_success(self, mock_open, mock_yaml_load, mock_eval):
        mock_yaml_load.return_value = {
            "name": "Test Suite",
            "runs": [
                {"name": "Run 1", "config_path": "path1.yaml"},
                {"name": "Run 2", "config_path": "path2.yaml"}
            ]
        }
        mock_eval.side_effect = [True, True]

        success = run_suite("suite.yaml")

        self.assertTrue(success)
        self.assertEqual(mock_eval.call_count, 2)
        mock_eval.assert_any_call("path1.yaml")
        mock_eval.assert_any_call("path2.yaml")

    @patch('evalbench.evalbench.eval')
    @patch('yaml.safe_load')
    @patch('builtins.open', new_callable=unittest.mock.mock_open)
    def test_run_suite_failure(self, mock_open, mock_yaml_load, mock_eval):
        mock_yaml_load.return_value = {
            "name": "Test Suite",
            "runs": [
                {"name": "Run 1", "config_path": "path1.yaml"},
                {"name": "Run 2", "config_path": "path2.yaml"}
            ]
        }
        mock_eval.side_effect = [True, False]

        success = run_suite("suite.yaml")

        self.assertFalse(success)

    @patch('evalbench.evalbench.run_script')
    @patch('os.path.exists')
    @patch('evalbench.evalbench.get_orchestrator')
    @patch('evalbench.evalbench.load_yaml_config')
    @patch('evalbench.evalbench.load_dataset_from_json')
    @patch('evalbench.evalbench.set_session_configs')
    @patch('evalbench.evalbench.load_session_configs')
    @patch('evalbench.evalbench.get_reporters')
    def test_eval_teardown_on_success(self, mock_get_reporters, mock_load_session, mock_set_session, mock_load_dataset, mock_load_yaml, mock_get_orch, mock_exists, mock_run_script):
        mock_load_yaml.return_value = {"dummy": "config"}

        def mock_set_session_fn(session, parsed_config):
            session["dataset_config"] = "fake_ds.json"
        mock_set_session.side_effect = mock_set_session_fn

        mock_load_session.return_value = ({"tear_down_script": "teardown.sh"}, [{}], {}, {})

        mock_evaluator = MagicMock()
        mock_evaluator.incomplete_reason = None
        mock_evaluator.job_id = "job123"
        mock_evaluator.process.return_value = ("job123", "10s", None, None, None)
        mock_get_orch.return_value = mock_evaluator

        mock_exists.return_value = True

        success = evalbench_eval("fake_config.yaml")

        self.assertTrue(success)
        mock_run_script.assert_called_once_with("teardown.sh", os.path.abspath("results/job123"), "teardown", timeout_seconds=None)

    @patch('evalbench.evalbench.run_script')
    @patch('os.path.exists')
    @patch('evalbench.evalbench.get_orchestrator')
    @patch('evalbench.evalbench.load_yaml_config')
    @patch('evalbench.evalbench.load_dataset_from_json')
    @patch('evalbench.evalbench.set_session_configs')
    @patch('evalbench.evalbench.load_session_configs')
    @patch('evalbench.evalbench.get_reporters')
    def test_eval_forwards_configured_script_timeout(
            self, mock_get_reporters, mock_load_session, mock_set_session,
            mock_load_dataset, mock_load_yaml, mock_get_orch, mock_exists,
            mock_run_script):
        mock_load_yaml.return_value = {"dummy": "config"}

        def mock_set_session_fn(session, parsed_config):
            session["dataset_config"] = "fake_ds.json"
        mock_set_session.side_effect = mock_set_session_fn

        mock_load_session.return_value = (
            {
                "set_up_script": "setup.sh",
                "tear_down_script": "teardown.sh",
                "script_timeout": "5m",
            },
            [{}],
            {},
            {},
        )

        mock_evaluator = MagicMock()
        mock_evaluator.incomplete_reason = None
        mock_evaluator.job_id = "job123"
        mock_evaluator.process.return_value = ("job123", "10s", None, None, None)
        mock_get_orch.return_value = mock_evaluator
        mock_exists.return_value = True

        success = evalbench_eval("fake_config.yaml")

        self.assertTrue(success)
        expected_dir = os.path.abspath("results/job123")
        self.assertEqual(
            mock_run_script.call_args_list,
            [
                call(
                    "setup.sh", expected_dir, "setup",
                    env_updates=None, timeout_seconds=300.0,
                ),
                call(
                    "teardown.sh", expected_dir, "teardown",
                    timeout_seconds=300.0,
                ),
            ],
        )

    @patch('evalbench.evalbench.run_script')
    @patch('os.path.exists')
    @patch('evalbench.evalbench.get_orchestrator')
    @patch('evalbench.evalbench.load_yaml_config')
    @patch('evalbench.evalbench.load_dataset_from_json')
    @patch('evalbench.evalbench.set_session_configs')
    @patch('evalbench.evalbench.load_session_configs')
    def test_eval_invalid_script_timeout_runs_neither_script(
            self, mock_load_session, mock_set_session, mock_load_dataset,
            mock_load_yaml, mock_get_orch, mock_exists, mock_run_script):
        mock_load_yaml.return_value = {"dummy": "config"}

        def mock_set_session_fn(session, parsed_config):
            session["dataset_config"] = "fake_ds.json"
        mock_set_session.side_effect = mock_set_session_fn

        mock_load_session.return_value = (
            {
                "set_up_script": "setup.sh",
                "tear_down_script": "teardown.sh",
                "script_timeout": "0s",
            },
            [{}],
            {},
            {},
        )

        mock_evaluator = MagicMock()
        mock_evaluator.job_id = "job123"
        mock_get_orch.return_value = mock_evaluator
        mock_exists.return_value = True

        success = evalbench_eval("fake_config.yaml")

        self.assertFalse(success)
        mock_run_script.assert_not_called()

    @patch('evalbench.evalbench.run_script')
    @patch('os.path.exists')
    @patch('evalbench.evalbench.get_orchestrator')
    @patch('evalbench.evalbench.load_yaml_config')
    @patch('evalbench.evalbench.load_dataset_from_json')
    @patch('evalbench.evalbench.set_session_configs')
    @patch('evalbench.evalbench.load_session_configs')
    def test_eval_teardown_on_error(self, mock_load_session, mock_set_session, mock_load_dataset, mock_load_yaml, mock_get_orch, mock_exists, mock_run_script):
        mock_load_yaml.return_value = {"dummy": "config"}

        def mock_set_session_fn(session, parsed_config):
            session["dataset_config"] = "fake_ds.json"
        mock_set_session.side_effect = mock_set_session_fn

        mock_load_session.return_value = ({"tear_down_script": "teardown.sh"}, [{}], {}, {})

        mock_evaluator = MagicMock()
        mock_evaluator.job_id = "job123"
        mock_evaluator.evaluate.side_effect = Exception("Evaluation failed!")
        mock_get_orch.return_value = mock_evaluator

        mock_exists.return_value = True

        success = evalbench_eval("fake_config.yaml")

        self.assertFalse(success)
        mock_run_script.assert_called_once_with("teardown.sh", os.path.abspath("results/job123"), "teardown", timeout_seconds=None)


class BigQueryReporter(MagicMock):
    """Fake reporter. _store_reports names failed reporters by class name."""


class CsvReporter(MagicMock):
    """Fake reporter. _store_reports names failed reporters by class name."""


class TestStoreReports(unittest.TestCase):

    def test_failed_reporter_does_not_stop_the_others(self):
        from evalbench.evalbench import _store_reports

        bigquery = BigQueryReporter()
        bigquery.store.side_effect = RuntimeError("403 Access Denied")
        csv_reporter = CsvReporter()

        failed = _store_reports(
            [bigquery, csv_reporter], "configs", "results", "scores", "summary")

        self.assertEqual(["BigQueryReporter"], failed)
        self.assertEqual(4, csv_reporter.store.call_count)
        csv_reporter.print_dashboard_links.assert_called_once()

    def test_no_failures_returns_an_empty_list(self):
        from evalbench.evalbench import _store_reports

        self.assertEqual([], _store_reports(
            [CsvReporter()], "configs", "results", "scores", "summary"))

    @patch('evalbench.evalbench._store_reports',
           return_value=["BigQueryReporter"])
    @patch('evalbench.evalbench.load_json', return_value=[])
    @patch('evalbench.evalbench.analyzer.analyze_result')
    @patch('evalbench.evalbench.config_to_df')
    @patch('evalbench.evalbench.get_orchestrator')
    @patch('evalbench.evalbench.load_yaml_config')
    @patch('evalbench.evalbench.load_dataset_from_json')
    @patch('evalbench.evalbench.set_session_configs')
    @patch('evalbench.evalbench.load_session_configs')
    @patch('evalbench.evalbench.get_reporters')
    def test_eval_fails_when_a_reporter_fails(
            self, mock_get_reporters, mock_load_session, mock_set_session,
            mock_load_dataset, mock_load_yaml, mock_get_orch,
            mock_config_to_df, mock_analyze, mock_load_json, mock_store):
        import pandas as pd

        mock_load_yaml.return_value = {"dummy": "config"}
        mock_set_session.side_effect = (
            lambda session, parsed_config: session.update(
                {"dataset_config": "fake_ds.json"}))
        mock_load_session.return_value = ({}, [{}], {}, {})
        mock_analyze.return_value = (pd.DataFrame(), pd.DataFrame())
        mock_evaluator = MagicMock()
        mock_evaluator.process.return_value = (
            "job123", "10s", "results.json", "scores.json", None)
        mock_get_orch.return_value = mock_evaluator

        success = evalbench_eval("fake_config.yaml")

        self.assertFalse(success)
        mock_store.assert_called_once()

    @patch('evalbench.evalbench._store_reports', return_value=[])
    @patch('evalbench.evalbench.load_json', return_value=[])
    @patch('evalbench.evalbench.analyzer.analyze_result')
    @patch('evalbench.evalbench.config_to_df')
    @patch('evalbench.evalbench.get_orchestrator')
    @patch('evalbench.evalbench.load_yaml_config')
    @patch('evalbench.evalbench.load_dataset_from_json')
    @patch('evalbench.evalbench.set_session_configs')
    @patch('evalbench.evalbench.load_session_configs')
    @patch('evalbench.evalbench.get_reporters')
    def test_eval_records_kill_switch_override_in_config_df(
            self, mock_get_reporters, mock_load_session, mock_set_session,
            mock_load_dataset, mock_load_yaml, mock_get_orch,
            mock_config_to_df, mock_analyze, mock_load_json, mock_store):
        import pandas as pd

        mock_load_yaml.return_value = {"containerization": True}
        mock_set_session.side_effect = (
            lambda session, parsed_config: session.update(
                {"dataset_config": "fake_ds.json"}))
        session_cfg = {"containerization": True}
        mock_load_session.return_value = (session_cfg, [{}], {}, {})
        mock_analyze.return_value = (pd.DataFrame(), pd.DataFrame())
        mock_evaluator = MagicMock()
        mock_evaluator.incomplete_reason = None
        mock_evaluator.containerization_disabled_by_env = True
        mock_evaluator.process.return_value = (
            "job123", "10s", "results.json", "scores.json", None)
        mock_get_orch.return_value = mock_evaluator

        with patch.dict(
            os.environ, {"EVALBENCH_CONTAINERIZATION_ENABLED": "false"}
        ):
            success = evalbench_eval("fake_config.yaml")

        self.assertTrue(success)
        reported_cfg = mock_config_to_df.call_args[0][2]
        self.assertIs(reported_cfg["containerization"], False)
        self.assertIs(reported_cfg["containerization_disabled_by_env"], True)
        # Caller config dict is not mutated.
        self.assertIs(session_cfg["containerization"], True)
        self.assertNotIn("containerization_disabled_by_env", session_cfg)

    @patch('evalbench.evalbench.run_script')
    @patch('evalbench.evalbench.get_orchestrator')
    @patch('evalbench.evalbench.load_yaml_config')
    @patch('evalbench.evalbench.load_dataset_from_json')
    @patch('evalbench.evalbench.set_session_configs')
    @patch('evalbench.evalbench.load_session_configs')
    def test_eval_invalid_kill_switch_skips_setup_and_teardown_scripts(
            self, mock_load_session, mock_set_session, mock_load_dataset,
            mock_load_yaml, mock_get_orch, mock_run_script):
        mock_load_yaml.return_value = {"containerization": True}
        mock_set_session.side_effect = (
            lambda session, parsed_config: session.update(
                {"dataset_config": "fake_ds.json"}))
        mock_load_session.return_value = (
            {
                "containerization": True,
                "set_up_script": "/bin/true",
                "tear_down_script": "/bin/true",
            },
            [{}],
            {},
            {},
        )
        mock_get_orch.return_value = MagicMock()

        with patch.dict(
            os.environ, {"EVALBENCH_CONTAINERIZATION_ENABLED": "flase"}
        ):
            success = evalbench_eval("fake_config.yaml")

        self.assertFalse(success)
        mock_run_script.assert_not_called()
        mock_get_orch.return_value.evaluate.assert_not_called()

    @patch('evalbench.evalbench.get_reporters')
    def test_build_reporters_isolates_init_failure_and_preserves_siblings(
            self, mock_get_reporters):
        from evalbench.evalbench import _build_reporters

        csv_reporter = CsvReporter()

        def _fake_get_reporters(reporting_cfg, job_id, run_time):
            if "bigquery" in reporting_cfg:
                raise ValueError("Unsupported BigQuery write_mode: 'bad'")
            return [csv_reporter]

        mock_get_reporters.side_effect = _fake_get_reporters

        reporters, failed = _build_reporters(
            {"bigquery": {"write_mode": "bad"}, "csv": {"output_directory": "x"}},
            "job123",
            "2026-11-18",
        )
        self.assertEqual(reporters, [csv_reporter])
        self.assertEqual(failed, ["bigquery"])
        self.assertEqual(_build_reporters(None, "job123", "t"), ([], []))
        self.assertEqual(_build_reporters({}, "job123", "t"), ([], []))
        self.assertEqual(_build_reporters(["bigquery"], "job123", "t"), ([], ["reporting"]))

    @patch('evalbench.evalbench.load_json', return_value=[])
    @patch('evalbench.evalbench.analyzer.analyze_result')
    @patch('evalbench.evalbench.config_to_df')
    @patch('evalbench.evalbench.get_orchestrator')
    @patch('evalbench.evalbench.load_yaml_config')
    @patch('evalbench.evalbench.load_dataset_from_json')
    @patch('evalbench.evalbench.set_session_configs')
    @patch('evalbench.evalbench.load_session_configs')
    @patch('evalbench.evalbench.get_reporters')
    def test_eval_flushes_csv_when_bigquery_init_fails_and_returns_false(
            self, mock_get_reporters, mock_load_session, mock_set_session,
            mock_load_dataset, mock_load_yaml, mock_get_orch,
            mock_config_to_df, mock_analyze, mock_load_json):
        import pandas as pd

        csv_reporter = CsvReporter()

        def _fake_get_reporters(reporting_cfg, job_id, run_time):
            if "bigquery" in reporting_cfg:
                raise ValueError("chunk_size must be greater than 0, got -1")
            if "csv" in reporting_cfg:
                return [csv_reporter]
            return []

        mock_get_reporters.side_effect = _fake_get_reporters
        reporting_cfg = {
            "bigquery": {"gcp_project_id": "test-project", "chunk_size": -1},
            "csv": {"output_directory": "results"},
        }
        mock_load_yaml.return_value = {"reporting": reporting_cfg}
        mock_set_session.side_effect = (
            lambda session, parsed_config: session.update(
                {"dataset_config": "fake_ds.json"}))
        mock_load_session.return_value = ({"reporting": reporting_cfg}, [{}], {}, {})
        mock_analyze.return_value = (pd.DataFrame(), pd.DataFrame())
        mock_evaluator = MagicMock()
        mock_evaluator.incomplete_reason = None
        mock_evaluator.process.return_value = (
            "job123", "10s", "results.json", "scores.json", None)
        mock_get_orch.return_value = mock_evaluator

        success = evalbench_eval("fake_config.yaml")

        self.assertFalse(success)
        self.assertEqual(csv_reporter.store.call_count, 4)
        csv_reporter.print_dashboard_links.assert_called_once()


if __name__ == '__main__':
    unittest.main()

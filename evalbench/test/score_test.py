"""Tests for score.py module and DEFAULT_SCORERS registration."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import MagicMock, patch

from scorers import score
from scorers.namedscorer import NamedScorer
from scorers.exactmatcher import ExactMatcher
from scorers.pythonscorer import PythonScorer
from scorers.turncount import TurnCount
from util.class_loader import CustomClassNotPermittedError
from util.context import confined_session_dir_var
from util.safepath import CONFINEMENT_ERRORS, SessionPathConfinementError


class TestScoreModule(unittest.TestCase):

    def test_default_scorers_map_contents(self):
        """Verify that standard registered scorers are present in DEFAULT_SCORERS."""
        expected_keys = [
            "exact_match", "recall_match", "set_match", "llmrater",
            "regexp_matcher", "returned_sql", "executable_sql",
            "trajectory_matcher", "skills_trajectory", "skills_best_practices",
            "goal_completion", "behavioral_metrics", "parameter_analysis",
            "turn_count", "agent_steps", "end_to_end_latency",
            "tool_call_latency", "token_consumption", "tokens_processed",
            "effective_billed_tokens", "binary_rubric_scorer", "python_scorer",
            "dataform_compile", "dataform_run", "dataform_cloud_compile",
            "dataform_cloud_run", "dbt_compile", "dbt_run", "dataset_quality",
            "analytics_scorer"
        ]
        self.assertGreater(len(score.DEFAULT_SCORERS), 0)
        for key in expected_keys:
            self.assertIn(key, score.DEFAULT_SCORERS, f"Key '{key}' missing from DEFAULT_SCORERS")

    # The Dataform cloud scorers create an API client, which needs GCP
    # credentials.
    @patch("scorers.dataformcloudscorer.dataform_v1beta1.DataformClient")
    @patch("google.auth.default", return_value=(MagicMock(), "project"))
    @patch("generators.models.load_yaml_config")
    def test_default_scorers_map_instantiation(
        self, mock_load_yaml, mock_auth_default, mock_dataform_client
    ):
        """Verify get_scorer_instance correctly instantiates all registered comparators."""
        mock_load_yaml.return_value = {"generator": "gemini_cli", "model_id": "test"}
        eval_output_item = {
            "id": 1,
            "nl_prompt": "prompt",
            "golden_sql": "SELECT 1",
            "query_type": "DQL",
            "golden_result": None,
            "golden_error": None,
            "generated_sql": "SELECT 1",
            "generated_result": None,
            "generated_error": None,
            "dialects": ["sqlite"],
            "database": "db",
            "job_id": "j1",
            "eval_results": json.dumps({"scenario": {"binary_rubric": ["Criterion A", "Criterion B"]}}),
        }
        experiment_config = {"database_configs": []}
        global_models = {"lock": MagicMock(), "registered_models": {}, "rater": MagicMock(), "simulated_user": MagicMock()}

        configs = {
            "llmrater": {"model_config": "model.yaml"},
            "analytics_scorer": {"model_config": "model.yaml"},
            "skills_best_practices": {"model_config": "model.yaml"},
            "goal_completion": {"model_config": "model.yaml"},
            "behavioral_metrics": {"model_config": "model.yaml"},
            "parameter_analysis": {"model_config": "model.yaml"},
            "binary_rubric_scorer": {"model_config": "model.yaml"},
            "dataset_quality": {
                "model_config": "model.yaml",
                "product_name": "test_product",
                "sub_scorers": {"trajectory_coverage": {}},
            },
            "regexp_matcher": {"regexp_string_list": [".*"]},
            "python_scorer": {"script_path": "my_script.py"},
            "dataform_compile": {"workspace_dir": "/tmp/df"},
            "dataform_run": {"workspace_dir": "/tmp/df"},
            "dataform_cloud_compile": {"gcp_project_id": "p", "gcp_region": "l", "repository_id": "r", "timeout_seconds": 60},
            "dataform_cloud_run": {"gcp_project_id": "p", "gcp_region": "l", "repository_id": "r", "timeout_seconds": 60},
            "dbt_compile": {"project_dir": "/tmp/dbt"},
            "dbt_run": {"project_dir": "/tmp/dbt"},
        }

        for scorer_name, expected_cls in score.DEFAULT_SCORERS.items():
            cfg = configs.get(scorer_name, {})
            instances = score.get_scorer_instance(
                scorer_name, cfg, experiment_config, eval_output_item, global_models
            )
            self.assertGreater(
                len(instances), 0, f"Failed to instantiate scorer '{scorer_name}'"
            )
            for inst in instances:
                self.assertIsInstance(
                    inst,
                    expected_cls,
                    f"Scorer '{scorer_name}' returned instance of {type(inst)}, expected {expected_cls}"
                )

    @patch("scorers.pythonscorer.subprocess.run")
    def test_score_compare_execution_all_scorers(self, mock_run):
        """Verify score.compare executes built-in comparators cleanly."""
        mock_res = MagicMock()
        mock_res.returncode = 0
        mock_res.stdout = '{"score": 100.0, "reason": "Passed"}'
        mock_res.stderr = ""
        mock_run.return_value = mock_res

        eval_output_item = {
            "id": 1,
            "nl_prompt": "prompt",
            "golden_sql": "SELECT 1",
            "query_type": "DQL",
            "golden_result": None,
            "golden_error": None,
            "generated_sql": "SELECT 1",
            "generated_result": None,
            "generated_error": None,
            "dialects": ["sqlite"],
            "database": "db",
            "job_id": "j1",
            "eval_results": "",
        }

        experiment_config = {
            "scorers": {
                "exact_match": {},
                "turn_count": {},
                "python_scorer": {"script_path": "rubric.py"},
            }
        }

        scoring_results = []
        score.compare(
            eval_output_item=eval_output_item,
            experiment_config=experiment_config,
            scoring_results=scoring_results,
            global_models={},
        )

        results_by_comp = {r["comparator"]: r for r in scoring_results}
        self.assertIn("exact_match", results_by_comp)
        self.assertIn("turn_count", results_by_comp)
        self.assertIn("rubric", results_by_comp)

    def test_get_scorer_instance_named_scorer_type_attr(self):
        """Verify get_scorer_instance wraps custom metric names using type attribute."""
        eval_output_item = {"id": 1, "eval_results": ""}
        experiment_config = {"database_configs": []}
        global_models = {}

        # rubric_pass_fail -> type: python_scorer
        instances = score.get_scorer_instance(
            "rubric_pass_fail",
            {"type": "python_scorer", "script_path": "rubric.py"},
            experiment_config,
            eval_output_item,
            global_models,
        )
        self.assertEqual(len(instances), 1)
        self.assertIsInstance(instances[0], NamedScorer)
        self.assertEqual(instances[0].name, "rubric_pass_fail")
        self.assertIsInstance(instances[0].base_scorer, PythonScorer)

    def test_get_scorer_instance_named_scorer_nested_dict(self):
        """Verify get_scorer_instance wraps custom metric names using nested type dict."""
        eval_output_item = {"id": 1, "eval_results": ""}
        experiment_config = {"database_configs": []}
        global_models = {}

        # rubric_validator -> python_scorer: { script_path: ... }
        instances = score.get_scorer_instance(
            "rubric_validator",
            {"python_scorer": {"script_path": "rubric_val.py"}},
            experiment_config,
            eval_output_item,
            global_models,
        )
        self.assertEqual(len(instances), 1)
        self.assertIsInstance(instances[0], NamedScorer)
        self.assertEqual(instances[0].name, "rubric_validator")
        self.assertIsInstance(instances[0].base_scorer, PythonScorer)

    @patch("scorers.pythonscorer.subprocess.run")
    def test_score_compare_execution(self, mock_run):
        """Verify score.compare runs both standard and NamedScorer comparators."""
        mock_res = MagicMock()
        mock_res.returncode = 0
        mock_res.stdout = '{"score": 100.0, "reason": "Passed"}'
        mock_res.stderr = ""
        mock_run.return_value = mock_res

        eval_output_item = {
            "id": 1,
            "nl_prompt": "prompt",
            "golden_sql": "SELECT 1",
            "query_type": "DQL",
            "golden_result": None,
            "golden_error": None,
            "generated_sql": "SELECT 1",
            "generated_result": None,
            "generated_error": None,
            "dialects": ["sqlite"],
            "database": "db",
            "job_id": "j1",
        }

        experiment_config = {
            "scorers": {
                "exact_match": {},
                "rubric_pass_fail": {
                    "type": "python_scorer",
                    "script_path": "rubric.py",
                },
            }
        }

        scoring_results = []
        score.compare(
            eval_output_item=eval_output_item,
            experiment_config=experiment_config,
            scoring_results=scoring_results,
            global_models={},
        )

        results_by_comp = {r["comparator"]: r for r in scoring_results}
        self.assertIn("exact_match", results_by_comp)
        self.assertIn("rubric_pass_fail", results_by_comp)
        self.assertEqual(results_by_comp["exact_match"]["score"], 100)
        self.assertEqual(results_by_comp["rubric_pass_fail"]["score"], 100.0)

    def test_compare_preserves_model_yaml_confinement_error(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        model_file = root / "model.yaml"
        model_file.write_text("generator: noop\n", encoding="utf-8")
        model_link = root / "model-link.yaml"
        model_link.symlink_to(model_file)
        token = confined_session_dir_var.set(str(root))
        self.addCleanup(confined_session_dir_var.reset, token)
        config = {"scorers": {"binary_rubric_scorer": {"model_config": str(model_link)}}}
        item = {
            "id": 1, "generated_sql": "SELECT 1", "generated_error": None,
            "dialects": ["sqlite"], "database": "db", "job_id": "test-job",
            "eval_results": {"scenario": {"binary_rubric": ["Correct answer"]}},
        }
        results = []
        with self.assertRaises(SessionPathConfinementError):
            score.compare(item, config, results, {"lock": threading.Lock(), "registered_models": {}})
        self.assertEqual(results, [])

    def test_compare_propagates_blocked_judge_class(self):
        results = []
        config = {"scorers": {"binary_rubric_scorer": {"model_config": "judge.yaml"}}}
        item = {
            "id": 1, "generated_sql": "SELECT 1", "generated_error": None,
            "dialects": ["sqlite"], "database": "db", "job_id": "test-job",
            "eval_results": {"scenario": {"binary_rubric": ["Correct answer"]}},
        }
        error = CustomClassNotPermittedError("blocked")
        with patch("scorers.binaryrubricscorer.get_generator", side_effect=error) as load:
            with self.assertRaises(CustomClassNotPermittedError):
                score.compare(item, config, results, {})
        load.assert_called_once()
        self.assertEqual(results, [])

    def test_compare_preserves_errors_from_scorer_execution(self):
        item = {
            "id": 1, "nl_prompt": "prompt", "golden_sql": "SELECT 1",
            "query_type": "DQL", "golden_result": None, "golden_error": None,
            "generated_sql": "SELECT 1", "generated_result": None, "generated_error": None,
            "dialects": ["sqlite"], "database": "db", "job_id": "test-job",
        }
        config = {"scorers": {"exact_match": {}}}
        for error_type in (*CONFINEMENT_ERRORS, CustomClassNotPermittedError):
            with self.subTest(error_type=error_type.__name__):
                results = []
                error = error_type("rejected")
                with patch.object(ExactMatcher, "compare", side_effect=error):
                    with self.assertRaises(error_type) as raised:
                        score.compare(item, config, results, {})
                self.assertIs(raised.exception, error)
                self.assertEqual(results, [])

    def test_get_scorer_instance_none_and_bool_config(self):
        """Verify get_scorer_instance accepts None and bool configs without error."""
        eval_output_item = {
            "id": 1,
            "nl_prompt": "prompt",
            "golden_sql": "SELECT 1",
            "query_type": "DQL",
            "golden_result": None,
            "golden_error": None,
            "generated_sql": "SELECT 1",
            "generated_result": None,
            "generated_error": None,
            "dialects": ["sqlite"],
            "database": "db",
            "job_id": "j1",
        }
        for cfg in (None, True, False):
            instances = score.get_scorer_instance(
                "exact_match", cfg, {}, eval_output_item, {}
            )
            self.assertEqual(len(instances), 1)
            self.assertIsInstance(instances[0], ExactMatcher)

    @patch("util.dataform_workspace._ENFORCE_DYNAMIC_REPOSITORIES", False)
    @patch("scorers.dataformcloudscorer.dataform_v1beta1.DataformClient")
    @patch(
        "scorers.dataformcloudscorer.google.auth.default",
        return_value=(MagicMock(), "p"),
    )
    def test_get_scorer_instance_wires_dataform_cloud_repo(
        self, _mock_auth, _mock_client
    ):
        """Verify score.py propagates job_id and static dataform_repository."""
        base_cfg = {"gcp_project_id": "p", "gcp_region": "l", "timeout_seconds": 60}
        eval_item = {"id": 1, "job_id": "job-99"}

        # Dynamic mode: derives evalbench-{job_id} from eval_output_item["job_id"].
        dynamic_instances = score.get_scorer_instance(
            "dataform_cloud_compile", base_cfg, {}, eval_item, {}
        )
        self.assertEqual(
            dynamic_instances[0].allowed_repository_ids, {"evalbench-job-99"}
        )

        # Static + dynamic config in local mode: allows both evalbench-{job_id}
        # (when setup scripts override static config) and the static repo.
        static_instances = score.get_scorer_instance(
            "dataform_cloud_run",
            base_cfg,
            {"dataform_repository": "team-static-repo"},
            eval_item,
            {},
        )
        self.assertEqual(
            static_instances[0].allowed_repository_ids,
            {"evalbench-job-99", "team-static-repo"},
        )

        # Runtime eval_output_item["job_id"] must override any client-supplied
        # job_id in scorer_config.
        tampered_cfg = {**base_cfg, "job_id": "victim-job"}
        overridden_instances = score.get_scorer_instance(
            "dataform_cloud_compile", tampered_cfg, {}, eval_item, {}
        )
        self.assertEqual(
            overridden_instances[0].allowed_repository_ids,
            {"evalbench-job-99"},
        )


if __name__ == "__main__":
    unittest.main()

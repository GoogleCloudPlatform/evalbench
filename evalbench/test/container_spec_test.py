import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import yaml

from container.spec import (
    CASE_DIR,
    CONTAINER_WORK_DIR_ROOT,
    EvalCaseSpec,
    expected_pod_comparators,
    partition_scorers,
    sanitize_case_id,
)


class TestSanitizeCaseId(unittest.TestCase):

    def test_lowercases_and_replaces_unsafe_chars(self):
        self.assertEqual(
            sanitize_case_id("List Instances/CUJ_01"), "list-instances-cuj-01")

    def test_strips_leading_and_trailing_separators(self):
        self.assertEqual(sanitize_case_id("__abc__"), "abc")

    def test_falls_back_when_nothing_survives(self):
        self.assertEqual(sanitize_case_id("!!!"), "case")

    def test_truncates_to_max_len(self):
        self.assertEqual(len(sanitize_case_id("a" * 100, max_len=12)), 12)


class TestEvalCaseSpecBuild(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

        self.model_path = os.path.join(self.tmp, "claude_model.yaml")
        with open(self.model_path, "w") as f:
            yaml.safe_dump({"generator": "claude_code", "model": "opus"}, f)

        self.judge_path = os.path.join(self.tmp, "judge_model.yaml")
        with open(self.judge_path, "w") as f:
            yaml.safe_dump({"generator": "gcp_vertex_gemini"}, f)

        self.config = {
            "orchestrator": "agent",
            "dataset_config": "datasets/foo.json",
            "model_config": self.model_path,
            "simulated_user_model_config": self.judge_path,
            "set_up_script": "setup.sh",
            "tear_down_script": "teardown.sh",
            "runners": {"agent_runners": 10},
            "containerization": {"enabled": True, "worker_pools": ["p1"]},
            "scorers": {
                "goal_completion": {"model_config": self.judge_path},
                "turn_count": {},
            },
        }
        self.scenario = {"id": "cuj_01", "starting_prompt": "hello"}

    def _build(self, **kwargs):
        return EvalCaseSpec.build(
            scenario=kwargs.pop("scenario", self.scenario),
            config=kwargs.pop("config", self.config),
            job_id=kwargs.pop("job_id", "job-abc"),
            run_time_iso=kwargs.pop("run_time_iso", "2026-09-10T00:00:00"),
            **kwargs,
        )

    def test_inlines_every_referenced_model_config(self):
        spec = self._build()
        # Two distinct files: the agent model and the simulated-user model.
        # Server-side scorers (goal_completion, turn_count) are stripped.
        self.assertEqual(len(spec.model_files), 2)
        self.assertIn(
            "generator: claude_code", "".join(spec.model_files.values()))
        self.assertEqual(spec.config["scorers"], {})

    def test_rewrites_model_paths_to_container_paths(self):
        config = {
            **self.config,
            "scorers": {
                "goal_completion": {"model_config": self.judge_path},
                "skills_best_practices": {"model_config": self.judge_path},
            },
        }
        spec = self._build(config=config)
        self.assertEqual(
            os.path.dirname(spec.config["model_config"]), CASE_DIR)
        self.assertNotIn("goal_completion", spec.config["scorers"])
        self.assertEqual(
            os.path.dirname(
                spec.config["scorers"]["skills_best_practices"]["model_config"]
            ),
            CASE_DIR,
        )

    def test_deduplicates_a_path_referenced_twice(self):
        config = {
            **self.config,
            "scorers": {
                "skills_best_practices": {"model_config": self.judge_path},
            },
        }
        spec = self._build(config=config)
        self.assertEqual(
            spec.config["simulated_user_model_config"],
            spec.config["scorers"]["skills_best_practices"]["model_config"],
        )

    def test_strips_answer_key_fields_from_scenario(self):
        scenario = {
            "id": "cuj_01",
            "starting_prompt": "hello",
            "max_turns": 1,
            "env": {"GOOGLE_CLOUD_PROJECT": "p"},
            "conversation_plan": "secret plan",
            "expected_trajectory": ["mcp__tool_a"],
            "expected_skills": ["skill_a"],
            "success_criteria": ["did X"],
            "binary_rubric": ["must do Y"],
            "golden_sql": "SELECT 1",
            "custom_secret_answer": "42",
        }
        spec = self._build(scenario=scenario)
        self.assertEqual(
            spec.scenario,
            {
                "id": "cuj_01",
                "starting_prompt": "hello",
                "max_turns": 1,
                "env": {"GOOGLE_CLOUD_PROJECT": "p"},
            },
        )
        serialized = json.loads(spec.to_files()["scenario.json"])
        for forbidden in (
            "conversation_plan",
            "expected_trajectory",
            "expected_skills",
            "success_criteria",
            "binary_rubric",
            "golden_sql",
            "custom_secret_answer",
        ):
            self.assertNotIn(forbidden, serialized)
        # Caller dict is never mutated.
        self.assertIn("expected_trajectory", scenario)

    def test_keeps_conversation_plan_only_for_multiturn_scenarios(self):
        scenario = {
            "id": "cuj_02",
            "starting_prompt": "I need a DB",
            "max_turns": 3,
            "conversation_plan": "Ask for a Postgres DB.",
            "expected_trajectory": ["cloud-sql__create_instance"],
        }
        spec = self._build(scenario=scenario)
        self.assertEqual(
            spec.scenario["conversation_plan"], "Ask for a Postgres DB.")
        self.assertNotIn("expected_trajectory", spec.scenario)

    def test_partition_scorers_and_expected_pod_comparators(self):
        scorers = {
            "trajectory_matcher": {},
            "goal_completion": {"model_config": self.judge_path},
            "dataform_compile": {},
            "dataform_run": None,
            "dbt_compile": True,
            "dbt_run": {"delegated": True},
            "skills_best_practices": {"model_config": self.judge_path},
            "skills_on_server": {
                "type": "skills_best_practices",
                "skills_dir": "/opt/skills",
                "model_config": self.judge_path,
            },
            "named_dbt": {
                "type": "dbt_compile",
                "scorer_name": "custom_dbt_metric",
            },
            "nested_df": {
                "dataform_compile": {},
            },
            "python_scorer": {"script_path": "check.py"},
        }
        pod, server = partition_scorers(scorers)
        self.assertEqual(
            set(pod),
            {
                "dataform_compile",
                "dataform_run",
                "dbt_compile",
                "skills_best_practices",
                "named_dbt",
                "nested_df",
            },
        )
        self.assertEqual(
            set(server),
            {
                "trajectory_matcher",
                "goal_completion",
                "dbt_run",
                "skills_on_server",
                "python_scorer",
            },
        )
        self.assertEqual(
            expected_pod_comparators(pod),
            frozenset({
                "dataform_compile",
                "dataform_run",
                "dbt_compile",
                "skills_best_practices",
                "custom_dbt_metric",
                "nested_df",
            }),
        )

    def test_partition_scorers_matches_score_py_precedence(self):
        # Built-in server scorer name or explicit non-pod `type` must stay on
        # the server even if the config dict also contains a pod-type key.
        scorers = {
            "goal_completion": {
                "model_config": self.judge_path,
                "dbt_compile": {"nested": True},
            },
            "named_server": {
                "type": "goal_completion",
                "dbt_compile": {"nested": True},
            },
        }
        pod, server = partition_scorers(scorers)
        self.assertEqual(pod, {})
        self.assertEqual(set(server), {"goal_completion", "named_server"})

    def test_strips_recursion_and_run_level_scripts(self):
        spec = self._build()
        self.assertNotIn("containerization", spec.config)
        self.assertNotIn("set_up_script", spec.config)
        self.assertNotIn("tear_down_script", spec.config)
        self.assertNotIn("dataset_config", spec.config)

    def test_forces_single_runner_in_the_container(self):
        spec = self._build()
        self.assertEqual(spec.config["runners"]["agent_runners"], 1)

    def test_strips_num_trials_so_cases_do_not_multiply_trials_in_pod(self):
        config = dict(self.config, num_trials=3)
        scenario = dict(self.scenario, num_trials=2)
        spec = self._build(config=config, scenario=scenario)
        self.assertNotIn("num_trials", spec.config)
        self.assertNotIn("num_trials", spec.scenario)
        self.assertEqual(config["num_trials"], 3)
        self.assertEqual(scenario["num_trials"], 2)

    def test_does_not_mutate_the_caller_config(self):
        self._build()
        self.assertEqual(self.config["model_config"], self.model_path)
        self.assertIn("containerization", self.config)
        self.assertEqual(self.config["runners"]["agent_runners"], 10)

    def test_leaves_unreadable_model_path_untouched(self):
        config = dict(self.config, model_config="/nope/missing.yaml")
        spec = self._build(config=config)
        self.assertEqual(spec.config["model_config"], "/nope/missing.yaml")

    def test_reroots_work_dir_into_the_container(self):
        scenario = dict(self.scenario, resolved_work_dir=self.tmp)
        spec = self._build(scenario=scenario)
        self.assertEqual(
            spec.scenario["resolved_work_dir"],
            os.path.join(CONTAINER_WORK_DIR_ROOT, "cuj-01"),
        )

    def test_collects_declared_env_files(self):
        env_dir = os.path.join(self.tmp, "session", "env_files", "env")
        os.makedirs(env_dir)
        with open(os.path.join(env_dir, "sleep.py"), "w") as f:
            f.write("print('hi')")

        scenario = dict(self.scenario, env_files=["env/sleep.py"])
        spec = self._build(
            scenario=scenario, session_dir=os.path.join(self.tmp, "session"))
        self.assertEqual(spec.env_files, {"env/sleep.py": "print('hi')"})

    def test_missing_env_file_is_skipped_not_fatal(self):
        scenario = dict(self.scenario, env_files=["env/absent.py"])
        spec = self._build(
            scenario=scenario, session_dir=os.path.join(self.tmp, "session"))
        self.assertEqual(spec.env_files, {})


class TestEvalCaseSpecRoundTrip(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

        self.model_path = os.path.join(self.tmp, "model.yaml")
        with open(self.model_path, "w") as f:
            yaml.safe_dump({"generator": "claude_code"}, f)

        self.spec = EvalCaseSpec.build(
            scenario={
                "id": "cuj/02",
                "starting_prompt": "hi",
                "env_files": ["env/a.txt"],
            },
            config={"model_config": self.model_path, "orchestrator": "agent"},
            job_id="job-1",
            run_time_iso="2026-09-10T12:00:00",
        )
        self.spec.env_files = {"env/a.txt": "contents"}

    def test_file_keys_are_configmap_safe(self):
        for key in self.spec.to_files():
            self.assertRegex(key, r"^[-._a-zA-Z0-9]+$", msg=key)

    def test_write_then_load_preserves_the_case(self):
        case_dir = os.path.join(self.tmp, "case")
        self.spec.write_to_dir(case_dir)
        loaded = EvalCaseSpec.load_from_dir(case_dir)

        self.assertEqual(loaded.case_id, "cuj/02")
        self.assertEqual(loaded.job_id, "job-1")
        self.assertEqual(loaded.run_time_iso, "2026-09-10T12:00:00")
        self.assertEqual(loaded.scenario["starting_prompt"], "hi")
        self.assertEqual(loaded.env_files, {"env/a.txt": "contents"})
        self.assertEqual(loaded.model_files, self.spec.model_files)

    def test_resolve_model_paths_reanchors_to_the_mount_point(self):
        case_dir = os.path.join(self.tmp, "case")
        self.spec.write_to_dir(case_dir)
        loaded = EvalCaseSpec.load_from_dir(case_dir)

        config = loaded.resolve_model_paths(case_dir)
        self.assertEqual(os.path.dirname(config["model_config"]), case_dir)
        self.assertTrue(os.path.isfile(config["model_config"]))

    def test_resolve_model_paths_is_a_noop_at_the_real_mount_point(self):
        config = self.spec.resolve_model_paths(CASE_DIR)
        self.assertEqual(config["model_config"], self.spec.config["model_config"])

    def test_size_bytes_counts_every_file(self):
        expected = sum(
            len(v.encode("utf-8")) for v in self.spec.to_files().values())
        self.assertEqual(self.spec.size_bytes, expected)

    def test_config_file_is_valid_yaml_and_scenario_valid_json(self):
        files = self.spec.to_files()
        self.assertEqual(
            yaml.safe_load(files["config.yaml"])["orchestrator"], "agent")
        self.assertEqual(json.loads(files["scenario.json"])["id"], "cuj/02")


class TestSessionResourceShipping(unittest.TestCase):
    """Session-uploaded files must travel with the case or fail it loudly."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # Stand in for /tmp_sessions/<id>/, which tests cannot write to.
        self.session = os.path.join(self.tmp, "sessions", "rpc-1") + "/"
        os.makedirs(self.session)
        patcher = patch("container.spec.SESSION_ROOTS",
                        (os.path.join(self.tmp, "sessions") + "/",))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write(self, rel, content):
        path = os.path.join(self.session, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)
        return path

    def _build(self, config):
        return EvalCaseSpec.build(
            scenario={"id": "cuj", "starting_prompt": "hi"},
            config=config, job_id="j", run_time_iso="")

    def test_a_referenced_session_file_is_shipped_and_its_path_rewritten(self):
        model = self._write("model.yaml", "generator: claude_code\n")
        pod_file = self._write("skills/prompt.md", "pod prompt")
        server_rubric = self._write("rubrics/goal.md", "secret rubric")
        spec = self._build({
            "model_config": model,
            "scorers": {
                "goal_completion": {"rubric": server_rubric},
                "skills_best_practices": {"extra": pod_file},
            },
        })
        self.assertNotIn("goal_completion", spec.config["scorers"])
        self.assertNotIn("secret rubric", spec.to_files().values())
        shipped = spec.config["scorers"]["skills_best_practices"]["extra"]
        self.assertEqual(os.path.dirname(shipped), CASE_DIR)
        self.assertEqual(spec.to_files()[os.path.basename(shipped)], "pod prompt")

    def test_session_paths_inside_model_yamls_are_shipped_too(self):
        prompt = self._write("prompts/system.txt", "you are an agent")
        model = self._write("model.yaml", yaml.safe_dump(
            {"generator": "claude_code", "setup": {"system_prompt": prompt}}))
        spec = self._build({"model_config": model})
        (model_text,) = spec.model_files.values()
        shipped = yaml.safe_load(model_text)["setup"]["system_prompt"]
        self.assertTrue(shipped.startswith(CASE_DIR))
        self.assertIn(os.path.basename(shipped), spec.resource_files)

    def test_the_same_file_referenced_twice_is_shipped_once(self):
        rubric = self._write("r.md", "x")
        spec = self._build({"model_config": "none.yaml",
                            "a": {"p": rubric}, "b": [rubric]})
        self.assertEqual(len(spec.resource_files), 1)
        self.assertEqual(spec.config["a"]["p"], spec.config["b"][0])

    def test_a_session_directory_fails_the_case_up_front(self):
        # e.g. a claude_code `skills_dir` uploaded with the suite: it would
        # silently be missing in the case pod and the agent scored without
        # its skills.
        skills = os.path.dirname(self._write("skills/a/SKILL.md", "skill"))
        model = self._write("model.yaml", yaml.safe_dump(
            {"generator": "claude_code", "setup": {"skills_dir": skills}}))
        with self.assertRaisesRegex(ValueError, "directory"):
            self._build({"model_config": model})

    def test_oversized_and_binary_files_fail_the_case(self):
        big = self._write("big.txt", "x" * (256 * 1024 + 1))
        with self.assertRaisesRegex(ValueError, "bytes"):
            self._build({"model_config": "m.yaml", "data": big})
        binary = os.path.join(self.session, "blob.bin")
        with open(binary, "wb") as f:
            f.write(b"\xff\xfe\x00")
        with self.assertRaisesRegex(ValueError, "binary"):
            self._build({"model_config": "m.yaml", "data": binary})

    def test_nonexistent_session_paths_are_left_alone(self):
        ghost = os.path.join(self.session, "fake_home")
        spec = self._build({"model_config": "m.yaml", "home": ghost})
        self.assertEqual(spec.config["home"], ghost)
        self.assertEqual(spec.resource_files, {})

    def test_untouched_model_yaml_is_kept_byte_for_byte(self):
        text = "# comment kept\ngenerator: claude_code\n"
        model = self._write("model.yaml", text)
        spec = self._build({"model_config": model})
        self.assertEqual(list(spec.model_files.values()), [text])

    def test_shipped_resources_round_trip_through_a_directory(self):
        rubric = self._write("r.md", "rubric text")
        spec = self._build({"model_config": "m.yaml", "rubric": rubric})
        out = spec.write_to_dir(os.path.join(self.tmp, "case"))
        loaded = EvalCaseSpec.load_from_dir(out)
        self.assertEqual(loaded.resource_files, spec.resource_files)
        resolved = loaded.resolve_model_paths(out)
        with open(resolved["rubric"]) as f:
            self.assertEqual(f.read(), "rubric text")


if __name__ == "__main__":
    unittest.main()

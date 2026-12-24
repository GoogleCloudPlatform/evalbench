import asyncio
import concurrent.futures
import contextvars
import datetime
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import unittest.mock

import yaml

from container.backend import (
    CaseHandle,
    CaseResult,
    ContainerBackend,
)
from container.config import (
    MAX_SLOT_WAIT_ENV,
    ContainerizationConfig,
    WorkerPool,
)
from container.pool_router import (
    SlotWaitCancelled,
    SlotWaitTimedOut,
    WorkerPoolRouter,
    reset_shared_slots,
    shared_slots,
)
from container.spec import EvalCaseSpec, MAX_SHIPPED_RESOURCE_BYTES
from dataset.evalgeminicliinput import EvalGeminiCliRequest
from evaluator.containeragentevaluator import (
    ContainerAgentEvaluator,
    _get_dispatch_executor,
    reset_dispatch_executor,
)
from util.context import (
    _reset_server_session_confinement_for_tests,
    confined_session_dir_var,
    enable_server_session_confinement,
    is_server_session_confinement_enabled,
    rpc_id_var,
)
from util.safepath import (
    ConfinedFileTooLargeError,
    SessionConfinementContextError,
    SessionPathConfinementError,
)


class FakeBackend(ContainerBackend):
    """Records submissions and returns canned results, no cluster involved."""

    def __init__(self, config, results=None, fail_case_ids=()):
        super().__init__(config)
        self.prepared_configs = []
        self.submissions = []
        self.submitted_configs = []
        self.wait_timeouts = []
        self.cleanups = []
        self.cancel_events = []
        self.closed = False
        self._results = results or {}
        self._fail_case_ids = set(fail_case_ids)
        self._lock = threading.Lock()

    def prepare(self, config):
        with self._lock:
            self.prepared_configs.append(config)

    def submit(self, spec, pool, deadline_seconds, config=None):
        with self._lock:
            self.submissions.append((spec, pool.name, deadline_seconds))
            self.submitted_configs.append(config)
        return CaseHandle(
            case_id=spec.case_id,
            pool=pool.name,
            name=f"job-{spec.case_id}",
            config=config,
        )

    def wait(self, handle, timeout_seconds=None, cancel_event=None):
        with self._lock:
            self.cancel_events.append(cancel_event)
            self.wait_timeouts.append(timeout_seconds)
        if handle.case_id in self._fail_case_ids:
            return CaseResult(
                case_id=handle.case_id,
                error="Case container produced no result payload.",
                pool=handle.pool,
                container_ref=handle.name,
                failure_category="infrastructure",
            )
        return self._results.get(
            handle.case_id,
            CaseResult(
                case_id=handle.case_id,
                agent_results=[{
                    "eval_id": handle.case_id,
                    "conversation_history": json.dumps(
                        [{"user": f"do {handle.case_id}", "agent": "done"}]
                    ),
                    "accumulated_tools": [],
                    "accumulated_skills": [],
                }],
                scoring_results=[],
                pool=handle.pool,
                container_ref=handle.name,
            ),
        )

    def cleanup(self, handle, succeeded):
        with self._lock:
            self.cleanups.append((handle.name, succeeded))

    def close(self):
        self.closed = True


class BlockingBackend(FakeBackend):
    """A case runs until its wait is cancelled, as on a real cluster."""

    # Bounds a test that fails because the cancel never arrives.
    GIVE_UP_SECONDS = 10.0

    def __init__(self, config):
        super().__init__(config)
        self.first_submitted = threading.Event()
        self.cancelled_waits = []
        self.abandoned_cleanups = []

    def submit(self, spec, pool, deadline_seconds, config=None):
        handle = super().submit(spec, pool, deadline_seconds, config=config)
        self.first_submitted.set()
        return handle

    def wait(self, handle, timeout_seconds=None, cancel_event=None):
        if not cancel_event.wait(self.GIVE_UP_SECONDS):
            return super().wait(handle, timeout_seconds, cancel_event)
        with self._lock:
            self.cancelled_waits.append(handle.case_id)
        # The Kubernetes backend marks a cancelled case this way, so that
        # cleanup stops it whatever `keep_failed_jobs` says.
        handle.abandoned = True
        return CaseResult(
            case_id=handle.case_id,
            error="Cancelled: the eval RPC that started this case was "
                  "cancelled before it finished.",
            pool=handle.pool,
            container_ref=handle.name,
            failure_category="cancelled",
        )

    def cleanup(self, handle, succeeded):
        super().cleanup(handle, succeeded)
        if handle.abandoned:
            with self._lock:
                self.abandoned_cleanups.append(handle.name)


class _EvaluatorTestBase(unittest.TestCase):

    def setUp(self):
        # Pool slots and the shared dispatch pool are process-wide.
        reset_shared_slots()
        reset_dispatch_executor()
        self.addCleanup(reset_shared_slots)
        self.addCleanup(reset_dispatch_executor)

        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

        self.model_path = os.path.join(self.tmp, "claude.yaml")
        with open(self.model_path, "w") as f:
            yaml.safe_dump({"generator": "claude_code", "model": "opus"}, f)

        self.containerization = ContainerizationConfig(
            enabled=True,
            image="img:latest",
            worker_pools=[WorkerPool(name="pool-a"), WorkerPool(name="pool-b")],
            max_concurrent_per_pool=2,
        )
        self.config = {
            "orchestrator": "agent",
            "model_config": self.model_path,
            "eval_case_timeout": 60,
            "scorers": {"turn_count": {}},
        }

    def _evaluator(self, backend=None, config=None, containerization=None):
        cfg = containerization or self.containerization
        backend = backend or FakeBackend(cfg)
        evaluator = ContainerAgentEvaluator(
            config or self.config, cfg, backend)
        return evaluator, backend

    @staticmethod
    def _dataset(scenario_ids):
        payload = {
            "scenarios": [
                {"id": sid, "starting_prompt": f"do {sid}"}
                for sid in scenario_ids
            ]
        }
        return [EvalGeminiCliRequest(id="0", payload=json.dumps(payload))]


class TestGeneratorValidation(_EvaluatorTestBase):

    def test_rejects_unsupported_generator(self):
        with open(self.model_path, "w") as f:
            yaml.safe_dump({"generator": "agent_grpc_proxy"}, f)
        with self.assertRaisesRegex(ValueError, "agent_grpc_proxy"):
            self._evaluator()

    def _write_codex_model(self, **settings):
        model = {
            "generator": "codex_cli",
            "codex_cli_version": "@openai/codex@0.174.0",
            "openai_api_key_secret": "projects/sample/secrets/codex/versions/3",
            **settings,
        }
        with open(self.model_path, "w") as f:
            yaml.safe_dump(model, f)

    def test_codex_requires_a_versioned_secret_without_inline_keys(self):
        mcp = {"mcp_servers": {"test": {"env": {"OPENAI_API_KEY": "inline"}}}}
        for settings in (
            {"openai_api_key_secret": None},
            {"openai_api_key_secret": "not-a-reference"},
            {"openai_api_key_secret": "secret_manager://projects/sample/secrets/codex/versions/01"},
            {"openai_api_key_secret": "projects/sample/secrets/codex/versions/1\n"},
            {"openai_api_key_secret": "projects/sample/secrets/codex/versions/latest"},
            {"env": {"OPENAI_API_KEY": "inline"}},
            {"env": {"CODEX_API_KEY": "inline"}},
            {"setup": mcp},
            {"setup": {"config": mcp}},
        ):
            with self.subTest(settings=settings):
                self._write_codex_model(**settings)
                with self.assertRaisesRegex(ValueError, "openai_api_key_secret") as error:
                    self._evaluator()
                self.assertNotIn("inline", str(error.exception))

    def test_codex_dispatches_only_the_secret_reference(self):
        secret = "secret_manager://projects/sample/secrets/codex/versions/3"
        self._write_codex_model(openai_api_key_secret=secret)
        with unittest.mock.patch("generators.models.codex_cli._fetch_secret_manager") as fetch:
            evaluator, backend = self._evaluator()
            evaluator.evaluate(self._dataset(["a"]), "job-1", _now())
            fetch.assert_not_called()
        (spec, _, _), = backend.submissions
        self.assertIn(secret, "".join(spec.model_files.values()))

    def test_codex_rechecks_the_model_before_dispatch(self):
        self._write_codex_model()
        evaluator, backend = self._evaluator()
        self._write_codex_model(env={"OPENAI_API_KEY": "inline"})
        with self.assertRaisesRegex(ValueError, "openai_api_key_secret"):
            evaluator.evaluate(self._dataset(["a"]), "job-1", _now())
        self.assertEqual(backend.submissions, [])

    def test_packaging_rejects_switch_to_codex_after_validation(self):
        evaluator, backend = self._evaluator()
        self._write_codex_model()
        with self.assertRaisesRegex(ValueError, "changed during packaging"):
            evaluator.evaluate(self._dataset(["a"]), "job-1", _now())
        self.assertEqual(backend.submissions, [])

    def test_codex_checks_the_simulated_user_model_too(self):
        self._write_codex_model()
        user_path = os.path.join(self.tmp, "user.yaml")
        config = {**self.config, "simulated_user_model_config": user_path}
        for user in ({"generator": "noop", "env": {"OPENAI_API_KEY": "inline"}},
                     {"generator": "codex_cli"}):
            with self.subTest(user=user):
                with open(user_path, "w") as f:
                    yaml.safe_dump(user, f)
                evaluator, backend = self._evaluator(config=config)
                with self.assertRaisesRegex(ValueError, "API keys|Codex home"):
                    evaluator.evaluate(self._dataset(["a"]), "job-1", _now())
                self.assertEqual(backend.submissions, [])

    def test_codex_cannot_also_be_the_simulated_user(self):
        self._write_codex_model()
        self.config["simulated_user_model_config"] = self.model_path
        evaluator, _ = self._evaluator()
        with self.assertRaisesRegex(ValueError, "Codex home"):
            evaluator.evaluate(self._dataset(["a"]), "job-1", _now())

    def test_local_codex_model_keeps_env_tags_for_the_worker(self):
        self._write_codex_model()
        with open(self.model_path, "a") as f:
            f.write("model: !ENV ${CODEX_TEST_MODEL}\n")
        with unittest.mock.patch.dict(os.environ, CODEX_TEST_MODEL="sample-model"):
            evaluator, backend = self._evaluator()
            evaluator.evaluate(self._dataset(["a"]), "job-1", _now())
        (spec, _, _), = backend.submissions
        model, = spec.model_files.values()
        self.assertIn("!ENV ${CODEX_TEST_MODEL}", model)
        self.assertNotIn("sample-model", model)

    def test_codex_rejects_scenario_key_and_home_overrides(self):
        self._write_codex_model()
        evaluator, backend = self._evaluator()
        for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "HOME", "CODEX_HOME"):
            with self.subTest(key=key):
                scenario = {"id": "a", "starting_prompt": "hi", "env": {key: "override"}}
                with self.assertRaisesRegex(ValueError, "cannot override"):
                    evaluator._build_specs([scenario], "job-1", _now())
        self.assertEqual(backend.submissions, [])

    def test_codex_requires_string_env_names_and_values(self):
        for env in ({1: "value"}, {"PORT": 8080}, {"DEBUG": False}, {"VALUE": None}):
            with self.subTest(env=env):
                self._write_codex_model(env=env)
                with self.assertRaisesRegex(ValueError, "strings"):
                    self._evaluator()

    def test_codex_rechecks_json_flag_during_packaging(self):
        self._write_codex_model(json_flag="--experimental-json")
        evaluator, backend = self._evaluator()
        self._write_codex_model(json_flag=["--json"])
        with self.assertRaisesRegex(ValueError, "json_flag"):
            evaluator.evaluate(self._dataset(["a"]), "job-1", _now())
        self.assertEqual(backend.submissions, [])

    def test_codex_rejects_malformed_run_env(self):
        self._write_codex_model()
        with self.assertRaisesRegex(ValueError, "mapping"):
            self._evaluator(config={**self.config, "env": [{"key": "value"}]})

    def test_codex_rejects_model_and_scenario_proxy_overrides(self):
        from util.secretauth import SecretNotPermittedError

        env = {"HTTPS_PROXY": "https://proxy.example"}
        self._write_codex_model(env=env)
        with self.assertRaises(SecretNotPermittedError):
            self._evaluator()
        self._write_codex_model()
        evaluator, backend = self._evaluator()
        with self.assertRaises(SecretNotPermittedError):
            evaluator._build_specs([{"id": "a", "env": env}], "job-1", _now())
        self.assertEqual(backend.submissions, [])

    def test_codex_rejects_job_key_overrides(self):
        self._write_codex_model()
        self.containerization.inherit_env = ["OPENAI_API_KEY"]
        with self.assertRaisesRegex(ValueError, "Job environment"):
            self._evaluator()
        self.containerization.inherit_env = []
        self.containerization.env = {"CODEX_API_KEY": "inline"}
        with self.assertRaisesRegex(ValueError, "Job environment"):
            self._evaluator()

    def test_codex_env_files_cannot_replace_auth(self):
        self._write_codex_model()
        evaluator, _ = self._evaluator()
        env_dir = os.path.join(self.tmp, "env_files", ".codex")
        os.makedirs(env_dir)
        with open(os.path.join(env_dir, "auth.json"), "w") as f:
            f.write("{}")
        scenario = {"id": "a", "env_files": ["./.codex/auth.json"]}
        with unittest.mock.patch.object(evaluator, "_session_dir", return_value=self.tmp):
            with self.assertRaisesRegex(ValueError, "cannot replace"):
                evaluator._build_specs([scenario], "job-1", _now())

    def test_rejects_generator_class(self):
        # get_generator uses `generator_class` and ignores `generator`.
        path = os.path.join(self.tmp, "custom.yaml")
        with open(path, "w") as f:
            yaml.safe_dump({"generator": "claude_code",
                            "generator_class": "subprocess:Popen"}, f)
        with self.assertRaisesRegex(ValueError, "generator_class"):
            ContainerAgentEvaluator(
                {"model_config": path}, self.containerization, FakeBackend(
                    self.containerization))

    def test_rejects_non_path_model_config(self):
        with self.assertRaisesRegex(ValueError, "model_config"):
            ContainerAgentEvaluator(
                {"model_config": {"generator": "claude_code"}},
                self.containerization,
                FakeBackend(self.containerization),
            )

    def test_rejects_disabled_containerization(self):
        with self.assertRaisesRegex(ValueError, "containerization.enabled"):
            ContainerAgentEvaluator(
                self.config, ContainerizationConfig(enabled=False))


class TestScenarioExpansion(_EvaluatorTestBase):

    def test_splits_a_bundled_evalset_into_one_case_each(self):
        scenarios = ContainerAgentEvaluator._expand_scenarios(
            self._dataset(["a", "b", "c"]))
        self.assertEqual([s["id"] for s in scenarios], ["a", "b", "c"])

    def test_accepts_a_bare_scenario_payload(self):
        item = EvalGeminiCliRequest(
            id="0", payload=json.dumps({"id": "solo", "starting_prompt": "hi"}))
        scenarios = ContainerAgentEvaluator._expand_scenarios([item])
        self.assertEqual([s["id"] for s in scenarios], ["solo"])

    def test_accepts_an_already_decoded_payload(self):
        item = EvalGeminiCliRequest(
            id="0", payload={"scenarios": [{"id": "x"}]})
        scenarios = ContainerAgentEvaluator._expand_scenarios([item])
        self.assertEqual([s["id"] for s in scenarios], ["x"])

    def test_skips_unparseable_payloads_without_failing_the_run(self):
        good = EvalGeminiCliRequest(id="1", payload=json.dumps({"id": "ok"}))
        bad = EvalGeminiCliRequest(id="2", payload="{not json")
        scenarios = ContainerAgentEvaluator._expand_scenarios([bad, good])
        self.assertEqual([s["id"] for s in scenarios], ["ok"])


class TestEvaluate(_EvaluatorTestBase):

    def test_submits_one_container_per_scenario_with_run_config(self):
        evaluator, backend = self._evaluator()
        evaluator.evaluate(self._dataset(["a", "b", "c"]), "job-1", _now())
        self.assertEqual(backend.prepared_configs, [self.containerization])
        self.assertEqual(len(backend.submissions), 3)
        self.assertEqual(
            sorted(s[0].case_id for s in backend.submissions), ["a", "b", "c"])
        self.assertEqual(
            backend.submitted_configs, [self.containerization] * 3)

    def test_prepare_failure_aborts_before_submit_and_releases_shared_backend(self):
        class FailingPrepareBackend(FakeBackend):
            def prepare(self, config):
                raise ValueError("missing service account")

        shared = FailingPrepareBackend(self.containerization)
        evaluator = ContainerAgentEvaluator(
            self.config, self.containerization, backend=None)
        with unittest.mock.patch(
            "evaluator.containeragentevaluator.acquire_shared_backend",
            return_value=shared,
        ), unittest.mock.patch(
            "evaluator.containeragentevaluator.release_shared_backend",
        ) as release:
            with self.assertRaisesRegex(ValueError, "missing service account"):
                evaluator.evaluate(self._dataset(["a", "b"]), "job-1", _now())
        self.assertEqual(shared.submissions, [])
        release.assert_called_once_with(shared)

    def test_spreads_cases_round_robin_over_pools(self):
        evaluator, backend = self._evaluator()
        evaluator.evaluate(self._dataset(["a", "b", "c", "d"]), "job-1", _now())
        pools = sorted(s[1] for s in backend.submissions)
        self.assertEqual(pools, ["pool-a", "pool-a", "pool-b", "pool-b"])

    def test_aggregates_results_from_every_container(self):
        evaluator, backend = self._evaluator()
        outputs, scores = evaluator.evaluate(
            self._dataset(["a", "b"]), "job-1", _now())
        self.assertEqual(sorted(o["eval_id"] for o in outputs), ["a", "b"])
        self.assertEqual(sorted(s["id"] for s in scores), ["a", "b"])

    def test_passes_the_case_deadline_to_the_backend(self):
        evaluator, backend = self._evaluator()
        evaluator.evaluate(self._dataset(["a"]), "job-1", _now())
        _, _, deadline = backend.submissions[0]
        # eval_case_timeout 60s + the default 10m grace.
        self.assertEqual(deadline, 660)

    def test_wait_budget_uses_clamped_poll_interval(self):
        cfg = ContainerizationConfig(
            enabled=True,
            image="img:latest",
            worker_pools=[WorkerPool(name="pool-a")],
            poll_interval_seconds=0,
        )
        evaluator, backend = self._evaluator(containerization=cfg)
        evaluator.evaluate(self._dataset(["a"]), "job-1", _now())
        # Must stay strictly above deadline (660) even when poll_interval is 0.
        self.assertGreater(backend.wait_timeouts[0], 660)

    def test_scenario_timeout_overrides_the_run_timeout(self):
        evaluator, backend = self._evaluator()
        payload = {
            "scenarios": [
                {"id": "a", "starting_prompt": "x", "eval_case_timeout": "5m"}
            ]
        }
        evaluator.evaluate(
            [EvalGeminiCliRequest(id="0", payload=json.dumps(payload))],
            "job-1", _now())
        self.assertEqual(backend.submissions[0][2], 300 + 600)

    def test_a_failed_case_becomes_a_failure_row_not_a_silent_drop(self):
        backend = FakeBackend(self.containerization, fail_case_ids={"b"})
        evaluator, _ = self._evaluator(backend)
        outputs, scores = evaluator.evaluate(
            self._dataset(["a", "b"]), "job-1", _now())

        self.assertEqual(len(outputs), 2)
        failure = next(o for o in outputs if o["eval_id"] == "b")
        self.assertEqual(failure["returncode"], 1)
        self.assertIn("no result payload", failure["stderr"])
        self.assertEqual(failure["job_id"], "job-1")
        self.assertEqual(failure["failure_category"], "infrastructure")
        self.assertNotIn("artifact_uri", failure)
        # The healthy case still contributes its score; the failed one does not.
        self.assertEqual([s["id"] for s in scores], ["a"])

    def test_failure_row_and_zero_row_carry_artifact_uri_through_csv(self):
        from reporting import report
        from reporting.csv import CsvReporter

        results = {
            "a": CaseResult(
                case_id="a",
                agent_results=[{"eval_id": "a", "fake_home": "/pod/a"}],
                scoring_results=[{"id": "a", "score": 1}],
                artifact_uri="gs://bkt/results/job-1/a.zip",
            ),
            "b": CaseResult(
                case_id="b",
                error="agent crashed",
                artifact_uri="gs://bkt/results/job-1/b.zip",
            ),
            # Defense-in-depth zero-row guard must preserve artifact_uri too.
            "c": CaseResult(
                case_id="c",
                agent_results=[],
                scoring_results=[],
                artifact_uri="gs://bkt/results/job-1/c.zip",
            ),
        }
        evaluator, _ = self._evaluator(
            FakeBackend(self.containerization, results=results),
            config={**self.config, "reporting": {"gcs_artifacts": {"bucket": "bkt"}}},
        )
        outputs, _ = evaluator.evaluate(
            self._dataset(["a", "b", "c"]), "job-1", _now())
        by_id = {o["eval_id"]: o for o in outputs}
        for cid in ("a", "b", "c"):
            self.assertEqual(
                by_id[cid]["artifact_uri"], f"gs://bkt/results/job-1/{cid}.zip"
            )
            self.assertIsNone(by_id[cid]["fake_home"])

        out_dir = os.path.join(self.tmp, "csv_out")
        df = report.get_dataframe(outputs)
        CsvReporter({"output_directory": out_dir}, "job-1", _now()).store(
            df, report.STORETYPE.EVALS
        )
        with open(os.path.join(out_dir, "job-1", "evals.csv")) as f:
            csv_text = f.read()
        for cid in ("a", "b", "c"):
            self.assertIn(f"gs://bkt/results/job-1/{cid}.zip", csv_text)

    def test_untrusted_and_mismatched_artifact_uris_are_dropped(self):
        config = {
            **self.config,
            "reporting": {
                "gcs_artifacts": {
                    "bucket": "expected-bkt",
                    "path_prefix": "custom/runs",
                }
            },
        }
        results = {
            "a": CaseResult(
                case_id="a",
                agent_results=[{
                    "eval_id": "a",
                    "artifact_uri": "gs://attacker/spoof.zip",
                }],
                scoring_results=[{"id": "a", "score": 1}],
                artifact_uri="gs://expected-bkt/custom/runs/job-1/a.zip",
            ),
            "b": CaseResult(
                case_id="b",
                agent_results=[{
                    "eval_id": "b",
                    "artifact_uri": "gs://attacker/wrong.zip",
                }],
                scoring_results=[{"id": "b", "score": 1}],
                artifact_uri="gs://attacker/wrong.zip",
            ),
            "c": CaseResult(
                case_id="c",
                agent_results=[{
                    "eval_id": "c",
                    "artifact_uri": "javascript:alert(1)",
                }],
                scoring_results=[{"id": "c", "score": 1}],
            ),
            "d": CaseResult(
                case_id="d",
                error="crashed",
                artifact_uri="gs://attacker/fail.zip",
            ),
            "e": CaseResult(
                case_id="e",
                error="crashed",
                artifact_uri="   ",
            ),
            # Same bucket, but wrong case_id / job_id / path_prefix.
            "f": CaseResult(
                case_id="f",
                agent_results=[{"eval_id": "f"}],
                scoring_results=[{"id": "f", "score": 1}],
                artifact_uri="gs://expected-bkt/custom/runs/job-1/a.zip",
            ),
            "g": CaseResult(
                case_id="g",
                agent_results=[{"eval_id": "g"}],
                scoring_results=[{"id": "g", "score": 1}],
                artifact_uri="gs://expected-bkt/custom/runs/other-job/g.zip",
            ),
            "h": CaseResult(
                case_id="h",
                error="crashed",
                artifact_uri="gs://expected-bkt/results/job-1/h.zip",
            ),
        }
        evaluator, _ = self._evaluator(
            FakeBackend(self.containerization, results=results),
            config=config,
        )
        with self.assertLogs(level="WARNING") as logs:
            outputs, _ = evaluator.evaluate(
                self._dataset(["a", "b", "c", "d", "e", "f", "g", "h"]),
                "job-1",
                _now(),
            )
        by_id = {o["eval_id"]: o for o in outputs}
        self.assertEqual(
            by_id["a"]["artifact_uri"],
            "gs://expected-bkt/custom/runs/job-1/a.zip",
        )
        for cid in ("b", "c", "d", "e", "f", "g", "h"):
            self.assertNotIn("artifact_uri", by_id[cid])
        log_text = "\n".join(logs.output)
        self.assertIn(
            "expected 'gs://expected-bkt/custom/runs/job-1/f.zip'", log_text
        )
        self.assertIn("Ignoring invalid artifact_uri", log_text)

    def test_non_gcs_delegated_and_blank_bucket_runs_drop_spoofed_artifact_uris(
        self,
    ):
        for reporting in (
            None,
            {"gcs_artifacts": {"bucket": "bkt", "delegated": True}},
            {"gcs_artifacts": {"bucket": "   "}},
        ):
            cfg = (
                dict(self.config)
                if reporting is None
                else {**self.config, "reporting": reporting}
            )
            results = {
                "a": CaseResult(
                    case_id="a",
                    agent_results=[{
                        "eval_id": "a",
                        "artifact_uri": "gs://attacker/ok.zip",
                    }],
                    scoring_results=[{"id": "a", "score": 1}],
                    artifact_uri="gs://attacker/ok.zip",
                ),
                "b": CaseResult(
                    case_id="b",
                    error="crashed",
                    artifact_uri="gs://attacker/fail.zip",
                ),
            }
            evaluator, _ = self._evaluator(
                FakeBackend(self.containerization, results=results),
                config=cfg,
            )
            with self.assertLogs(level="WARNING") as logs:
                outputs, _ = evaluator.evaluate(
                    self._dataset(["a", "b"]), "job-1", _now())
            for row in outputs:
                self.assertNotIn("artifact_uri", row)
            self.assertIn("gcs_artifacts is not enabled", "\n".join(logs.output))

    def test_a_run_with_a_result_for_every_case_is_complete(self):
        evaluator, _ = self._evaluator()
        evaluator.evaluate(self._dataset(["a", "b"]), "job-1", _now())
        self.assertIsNone(evaluator.incomplete_reason)

    def test_a_case_without_a_result_makes_the_run_incomplete(self):
        backend = FakeBackend(self.containerization, fail_case_ids={"b"})
        evaluator, _ = self._evaluator(backend)
        evaluator.evaluate(self._dataset(["a", "b", "c"]), "job-1", _now())
        self.assertEqual(
            evaluator.incomplete_reason,
            "1 of 3 eval case(s) produced no result (infrastructure: 1). "
            "First: b: Case container produced no result payload.")

    def test_incomplete_reason_counts_the_cases_of_each_category(self):
        results = {
            # A case that reports its own error has no category.
            "a": CaseResult(
                case_id="a",
                error="\nValueError: boom\nTraceback (most recent call last):"),
            "b": CaseResult(
                case_id="b", error="unschedulable",
                failure_category="capacity"),
            "c": CaseResult(
                case_id="c", error="killed", timed_out=True,
                failure_category="timeout"),
            "d": CaseResult(
                case_id="d", error="evicted", failure_category="capacity"),
        }
        evaluator, _ = self._evaluator(
            FakeBackend(self.containerization, results=results))
        evaluator.evaluate(
            self._dataset(["a", "b", "c", "d", "e"]), "job-1", _now())
        self.assertEqual(
            evaluator.incomplete_reason,
            "4 of 5 eval case(s) produced no result (capacity: 2, "
            "case error: 1, timeout: 1). First: a: ValueError: boom")

    def test_incomplete_reason_keeps_a_long_error_short(self):
        # The reason goes into the status details of the Eval RPC.
        results = {"a": CaseResult(case_id="a", error="x" * 5000)}
        evaluator, _ = self._evaluator(
            FakeBackend(self.containerization, results=results))
        evaluator.evaluate(self._dataset(["a"]), "job-1", _now())
        self.assertLess(len(evaluator.incomplete_reason), 400)

    def test_a_successful_result_with_zero_rows_is_treated_as_failure(self):
        results = {
            "a": CaseResult(
                case_id="a",
                agent_results=[],
                scoring_results=[],
                agent_version="claude@2.1.0",
            )
        }
        backend = FakeBackend(self.containerization, results=results)
        evaluator, _ = self._evaluator(backend)
        outputs, scores = evaluator.evaluate(
            self._dataset(["a"]), "job-1", _now())

        self.assertEqual(len(outputs), 1)
        self.assertEqual(outputs[0]["returncode"], 1)
        self.assertIn("without producing any result rows", outputs[0]["stderr"])
        self.assertEqual(outputs[0]["failure_category"], "infrastructure")
        self.assertEqual(scores, [])
        # Cleanup must treat it as failed so failed-job retention keeps it.
        self.assertEqual(backend.cleanups, [("job-a", False)])
        self.assertEqual(evaluator.agent_version, "claude@2.1.0")

    def test_cleans_up_every_container(self):
        backend = FakeBackend(self.containerization, fail_case_ids={"b"})
        evaluator, _ = self._evaluator(backend)
        evaluator.evaluate(self._dataset(["a", "b"]), "job-1", _now())
        self.assertEqual(
            sorted(backend.cleanups), [("job-a", True), ("job-b", False)])

    def test_empty_dataset_short_circuits(self):
        evaluator, backend = self._evaluator()
        outputs, scores = evaluator.evaluate([], "job-1", _now())
        self.assertEqual((outputs, scores), ([], []))
        self.assertEqual(backend.submissions, [])
        self.assertEqual(backend.prepared_configs, [])

    def test_specs_carry_the_inlined_model_config(self):
        evaluator, backend = self._evaluator()
        evaluator.evaluate(self._dataset(["a"]), "job-1", _now())
        spec = backend.submissions[0][0]
        self.assertEqual(spec.job_id, "job-1")
        self.assertIn("generator: claude_code", "".join(spec.model_files.values()))
        self.assertNotIn("containerization", spec.config)

    def test_a_backend_that_raises_does_not_sink_the_run(self):
        class ExplodingBackend(FakeBackend):
            def wait(self, handle, timeout_seconds=None, cancel_event=None):
                if handle.case_id == "b":
                    raise RuntimeError("api down")
                return super().wait(handle, timeout_seconds)

        backend = ExplodingBackend(self.containerization)
        evaluator, _ = self._evaluator(backend)
        outputs, scores = evaluator.evaluate(
            self._dataset(["a", "b"]), "job-1", _now())

        self.assertEqual(len(outputs), 2)
        failure = next(o for o in outputs if o["eval_id"] == "b")
        self.assertIn("api down", failure["stderr"])
        self.assertEqual([s["id"] for s in scores], ["a"])

    def test_strips_answer_keys_from_pod_spec_and_scores_on_server(self):
        payload = {
            "scenarios": [{
                "id": "s1",
                "starting_prompt": "list instances",
                "max_turns": 1,
                "conversation_plan": "secret single-turn plan",
                "expected_trajectory": ["cloud-sql__list_instances"],
                "expected_skills": ["sql-admin"],
                "binary_rubric": ["must list instances"],
            }]
        }
        config = {
            **self.config,
            "scorers": {
                "trajectory_matcher": {},
                "skills_trajectory": {},
            },
        }
        results = {
            "s1": CaseResult(
                case_id="s1",
                agent_results=[{
                    "eval_id": "spoofed_id",
                    "job_id": "spoofed_job",
                    "scenario": {"expected_trajectory": []},
                    "prompt": "spoofed prompt",
                    "generated_sql": "SELECT 'forged'",
                    "failure_category": "capacity",
                    "worker_pool": "spoofed-pool",
                    "container_ref": "spoofed-pod",
                    "conversation_history": json.dumps(
                        [{"user": "list instances", "agent": "done"}]
                    ),
                    "accumulated_tools": ["cloud-sql__list_instances"],
                    "accumulated_skills": ["sql-admin"],
                }],
                # Forged score from the pod must be ignored.
                scoring_results=[{
                    "id": "s1",
                    "comparator": "trajectory_matcher",
                    "score": 0.0,
                }],
            )
        }
        evaluator, backend = self._evaluator(
            FakeBackend(self.containerization, results=results),
            config=config,
        )
        with self.assertLogs(level="WARNING") as logs:
            outputs, scores = evaluator.evaluate(
                [EvalGeminiCliRequest(id="0", payload=json.dumps(payload))],
                "job-1",
                _now(),
            )

        spec = backend.submissions[0][0]
        self.assertEqual(spec.config["scorers"], {})
        for forbidden in (
            "conversation_plan",
            "expected_trajectory",
            "expected_skills",
            "binary_rubric",
        ):
            self.assertNotIn(forbidden, spec.scenario)

        # Output row has server-trusted identity and full scenario restored,
        # and server-owned infra/failure fields stripped.
        self.assertEqual(outputs[0]["eval_id"], "s1")
        self.assertEqual(outputs[0]["job_id"], "job-1")
        self.assertEqual(outputs[0]["prompt"], "list instances")
        self.assertEqual(outputs[0]["generated_sql"], "skipped")
        for stripped in ("failure_category", "worker_pool", "container_ref"):
            self.assertNotIn(stripped, outputs[0])
        self.assertEqual(
            outputs[0]["scenario"]["expected_trajectory"],
            ["cloud-sql__list_instances"],
        )

        # Server computed real 100.0 scores and dropped the forged pod score.
        by_comp = {s["comparator"]: s["score"] for s in scores}
        self.assertEqual(
            by_comp,
            {"trajectory_matcher": 100.0, "skills_trajectory": 100.0},
        )
        self.assertIn("unexpected pod score row", "\n".join(logs.output))

    def test_accepts_only_configured_pod_scorers_and_drops_forged_or_duplicates(
        self,
    ):
        config = {
            **self.config,
            "dialects": ["postgres"],
            "database": "testdb",
            "scorers": {
                "dbt_compile": {},
                "my_df": {"type": "dataform_compile", "scorer_name": "df_ok"},
                "turn_count": {},
            },
        }
        results = {
            "a": CaseResult(
                case_id="a",
                agent_results=[{
                    "eval_id": "a",
                    "conversation_history": json.dumps(
                        [{"user": "do a", "agent": "ok"}]
                    ),
                }],
                scoring_results=[
                    {
                        "id": "spoofed",
                        "job_id": "spoofed-job",
                        "comparator": "dbt_compile",
                        "score": 100.0,
                        "generated_sql": None,
                        "injected_col": "evil",
                    },
                    # Duplicate pod score for dbt_compile must be dropped.
                    {
                        "id": "a",
                        "comparator": "dbt_compile",
                        "score": 0.0,
                    },
                    # Unhashable comparator values must not crash evaluation.
                    {
                        "id": "a",
                        "comparator": ["dbt_compile"],
                        "score": 100.0,
                    },
                    {
                        "id": "a",
                        "comparator": {"name": "dbt_compile"},
                        "score": 100.0,
                    },
                    # Named pod scorer using custom scorer_name is allowed.
                    {
                        "id": "spoofed",
                        "comparator": "df_ok",
                        "score": 100.0,
                    },
                    # Server-side scorer forged by pod must be dropped.
                    {
                        "id": "a",
                        "comparator": "turn_count",
                        "score": 999.0,
                    },
                    # Non-dict entry must be dropped.
                    "bad-row",
                ],
            )
        }
        evaluator, backend = self._evaluator(
            FakeBackend(self.containerization, results=results),
            config=config,
        )
        with self.assertLogs(level="WARNING") as logs:
            _, scores = evaluator.evaluate(
                self._dataset(["a"]), "job-1", _now())

        spec = backend.submissions[0][0]
        self.assertEqual(set(spec.config["scorers"]), {"dbt_compile", "my_df"})
        by_comp = [s["comparator"] for s in scores]
        self.assertEqual(by_comp, ["dbt_compile", "df_ok", "turn_count"])
        dbt_row = next(s for s in scores if s["comparator"] == "dbt_compile")
        self.assertEqual(dbt_row["id"], "a")
        self.assertEqual(dbt_row["job_id"], "job-1")
        self.assertEqual(dbt_row["dialects"], ["postgres"])
        self.assertEqual(dbt_row["database"], "testdb")
        self.assertEqual(dbt_row["generated_sql"], "skipped")
        self.assertNotIn("injected_col", dbt_row)
        self.assertEqual(dbt_row["score"], 100.0)
        turn_row = next(s for s in scores if s["comparator"] == "turn_count")
        self.assertEqual(turn_row["score"], 1)
        log_text = "\n".join(logs.output)
        self.assertIn("duplicate pod score row", log_text)
        self.assertIn("untrusted pod score comparator 'turn_count'", log_text)

    def test_pod_scores_with_invalid_score_values_are_rejected(self):
        config = {**self.config, "scorers": {"dbt_compile": {}}}
        for bad_score in (
            "not-a-number",
            True,
            False,
            float("nan"),
            float("inf"),
            -1.0,
            100.1,
            [100],
        ):
            with self.subTest(bad_score=bad_score):
                results = {
                    "a": CaseResult(
                        case_id="a",
                        agent_results=[{"eval_id": "a"}],
                        scoring_results=[{
                            "comparator": "dbt_compile",
                            "score": bad_score,
                        }],
                    )
                }
                evaluator, _ = self._evaluator(
                    FakeBackend(self.containerization, results=results),
                    config=config,
                )
                with self.assertLogs(level="WARNING"):
                    _, scores = evaluator.evaluate(
                        self._dataset(["a"]), "job-1", _now())
                self.assertEqual(scores, [])

    def test_cancellation_during_server_scoring_marks_case_cancelled(self):
        from container.cancellation import cancel_session
        from work.agentscorework import AgentScoreWork

        config = {**self.config, "session_id": "rpc-score-cancel"}

        class CancelAfterWaitBackend(FakeBackend):
            def wait(self, handle, timeout_seconds=None, cancel_event=None):
                res = super().wait(handle, timeout_seconds, cancel_event)
                # Simulate RPC cancellation arriving right before scoring.
                cancel_session("rpc-score-cancel")
                return res

        evaluator, _ = self._evaluator(
            CancelAfterWaitBackend(self.containerization),
            config=config,
        )
        with unittest.mock.patch.object(
            AgentScoreWork, "run"
        ) as score_run:
            outputs, scores = evaluator.evaluate(
                self._dataset(["a"]), "job-1", _now())

        score_run.assert_not_called()
        self.assertEqual(scores, [])
        self.assertEqual(outputs[0]["failure_category"], "cancelled")
        self.assertIn("Cancelled", outputs[0]["stderr"])
        self.assertIn("cancelled: 1", evaluator.incomplete_reason)

    def test_multi_row_or_non_dict_agent_results_are_rejected(self):
        results = {
            "a": CaseResult(
                case_id="a",
                agent_results=[{"eval_id": "a"}, {"eval_id": "a"}],
            ),
            "b": CaseResult(
                case_id="b",
                agent_results=["not-a-dict"],
            ),
        }
        backend = FakeBackend(self.containerization, results=results)
        evaluator, _ = self._evaluator(backend)
        outputs, scores = evaluator.evaluate(
            self._dataset(["a", "b"]), "job-1", _now())

        self.assertEqual(scores, [])
        self.assertEqual(len(outputs), 2)
        for row in outputs:
            self.assertEqual(row["returncode"], 1)
            self.assertEqual(row["failure_category"], "infrastructure")
            self.assertIn("invalid result rows", row["stderr"])
        self.assertEqual(
            sorted(backend.cleanups), [("job-a", False), ("job-b", False)])

    def test_server_scoring_error_fails_only_affected_case(self):
        from work.agentscorework import AgentScoreWork

        orig_run = AgentScoreWork.run

        def flaky_score(work_self, *args, **kwargs):
            if work_self.eval_output.get("eval_id") == "b":
                raise RuntimeError("judge exploded")
            return orig_run(work_self, *args, **kwargs)

        evaluator, _ = self._evaluator()
        with unittest.mock.patch.object(
            AgentScoreWork, "run", flaky_score
        ):
            outputs, scores = evaluator.evaluate(
                self._dataset(["a", "b"]), "job-1", _now())

        self.assertEqual([s["id"] for s in scores], ["a"])
        by_id = {o["eval_id"]: o for o in outputs}
        self.assertIn("judge exploded", by_id["b"]["stderr"])
        self.assertEqual(by_id["b"]["failure_category"], "infrastructure")
        self.assertIn("1 of 2 eval case(s)", evaluator.incomplete_reason)

    def test_server_scoring_preserves_rpc_id_contextvar_across_threads(self):
        from util.context import rpc_id_var
        from work.agentscorework import AgentScoreWork

        seen_rpc_ids = []

        def capture_rpc_id(work_self, *args, **kwargs):
            seen_rpc_ids.append(rpc_id_var.get())
            return work_self.eval_output

        evaluator, _ = self._evaluator()
        token = rpc_id_var.set("sess-ctx-42")
        try:
            with unittest.mock.patch.object(
                AgentScoreWork, "run", capture_rpc_id
            ):
                evaluator.evaluate(
                    self._dataset(["a", "b", "c"]), "job-1", _now())
        finally:
            rpc_id_var.reset(token)

        self.assertEqual(seen_rpc_ids, ["sess-ctx-42"] * 3)

    def test_server_scoring_reraises_mcp_policy_and_config_errors(self):
        from generators.models.mcp_tools import (
            McpToolsInvalidConfigError,
            McpToolsNotPermittedError,
        )
        from work.agentscorework import AgentScoreWork

        for exc_cls in (
            McpToolsNotPermittedError,
            McpToolsInvalidConfigError,
        ):
            for case_ids in (["a"], ["a", "b"]):
                with self.subTest(exc=exc_cls.__name__, cases=case_ids):
                    evaluator, _ = self._evaluator()
                    with unittest.mock.patch.object(
                        AgentScoreWork,
                        "run",
                        side_effect=exc_cls("blocked mcp config"),
                    ):
                        with self.assertRaises(exc_cls):
                            evaluator.evaluate(
                                self._dataset(case_ids), "job-1", _now()
                            )

    def test_mcp_errors_cancel_pending_server_scores_without_waiting(self):
        from generators.models.mcp_tools import (
            McpToolsInvalidConfigError,
            McpToolsNotPermittedError,
        )

        evaluator, _ = self._evaluator()
        for exc_cls in (McpToolsNotPermittedError, McpToolsInvalidConfigError):
            with self.subTest(exc=exc_cls.__name__):
                failed = concurrent.futures.Future()
                failed.set_exception(exc_cls("blocked mcp config"))
                pending = concurrent.futures.Future()
                # Call scoring directly so the mock cannot replace the dispatch pool.
                with unittest.mock.patch("concurrent.futures.ThreadPoolExecutor") as executor:
                    pool = executor.return_value
                    pool.submit.side_effect = [failed, pending]
                    with self.assertRaises(exc_cls):
                        evaluator._score_cases_on_server(
                            [{}, {}], [], {"turn_count": {}}, cancelled=None
                        )
                self.assertTrue(pending.cancelled())
                pool.shutdown.assert_called_once_with(wait=False, cancel_futures=True)


class TestMultiTrial(_EvaluatorTestBase):

    def test_expands_each_trial_into_its_own_container_and_sets_expected_trials(self):
        config = {**self.config, "num_trials": 3}
        payload = {
            "scenarios": [
                {"id": "s1", "starting_prompt": "p1"},
                {"id": "s2", "starting_prompt": "p2", "num_trials": 2},
                {"id": "s3", "starting_prompt": "p3", "num_trials": 5},
            ]
        }
        evaluator, backend = self._evaluator(config=config)
        with self.assertLogs(level="WARNING") as logs:
            evaluator.evaluate(
                [EvalGeminiCliRequest(id="0", payload=json.dumps(payload))],
                "job-1", _now())

        self.assertIn("above the run value 3", "\n".join(logs.output))
        self.assertIn("run at the same time", "\n".join(logs.output))
        self.assertEqual(evaluator.expected_trials, {"s1": 3, "s2": 2, "s3": 3})
        self.assertIsNone(evaluator.incomplete_reason)
        submitted_ids = sorted(s[0].case_id for s in backend.submissions)
        self.assertEqual(submitted_ids, [
            "s1_trial_0", "s1_trial_1", "s1_trial_2",
            "s2_trial_0", "s2_trial_1",
            "s3_trial_0", "s3_trial_1", "s3_trial_2",
        ])
        for spec, _, _ in backend.submissions:
            self.assertNotIn("num_trials", spec.config)
            self.assertNotIn("num_trials", spec.scenario)
            self.assertIn("prompt_id", spec.scenario)
            self.assertIn("trial_index", spec.scenario)
            # `shared_sub_goals` stays on the server and is stripped from pods.
            self.assertNotIn("shared_sub_goals", spec.scenario)

    def test_failed_trial_row_carries_prompt_id_and_trial_index(self):
        config = {**self.config, "num_trials": 2}
        backend = FakeBackend(
            self.containerization, fail_case_ids={"a_trial_1"})
        evaluator, _ = self._evaluator(backend=backend, config=config)
        outputs, _ = evaluator.evaluate(self._dataset(["a"]), "job-1", _now())

        failed = next(o for o in outputs if o["eval_id"] == "a_trial_1")
        self.assertEqual(failed["prompt_id"], "a")
        self.assertEqual(failed["trial_index"], 1)

    def test_multi_trial_scores_carry_server_trusted_prompt_id_and_trial_index(
        self,
    ):
        config = {
            **self.config,
            "num_trials": 2,
            "scorers": {"dbt_compile": {}, "turn_count": {}},
        }
        results = {
            f"a_trial_{idx}": CaseResult(
                case_id=f"a_trial_{idx}",
                agent_results=[{
                    "eval_id": "spoofed",
                    "prompt_id": "spoofed",
                    "trial_index": 99,
                    "conversation_history": json.dumps(
                        [{"user": "do a", "agent": "ok"}]
                    ),
                }],
                scoring_results=[{
                    "id": "spoofed",
                    "prompt_id": "spoofed",
                    "trial_index": 99,
                    "comparator": "dbt_compile",
                    "score": 100.0,
                }],
            )
            for idx in (0, 1)
        }
        evaluator, _ = self._evaluator(
            FakeBackend(self.containerization, results=results),
            config=config,
        )
        _, scores = evaluator.evaluate(self._dataset(["a"]), "job-1", _now())

        self.assertEqual(len(scores), 4)
        for idx in (0, 1):
            for comp in ("dbt_compile", "turn_count"):
                row = next(
                    s for s in scores
                    if s["id"] == f"a_trial_{idx}" and s["comparator"] == comp
                )
                self.assertEqual(row["prompt_id"], "a")
                self.assertEqual(row["trial_index"], idx)

    def test_multi_trial_goal_completion_shares_sub_goals_on_server(self):
        from scorers import goalcompletionrate

        config = {
            **self.config,
            "num_trials": 3,
            "scorers": {"goal_completion": {"model_config": "judge.yaml"}},
        }
        payload = {
            "scenarios": [
                {"id": "s1", "starting_prompt": "p1",
                 "conversation_plan": "Plan A."},
                {"id": "once", "starting_prompt": "p2",
                 "conversation_plan": "Plan B.", "num_trials": 1},
            ]
        }
        lock = threading.Lock()
        prompts_by_plan = {"Plan A.": [], "Plan B.": []}
        sub_goal_counter = [0]

        def fake_generate(prompt):
            with lock:
                for plan in prompts_by_plan:
                    if plan in prompt:
                        prompts_by_plan[plan].append(prompt)
                if "Conversation History" not in prompt:
                    sub_goal_counter[0] += 1
                    goal = f"Shared goal {sub_goal_counter[0]}."
                    return json.dumps({"sub_goals": [{"goal": goal}]})
            if "**Success Criteria:**" in prompt:
                return json.dumps({
                    "success_criteria": [
                        {"index": 1, "met": True, "reasoning": "ok"}
                    ]
                })
            return json.dumps({
                "sub_goals": [
                    {"goal": "Single-trial goal.", "met": True,
                     "reasoning": "ok"}
                ]
            })

        judge = unittest.mock.MagicMock(spec=["generate"])
        judge.generate.side_effect = fake_generate
        evaluator, backend = self._evaluator(config=config)

        with unittest.mock.patch.dict(
            goalcompletionrate._PLAN_SUB_GOALS, clear=True
        ), unittest.mock.patch(
            "scorers.goalcompletionrate.get_generator", return_value=judge
        ):
            _, scores = evaluator.evaluate(
                [EvalGeminiCliRequest(id="0", payload=json.dumps(payload))],
                "job-1", _now())
            stored = dict(goalcompletionrate._PLAN_SUB_GOALS)

        # Pod specs never receive `shared_sub_goals`.
        for spec, _, _ in backend.submissions:
            self.assertNotIn("shared_sub_goals", spec.scenario)

        # `s1` makes one list call and shares it across all 3 server trials.
        key = ("job-1", "judge.yaml", "Plan A.")
        self.assertEqual(sub_goal_counter[0], 1)
        self.assertEqual(len(prompts_by_plan["Plan A."]), 4)
        self.assertEqual(list(stored.keys()), [key])
        winning_goal = stored[key][0]
        s1_rows = [
            s for s in scores
            if s["comparator"] == "goal_completion"
            and s.get("prompt_id") == "s1"
        ]
        self.assertEqual(len(s1_rows), 3)
        for row in s1_rows:
            self.assertEqual(row["score"], 100.0)
            self.assertIn(f"[MET] {winning_goal}", row["comparison_logs"])

        # `once` runs one trial, so it makes one judge call and stores nothing.
        self.assertEqual(len(prompts_by_plan["Plan B."]), 1)
        self.assertIn("Conversation History", prompts_by_plan["Plan B."][0])

    def test_validates_num_trials_in_run_config_and_scenarios(self):
        with self.assertRaisesRegex(ValueError, "num_trials"):
            self._evaluator(config={**self.config, "num_trials": 0})

        evaluator, _ = self._evaluator()
        bad_payload = {
            "scenarios": [{"id": "a", "starting_prompt": "x", "num_trials": 0}]
        }
        with self.assertRaisesRegex(ValueError, "scenario a"):
            evaluator.evaluate(
                [EvalGeminiCliRequest(id="0", payload=json.dumps(bad_payload))],
                "job-1", _now())


class TestProductionBehaviour(_EvaluatorTestBase):

    def test_agent_version_comes_from_the_case_results(self):
        results = {"a": CaseResult(case_id="a", agent_results=[{"eval_id": "a"}],
                                   agent_version="claude@2.1.0")}
        evaluator, _ = self._evaluator(
            FakeBackend(self.containerization, results=results))
        self.assertIsNone(evaluator.agent_version)
        evaluator.evaluate(self._dataset(["a"]), "job", datetime.datetime.now())
        self.assertEqual(evaluator.agent_version, "claude@2.1.0")

    def test_pod_local_fake_home_paths_are_not_reported(self):
        # The path only existed in the case pod; on this host the GCS
        # reporter would zip whatever happens to live there.
        results = {"a": CaseResult(case_id="a", agent_results=[
            {"eval_id": "a", "fake_home": "/evalbench/.venv/fake_home_claude"}])}
        evaluator, _ = self._evaluator(
            FakeBackend(self.containerization, results=results))
        outputs, _ = evaluator.evaluate(
            self._dataset(["a"]), "job", datetime.datetime.now())
        self.assertIsNone(outputs[0]["fake_home"])

    def test_timed_out_and_capacity_failure_rows_preserve_flags(self):
        results = {
            "a": CaseResult(
                case_id="a", error="killed", timed_out=True,
                failure_category="timeout"),
            "b": CaseResult(
                case_id="b", error="unschedulable", timed_out=False,
                failure_category="capacity"),
        }
        evaluator, _ = self._evaluator(
            FakeBackend(self.containerization, results=results))
        outputs, _ = evaluator.evaluate(
            self._dataset(["a", "b"]), "job", datetime.datetime.now())
        by_id = {o["eval_id"]: o for o in outputs}
        self.assertTrue(by_id["a"]["timed_out"])
        self.assertEqual(by_id["a"]["failure_category"], "timeout")
        self.assertFalse(by_id["b"]["timed_out"])
        self.assertEqual(by_id["b"]["failure_category"], "capacity")

    def test_waits_get_the_sessions_cancellation_token(self):
        from container.cancellation import cancel_session

        config = {**self.config, "session_id": "rpc-7"}
        evaluator, backend = self._evaluator(config=config)
        evaluator.evaluate(self._dataset(["a", "b"]), "job",
                           datetime.datetime.now())
        self.assertEqual(len(backend.cancel_events), 2)
        token = backend.cancel_events[0]
        self.assertIs(token, backend.cancel_events[1])
        # The scope has closed, so a late cancel no longer reaches it.
        self.assertEqual(cancel_session("rpc-7"), 0)
        self.assertFalse(token.is_set())

    def test_a_case_cancelled_before_submit_never_reaches_the_cluster(self):
        evaluator, backend = self._evaluator()
        specs = evaluator._build_specs(
            [{"id": "a", "starting_prompt": "x"}], "job", datetime.datetime.now())
        cancelled = threading.Event()
        cancelled.set()
        result = evaluator._run_one(specs[0], cancelled)
        self.assertFalse(result.ok)
        self.assertEqual(result.failure_category, "cancelled")
        self.assertIn("Cancelled", result.error)
        self.assertEqual(backend.submissions, [])

    def test_a_case_queued_for_a_slot_gives_up_when_cancelled(self):
        self.containerization.worker_pools = [WorkerPool(name="only")]
        self.containerization.max_concurrent_per_pool = 1
        evaluator, _ = self._evaluator()
        cancelled = threading.Event()
        with evaluator.router.acquire():
            threading.Timer(0.2, cancelled.set).start()
            with self.assertRaises(SlotWaitCancelled):
                with evaluator.router.acquire(cancelled):
                    # Must raise before entering the block.
                    self.fail("acquired slot despite cancellation")

    def test_a_cancelled_case_is_logged_as_a_warning_not_an_error(self):
        # Its caller went away. That is not a fault of the server.
        results = {
            "a": CaseResult(
                case_id="a", error="Cancelled: the eval RPC was cancelled.",
                failure_category="cancelled"),
            "b": CaseResult(
                case_id="b", error="evicted",
                failure_category="infrastructure"),
        }
        evaluator, _ = self._evaluator(
            FakeBackend(self.containerization, results=results))
        with self.assertLogs(level="WARNING") as logs:
            evaluator.evaluate(self._dataset(["a", "b"]), "job", _now())
        levels = {
            record.args[0]: record.levelname
            for record in logs.records
            if str(record.msg).startswith("Eval case")
        }
        self.assertEqual(levels, {"a": "WARNING", "b": "ERROR"})

    def test_pre_cancelled_run_skips_prepare_backend_and_dispatch(self):
        # An RPC cancelled while queued in the executor must not call
        # backend.prepare(), create a shared backend, or submit any case.
        from container.cancellation import new_rpc_token

        def run():
            new_rpc_token().set()
            evaluator = ContainerAgentEvaluator(
                self.config, self.containerization)
            with unittest.mock.patch(
                "evaluator.containeragentevaluator.acquire_shared_backend",
            ) as acquire, unittest.mock.patch(
                "evaluator.containeragentevaluator._get_dispatch_executor",
            ) as get_exec:
                outputs, scores = evaluator.evaluate(
                    self._dataset(["a", "b"]), "job", _now())
            return outputs, scores, acquire, get_exec

        outputs, scores, acquire, get_exec = (
            contextvars.copy_context().run(run))
        acquire.assert_not_called()
        get_exec.assert_not_called()
        self.assertEqual(scores, [])
        self.assertEqual([o["eval_id"] for o in outputs], ["a", "b"])
        self.assertTrue(
            all(o["failure_category"] == "cancelled" for o in outputs))

    def test_single_case_runs_directly_without_dispatch_executor(self):
        caller_thread = threading.get_ident()
        submit_threads = []

        class RecordingThreadBackend(FakeBackend):
            def submit(self, spec, pool, deadline_seconds, config=None):
                submit_threads.append(threading.get_ident())
                return super().submit(
                    spec, pool, deadline_seconds, config=config)

        backend = RecordingThreadBackend(self.containerization)
        evaluator, _ = self._evaluator(backend)
        with unittest.mock.patch(
            "evaluator.containeragentevaluator._get_dispatch_executor",
        ) as get_exec:
            outputs, scores = evaluator.evaluate(
                self._dataset(["only"]), "job", _now())
        get_exec.assert_not_called()
        self.assertEqual(submit_threads, [caller_thread])
        self.assertEqual([o["eval_id"] for o in outputs], ["only"])
        self.assertEqual([s["id"] for s in scores], ["only"])

    def test_concurrent_multi_case_runs_share_dispatch_pool_bounded_by_slots(self):
        # Six concurrent multi-scenario runs share two cluster slots. Because
        # a case only enters the shared dispatch pool after holding a slot,
        # live dispatch threads stay bounded by the two slots rather than
        # multiplying by the number of concurrent RPCs.
        cfg = ContainerizationConfig(
            enabled=True,
            image="img:latest",
            worker_pools=[WorkerPool(name="pool-a"), WorkerPool(name="pool-b")],
            max_concurrent_per_pool=1,
        )

        lock = threading.Lock()
        in_flight = 0
        peak_in_flight = 0
        two_in_flight = threading.Event()
        all_six_entered = threading.Event()
        release_gate = threading.Event()
        seen_routers = set()

        class GatedBackend(FakeBackend):
            def wait(self, handle, timeout_seconds=None, cancel_event=None):
                nonlocal in_flight, peak_in_flight
                with lock:
                    in_flight += 1
                    peak_in_flight = max(peak_in_flight, in_flight)
                    if in_flight == 2:
                        two_in_flight.set()
                try:
                    release_gate.wait(timeout=10)
                    return super().wait(handle, timeout_seconds, cancel_event)
                finally:
                    with lock:
                        in_flight -= 1

        orig_acquire = WorkerPoolRouter.acquire_slot

        def tracking_acquire(
            router_self, cancel_event=None, timeout_seconds=None
        ):
            with lock:
                seen_routers.add(id(router_self))
                if len(seen_routers) == 6:
                    all_six_entered.set()
            return orig_acquire(
                router_self, cancel_event, timeout_seconds=timeout_seconds
            )

        backend = GatedBackend(cfg)
        start = threading.Barrier(6, timeout=10)
        results = {}
        errors = []

        def run_one_rpc(rpc_index):
            try:
                ev, _ = self._evaluator(backend=backend, containerization=cfg)
                ids = [f"r{rpc_index}-c{i}" for i in range(4)]
                start.wait()
                outputs, _ = ev.evaluate(
                    self._dataset(ids), f"job-{rpc_index}", _now())
                results[rpc_index] = [o["eval_id"] for o in outputs]
            except Exception as e:
                errors.append(e)

        with unittest.mock.patch.object(
            WorkerPoolRouter, "acquire_slot", tracking_acquire
        ):
            threads = [
                threading.Thread(target=run_one_rpc, args=(i,))
                for i in range(6)
            ]
            for t in threads:
                t.start()
            try:
                self.assertTrue(
                    two_in_flight.wait(timeout=10),
                    "expected 2 cases to enter backend.wait concurrently",
                )
                self.assertTrue(
                    all_six_entered.wait(timeout=10),
                    "expected all 6 concurrent RPCs to reach acquire_slot",
                )
                # While all 6 RPCs are active and both cluster slots are
                # saturated, only 2 tasks have entered the shared executor;
                # measure before releasing the slots to avoid the worker
                # handoff race. A worker can enter backend.wait before
                # submit() registers it, so take the submit lock to count.
                executor = _get_dispatch_executor()
                with executor._shutdown_lock:
                    threads_while_saturated = len(executor._threads)
            finally:
                release_gate.set()
                for t in threads:
                    t.join(timeout=30)

        self.assertEqual(errors, [])
        for i in range(6):
            self.assertEqual(results[i], [f"r{i}-c{j}" for j in range(4)])
        self.assertEqual(peak_in_flight, 2)
        self.assertEqual(threads_while_saturated, 2)

    def test_interrupt_during_single_case_cleans_up_abandoned_job(self):
        # Ctrl-C on a 1-case CLI run interrupts backend.wait on the main thread;
        # the running Job must be marked abandoned and cleaned up.
        class InterruptingBackend(FakeBackend):
            def __init__(self, config):
                super().__init__(config)
                self.abandoned_cleanups = []

            def wait(self, handle, timeout_seconds=None, cancel_event=None):
                raise KeyboardInterrupt()

            def cleanup(self, handle, succeeded):
                super().cleanup(handle, succeeded)
                if handle.abandoned:
                    self.abandoned_cleanups.append(handle.name)

        backend = InterruptingBackend(self.containerization)
        evaluator, _ = self._evaluator(backend)
        with self.assertRaises(KeyboardInterrupt):
            evaluator.evaluate(self._dataset(["only"]), "job", _now())

        self.assertEqual(backend.abandoned_cleanups, ["job-only"])
        self.assertEqual(backend.cleanups, [("job-only", False)])
        self.assertEqual(sum(evaluator.router.in_flight().values()), 0)

    def test_interrupt_while_waiting_for_slot_cancels_running_cases(self):
        # Multi-case CLI run with 2 slots and 3 cases: "a" and "b" run on the
        # dispatch pool while the main thread blocks acquiring a slot for "c".
        self.containerization.worker_pools = [WorkerPool(name="only")]
        self.containerization.max_concurrent_per_pool = 2
        backend = BlockingBackend(self.containerization)
        evaluator, _ = self._evaluator(backend)
        real_acquire = evaluator.router.acquire_slot
        calls = 0

        def interrupt_on_third(cancel_event=None, timeout_seconds=None):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise KeyboardInterrupt()
            return real_acquire(cancel_event, timeout_seconds=timeout_seconds)

        with unittest.mock.patch.object(
                evaluator.router, "acquire_slot", side_effect=interrupt_on_third):
            with self.assertRaises(KeyboardInterrupt):
                evaluator.evaluate(
                    self._dataset(["a", "b", "c"]), "job", _now())

        self.assertEqual(
            sorted(s[0].case_id for s in backend.submissions), ["a", "b"])
        self.assertEqual(sorted(backend.cancelled_waits), ["a", "b"])
        self.assertEqual(
            sorted(backend.abandoned_cleanups), ["job-a", "job-b"])
        self.assertEqual(sum(evaluator.router.in_flight().values()), 0)

    def test_an_interrupt_stops_the_running_case_and_submits_no_more(self):
        # Ctrl-C while collecting results on a multi-case run cancels in-flight
        # cases and waits for cleanup before propagating.
        self.containerization.worker_pools = [WorkerPool(name="only")]
        self.containerization.max_concurrent_per_pool = 2
        backend = BlockingBackend(self.containerization)
        evaluator, _ = self._evaluator(backend)

        def interrupt(_futures):
            self.assertTrue(backend.first_submitted.wait(timeout=10))
            raise KeyboardInterrupt()

        with unittest.mock.patch(
                "concurrent.futures.as_completed", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                evaluator.evaluate(
                    self._dataset(["a", "b"]), "job", _now())

        self.assertEqual(
            sorted(s[0].case_id for s in backend.submissions), ["a", "b"])
        self.assertEqual(sorted(backend.cancelled_waits), ["a", "b"])
        self.assertEqual(
            sorted(backend.abandoned_cleanups), ["job-a", "job-b"])
        self.assertEqual(sum(evaluator.router.in_flight().values()), 0)

    def test_session_dir_fails_closed_under_eval_server_without_context(self):
        evaluator, _ = self._evaluator(
            config={**self.config, "session_id": "../escape"})
        token = rpc_id_var.set("session-rpc-id-00001")
        try:
            with unittest.mock.patch("sys.argv", ["eval_server.py"]):
                with self.assertRaises(SessionConfinementContextError):
                    evaluator._session_dir()
                with self.assertRaises(SessionConfinementContextError):
                    evaluator._confined_session_dir()
        finally:
            rpc_id_var.reset(token)

        evaluator_valid, _ = self._evaluator(
            config={**self.config, "session_id": "session-config-00001"})
        with unittest.mock.patch("sys.argv", ["/app/evalbench/eval_server.py"]):
            with self.assertRaises(SessionConfinementContextError):
                evaluator_valid._session_dir()

    def test_session_dir_uses_confined_session_dir_var(self):
        bound_dir = "/custom_sessions/session-bound-000001"
        evaluator, _ = self._evaluator(
            config={**self.config, "session_id": "session-config-00001"})
        rpc_token = rpc_id_var.set("session-rpc-id-00001")
        dir_token = confined_session_dir_var.set(bound_dir)
        try:
            with unittest.mock.patch("sys.argv", ["eval_server.py"]):
                self.assertEqual(evaluator._session_dir(), bound_dir)
                self.assertEqual(evaluator._confined_session_dir(), bound_dir)
        finally:
            confined_session_dir_var.reset(dir_token)
            rpc_id_var.reset(rpc_token)


class TestSessionConfinement(_EvaluatorTestBase):

    OWNER_SID = "session-owner-000001"
    VICTIM_SID = "session-victim-00002"

    def setUp(self):
        super().setUp()
        prev_enabled = is_server_session_confinement_enabled()
        prev_dir = confined_session_dir_var.get()
        self.addCleanup(self._restore_confinement, prev_enabled, prev_dir)

        self.sessions_root = os.path.join(self.tmp, "sessions")
        self.owner_dir = os.path.join(self.sessions_root, self.OWNER_SID)
        self.victim_dir = os.path.join(self.sessions_root, self.VICTIM_SID)
        os.makedirs(self.owner_dir)
        os.makedirs(self.victim_dir)

        self.owner_model = os.path.join(self.owner_dir, "claude.yaml")
        with open(self.owner_model, "w", encoding="utf-8") as f:
            yaml.safe_dump({"generator": "claude_code", "model": "opus"}, f)

        self.victim_model = os.path.join(self.victim_dir, "claude.yaml")
        with open(self.victim_model, "w", encoding="utf-8") as f:
            yaml.safe_dump({"generator": "claude_code", "model": "opus"}, f)

    @staticmethod
    def _restore_confinement(prev_enabled, prev_dir):
        confined_session_dir_var.set(prev_dir)
        if prev_enabled:
            enable_server_session_confinement()
        else:
            _reset_server_session_confinement_for_tests()

    def test_local_run_with_venv_stays_unconfined(self):
        work_dir = os.path.join(self.tmp, "local_cwd")
        venv_dir = os.path.join(work_dir, ".venv")
        os.makedirs(venv_dir)
        orig_cwd = os.getcwd()
        os.chdir(work_dir)
        self.addCleanup(os.chdir, orig_cwd)

        with unittest.mock.patch("sys.argv", ["my_eval_server.py"]):
            evaluator, _ = self._evaluator()
            self.assertIsNone(evaluator._confined_session_dir())
            self.assertEqual(evaluator._session_dir(), venv_dir)
            with unittest.mock.patch.object(
                EvalCaseSpec, "build", wraps=EvalCaseSpec.build
            ) as build_mock:
                evaluator._build_specs(
                    [{"id": "s1", "starting_prompt": "hi"}], "job-1", _now()
                )
            _, kwargs = build_mock.call_args
            self.assertEqual(kwargs["session_dir"], venv_dir)
            self.assertIsNone(kwargs["allowed_root"])

    def test_server_mode_missing_context_var_fails_closed(self):
        work_dir = os.path.join(self.tmp, "server_cwd")
        os.makedirs(os.path.join(work_dir, ".venv"))
        orig_cwd = os.getcwd()
        os.chdir(work_dir)
        self.addCleanup(os.chdir, orig_cwd)

        cfg = {
            **self.config,
            "model_config": self.owner_model,
            "session_id": self.OWNER_SID,
        }
        rpc_token = rpc_id_var.set(self.OWNER_SID)
        try:
            enable_server_session_confinement()
            with self.assertRaises(SessionConfinementContextError):
                ContainerAgentEvaluator._confined_session_dir()
            with self.assertRaises(SessionConfinementContextError):
                ContainerAgentEvaluator._validate_generator(cfg)
            with self.assertRaises(SessionConfinementContextError):
                self._evaluator(config=cfg)

            _reset_server_session_confinement_for_tests()
            with unittest.mock.patch("sys.argv", ["eval_server.py"]):
                with self.assertRaises(SessionConfinementContextError):
                    ContainerAgentEvaluator._confined_session_dir()
                with self.assertRaises(SessionConfinementContextError):
                    ContainerAgentEvaluator._validate_generator(cfg)
                with self.assertRaises(SessionConfinementContextError):
                    self._evaluator(config=cfg)
        finally:
            rpc_id_var.reset(rpc_token)

    def test_empty_confined_session_dir_var_fails_closed(self):
        for bad in ("", "   "):
            with self.subTest(bad=bad):
                token = confined_session_dir_var.set(bad)
                try:
                    with self.assertRaises(SessionConfinementContextError):
                        ContainerAgentEvaluator._confined_session_dir()
                finally:
                    confined_session_dir_var.reset(token)

    def test_config_session_id_cannot_override_confined_session_dir(self):
        enable_server_session_confinement()
        dir_token = confined_session_dir_var.set(self.owner_dir)
        rpc_token = rpc_id_var.set(self.VICTIM_SID)
        try:
            bad_cfg = {
                **self.config,
                "model_config": self.victim_model,
                "session_id": self.VICTIM_SID,
            }
            with self.assertRaises(SessionPathConfinementError):
                self._evaluator(config=bad_cfg)

            good_cfg = {
                **self.config,
                "model_config": self.owner_model,
                "session_id": self.VICTIM_SID,
            }
            evaluator, _ = self._evaluator(config=good_cfg)
            self.assertEqual(evaluator._session_dir(), self.owner_dir)
            with unittest.mock.patch.object(
                EvalCaseSpec, "build", wraps=EvalCaseSpec.build
            ) as build_mock:
                evaluator._build_specs(
                    [{"id": "s1", "starting_prompt": "hi"}], "job-1", _now()
                )
            _, kwargs = build_mock.call_args
            self.assertEqual(kwargs["session_dir"], self.owner_dir)
            self.assertEqual(kwargs["allowed_root"], self.owner_dir)

            # Clearing the contextvar after __init__ fails closed on build.
            confined_session_dir_var.set(None)
            with self.assertRaises(SessionConfinementContextError):
                evaluator._build_specs(
                    [{"id": "s1", "starting_prompt": "hi"}], "job-1", _now()
                )
        finally:
            rpc_id_var.reset(rpc_token)
            confined_session_dir_var.reset(dir_token)

    def test_build_specs_enforces_confinement_end_to_end(self):
        enable_server_session_confinement()
        dir_token = confined_session_dir_var.set(self.owner_dir)
        try:
            cfg = {
                **self.config,
                "model_config": self.owner_model,
                "simulated_user_model_config": self.victim_model,
            }
            evaluator, _ = self._evaluator(config=cfg)
            with self.assertRaises(SessionPathConfinementError):
                evaluator._build_specs(
                    [{"id": "s1", "starting_prompt": "hi"}], "job-1", _now()
                )

            ok_cfg = {**self.config, "model_config": self.owner_model}
            ok_eval, _ = self._evaluator(config=ok_cfg)
            specs = ok_eval._build_specs(
                [{"id": "s1", "starting_prompt": "hi"}], "job-1", _now()
            )
            self.assertEqual(len(specs), 1)
        finally:
            confined_session_dir_var.reset(dir_token)

    def test_validate_generator_rejects_outside_without_reading(self):
        sym = os.path.join(self.owner_dir, "sym.yaml")
        os.symlink(self.victim_model, sym)
        hard = os.path.join(self.owner_dir, "hard.yaml")
        os.link(self.victim_model, hard)
        fifo = os.path.join(self.owner_dir, "pipe.yaml")
        os.mkfifo(fifo)
        subdir = os.path.join(self.owner_dir, "subdir")
        os.makedirs(subdir)

        bad_paths = [
            self.victim_model,
            os.path.join(self.victim_dir, "missing.yaml"),
            self.model_path,
            f"{self.owner_dir}/../{self.VICTIM_SID}/claude.yaml",
            "relative.yaml",
            "//tmp_sessions/session-victim-00002/claude.yaml",
            f"{self.owner_dir}/bad\x00.yaml",
            sym,
            hard,
            fifo,
            subdir,
        ]
        with unittest.mock.patch(
            "evaluator.containeragentevaluator.load_yaml_config"
        ) as load_mock, unittest.mock.patch(
            "evaluator.containeragentevaluator.yaml.safe_load"
        ) as yaml_mock:
            for bad in bad_paths:
                with self.subTest(bad=bad):
                    with self.assertRaises(SessionPathConfinementError) as ctx:
                        ContainerAgentEvaluator._validate_generator(
                            {"model_config": bad},
                            allowed_root=self.owner_dir,
                        )
                    self.assertEqual(
                        str(ctx.exception),
                        f"Model config {bad} (outside session directory)",
                    )
            load_mock.assert_not_called()
            yaml_mock.assert_not_called()

    def test_validate_generator_confined_valid_and_own_session_errors(self):
        self.assertEqual(
            ContainerAgentEvaluator._validate_generator(
                {"model_config": self.owner_model},
                allowed_root=self.owner_dir,
            ),
            "claude_code",
        )

        big = os.path.join(self.owner_dir, "big.yaml")
        with open(big, "w", encoding="utf-8") as f:
            f.write("x" * (MAX_SHIPPED_RESOURCE_BYTES + 1))
        with self.assertRaisesRegex(
            ConfinedFileTooLargeError, "exceeds"
        ) as ctx:
            ContainerAgentEvaluator._validate_generator(
                {"model_config": big}, allowed_root=self.owner_dir
            )
        self.assertNotIsInstance(ctx.exception, SessionPathConfinementError)

        binary = os.path.join(self.owner_dir, "bin.yaml")
        with open(binary, "wb") as f:
            f.write(b"\xff\xfe\x00")
        with self.assertRaisesRegex(ValueError, "UTF-8") as ctx:
            ContainerAgentEvaluator._validate_generator(
                {"model_config": binary}, allowed_root=self.owner_dir
            )
        self.assertNotIsInstance(ctx.exception, SessionPathConfinementError)

        env_yaml = os.path.join(self.owner_dir, "env.yaml")
        with open(env_yaml, "w", encoding="utf-8") as f:
            f.write("generator: !ENV ${SOME_VAR}\n")
        with self.assertRaises(yaml.YAMLError):
            ContainerAgentEvaluator._validate_generator(
                {"model_config": env_yaml}, allowed_root=self.owner_dir
            )

        scalar_yaml = os.path.join(self.owner_dir, "scalar.yaml")
        with open(scalar_yaml, "w", encoding="utf-8") as f:
            f.write("just-a-string\n")
        with self.assertRaisesRegex(ValueError, "mapping"):
            ContainerAgentEvaluator._validate_generator(
                {"model_config": scalar_yaml}, allowed_root=self.owner_dir
            )

        with self.assertRaises(FileNotFoundError):
            ContainerAgentEvaluator._validate_generator(
                {"model_config": os.path.join(self.owner_dir, "missing.yaml")},
                allowed_root=self.owner_dir,
            )


class TestSlotWaitTimeout(_EvaluatorTestBase):

    def test_single_case_all_timed_out_raises_and_releases_shared_backend(self):
        cfg = ContainerizationConfig(
            enabled=True,
            image="img:latest",
            worker_pools=[WorkerPool(name="pool-a")],
            max_concurrent_per_pool=1,
            slot_wait_timeout_seconds=0.05,
        )
        shared = FakeBackend(cfg)
        evaluator = ContainerAgentEvaluator(self.config, cfg, backend=None)
        slot_sem = shared_slots(cfg)["pool-a"]
        self.assertTrue(slot_sem.acquire(blocking=False))
        try:
            with unittest.mock.patch(
                "evaluator.containeragentevaluator.acquire_shared_backend",
                return_value=shared,
            ), unittest.mock.patch(
                "evaluator.containeragentevaluator.release_shared_backend",
            ) as release:
                with self.assertRaises(SlotWaitTimedOut):
                    evaluator.evaluate(
                        self._dataset(["a"]), "job-1", _now()
                    )
        finally:
            slot_sem.release()

        self.assertEqual(shared.submissions, [])
        release.assert_called_once_with(shared)
        self.assertEqual(sum(evaluator.router.in_flight().values()), 0)
        # Slot was not leaked.
        self.assertTrue(slot_sem.acquire(blocking=False))
        slot_sem.release()

    def test_multi_case_all_timed_out_raises_and_releases_shared_backend(self):
        cfg = ContainerizationConfig(
            enabled=True,
            image="img:latest",
            worker_pools=[WorkerPool(name="pool-a"), WorkerPool(name="pool-b")],
            max_concurrent_per_pool=1,
            slot_wait_timeout_seconds=0.05,
        )
        shared = FakeBackend(cfg)
        evaluator = ContainerAgentEvaluator(self.config, cfg, backend=None)
        slots = shared_slots(cfg)
        self.assertTrue(slots["pool-a"].acquire(blocking=False))
        self.assertTrue(slots["pool-b"].acquire(blocking=False))
        try:
            with unittest.mock.patch(
                "evaluator.containeragentevaluator.acquire_shared_backend",
                return_value=shared,
            ), unittest.mock.patch(
                "evaluator.containeragentevaluator.release_shared_backend",
            ) as release:
                with self.assertRaises(SlotWaitTimedOut):
                    evaluator.evaluate(
                        self._dataset(["a", "b", "c"]), "job-1", _now()
                    )
        finally:
            slots["pool-a"].release()
            slots["pool-b"].release()

        self.assertEqual(shared.submissions, [])
        release.assert_called_once_with(shared)
        self.assertEqual(sum(evaluator.router.in_flight().values()), 0)
        for name in ("pool-a", "pool-b"):
            self.assertTrue(slots[name].acquire(blocking=False))
            slots[name].release()

    def test_multi_case_admitted_run_exceeding_capacity_does_not_self_starve(
        self,
    ):
        # Capacity 2 with 4 cases and a 50ms admission timeout: once "a" and
        # "b" acquire slots and hold them longer than 50ms (150ms), "c" and
        # "d" must wait for their own siblings rather than self-starving.
        cfg = ContainerizationConfig(
            enabled=True,
            image="img:latest",
            worker_pools=[WorkerPool(name="pool-a")],
            max_concurrent_per_pool=2,
            slot_wait_timeout_seconds=0.05,
        )

        class SlowFirstBatchBackend(FakeBackend):
            def wait(self, handle, timeout_seconds=None, cancel_event=None):
                if handle.case_id in ("a", "b"):
                    time.sleep(0.15)
                return super().wait(handle, timeout_seconds, cancel_event)

        backend = SlowFirstBatchBackend(cfg)
        evaluator, _ = self._evaluator(backend=backend, containerization=cfg)
        outputs, scores = evaluator.evaluate(
            self._dataset(["a", "b", "c", "d"]), "job-1", _now()
        )

        self.assertEqual([o["eval_id"] for o in outputs], ["a", "b", "c", "d"])
        self.assertEqual(
            sorted(s["id"] for s in scores), ["a", "b", "c", "d"]
        )
        self.assertEqual(
            sorted(s[0].case_id for s in backend.submissions),
            ["a", "b", "c", "d"],
        )
        self.assertIsNone(evaluator.incomplete_reason)
        self.assertEqual(sum(evaluator.router.in_flight().values()), 0)

    def test_serial_admitted_run_waits_for_remaining_cases_without_timing_out(
        self,
    ):
        # Capacity 1 (serial path) with 3 cases and a 50ms admission timeout:
        # once "a" runs, holding the slot externally for 150ms (> 50ms) before
        # "b" must not fail "b" or "c".
        cfg = ContainerizationConfig(
            enabled=True,
            image="img:latest",
            worker_pools=[WorkerPool(name="pool-a")],
            max_concurrent_per_pool=1,
            slot_wait_timeout_seconds=0.05,
        )
        evaluator, backend = self._evaluator(containerization=cfg)
        slot_sem = shared_slots(cfg)["pool-a"]
        real_acquire = evaluator.router.acquire_slot
        calls = 0
        release_timer = None

        def hold_briefly_before_second(
            cancel_event=None, timeout_seconds=None
        ):
            nonlocal calls, release_timer
            calls += 1
            if calls == 2:
                self.assertIsNone(timeout_seconds)
                self.assertTrue(slot_sem.acquire(blocking=False))
                release_timer = threading.Timer(0.15, slot_sem.release)
                release_timer.start()
            return real_acquire(cancel_event, timeout_seconds=timeout_seconds)

        try:
            with unittest.mock.patch.object(
                evaluator.router,
                "acquire_slot",
                side_effect=hold_briefly_before_second,
            ):
                outputs, scores = evaluator.evaluate(
                    self._dataset(["a", "b", "c"]), "job-1", _now()
                )
        finally:
            if release_timer is not None:
                release_timer.join(timeout=2)

        self.assertEqual([o["eval_id"] for o in outputs], ["a", "b", "c"])
        self.assertEqual(sorted(s["id"] for s in scores), ["a", "b", "c"])
        self.assertEqual(
            [s[0].case_id for s in backend.submissions], ["a", "b", "c"]
        )
        self.assertIsNone(evaluator.incomplete_reason)
        self.assertEqual(sum(evaluator.router.in_flight().values()), 0)


class TestOrchestratorSelection(unittest.TestCase):

    def test_disabled_containerization_keeps_the_in_process_evaluator(self):
        from evaluator.agentorchestrator import AgentOrchestrator

        orchestrator = AgentOrchestrator({"model_config": "m.yaml"}, [], {})
        with unittest.mock.patch(
                "evaluator.agentorchestrator.AgentEvaluator") as in_process:
            self.assertIs(orchestrator._get_evaluator(), in_process.return_value)
        self.assertFalse(orchestrator.containerization_disabled_by_env)

    def test_enabled_containerization_selects_the_container_evaluator(self):
        from evaluator.agentorchestrator import AgentOrchestrator

        with unittest.mock.patch.dict(
            os.environ, {"EVALBENCH_WORKER_POOLS": "pool-1,pool-2"}, clear=True
        ):
            for cfg_value in (True, {"enabled": True}):
                with self.subTest(cfg_value=cfg_value):
                    orchestrator = AgentOrchestrator(
                        {"containerization": cfg_value}, [], {}
                    )
                    with unittest.mock.patch(
                        "evaluator.containeragentevaluator.ContainerAgentEvaluator"
                    ) as container:
                        self.assertIs(
                            orchestrator._get_evaluator(), container.return_value
                        )
                        self.assertFalse(
                            orchestrator.containerization_disabled_by_env
                        )

    def test_kill_switch_falls_back_to_in_process_evaluator(self):
        from evaluator import get_orchestrator
        from evaluator.agentorchestrator import AgentOrchestrator

        with unittest.mock.patch.dict(
            os.environ,
            {"EVALBENCH_CONTAINERIZATION_ENABLED": "false"},
            clear=True,
        ):
            for cfg_value in (True, {"enabled": True}):
                with self.subTest(cfg_value=cfg_value):
                    orchestrator = AgentOrchestrator(
                        {"containerization": cfg_value}, [], {}
                    )
                    with unittest.mock.patch(
                        "evaluator.agentorchestrator.AgentEvaluator"
                    ) as in_process:
                        self.assertIs(
                            orchestrator._get_evaluator(),
                            in_process.return_value,
                        )
                        self.assertTrue(
                            orchestrator.containerization_disabled_by_env
                        )

            # Unsupported orchestrators still fail validation when disabled.
            with self.assertRaisesRegex(ValueError, "oneshot"):
                get_orchestrator(
                    {"orchestrator": "oneshot", "containerization": True},
                    [],
                    {},
                )

    def test_orchestrator_copies_version_incomplete_and_expected_trials(self):
        from evaluator.agentorchestrator import AgentOrchestrator

        evaluator = unittest.mock.MagicMock(
            agent_version=None,
            incomplete_reason=None,
            expected_trials={},
        )

        def run(*_):
            evaluator.agent_version = "claude@2.1.0"
            evaluator.incomplete_reason = "stopped early"
            evaluator.expected_trials = {"a": 3}
            return [], []

        evaluator.evaluate.side_effect = run
        orchestrator = AgentOrchestrator({}, [], {})
        with unittest.mock.patch.object(
                orchestrator, "_get_evaluator", return_value=evaluator):
            orchestrator.evaluate([])
        self.assertEqual(orchestrator.agent_version, "claude@2.1.0")
        self.assertEqual(orchestrator.incomplete_reason, "stopped early")
        self.assertEqual(orchestrator.expected_trials, {"a": 3})

    def test_non_agent_and_streaming_orchestrators_reject_containerization(self):
        from evaluator import get_orchestrator, get_streaming_orchestrator

        for cfg_value in (True, {"enabled": True, "worker_pools": ["p"]}):
            with self.subTest(cfg_value=cfg_value):
                cfg = {
                    "orchestrator": "oneshot",
                    "containerization": cfg_value,
                }
                with self.assertRaisesRegex(ValueError, "oneshot"):
                    get_orchestrator(cfg, [], {})
                with self.assertRaisesRegex(ValueError, "streaming"):
                    get_streaming_orchestrator(cfg, [], {})


class TestEvalServiceWiring(unittest.TestCase):
    """Which executor eval_service.py runs an Eval RPC on.

    container_eval_rpc_test.py covers the RPC itself on a real server.
    """

    def setUp(self):
        prev_enabled = is_server_session_confinement_enabled()
        prev_dir = confined_session_dir_var.get()

        def _restore():
            confined_session_dir_var.set(prev_dir)
            if prev_enabled:
                enable_server_session_confinement()
            else:
                _reset_server_session_confinement_for_tests()

        self.addCleanup(_restore)
        env_patcher = unittest.mock.patch.dict(
            os.environ, {"EVALBENCH_CONTAINERIZATION_ENABLED": ""}
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        os.environ.pop(MAX_SLOT_WAIT_ENV, None)

    def _run_eval_rpc(self, config):
        import eval_service
        from util.context import rpc_id_var

        fake_ctx = unittest.mock.MagicMock()

        container_exec = unittest.mock.MagicMock()
        inprocess_exec = unittest.mock.MagicMock()

        async def _run_sync(fn, *args):
            return fn(*args)

        container_exec.run.side_effect = _run_sync
        inprocess_exec.run.side_effect = _run_sync

        orchestrator = unittest.mock.MagicMock()
        orchestrator.process.return_value = (
            "job-1", _now(), "r.json", "s.json", None)
        orchestrator.expected_trials = {}
        orchestrator.incomplete_reason = None

        token = rpc_id_var.set("sess-42-0123456789abcdef")
        try:
            with unittest.mock.patch.object(
                eval_service.SESSIONMANAGER, "acquire_execution_lock",
                return_value={"streaming_eval": False},
            ), unittest.mock.patch.object(
                eval_service, "load_session_configs",
                return_value=(dict(config), [], {}, {}),
            ), unittest.mock.patch.object(
                eval_service, "get_container_eval_executor",
                return_value=container_exec,
            ), unittest.mock.patch.object(
                eval_service, "get_eval_executor",
                return_value=inprocess_exec,
            ), unittest.mock.patch.object(
                eval_service, "get_dataset_from_request",
                new=unittest.mock.AsyncMock(return_value=[]),
            ), unittest.mock.patch.object(
                eval_service, "get_orchestrator",
                return_value=orchestrator,
            ), unittest.mock.patch.object(
                eval_service, "get_reporters", return_value=[],
            ), unittest.mock.patch.object(
                eval_service, "_process_results", return_value="ok",
            ):
                # get_dataset_from_request is patched: nothing reads these.
                asyncio.run(
                    eval_service.EvalServicer().Eval(
                        unittest.mock.sentinel.requests, fake_ctx))
        finally:
            rpc_id_var.reset(token)

        return container_exec, inprocess_exec

    def test_routes_containerized_agent_rpc_to_container_executor(self):
        for cfg_value in (True, {"enabled": True}):
            with self.subTest(cfg_value=cfg_value):
                cfg = {"orchestrator": "agent", "containerization": cfg_value}
                container_exec, inprocess_exec = self._run_eval_rpc(cfg)
                self.assertGreaterEqual(container_exec.run.call_count, 1)
                inprocess_exec.run.assert_not_called()

    def test_routes_in_process_rpc_to_default_executor(self):
        cfg = {"orchestrator": "agent"}
        container_exec, inprocess_exec = self._run_eval_rpc(cfg)
        self.assertGreaterEqual(inprocess_exec.run.call_count, 1)
        container_exec.run.assert_not_called()

    def test_kill_switch_routes_containerized_rpc_to_default_executor(self):
        with unittest.mock.patch.dict(
            os.environ, {"EVALBENCH_CONTAINERIZATION_ENABLED": "false"}
        ):
            cfg = {"orchestrator": "agent", "containerization": True}
            container_exec, inprocess_exec = self._run_eval_rpc(cfg)
            self.assertGreaterEqual(inprocess_exec.run.call_count, 1)
            container_exec.run.assert_not_called()


def _now():
    return datetime.datetime(2026, 9, 10, 12, 0, 0)


if __name__ == "__main__":
    unittest.main()

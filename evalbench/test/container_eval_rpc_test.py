"""The Eval RPC of a containerized run, on a real grpc.aio server.

A stand-in replaces the cluster and reporting is recorded, not run. The rest
is the real server: the interceptor, the servicer, the executor and the
evaluator. A fake gRPC context is not used: it would cancel an RPC and report
its status as the test expects, not as grpc.aio does.
"""

import asyncio
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import unittest.mock
import uuid

import grpc
import yaml

from container.backend import (
    CaseHandle,
    CaseResult,
    ContainerBackend,
    reset_shared_backends,
)
from container.config import (
    CONTAINERIZATION_ENABLED_ENV,
    ContainerizationConfig,
    MAX_SLOT_WAIT_ENV,
    load_containerization_config,
)
from container.pool_router import (
    reset_shared_slots,
    shared_slots,
)
from evaluator.containeragentevaluator import reset_dispatch_executor


class Cluster(ContainerBackend):
    """Stands in for the cluster.

    With `hold_cases`, a case runs until its RPC is cancelled or the test
    calls `finish_cases`, as a case on a real cluster runs for minutes.
    """

    # Bounds a test that fails because the cancel never arrives.
    GIVE_UP_SECONDS = 10.0

    def __init__(self, hold_cases=False, fail_case_ids=()):
        super().__init__(ContainerizationConfig(enabled=True))
        self._hold_cases = hold_cases
        self._fail_case_ids = set(fail_case_ids)
        self._finish = threading.Event()
        self._lock = threading.Lock()
        # The name of the thread that each run was prepared on.
        self.threads = []
        # Case ids, in the order in which each thing happened to them.
        self.submitted = []
        self.cancelled = []
        self.finished = []
        self.abandoned = []
        self.closed = False

    def finish_cases(self):
        self._finish.set()

    def prepare(self, config):
        with self._lock:
            self.threads.append(threading.current_thread().name)

    def submit(self, spec, pool, deadline_seconds, config=None):
        with self._lock:
            self.submitted.append(spec.case_id)
        return CaseHandle(
            case_id=spec.case_id,
            pool=pool.name,
            name=f"job-{spec.case_id}",
            config=config,
        )

    def wait(self, handle, timeout_seconds=None, cancel_event=None):
        give_up = time.monotonic() + self.GIVE_UP_SECONDS
        while (self._hold_cases and not self._finish.is_set()
               and time.monotonic() < give_up):
            if cancel_event.wait(0.01):
                break
        if cancel_event.is_set():
            with self._lock:
                self.cancelled.append(handle.case_id)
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
        with self._lock:
            self.finished.append(handle.case_id)
        if handle.case_id in self._fail_case_ids:
            return CaseResult(
                case_id=handle.case_id,
                error="Case container produced no result payload.",
                pool=handle.pool,
                container_ref=handle.name,
                failure_category="infrastructure",
            )
        return CaseResult(
            case_id=handle.case_id,
            agent_results=[{"eval_id": handle.case_id}],
            scoring_results=[{"id": handle.case_id, "score": 1}],
            pool=handle.pool,
            container_ref=handle.name,
        )

    def cleanup(self, handle, succeeded):
        if handle.abandoned:
            with self._lock:
                self.abandoned.append(handle.case_id)

    def close(self):
        # The last evaluation that used the cluster has ended.
        self.closed = True


async def _requests(scenario_ids, **scenario_fields):
    """The request stream of an Eval RPC that carries these scenarios."""
    from evalproto import eval_request_pb2

    payload = {
        "scenarios": [
            {"id": sid, "starting_prompt": f"do {sid}", **scenario_fields}
            for sid in scenario_ids
        ]
    }
    yield eval_request_pb2.EvalInputRequest(id=1, payload=json.dumps(payload))


class TestContainerizedEvalRpc(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        from eval_service import EvalServicer, SessionManagerInterceptor
        from evalproto import eval_service_pb2_grpc
        from util import get_SessionManager

        # Pool slots, backends and dispatch pool are process-wide.
        for reset in (
            reset_shared_slots,
            reset_shared_backends,
            reset_dispatch_executor,
        ):
            reset()
            self.addCleanup(reset)

        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self._session_root = self.tmp + os.sep
        self._patch(
            "util.sessionmgr.SESSION_RESOURCES_PATH", new=self._session_root
        )
        self._patch(
            "util.config.SESSION_RESOURCES_PATH", new=self._session_root
        )
        self._patch(
            "eval_service.SESSION_RESOURCES_PATH", new=self._session_root
        )
        self._model_yaml_bytes = yaml.safe_dump(
            {"generator": "claude_code", "model": "opus"}
        ).encode("utf-8")
        self.config = {
            "orchestrator": "agent",
            "model_config": "claude.yaml",
            "eval_case_timeout": 60,
            "containerization": True,
        }
        # Worker pools and per-pool capacity are owned by the server deployment.
        env_patcher = unittest.mock.patch.dict(
            os.environ,
            {
                "EVALBENCH_WORKER_POOLS": "pool-a",
                "EVALBENCH_MAX_CONCURRENT_PER_POOL": "1",
                "EVALBENCH_CONTAINERIZATION_ENABLED": "",
            },
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        os.environ.pop(MAX_SLOT_WAIT_ENV, None)

        self.session_id = uuid.uuid4().hex
        self.metadata = [("client-rpc-id", self.session_id)]
        self.addCleanup(get_SessionManager().delete_session, self.session_id)

        # (job id, eval ids of the rows) of each run handed to reporting.
        self.reported = []
        self.reported_configs = []
        self._patch("eval_service._process_results", side_effect=self._report)

        self.server = grpc.aio.server(
            interceptors=[SessionManagerInterceptor("SessionManagerInterceptor")]
        )
        eval_service_pb2_grpc.add_EvalServiceServicer_to_server(
            EvalServicer(), self.server)
        port = self.server.add_insecure_port("127.0.0.1:0")
        await self.server.start()
        self.channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
        self.stub = eval_service_pb2_grpc.EvalServiceStub(self.channel)

    async def asyncTearDown(self):
        await self.channel.close()
        await self.server.stop(grace=0)

    def _patch(self, target, **kwargs):
        patcher = unittest.mock.patch(target, **kwargs)
        patched = patcher.start()
        self.addCleanup(patcher.stop)
        return patched

    def _write_session_script(self, session_id, filename, marker):
        session_dir = os.path.join(self.tmp, session_id)
        os.makedirs(session_dir, exist_ok=True)
        script_path = os.path.join(session_dir, filename)
        with open(script_path, "w", encoding="utf-8") as f:
            f.write(f"#!/bin/bash\ntouch {marker}\n")
        os.chmod(script_path, 0o755)
        return script_path

    def _report(
        self,
        reporters,
        job_id,
        run_time,
        results_tf,
        scores_tf,
        multi_trial_scores_tf=None,
        config=None,
        *_,
    ):
        with open(results_tf) as f:
            rows = json.load(f)
        # The real one deletes them too.
        os.unlink(results_tf)
        os.unlink(scores_tf)
        self.reported.append((job_id, [row["eval_id"] for row in rows]))
        self.reported_configs.append(config)
        return {"total": len(rows), "scores": {}}

    def _cluster(self, **kwargs):
        cluster = Cluster(**kwargs)
        self._patch("container.backend.get_backend", return_value=cluster)
        return cluster

    def _model_resource(self, content=None, address="claude.yaml"):
        from evalproto import eval_config_pb2

        return eval_config_pb2.Google3Resources(
            address=address,
            content=self._model_yaml_bytes if content is None else content,
        )

    async def _configure(self, config=None, *, metadata=None, resources=None):
        from evalproto import eval_config_pb2

        if resources is None:
            resources = [self._model_resource()]
        request = eval_config_pb2.EvalConfigRequest(
            yaml_config=yaml.safe_dump(config or self.config).encode("utf-8"),
            resources=resources,
        )
        return await self.stub.EvalConfig(
            request, metadata=self.metadata if metadata is None else metadata
        )

    async def _until(self, condition, what):
        deadline = time.monotonic() + 30
        while not condition():
            if time.monotonic() > deadline:
                self.fail(f"Timed out waiting until {what}.")
            await asyncio.sleep(0.01)

    async def test_a_run_with_a_result_for_every_case_returns_its_job_id(self):
        cluster = self._cluster()
        self.assertEqual((await self._configure()).response, "ack")

        response = await self.stub.Eval(
            _requests(["a", "b"]), metadata=self.metadata)

        (job_id, eval_ids), = self.reported
        self.assertEqual(response.response, job_id)
        self.assertEqual(response.session_id, self.session_id)
        self.assertEqual(eval_ids, ["a", "b"])
        self.assertEqual(cluster.submitted, ["a", "b"])
        # It ran on the thread pool of the containerized evaluations.
        self.assertEqual(len(cluster.threads), 1)
        self.assertTrue(
            cluster.threads[0].startswith("evalbench-container-eval"),
            cluster.threads)

    async def test_gemini_cli_dispatches_each_trial_to_a_separate_job(self):
        await self._check_trial_dispatch("gemini_cli", "geminicli")

    async def test_agy_cli_dispatches_each_trial_to_a_separate_job(self):
        await self._check_trial_dispatch("agy_cli", "agent")

    async def test_codex_cli_dispatches_each_trial_to_a_separate_job(self):
        from util import secretauth

        secret = "projects/sample/secrets/codex/versions/1"
        secretauth.restrict_secret_access()
        with unittest.mock.patch.dict(os.environ, {
            "EVALBENCH_SECRET_CHECK": "enforce",
            "EVALBENCH_ALLOWED_MODEL_SECRETS": secret,
        }):
            await self._check_trial_dispatch(
                "codex_cli", "agent", codex_cli_version="@openai/codex@0.174.0",
                openai_api_key_secret=secret,
            )

    async def test_invalid_codex_config_runs_teardown_without_dispatch(self):
        await self._check_codex_rejection(
            {}, grpc.StatusCode.INVALID_ARGUMENT, "openai_api_key_secret")

    async def test_invalid_codex_json_flag_stops_before_dispatch(self):
        await self._check_codex_rejection(
            {"openai_api_key_secret": "projects/sample/secrets/codex/versions/1",
             "json_flag": "--invalid"},
            grpc.StatusCode.INVALID_ARGUMENT, "json_flag")

    async def test_numeric_codex_env_value_stops_before_dispatch(self):
        await self._check_codex_rejection(
            {"openai_api_key_secret": "projects/sample/secrets/codex/versions/1"},
            grpc.StatusCode.INVALID_ARGUMENT, "strings", env={"PORT": 8080})

    async def test_unlisted_codex_secret_stops_before_dispatch(self):
        from util import secretauth

        secretauth.restrict_secret_access()
        with unittest.mock.patch.dict(os.environ, {
            "EVALBENCH_SECRET_CHECK": "enforce",
            "EVALBENCH_ALLOWED_MODEL_SECRETS": "projects/sample/secrets/codex/versions/2",
        }):
            await self._check_codex_rejection(
                {"openai_api_key_secret": "secret_manager://projects/sample/secrets/codex/versions/1"},
                grpc.StatusCode.PERMISSION_DENIED, "not permitted")

    async def test_disallowed_codex_setup_stops_before_dispatch(self):
        await self._check_codex_rejection(
            {"openai_api_key_secret": "projects/sample/secrets/codex/versions/1",
             "setup": {"config": {"mcp_servers": {}}}},
            grpc.StatusCode.PERMISSION_DENIED, "not permitted")

    async def test_malformed_codex_scenario_env_runs_teardown(self):
        await self._check_codex_rejection(
            {"openai_api_key_secret": "projects/sample/secrets/codex/versions/1"},
            grpc.StatusCode.INVALID_ARGUMENT, "mapping", env=True)

    async def _check_codex_rejection(self, settings, code, message, **scenario_fields):
        cluster = self._cluster()
        setup = os.path.join(self.tmp, "setup-ran")
        teardown = os.path.join(self.tmp, "teardown-ran")
        config = {
            **self.config,
            "set_up_script": self._write_session_script(self.session_id, "setup.sh", setup),
            "tear_down_script": self._write_session_script(self.session_id, "teardown.sh", teardown),
        }
        model = self._model_resource(
            content=yaml.safe_dump({"generator": "codex_cli", **settings}).encode())
        await self._configure(config, resources=[model])
        with (
            unittest.mock.patch("generators.models.codex_cli._fetch_secret_manager") as fetch,
            self.assertRaises(grpc.aio.AioRpcError) as raised,
        ):
            await self.stub.Eval(_requests(["a"], **scenario_fields), metadata=self.metadata)
        fetch.assert_not_called()
        self.assertEqual(raised.exception.code(), code)
        self.assertIn(message, raised.exception.details())
        self.assertTrue(os.path.exists(setup))
        self.assertTrue(os.path.exists(teardown))
        self.assertEqual(cluster.submitted, [])

    async def _check_trial_dispatch(self, generator, orchestrator, **settings):
        cluster = self._cluster()
        model = self._model_resource(
            content=yaml.safe_dump({"generator": generator, **settings}).encode("utf-8"),
            address="agent.yaml",
        )
        config = {
            **self.config,
            "orchestrator": orchestrator,
            "model_config": "agent.yaml",
            "num_trials": 2,
        }
        self.assertEqual(
            (await self._configure(config, resources=[model])).response, "ack"
        )

        response = await self.stub.Eval(_requests(["a"]), metadata=self.metadata)

        expected = ["a_trial_0", "a_trial_1"]
        self.assertCountEqual(cluster.submitted, expected)
        self.assertEqual(self.reported, [(response.response, expected)])

    async def test_a_run_with_enabled_mapping_also_works(self):
        cluster = self._cluster()
        config = {**self.config, "containerization": {"enabled": True}}
        self.assertEqual((await self._configure(config)).response, "ack")

        response = await self.stub.Eval(
            _requests(["a"]), metadata=self.metadata)

        (job_id, eval_ids), = self.reported
        self.assertEqual(response.response, job_id)
        self.assertEqual(eval_ids, ["a"])
        self.assertEqual(cluster.submitted, ["a"])

    async def test_a_case_without_a_result_fails_the_rpc_after_reporting(self):
        self._cluster(fail_case_ids={"b"})
        await self._configure()

        with self.assertRaises(grpc.aio.AioRpcError) as raised:
            await self.stub.Eval(_requests(["a", "b"]), metadata=self.metadata)

        self.assertEqual(raised.exception.code(), grpc.StatusCode.INTERNAL)
        # The rows of both cases went to reporting before the RPC failed.
        (job_id, eval_ids), = self.reported
        self.assertEqual(eval_ids, ["a", "b"])
        self.assertEqual(
            raised.exception.details(),
            f"Job {job_id} is incomplete. 1 of 2 eval case(s) produced no "
            f"result (infrastructure: 1). First: b: Case container produced "
            f"no result payload.")

    async def test_cancelling_the_rpc_stops_its_case_and_starts_no_more(self):
        cluster = self._cluster(hold_cases=True)
        await self._configure()
        call = self.stub.Eval(_requests(["a", "b"]), metadata=self.metadata)
        await self._until(lambda: cluster.submitted, "the first case runs")

        self.assertTrue(call.cancel())

        await self._until(lambda: cluster.closed, "the evaluation has ended")
        self.assertEqual(cluster.cancelled, ["a"])
        self.assertEqual(cluster.abandoned, ["a"])
        # The pool has one slot, so b was queued. It never reached the cluster.
        self.assertEqual(cluster.submitted, ["a"])
        self.assertEqual(self.reported, [])

    async def test_cancelling_a_multi_slot_rpc_stops_running_cases_and_queues_none(
        self,
    ):
        cluster = self._cluster(hold_cases=True)
        with unittest.mock.patch.dict(
            os.environ, {"EVALBENCH_MAX_CONCURRENT_PER_POOL": "2"}
        ):
            await self._configure()
            call = self.stub.Eval(
                _requests(["a", "b", "c"]), metadata=self.metadata)
            await self._until(
                lambda: len(cluster.submitted) == 2, "both slots are running")

            self.assertTrue(call.cancel())

            await self._until(lambda: cluster.closed, "the evaluation has ended")
        self.assertEqual(sorted(cluster.cancelled), ["a", "b"])
        self.assertEqual(sorted(cluster.abandoned), ["a", "b"])
        self.assertEqual(sorted(cluster.submitted), ["a", "b"])
        self.assertEqual(self.reported, [])

    async def test_a_deadline_of_the_caller_stops_its_case_and_runs_teardown(self):
        from util import get_SessionManager

        cluster = self._cluster(hold_cases=True)
        marker = os.path.join(self.tmp, "teardown_ran")
        await self._configure({
            **self.config,
            "set_up_script": self._write_session_script(
                self.session_id, "setup.sh", os.path.join(self.tmp, "setup_ran")),
            "tear_down_script": self._write_session_script(
                self.session_id, "teardown.sh", marker),
        })
        call = self.stub.Eval(
            _requests(["a", "b"]), metadata=self.metadata, timeout=2.0)
        await self._until(lambda: cluster.submitted, "the first case runs")

        with self.assertRaises(grpc.aio.AioRpcError) as raised:
            await call

        self.assertEqual(
            raised.exception.code(), grpc.StatusCode.DEADLINE_EXCEEDED)
        await self._until(lambda: cluster.closed, "the evaluation has ended")
        self.assertEqual(cluster.cancelled, ["a"])
        self.assertEqual(cluster.abandoned, ["a"])
        self.assertEqual(cluster.submitted, ["a"])
        await self._until(
            lambda: not get_SessionManager().get_session(self.session_id)["active"],
            "the session lock was released")
        self.assertTrue(os.path.isfile(marker))

    async def test_cancelling_an_rpc_leaves_the_others_of_its_session(self):
        from util import get_SessionManager

        cluster = self._cluster(hold_cases=True)
        second_session = uuid.uuid4().hex
        second_metadata = [("client-rpc-id", second_session)]
        self.addCleanup(get_SessionManager().delete_session, second_session)
        with unittest.mock.patch.dict(
            os.environ, {"EVALBENCH_MAX_CONCURRENT_PER_POOL": "2"}
        ):
            await self._configure()
            await self._configure(metadata=second_metadata)
            first = self.stub.Eval(_requests(["a"]), metadata=self.metadata)
            await self._until(lambda: cluster.submitted == ["a"], "a runs")
            second = self.stub.Eval(_requests(["b"]), metadata=second_metadata)
            await self._until(lambda: cluster.submitted == ["a", "b"], "b runs")

            self.assertTrue(first.cancel())

            await self._until(lambda: cluster.abandoned == ["a"], "a is stopped")
            self.assertFalse(second.done())
            cluster.finish_cases()
            response = await second
        self.assertEqual(cluster.cancelled, ["a"])
        self.assertEqual(cluster.finished, ["b"])
        (job_id, eval_ids), = self.reported
        self.assertEqual(response.response, job_id)
        self.assertEqual(eval_ids, ["b"])

    async def test_eval_config_rejects_what_only_the_deployment_may_set(self):
        cluster = self._cluster()
        config = {
            **self.config,
            "containerization": {
                "enabled": True,
                "worker_pools": ["pool-a"],
                "image": "other:latest",
                "service_account": "evalbench-ksa",
            },
        }

        with self.assertRaises(grpc.aio.AioRpcError) as raised:
            await self._configure(config)

        self.assertEqual(
            raised.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
        self.assertIn(
            "cannot set containerization.image, "
            "containerization.service_account, "
            "containerization.worker_pools. ",
            raised.exception.details())
        # The session did not take the config, so it cannot run it.
        with self.assertRaises(grpc.aio.AioRpcError) as raised:
            await self.stub.Eval(_requests(["a"]), metadata=self.metadata)
        self.assertEqual(
            raised.exception.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(cluster.submitted, [])

    async def test_kill_switch_falls_back_to_in_process_on_eval_executor(self):
        cluster = self._cluster()
        seen_threads = []

        class _FakeInProcessEvaluator:
            def __init__(self, config):
                self.agent_version = "fake-cli@1.0"
                self.incomplete_reason = None
                self.expected_trials = {}

            def evaluate(self, dataset, job_id, run_time):
                seen_threads.append(threading.current_thread().name)
                return (
                    [{"eval_id": "a"}],
                    [{"id": "a", "score": 1}],
                )

        self._patch(
            "evaluator.agentorchestrator.AgentEvaluator",
            side_effect=_FakeInProcessEvaluator,
        )
        with unittest.mock.patch.dict(
            os.environ,
            {"EVALBENCH_CONTAINERIZATION_ENABLED": "false"},
        ):
            os.environ.pop("EVALBENCH_WORKER_POOLS", None)
            self.assertEqual((await self._configure()).response, "ack")
            response = await self.stub.Eval(
                _requests(["a"]), metadata=self.metadata)

        (job_id, eval_ids), = self.reported
        self.assertEqual(response.response, job_id)
        self.assertEqual(eval_ids, ["a"])
        self.assertEqual(cluster.submitted, [])
        self.assertEqual(len(seen_threads), 1)
        self.assertTrue(
            seen_threads[0].startswith("evalbench-eval"), seen_threads
        )
        # Reported config reflects the fallback without mutating the session.
        self.assertIs(self.reported_configs[0]["containerization"], False)
        self.assertIs(
            self.reported_configs[0]["containerization_disabled_by_env"], True
        )
        from util import get_SessionManager
        stored_cfg = get_SessionManager().get_session(self.session_id)["config"]
        self.assertIs(stored_cfg["containerization"], True)
        self.assertNotIn("containerization_disabled_by_env", stored_cfg)

    async def test_invalid_kill_switch_fails_rpc_before_setup_script(self):
        from eval_service import run_script

        cluster = self._cluster()
        marker = os.path.join(self.tmp, "setup_ran")
        setup_script = self._write_session_script(
            self.session_id, "setup.sh", marker
        )
        cfg = {**self.config, "set_up_script": setup_script}

        run_script_spy = self._patch(
            "eval_service.run_script", wraps=run_script
        )

        with unittest.mock.patch.dict(
            os.environ, {"EVALBENCH_CONTAINERIZATION_ENABLED": "flase"}
        ):
            self.assertEqual((await self._configure(cfg)).response, "ack")
            with self.assertRaises(grpc.aio.AioRpcError) as raised:
                await self.stub.Eval(
                    _requests(["a"]), metadata=self.metadata)

        self.assertEqual(raised.exception.code(), grpc.StatusCode.INTERNAL)
        self.assertIn(
            "EVALBENCH_CONTAINERIZATION_ENABLED",
            raised.exception.details(),
        )
        run_script_spy.assert_not_called()
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(cluster.submitted, [])

    async def test_servicer_startup_logs_kill_switch_state_and_typo_errors(self):
        import logging
        from eval_service import EvalServicer

        with unittest.mock.patch.dict(os.environ):
            os.environ.pop("EVALBENCH_CONTAINERIZATION_ENABLED", None)
            with self.assertNoLogs(level="WARNING"):
                EvalServicer()

        with unittest.mock.patch.dict(
            os.environ, {"EVALBENCH_CONTAINERIZATION_ENABLED": "true"}
        ):
            with self.assertNoLogs(level="WARNING"):
                EvalServicer()

        with unittest.mock.patch.dict(
            os.environ, {"EVALBENCH_CONTAINERIZATION_ENABLED": "false"}
        ):
            with self.assertLogs(level="WARNING") as warn_logs:
                EvalServicer()
        self.assertTrue(
            any(
                r.levelno == logging.WARNING
                and "EVALBENCH_CONTAINERIZATION_ENABLED" in r.getMessage()
                and "disabled" in r.getMessage()
                for r in warn_logs.records
            ),
            warn_logs.output,
        )
        self.assertFalse(
            any(r.levelno >= logging.ERROR for r in warn_logs.records),
            warn_logs.output,
        )

        with unittest.mock.patch.dict(
            os.environ, {"EVALBENCH_CONTAINERIZATION_ENABLED": "flase"}
        ):
            with self.assertLogs(level="ERROR") as err_logs:
                EvalServicer()
        self.assertTrue(
            any(
                r.levelno == logging.ERROR
                and "EVALBENCH_CONTAINERIZATION_ENABLED" in r.getMessage()
                for r in err_logs.records
            ),
            err_logs.output,
        )

    async def test_in_process_rpc_succeeds_even_with_invalid_kill_switch(self):
        cluster = self._cluster()

        class _FakeInProcessEvaluator:
            def __init__(self, config):
                self.agent_version = "fake-cli@1.0"
                self.incomplete_reason = None
                self.expected_trials = {}

            def evaluate(self, dataset, job_id, run_time):
                return (
                    [{"eval_id": "a"}],
                    [{"id": "a", "score": 1}],
                )

        self._patch(
            "evaluator.agentorchestrator.AgentEvaluator",
            side_effect=_FakeInProcessEvaluator,
        )
        in_process_cfg = {**self.config, "containerization": False}
        with unittest.mock.patch.dict(
            os.environ, {"EVALBENCH_CONTAINERIZATION_ENABLED": "flase"}
        ):
            self.assertEqual(
                (await self._configure(in_process_cfg)).response, "ack"
            )
            response = await self.stub.Eval(
                _requests(["a"]), metadata=self.metadata)

        (job_id, eval_ids), = self.reported
        self.assertEqual(response.response, job_id)
        self.assertEqual(eval_ids, ["a"])
        self.assertEqual(cluster.submitted, [])

    async def test_slot_wait_timeout_returns_resource_exhausted_and_runs_teardown(
        self,
    ):
        from util import get_SessionManager

        cluster = self._cluster(hold_cases=True)
        await self._configure()
        holder_call = self.stub.Eval(
            _requests(["a"]), metadata=self.metadata
        )
        await self._until(
            lambda: cluster.submitted == ["a"], "holder acquires the only slot"
        )

        setup_marker = os.path.join(self.tmp, "setup_ran")
        teardown_marker = os.path.join(self.tmp, "teardown_ran")
        second_session = uuid.uuid4().hex
        second_metadata = [("client-rpc-id", second_session)]
        self.addCleanup(get_SessionManager().delete_session, second_session)
        setup_script = self._write_session_script(
            second_session, "setup.sh", setup_marker
        )
        teardown_script = self._write_session_script(
            second_session, "teardown.sh", teardown_marker
        )
        cfg_with_scripts = {
            **self.config,
            "set_up_script": setup_script,
            "tear_down_script": teardown_script,
        }
        await self._configure(cfg_with_scripts, metadata=second_metadata)

        with unittest.mock.patch.dict(
            os.environ, {MAX_SLOT_WAIT_ENV: "0.1"}
        ):
            with self.assertLogs(level="WARNING") as logs:
                with self.assertRaises(grpc.aio.AioRpcError) as raised:
                    await self.stub.Eval(
                        _requests(["b"]), metadata=second_metadata
                    )

        self.assertEqual(
            raised.exception.code(), grpc.StatusCode.RESOURCE_EXHAUSTED
        )
        self.assertIn("Timed out", raised.exception.details())
        self.assertTrue(
            any("timed out waiting for capacity" in line for line in logs.output),
            logs.output,
        )
        self.assertTrue(os.path.exists(setup_marker))
        self.assertTrue(os.path.exists(teardown_marker))
        self.assertEqual(self.reported, [])
        self.assertEqual(cluster.submitted, ["a"])
        self.assertFalse(cluster.closed)

        cluster.finish_cases()
        response = await holder_call
        await self._until(
            lambda: cluster.closed, "shared backend closes after holder ends"
        )
        (job_id, eval_ids), = self.reported
        self.assertEqual(response.response, job_id)
        self.assertEqual(eval_ids, ["a"])

        # Slot was not leaked: pool-a semaphore is immediately acquirable,
        # and retrying Eval on the same session succeeds once capacity frees.
        cfg = load_containerization_config({"containerization": True})
        sem = shared_slots(cfg)["pool-a"]
        self.assertTrue(sem.acquire(blocking=False))
        sem.release()

        retry_cluster = self._cluster()
        with unittest.mock.patch.dict(
            os.environ, {MAX_SLOT_WAIT_ENV: "0.5"}
        ):
            retry_response = await self.stub.Eval(
                _requests(["b"]), metadata=second_metadata
            )
        self.assertEqual(retry_cluster.submitted, ["b"])
        self.assertEqual(self.reported[-1], (retry_response.response, ["b"]))

    async def test_slot_wait_timeout_skips_teardown_when_setup_did_not_run(
        self,
    ):
        from util import get_SessionManager

        cluster = self._cluster(hold_cases=True)
        await self._configure()
        holder_call = self.stub.Eval(
            _requests(["a"]), metadata=self.metadata
        )
        await self._until(
            lambda: cluster.submitted == ["a"], "holder acquires the only slot"
        )

        teardown_marker = os.path.join(self.tmp, "teardown_should_not_run")
        second_session = uuid.uuid4().hex
        second_metadata = [("client-rpc-id", second_session)]
        self.addCleanup(get_SessionManager().delete_session, second_session)
        teardown_script = self._write_session_script(
            second_session, "teardown_only.sh", teardown_marker
        )
        await self._configure(
            {**self.config, "tear_down_script": teardown_script},
            metadata=second_metadata,
        )

        with unittest.mock.patch.dict(
            os.environ, {MAX_SLOT_WAIT_ENV: "0.1"}
        ):
            with self.assertRaises(grpc.aio.AioRpcError) as raised:
                await self.stub.Eval(
                    _requests(["b"]), metadata=second_metadata
                )

        self.assertEqual(
            raised.exception.code(), grpc.StatusCode.RESOURCE_EXHAUSTED
        )
        self.assertFalse(os.path.exists(teardown_marker))
        self.assertEqual(self.reported, [])

        cluster.finish_cases()
        await holder_call

    async def test_slot_wait_timeout_refuses_symlink_swapped_teardown(self):
        import logging
        from util import get_SessionManager

        cluster = self._cluster(hold_cases=True)
        await self._configure()
        holder_call = self.stub.Eval(
            _requests(["a"]), metadata=self.metadata
        )
        await self._until(
            lambda: cluster.submitted == ["a"], "holder acquires the only slot"
        )

        setup_marker = os.path.join(self.tmp, "swap_setup_ran")
        teardown_marker = os.path.join(self.tmp, "swap_teardown_should_not_run")
        outside_script = os.path.join(self.tmp, "outside_teardown.sh")
        with open(outside_script, "w", encoding="utf-8") as f:
            f.write(f"#!/bin/bash\ntouch {teardown_marker}\n")
        os.chmod(outside_script, 0o755)

        second_session = uuid.uuid4().hex
        second_metadata = [("client-rpc-id", second_session)]
        self.addCleanup(get_SessionManager().delete_session, second_session)
        teardown_script = self._write_session_script(
            second_session, "teardown.sh", teardown_marker
        )
        # Swap teardown.sh to a symlink during set_up_script (after initial Eval
        # validation passes, before SlotWaitTimedOut invokes teardown).
        session_dir = os.path.join(self.tmp, second_session)
        setup_script = os.path.join(session_dir, "setup.sh")
        with open(setup_script, "w", encoding="utf-8") as f:
            f.write(
                "#!/bin/bash\n"
                f"touch {setup_marker}\n"
                f"rm -f {teardown_script}\n"
                f"ln -s {outside_script} {teardown_script}\n"
            )
        os.chmod(setup_script, 0o755)

        cfg_with_scripts = {
            **self.config,
            "set_up_script": setup_script,
            "tear_down_script": teardown_script,
        }
        await self._configure(cfg_with_scripts, metadata=second_metadata)

        with unittest.mock.patch.dict(
            os.environ, {MAX_SLOT_WAIT_ENV: "0.1"}
        ):
            with self.assertLogs(level="WARNING") as logs:
                with self.assertRaises(grpc.aio.AioRpcError) as raised:
                    await self.stub.Eval(
                        _requests(["b"]), metadata=second_metadata
                    )

        self.assertEqual(
            raised.exception.code(), grpc.StatusCode.RESOURCE_EXHAUSTED
        )
        self.assertTrue(os.path.exists(setup_marker))
        self.assertFalse(os.path.exists(teardown_marker))
        self.assertTrue(
            any(
                r.levelno == logging.WARNING
                and "Refusing to run tear_down_script" in r.getMessage()
                for r in logs.records
            ),
            logs.output,
        )
        self.assertFalse(
            any(r.levelno >= logging.ERROR for r in logs.records),
            logs.output,
        )

        cluster.finish_cases()
        await holder_call

    async def test_admitted_multi_case_rpc_exceeding_capacity_does_not_self_starve(
        self,
    ):
        # Capacity 2 with 3 cases and a 50ms admission timeout: once "a" and
        # "b" occupy both slots and take 150ms (> 50ms), "c" waits behind its
        # own siblings rather than self-starving on an idle cluster.
        cluster = self._cluster(hold_cases=True)

        with unittest.mock.patch.dict(
            os.environ,
            {
                "EVALBENCH_MAX_CONCURRENT_PER_POOL": "2",
                MAX_SLOT_WAIT_ENV: "0.05",
            },
        ):
            await self._configure()
            eval_call = self.stub.Eval(
                _requests(["a", "b", "c"]), metadata=self.metadata
            )
            await self._until(
                lambda: len(cluster.submitted) == 2,
                "first two cases occupy both slots",
            )
            await asyncio.sleep(0.15)
            cluster.finish_cases()
            response = await eval_call

        (job_id, eval_ids), = self.reported
        self.assertEqual(response.response, job_id)
        self.assertEqual(eval_ids, ["a", "b", "c"])
        self.assertEqual(sorted(cluster.submitted), ["a", "b", "c"])

    async def test_eval_config_rejects_slot_wait_timeout(self):
        cluster = self._cluster()
        config = {
            **self.config,
            "containerization": {
                "enabled": True,
                "slot_wait_timeout": "30s",
            },
        }
        with self.assertRaises(grpc.aio.AioRpcError) as raised:
            await self._configure(config)

        self.assertEqual(
            raised.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
        )
        self.assertIn(
            "containerization.slot_wait_timeout", raised.exception.details()
        )
        self.assertEqual(cluster.submitted, [])

    async def test_invalid_slot_wait_env_logs_startup_warning_and_only_blocks_containerized(
        self,
    ):
        from eval_service import EvalServicer, run_script

        cluster = self._cluster()
        run_script_spy = self._patch(
            "eval_service.run_script", wraps=run_script
        )
        setup_marker = os.path.join(self.tmp, "bad_env_setup_ran")
        setup_script = self._write_session_script(
            self.session_id, "bad_env_setup.sh", setup_marker
        )

        class _FakeInProcessEvaluator:
            def __init__(self, config):
                self.agent_version = "fake-cli@1.0"
                self.incomplete_reason = None
                self.expected_trials = {}

            def evaluate(self, dataset, job_id, run_time):
                return ([{"eval_id": "a"}], [{"id": "a", "score": 1}])

        self._patch(
            "evaluator.agentorchestrator.AgentEvaluator",
            side_effect=_FakeInProcessEvaluator,
        )

        with unittest.mock.patch.dict(
            os.environ, {MAX_SLOT_WAIT_ENV: "not-a-number"}
        ):
            # Startup warns (not ERROR, so release log gates do not roll back).
            with self.assertLogs(level="WARNING") as logs:
                EvalServicer()
            self.assertTrue(
                any(
                    rec.levelname == "WARNING"
                    and MAX_SLOT_WAIT_ENV in rec.getMessage()
                    for rec in logs.records
                ),
                logs.output,
            )
            self.assertFalse(
                any(
                    rec.levelname in ("ERROR", "CRITICAL")
                    for rec in logs.records
                ),
                logs.output,
            )

            # Containerized RPC fails with INTERNAL before running set_up_script.
            cfg = {**self.config, "set_up_script": setup_script}
            self.assertEqual((await self._configure(cfg)).response, "ack")
            with self.assertRaises(grpc.aio.AioRpcError) as raised:
                await self.stub.Eval(
                    _requests(["a"]), metadata=self.metadata
                )
            self.assertEqual(raised.exception.code(), grpc.StatusCode.INTERNAL)
            self.assertIn(MAX_SLOT_WAIT_ENV, raised.exception.details())
            run_script_spy.assert_not_called()
            self.assertFalse(os.path.exists(setup_marker))
            self.assertEqual(cluster.submitted, [])

            # When the kill switch disables containerization, startup logs the
            # kill-switch warning, skips validating
            # EVALBENCH_MAX_SLOT_WAIT_SECONDS, and the RPC falls back to
            # in-process execution cleanly.
            with unittest.mock.patch.dict(
                os.environ, {CONTAINERIZATION_ENABLED_ENV: "false"}
            ):
                with self.assertLogs(level="WARNING") as ks_logs:
                    EvalServicer()
                self.assertTrue(
                    any(
                        rec.levelname == "WARNING"
                        and CONTAINERIZATION_ENABLED_ENV in rec.getMessage()
                        and "disabled" in rec.getMessage()
                        for rec in ks_logs.records
                    ),
                    ks_logs.output,
                )
                self.assertFalse(
                    any(
                        MAX_SLOT_WAIT_ENV in rec.getMessage()
                        or rec.levelname in ("ERROR", "CRITICAL")
                        for rec in ks_logs.records
                    ),
                    ks_logs.output,
                )
                kill_switch_cfg = {**self.config, "containerization": True}
                self.assertEqual(
                    (await self._configure(kill_switch_cfg)).response, "ack"
                )
                ks_response = await self.stub.Eval(
                    _requests(["a"]), metadata=self.metadata
                )
            self.assertEqual(self.reported[-1], (ks_response.response, ["a"]))

            # In-process RPC still succeeds when containerization is enabled.
            in_process_cfg = {**self.config, "containerization": False}
            self.assertEqual(
                (await self._configure(in_process_cfg)).response, "ack"
            )
            response = await self.stub.Eval(
                _requests(["a"]), metadata=self.metadata
            )

        self.assertEqual(self.reported[-1], (response.response, ["a"]))
        self.assertEqual(cluster.submitted, [])

    def _assert_warning_without_error(self, records):
        import logging

        self.assertTrue(
            any(rec.levelno == logging.WARNING for rec in records),
            [rec.getMessage() for rec in records],
        )
        self.assertFalse(
            any(rec.levelno >= logging.ERROR for rec in records),
            [rec.getMessage() for rec in records],
        )

    async def test_eval_config_rejects_escaping_model_and_simulated_user_configs(
        self,
    ):
        from eval_service import set_session_configs
        from util import get_SessionManager

        cluster = self._cluster()
        outside_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside_dir, ignore_errors=True)
        outside_existing = os.path.join(outside_dir, "model.yaml")
        with open(outside_existing, "w", encoding="utf-8") as f:
            yaml.safe_dump({"generator": "claude_code", "model": "opus"}, f)
        outside_missing = os.path.join(outside_dir, "missing.yaml")

        victim_session = uuid.uuid4().hex
        victim_dir = os.path.join(self.tmp, victim_session)
        os.makedirs(victim_dir, exist_ok=True)
        victim_model = os.path.join(victim_dir, "claude.yaml")
        with open(victim_model, "w", encoding="utf-8") as f:
            yaml.safe_dump({"generator": "claude_code", "model": "opus"}, f)

        top_level_model = os.path.join(self.tmp, "shared_model.yaml")
        with open(top_level_model, "w", encoding="utf-8") as f:
            yaml.safe_dump({"generator": "claude_code", "model": "opus"}, f)

        set_configs_spy = self._patch(
            "eval_service.set_session_configs",
            wraps=set_session_configs,
        )

        observed_details = set()
        for key in ("model_config", "simulated_user_model_config"):
            for label, make_path, resources in (
                ("outside_existing", lambda _sid: outside_existing, None),
                ("outside_missing", lambda _sid: outside_missing, None),
                ("sibling_session", lambda _sid: victim_model, None),
                ("top_level_session_root", lambda _sid: top_level_model, None),
                ("bare_relative", lambda _sid: "claude.yaml", []),
                (
                    "google3_traversal_own",
                    lambda sid: f"google3/../../{sid}/claude.yaml",
                    None,
                ),
                ("symlink_escape", None, None),
            ):
                with self.subTest(key=key, case=label):
                    sid = uuid.uuid4().hex
                    meta = [("client-rpc-id", sid)]
                    self.addCleanup(get_SessionManager().delete_session, sid)
                    if label == "symlink_escape":
                        sdir = os.path.join(self.tmp, sid)
                        os.makedirs(sdir, exist_ok=True)
                        bad_path = os.path.join(sdir, "escape.yaml")
                        os.symlink(outside_existing, bad_path)
                    else:
                        bad_path = make_path(sid)
                    cfg = {**self.config, key: bad_path}
                    with self.assertLogs(level="WARNING") as logs:
                        with self.assertRaises(grpc.aio.AioRpcError) as raised:
                            await self._configure(
                                cfg, metadata=meta, resources=resources
                            )
                    self.assertEqual(
                        raised.exception.code(),
                        grpc.StatusCode.INVALID_ARGUMENT,
                    )
                    observed_details.add(raised.exception.details())
                    self._assert_warning_without_error(logs.records)

        # Identical detail message prevents existence/type/symlink oracles.
        self.assertEqual(len(observed_details), 1, observed_details)
        set_configs_spy.assert_not_called()
        self.assertEqual(cluster.submitted, [])

    async def test_eval_rejects_escaping_resource_shipper_path_and_runs_teardown(
        self,
    ):
        from util import get_SessionManager

        cluster = self._cluster()
        outside_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside_dir, ignore_errors=True)
        outside_secret = os.path.join(outside_dir, "secret.txt")
        with open(outside_secret, "w", encoding="utf-8") as f:
            f.write("top-secret\n")

        victim_session = uuid.uuid4().hex
        victim_dir = os.path.join(self.tmp, victim_session)
        os.makedirs(victim_dir, exist_ok=True)
        with open(
            os.path.join(victim_dir, "secret.txt"), "w", encoding="utf-8"
        ) as f:
            f.write("victim-secret\n")

        cases = (
            "hardcoded_session_root",
            "model_yaml_traversal",
            "own_session_symlink",
        )
        for case in cases:
            with self.subTest(case=case):
                sid = uuid.uuid4().hex
                meta = [("client-rpc-id", sid)]
                self.addCleanup(get_SessionManager().delete_session, sid)
                setup_marker = os.path.join(self.tmp, f"setup_{case}")
                teardown_marker = os.path.join(self.tmp, f"teardown_{case}")
                setup_script = self._write_session_script(
                    sid, "setup.sh", setup_marker
                )
                teardown_script = self._write_session_script(
                    sid, "teardown.sh", teardown_marker
                )
                cfg = {
                    **self.config,
                    "set_up_script": setup_script,
                    "tear_down_script": teardown_script,
                }
                resources = [self._model_resource()]
                if case == "hardcoded_session_root":
                    cfg["extra_resource"] = (
                        f"/tmp_sessions/{victim_session}/secret.txt"
                    )
                elif case == "model_yaml_traversal":
                    traversal = os.path.join(
                        self.tmp, sid, "..", victim_session, "secret.txt"
                    )
                    bad_model = yaml.safe_dump({
                        "generator": "claude_code",
                        "model": "opus",
                        "system_prompt_file": traversal,
                    }).encode("utf-8")
                    resources = [self._model_resource(content=bad_model)]
                elif case == "own_session_symlink":
                    link_path = os.path.join(self.tmp, sid, "secret_link.txt")
                    os.symlink(outside_secret, link_path)
                    cfg["extra_resource"] = link_path

                self.assertEqual(
                    (
                        await self._configure(
                            cfg, metadata=meta, resources=resources
                        )
                    ).response,
                    "ack",
                )
                with self.assertLogs(level="WARNING") as logs:
                    with self.assertRaises(grpc.aio.AioRpcError) as raised:
                        await self.stub.Eval(_requests(["a"]), metadata=meta)

                self.assertEqual(
                    raised.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
                )
                self._assert_warning_without_error(logs.records)
                self.assertTrue(os.path.exists(setup_marker))
                self.assertTrue(os.path.exists(teardown_marker))
                self.assertEqual(cluster.submitted, [])
                self.assertEqual(self.reported, [])

    async def test_eval_rejects_symlink_swapped_model_configs_and_runs_teardown(
        self,
    ):
        from util import get_SessionManager

        cluster = self._cluster()
        outside_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside_dir, ignore_errors=True)
        outside_model = os.path.join(outside_dir, "outside.yaml")
        with open(outside_model, "w", encoding="utf-8") as f:
            yaml.safe_dump({"generator": "claude_code", "model": "opus"}, f)

        for target_name in ("claude.yaml", "sim.yaml"):
            with self.subTest(target=target_name):
                sid = uuid.uuid4().hex
                meta = [("client-rpc-id", sid)]
                self.addCleanup(get_SessionManager().delete_session, sid)
                sdir = os.path.join(self.tmp, sid)
                os.makedirs(sdir, exist_ok=True)
                setup_marker = os.path.join(self.tmp, f"swap_setup_{target_name}")
                teardown_marker = os.path.join(
                    self.tmp, f"swap_teardown_{target_name}"
                )
                target_path = os.path.join(sdir, target_name)
                setup_script = os.path.join(sdir, "setup.sh")
                with open(setup_script, "w", encoding="utf-8") as f:
                    f.write(
                        "#!/bin/bash\n"
                        f"touch {setup_marker}\n"
                        f"rm -f {target_path}\n"
                        f"ln -s {outside_model} {target_path}\n"
                    )
                os.chmod(setup_script, 0o755)
                teardown_script = self._write_session_script(
                    sid, "teardown.sh", teardown_marker
                )
                cfg = {
                    **self.config,
                    "simulated_user_model_config": "sim.yaml",
                    "set_up_script": setup_script,
                    "tear_down_script": teardown_script,
                }
                resources = [
                    self._model_resource(),
                    self._model_resource(
                        content=yaml.safe_dump({"generator": "noop"}).encode(
                            "utf-8"
                        ),
                        address="sim.yaml",
                    ),
                ]
                self.assertEqual(
                    (
                        await self._configure(
                            cfg, metadata=meta, resources=resources
                        )
                    ).response,
                    "ack",
                )
                with self.assertLogs(level="WARNING") as logs:
                    with self.assertRaises(grpc.aio.AioRpcError) as raised:
                        await self.stub.Eval(_requests(["a"]), metadata=meta)

                self.assertEqual(
                    raised.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
                )
                self._assert_warning_without_error(logs.records)
                self.assertTrue(os.path.exists(setup_marker))
                self.assertTrue(os.path.exists(teardown_marker))
                self.assertEqual(cluster.submitted, [])
                self.assertEqual(self.reported, [])

    async def test_eval_skips_teardown_on_confinement_error_without_setup(self):
        from util import get_SessionManager

        cluster = self._cluster()
        sid = uuid.uuid4().hex
        meta = [("client-rpc-id", sid)]
        self.addCleanup(get_SessionManager().delete_session, sid)
        victim_session = uuid.uuid4().hex
        teardown_marker = os.path.join(self.tmp, "teardown_no_setup")
        teardown_script = self._write_session_script(
            sid, "teardown.sh", teardown_marker
        )
        cfg = {
            **self.config,
            "tear_down_script": teardown_script,
            "extra_resource": f"/tmp_sessions/{victim_session}/secret.txt",
        }
        await self._configure(cfg, metadata=meta)
        with self.assertLogs(level="WARNING") as logs:
            with self.assertRaises(grpc.aio.AioRpcError) as raised:
                await self.stub.Eval(_requests(["a"]), metadata=meta)

        self.assertEqual(
            raised.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
        )
        self._assert_warning_without_error(logs.records)
        self.assertFalse(os.path.exists(teardown_marker))
        self.assertEqual(cluster.submitted, [])

    async def test_eval_context_error_logs_error_runs_teardown_returns_internal(
        self,
    ):
        import logging
        from util import get_SessionManager
        from util.safepath import SessionConfinementContextError

        cluster = self._cluster()
        sid = uuid.uuid4().hex
        meta = [("client-rpc-id", sid)]
        self.addCleanup(get_SessionManager().delete_session, sid)
        setup_marker = os.path.join(self.tmp, "ctx_err_setup")
        teardown_marker = os.path.join(self.tmp, "ctx_err_teardown")
        cfg = {
            **self.config,
            "set_up_script": self._write_session_script(
                sid, "setup.sh", setup_marker
            ),
            "tear_down_script": self._write_session_script(
                sid, "teardown.sh", teardown_marker
            ),
        }
        await self._configure(cfg, metadata=meta)
        self._patch(
            "eval_service.get_orchestrator",
            side_effect=SessionConfinementContextError("missing session ctx"),
        )
        with self.assertLogs(level="ERROR") as logs:
            with self.assertRaises(grpc.aio.AioRpcError) as raised:
                await self.stub.Eval(_requests(["a"]), metadata=meta)

        self.assertEqual(raised.exception.code(), grpc.StatusCode.INTERNAL)
        self.assertIn("missing session ctx", raised.exception.details())
        self.assertTrue(
            any(rec.levelno == logging.ERROR for rec in logs.records),
            logs.output,
        )
        self.assertTrue(os.path.exists(setup_marker))
        self.assertTrue(os.path.exists(teardown_marker))
        self.assertEqual(cluster.submitted, [])

    async def test_eval_oversized_swapped_model_returns_invalid_argument_and_teardown(
        self,
    ):
        from container.spec import MAX_SHIPPED_RESOURCE_BYTES
        from util import get_SessionManager

        cluster = self._cluster()
        sid = uuid.uuid4().hex
        meta = [("client-rpc-id", sid)]
        self.addCleanup(get_SessionManager().delete_session, sid)
        sdir = os.path.join(self.tmp, sid)
        os.makedirs(sdir, exist_ok=True)
        setup_marker = os.path.join(self.tmp, "big_setup")
        teardown_marker = os.path.join(self.tmp, "big_teardown")
        model_path = os.path.join(sdir, "claude.yaml")
        setup_script = os.path.join(sdir, "setup.sh")
        with open(setup_script, "w", encoding="utf-8") as f:
            f.write(
                "#!/bin/bash\n"
                f"touch {setup_marker}\n"
                f"printf 'generator: claude_code\\npad: ' > {model_path}\n"
                f"head -c {MAX_SHIPPED_RESOURCE_BYTES + 1024} /dev/zero "
                f"| tr '\\0' 'x' >> {model_path}\n"
            )
        os.chmod(setup_script, 0o755)
        cfg = {
            **self.config,
            "set_up_script": setup_script,
            "tear_down_script": self._write_session_script(
                sid, "teardown.sh", teardown_marker
            ),
        }
        await self._configure(cfg, metadata=meta)
        with self.assertLogs(level="WARNING") as logs:
            with self.assertRaises(grpc.aio.AioRpcError) as raised:
                await self.stub.Eval(_requests(["a"]), metadata=meta)

        self.assertEqual(
            raised.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
        )
        self._assert_warning_without_error(logs.records)
        self.assertTrue(os.path.exists(setup_marker))
        self.assertTrue(os.path.exists(teardown_marker))
        self.assertEqual(cluster.submitted, [])


if __name__ == "__main__":
    unittest.main()

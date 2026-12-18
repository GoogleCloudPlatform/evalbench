"""Regression tests ensuring EvalConfig rejects !ENV tags without polluting yaml.SafeLoader."""

import os
import sys
import tempfile
import unittest
import unittest.mock

import grpc
import yaml

_EVALBENCH_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PROTO_DIR = os.path.join(_EVALBENCH_DIR, "evalproto")
for _path in (_EVALBENCH_DIR, _PROTO_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from container import case_runner  # noqa: E402
from container import spec as container_spec  # noqa: E402
from util import config as config_mod  # noqa: E402


async def _start_server():
    import eval_service
    from evalproto import eval_service_pb2_grpc

    server = grpc.aio.server(
        interceptors=[
            eval_service.SessionManagerInterceptor("SessionManagerInterceptor")
        ]
    )
    eval_service_pb2_grpc.add_EvalServiceServicer_to_server(
        eval_service.EvalServicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
    return server, channel, eval_service_pb2_grpc.EvalServiceStub(channel)


class TestLoadYamlConfigSafeLoader(unittest.TestCase):

    def setUp(self):
        self._old = os.environ.get("EVAL_YAML_TEST_SECRET")
        os.environ["EVAL_YAML_TEST_SECRET"] = "top-secret-value"

    def tearDown(self):
        if self._old is None:
            os.environ.pop("EVAL_YAML_TEST_SECRET", None)
        else:
            os.environ["EVAL_YAML_TEST_SECRET"] = self._old

    def test_expand_env_does_not_mutate_safe_loader(self):
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".yaml", delete=False
        ) as f:
            f.write("model: !ENV ${EVAL_YAML_TEST_SECRET}\n")
            path = f.name
        try:
            loaded = config_mod.load_yaml_config(path)
            self.assertEqual(loaded["model"], "top-secret-value")
            with self.assertRaises(yaml.YAMLError):
                yaml.safe_load("model: !ENV ${EVAL_YAML_TEST_SECRET}\n")
            with self.assertRaises(yaml.YAMLError):
                config_mod.load_yaml_config(path, expand_env=False)
        finally:
            os.unlink(path)

    def test_allow_yaml_env_contextvar_blocks_expansion(self):
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".yaml", delete=False
        ) as f:
            f.write("model: !ENV ${EVAL_YAML_TEST_SECRET}\n")
            path = f.name
        try:
            token = config_mod.allow_yaml_env_var.set(False)
            try:
                with self.assertRaises(yaml.YAMLError):
                    config_mod.load_yaml_config(path)
            finally:
                config_mod.allow_yaml_env_var.reset(token)
            self.assertEqual(
                config_mod.load_yaml_config(path)["model"], "top-secret-value")
        finally:
            os.unlink(path)

    def test_disable_yaml_env_expansion_blocks_process_wide(self):
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".yaml", delete=False
        ) as f:
            f.write("model: !ENV ${EVAL_YAML_TEST_SECRET}\n")
            path = f.name
        try:
            with unittest.mock.patch.object(
                config_mod, "_yaml_env_expansion_disabled", False
            ):
                self.assertTrue(config_mod.is_yaml_env_expansion_enabled())
                self.assertEqual(
                    config_mod.load_yaml_config(path)["model"],
                    "top-secret-value",
                )
                config_mod.disable_yaml_env_expansion()
                self.assertFalse(config_mod.is_yaml_env_expansion_enabled())
                with self.assertRaises(yaml.YAMLError):
                    config_mod.load_yaml_config(path)
        finally:
            os.unlink(path)

    def test_case_spec_propagates_yaml_env_policy_to_case_runner(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            model_path = os.path.join(tmpdir, "model.yaml")
            with open(model_path, "w", encoding="utf-8") as f:
                f.write("model: !ENV ${EVAL_YAML_TEST_SECRET}\n")

            local_spec = container_spec.EvalCaseSpec.build(
                scenario={"id": "case-local", "starting_prompt": "hi"},
                config={"model_config": model_path},
                job_id="job-local",
                run_time_iso="2026-12-11T00:00:00",
            )
            self.assertTrue(local_spec.allow_yaml_env)

            with unittest.mock.patch.object(
                config_mod, "_yaml_env_expansion_disabled", False
            ):
                config_mod.disable_yaml_env_expansion()
                server_spec = container_spec.EvalCaseSpec.build(
                    scenario={"id": "case-server", "starting_prompt": "hi"},
                    config={"model_config": model_path},
                    job_id="job-server",
                    run_time_iso="2026-12-11T00:00:00",
                )
            self.assertFalse(server_spec.allow_yaml_env)

            case_dir = os.path.join(tmpdir, "case")
            server_spec.write_to_dir(case_dir)
            loaded_spec = container_spec.EvalCaseSpec.load_from_dir(case_dir)
            self.assertFalse(loaded_spec.allow_yaml_env)

            def _fake_agent_evaluator(cfg):
                config_mod.load_yaml_config(cfg["model_config"])
                raise AssertionError("Expected YAMLError for !ENV tag")

            with unittest.mock.patch.object(
                config_mod, "_yaml_env_expansion_disabled", False
            ), unittest.mock.patch(
                "evaluator.agentevaluator.AgentEvaluator",
                side_effect=_fake_agent_evaluator,
            ):
                with self.assertRaises(yaml.YAMLError):
                    case_runner.run_case(case_dir)
                self.assertFalse(config_mod.is_yaml_env_expansion_enabled())


class TestEvalConfigRejectsEnvTags(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        import eval_service
        from util import sessionmgr

        self._old = os.environ.get("EVAL_YAML_TEST_SECRET")
        os.environ["EVAL_YAML_TEST_SECRET"] = "top-secret-value"
        # Exercise the global-loader regression path by running local !ENV
        # expansion before EvalConfig executes.
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".yaml", delete=False
        ) as f:
            f.write("value: !ENV ${EVAL_YAML_TEST_SECRET}\n")
            tmp_path = f.name
        try:
            self.assertEqual(
                config_mod.load_yaml_config(tmp_path)["value"],
                "top-secret-value",
            )
        finally:
            os.unlink(tmp_path)

        self._session_tmp = tempfile.TemporaryDirectory()
        self._session_root = self._session_tmp.name + "/"
        self._patches = [
            unittest.mock.patch.object(
                sessionmgr, "SESSION_RESOURCES_PATH", self._session_root),
            unittest.mock.patch.object(
                config_mod, "SESSION_RESOURCES_PATH", self._session_root),
            unittest.mock.patch.object(
                eval_service, "SESSION_RESOURCES_PATH", self._session_root),
        ]
        for patcher in self._patches:
            patcher.start()
        self.server, self.channel, self.stub = await _start_server()

    async def asyncTearDown(self):
        await self.channel.close()
        await self.server.stop(grace=0)
        for patcher in reversed(self._patches):
            patcher.stop()
        self._session_tmp.cleanup()
        if self._old is None:
            os.environ.pop("EVAL_YAML_TEST_SECRET", None)
        else:
            os.environ["EVAL_YAML_TEST_SECRET"] = self._old

    async def test_eval_config_rejects_env_in_run_and_resource_configs(self):
        from evalproto import eval_config_pb2
        from util import get_SessionManager

        env_payload = b"model: !ENV ${EVAL_YAML_TEST_SECRET}\n"
        direct_session_id = "envtagdirect_012345"
        direct_judge_path = os.path.join(
            self._session_root, direct_session_id, "judge.txt"
        )

        def _req_case(label, sid, cfg, address=None):
            run_yaml = cfg if isinstance(cfg, bytes) else yaml.dump(cfg).encode("utf-8")
            resources = (
                [eval_config_pb2.Google3Resources(address=address, content=env_payload)]
                if address
                else []
            )
            return label, sid, run_yaml, resources

        cases = [
            _req_case("run_config", "envtagtest0_0123456", env_payload),
            _req_case("yaml_ext", "envtagtest1_0123456", {"model_config": "model.yaml"}, "model.yaml"),
            _req_case("yml_ext", "envtagtest2_0123456", {"model_config": "model.yml"}, "model.yml"),
            _req_case("upper_yaml_ext", "envtagtest3_0123456", {"model_config": "model.YAML"}, "model.YAML"),
            _req_case("non_yaml_model_config", "envtagtest4_0123456", {"model_config": "model.txt"}, "model.txt"),
            _req_case("non_yaml_simulated_user", "envtagtest5_0123456", {"simulated_user_model_config": "sim.txt"}, "sim.txt"),
            _req_case("non_yaml_db_config", "envtagtest6_0123456", {"database_configs": ["db.txt"]}, "db.txt"),
            _req_case("non_yaml_tools_generator", "envtagtest7_0123456", {"tools_generator_config": "tools.txt"}, "tools.txt"),
            _req_case("non_yaml_vuser_model", "envtagtest8_0123456", {"vuser_model_config": "vuser.txt"}, "vuser.txt"),
            _req_case("non_yaml_endpoints_config", "envtagtest9_0123456", {"endpoints_config": "endpoints.txt"}, "endpoints.txt"),
            _req_case("non_yaml_exceptions_config", "envtagtest10_012345", {"exceptions_config": "exceptions.txt"}, "exceptions.txt"),
            _req_case("unnormalized_google3_path", "envtagtest11_012345", {"simulated_user_model_config": "google3/./sim.txt"}, "google3/sim.txt"),
            _req_case("direct_session_path", direct_session_id, {"scorers": {"llmrater": {"model_config": direct_judge_path}}}, "judge.txt"),
        ]
        for label, session_id, run_yaml, resources in cases:
            with self.subTest(case=label):
                request = eval_config_pb2.EvalConfigRequest(
                    yaml_config=run_yaml,
                    resources=resources,
                )
                try:
                    with self.assertRaises(grpc.aio.AioRpcError) as err:
                        await self.stub.EvalConfig(
                            request,
                            metadata=[("client-rpc-id", session_id)],
                        )
                    self.assertEqual(
                        err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
                finally:
                    get_SessionManager().delete_session(session_id)
                    get_SessionManager().prune_resource_files(session_id)

    async def test_two_step_upload_rejects_env_in_eval_config(self):
        from evalproto import eval_config_pb2
        from util import get_SessionManager

        env_payload = b"model: !ENV ${EVAL_YAML_TEST_SECRET}\n"
        cases = [
            (
                "simulated_user_model_config",
                "twosteptest1_012345",
                {"simulated_user_model_config": "google3/sim.txt"},
            ),
            (
                "scorer_model_config",
                "twosteptest2_012345",
                {"scorers": {"llmrater": {"model_config": "google3/sim.txt"}}},
            ),
        ]
        for label, session_id, run_cfg in cases:
            with self.subTest(case=label):
                try:
                    await self.stub.EvalConfig(
                        eval_config_pb2.EvalConfigRequest(
                            yaml_config=b"{}\n",
                            resources=[eval_config_pb2.Google3Resources(
                                address="google3/sim.txt",
                                content=env_payload,
                            )],
                        ),
                        metadata=[("client-rpc-id", session_id)],
                    )
                    with self.assertRaises(grpc.aio.AioRpcError) as err:
                        await self.stub.EvalConfig(
                            eval_config_pb2.EvalConfigRequest(
                                yaml_config=yaml.dump(run_cfg).encode("utf-8"),
                                resources=[],
                            ),
                            metadata=[("client-rpc-id", session_id)],
                        )
                    self.assertEqual(
                        err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
                    uploaded_path = os.path.join(
                        self._session_root, session_id, "google3", "sim.txt"
                    )
                    with self.assertRaises(yaml.YAMLError):
                        config_mod.load_yaml_config(uploaded_path)
                finally:
                    get_SessionManager().delete_session(session_id)
                    get_SessionManager().prune_resource_files(session_id)

    async def test_eval_config_accepts_plain_yml_and_preserves_non_yaml(self):
        from evalproto import eval_config_pb2
        from util import get_SessionManager

        session_id = "plainymltest_012345"
        dataset_bytes = b'[{"id": "1", "prompt": "SELECT * FROM t"}]\n'
        sql_bytes = b"SELECT 1: [not: valid: yaml\n"
        request = eval_config_pb2.EvalConfigRequest(
            yaml_config=yaml.dump({
                "model_config": "model.yml",
                "dataset_config": "dataset.json",
            }).encode("utf-8"),
            resources=[
                eval_config_pb2.Google3Resources(
                    address="model.yml",
                    content=b"model: gemini-2.5-pro\n",
                ),
                eval_config_pb2.Google3Resources(
                    address="dataset.json",
                    content=dataset_bytes,
                ),
                eval_config_pb2.Google3Resources(
                    address="setup.sql",
                    content=sql_bytes,
                ),
            ],
        )
        try:
            response = await self.stub.EvalConfig(
                request, metadata=[("client-rpc-id", session_id)])
            self.assertEqual(response.response, "ack")
            session = get_SessionManager().get_session(session_id)
            self.assertEqual(
                session["model_config"], {"model": "gemini-2.5-pro"})
            with open(
                os.path.join(self._session_root, session_id, "dataset.json"),
                "rb",
            ) as f:
                self.assertEqual(f.read(), dataset_bytes)
            with open(
                os.path.join(self._session_root, session_id, "setup.sql"),
                "rb",
            ) as f:
                self.assertEqual(f.read(), sql_bytes)
        finally:
            get_SessionManager().delete_session(session_id)
            get_SessionManager().prune_resource_files(session_id)


if __name__ == "__main__":
    unittest.main()

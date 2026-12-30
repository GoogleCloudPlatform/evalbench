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
from evaluator import streamingorchestrator  # noqa: E402
from util import config as config_mod  # noqa: E402
from util import context as ctx_mod  # noqa: E402
from util.safepath import (  # noqa: E402
    ConfinedFileTooLargeError,
    SessionConfinementContextError,
    SessionPathConfinementError,
)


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

    def test_server_yaml_reads_require_a_session_context(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml") as model:
            model.write("generator: noop\n")
            model.flush()
            self.assertEqual(
                config_mod.load_yaml_config(model.name), {"generator": "noop"}
            )
            ctx_mod.enable_server_session_confinement()
            with self.assertRaises(SessionConfinementContextError):
                config_mod.load_yaml_config(model.name)

    def test_streaming_model_yaml_errors_propagate(self):
        config = {"model_config": "model.yaml"}
        item = unittest.mock.Mock(database="db1", query_type="dql")
        item.dialects = ["sqlite"]
        item.copy_for_dialect.return_value = item
        for error in (
            ConfinedFileTooLargeError,
            SessionConfinementContextError,
            SessionPathConfinementError,
        ):
            with (
                self.subTest(error=error.__name__),
                unittest.mock.patch.object(streamingorchestrator.databases, "get_database"),
                unittest.mock.patch.object(streamingorchestrator.prompts, "get_generator"),
                unittest.mock.patch.object(
                    streamingorchestrator.models, "get_generator", side_effect=error
                ),
            ):
                orch = streamingorchestrator.StreamingOrchestrator(
                    config, {"sqlite": [{}]}, {}
                )
                with self.assertRaises(error):
                    orch.evaluate_item(item)

    def test_session_bound_yaml_reads_stay_confined(self):
        with tempfile.TemporaryDirectory() as root:
            session_dir = os.path.join(root, "session")
            os.mkdir(session_dir)
            path = os.path.join(session_dir, "model.yaml")
            with open(path, "w", encoding="utf-8") as f:
                f.write("generator: noop\n")
            token = ctx_mod.confined_session_dir_var.set(session_dir)
            try:
                self.assertEqual(config_mod.load_yaml_config(path), {"generator": "noop"})
                with self.assertRaises(SessionPathConfinementError):
                    config_mod.load_yaml_config(os.path.join(root, "outside.yaml"))
                with open(path, "w", encoding="utf-8") as f:
                    f.write("model: !ENV ${EVAL_YAML_TEST_SECRET}\n")
                with self.assertRaises(SessionPathConfinementError):
                    config_mod.load_yaml_config(path, expand_env=True)
            finally:
                ctx_mod.confined_session_dir_var.reset(token)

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
                    session_dir = os.path.join(self._session_root, session_id)
                    uploaded_path = os.path.join(session_dir, "google3", "sim.txt")
                    token = ctx_mod.confined_session_dir_var.set(session_dir)
                    try:
                        with self.assertRaises(SessionPathConfinementError) as load_err:
                            config_mod.load_yaml_config(uploaded_path)
                        self.assertIsInstance(load_err.exception.__cause__, yaml.YAMLError)
                    finally:
                        ctx_mod.confined_session_dir_var.reset(token)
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


class TestEvalConfigSessionConfinement(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        import eval_service
        from util import sessionmgr

        self._session_tmp = tempfile.TemporaryDirectory()
        self._outside_tmp = tempfile.TemporaryDirectory()
        self._session_root = self._session_tmp.name + os.sep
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
        self._outside_tmp.cleanup()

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

    async def test_rejects_invalid_yaml_field_shapes(self):
        from evalproto import eval_config_pb2
        from util import get_SessionManager

        cases = (
            ("database_configs", "db.yaml", "must be a list of paths"),
            ("model_config", 12, "must contain non-empty file paths"),
        )
        for index, (key, invalid_value, message) in enumerate(cases):
            with self.subTest(field=key):
                sid = f"invalid-yaml-shape-{index:02}"
                self.addCleanup(get_SessionManager().delete_session, sid)
                request = eval_config_pb2.EvalConfigRequest(
                    yaml_config=yaml.safe_dump({key: invalid_value}).encode("utf-8")
                )
                with self.assertRaises(grpc.aio.AioRpcError) as err:
                    await self.stub.EvalConfig(
                        request, metadata=[("client-rpc-id", sid)]
                    )
                self.assertEqual(err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
                self.assertIn(f"{key} {message}", err.exception.details())

    async def test_reports_missing_yaml_file_inside_session(self):
        from evalproto import eval_config_pb2
        from util import get_SessionManager

        sid = "missing-yaml-file-01"
        self.addCleanup(get_SessionManager().delete_session, sid)
        os.mkdir(os.path.join(self._session_root, sid))
        request = eval_config_pb2.EvalConfigRequest(
            yaml_config=b"model_config: google3/missing.yaml\n"
        )
        with self.assertRaises(grpc.aio.AioRpcError) as err:
            await self.stub.EvalConfig(request, metadata=[("client-rpc-id", sid)])
        self.assertEqual(err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
        self.assertEqual(
            err.exception.details(),
            "Referenced YAML file was not found in the session directory.",
        )

    async def test_rejects_session_escapes_and_nul_bytes(self):
        import eval_service
        from evalproto import eval_config_pb2
        from util import get_SessionManager

        victim_sid = "victim-session-0001"
        victim_dir = os.path.join(self._session_root, victim_sid)
        os.makedirs(victim_dir, exist_ok=True)
        victim_file = os.path.join(victim_dir, "sim.yaml")
        with open(victim_file, "w", encoding="utf-8") as f:
            f.write("model: secret-victim\n")

        outside_file = os.path.join(self._outside_tmp.name, "outside.yaml")
        with open(outside_file, "w", encoding="utf-8") as f:
            f.write("model: secret-outside\n")

        top_level_file = os.path.join(self._session_root, "shared.yaml")
        with open(top_level_file, "w", encoding="utf-8") as f:
            f.write("model: shared\n")

        stripped_root = os.path.normpath(self._session_root).lstrip("/")
        cases = (
            ("cross_session", lambda _sid: victim_file),
            ("top_level_session_root", lambda _sid: top_level_file),
            ("bare_session_root", lambda _sid: self._session_root.rstrip("/")),
            ("double_slash_session_root", lambda _sid: f"//{stripped_root}/{victim_sid}/sim.yaml"),
            ("double_slash_hardcoded", lambda _sid: f"//tmp_sessions/{victim_sid}/sim.yaml"),
            ("tmp_session_files", lambda _sid: "/tmp_session_files/other.yaml"),
            ("google3_traversal_victim", lambda _sid: f"google3/../../{victim_sid}/sim.yaml"),
            ("google3_traversal_own", lambda sid: f"google3/../../{sid}/sim.yaml"),
            ("own_dir_traversal", lambda sid: f"{self._session_root}{sid}/../{sid}/sim.yaml"),
            ("nul_byte_ref", lambda _sid: "datasets/model\x00.yaml"),
            ("symlink_escape", None),
            ("hardlink_escape", None),
            ("fifo_in_session", None),
        )
        observed_details = set()
        for idx, (label, make_path) in enumerate(cases):
            sid = f"confinement-test-{idx:04d}"
            with self.subTest(case=label):
                own_dir = os.path.join(self._session_root, sid)
                os.makedirs(own_dir, exist_ok=True)
                with open(
                    os.path.join(own_dir, "sim.yaml"), "w", encoding="utf-8"
                ) as f:
                    f.write("model: own\n")
                if label == "symlink_escape":
                    bad_path = os.path.join(own_dir, "link.yaml")
                    os.symlink(outside_file, bad_path)
                elif label == "hardlink_escape":
                    bad_path = os.path.join(own_dir, "hard.yaml")
                    os.link(victim_file, bad_path)
                elif label == "fifo_in_session":
                    bad_path = os.path.join(own_dir, "pipe.yaml")
                    os.mkfifo(bad_path)
                else:
                    bad_path = make_path(sid)

                req = eval_config_pb2.EvalConfigRequest(
                    yaml_config=yaml.safe_dump(
                        {"simulated_user_model_config": bad_path}
                    ).encode("utf-8"),
                )
                try:
                    with self.assertLogs(level="WARNING") as logs:
                        with self.assertRaises(grpc.aio.AioRpcError) as err:
                            await self.stub.EvalConfig(
                                req, metadata=[("client-rpc-id", sid)]
                            )
                    self.assertEqual(
                        err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
                    )
                    observed_details.add(err.exception.details())
                    self._assert_warning_without_error(logs.records)
                    # Direct _apply_eval_config raises _InvalidEvalConfigError.
                    with self.assertRaises(eval_service._InvalidEvalConfigError):
                        eval_service._apply_eval_config(req, sid)
                finally:
                    get_SessionManager().delete_session(sid)

        self.assertEqual(len(observed_details), 1, observed_details)

        # Lone surrogates in config paths and resource addresses are rejected
        # cleanly without escaping to os.path.realpath or UnicodeEncodeError.
        import types

        surr_sid = "surrogate-path-test-01"
        surr_cfg_req = types.SimpleNamespace(
            yaml_config=b"{}\n",
            resources=[],
        )
        with unittest.mock.patch.object(
            eval_service.yaml,
            "safe_load",
            return_value={"simulated_user_model_config": "bad\ud800.yaml"},
        ):
            with self.assertLogs(level="WARNING") as logs:
                with self.assertRaises(eval_service._InvalidEvalConfigError):
                    eval_service._apply_eval_config(surr_cfg_req, surr_sid)
            self._assert_warning_without_error(logs.records)

        surr_res_req = types.SimpleNamespace(
            yaml_config=b"{}\n",
            resources=[
                types.SimpleNamespace(
                    address="bad\ud800.yaml", content=b"model: ok\n"
                )
            ],
        )
        with self.assertLogs(level="WARNING") as logs:
            with self.assertRaises(eval_service._InvalidEvalConfigError):
                eval_service._apply_eval_config(surr_res_req, surr_sid)
        self._assert_warning_without_error(logs.records)

        # Also check over gRPC EvalConfig (YAML \uD800 escape).
        try:
            with self.assertLogs(level="WARNING") as logs:
                with self.assertRaises(grpc.aio.AioRpcError) as err:
                    await self.stub.EvalConfig(
                        eval_config_pb2.EvalConfigRequest(
                            yaml_config=(
                                b'simulated_user_model_config: "bad\\uD800.yaml"\n'
                            ),
                        ),
                        metadata=[("client-rpc-id", surr_sid)],
                    )
            self.assertEqual(
                err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
            )
            self._assert_warning_without_error(logs.records)
        finally:
            get_SessionManager().delete_session(surr_sid)

    async def test_rejects_cwd_relative_traversal_into_session_root(self):
        from evalproto import eval_config_pb2
        from util import get_SessionManager

        victim_sid = "cwd-victim-session-001"
        victim_dir = os.path.join(self._session_root, victim_sid)
        os.makedirs(victim_dir, exist_ok=True)
        with open(
            os.path.join(victim_dir, "sim.yaml"), "w", encoding="utf-8"
        ) as f:
            f.write("model: victim\n")
        with open(
            os.path.join(self._session_root, "shared.json"),
            "w",
            encoding="utf-8",
        ) as f:
            f.write('{"shared": true}\n')

        work_dir = os.path.join(self._outside_tmp.name, "workdir")
        os.makedirs(os.path.join(work_dir, "datasets"), exist_ok=True)
        with open(
            os.path.join(work_dir, "datasets", "ok.yaml"), "w", encoding="utf-8"
        ) as f:
            f.write("model: gemini-2.5-pro\n")
        rel_root = os.path.relpath(self._session_root.rstrip("/"), work_dir)

        orig_cwd = os.getcwd()
        os.chdir(work_dir)
        try:
            own_sid = "cwd-own-session-00001"
            own_dir = os.path.join(self._session_root, own_sid)
            os.makedirs(own_dir, exist_ok=True)
            with open(
                os.path.join(own_dir, "env.txt"), "w", encoding="utf-8"
            ) as f:
                f.write("model: !ENV ${EVAL_YAML_TEST_SECRET}\n")
            cases = (
                (
                    "rel_victim",
                    {
                        "simulated_user_model_config": (
                            f"{rel_root}/{victim_sid}/sim.yaml"
                        )
                    },
                ),
                (
                    "datasets_traversal_victim",
                    {
                        "simulated_user_model_config": (
                            f"datasets/../{rel_root}/{victim_sid}/sim.yaml"
                        )
                    },
                ),
                (
                    "database_configs_shared",
                    {"database_configs": [f"{rel_root}/shared.json"]},
                ),
                (
                    "own_two_step_rel_env",
                    {
                        "simulated_user_model_config": (
                            f"{rel_root}/{own_sid}/env.txt"
                        )
                    },
                ),
            )
            for label, cfg in cases:
                with self.subTest(case=label):
                    try:
                        with self.assertLogs(level="WARNING") as logs:
                            with self.assertRaises(grpc.aio.AioRpcError) as err:
                                await self.stub.EvalConfig(
                                    eval_config_pb2.EvalConfigRequest(
                                        yaml_config=yaml.safe_dump(cfg).encode(
                                            "utf-8"
                                        ),
                                    ),
                                    metadata=[("client-rpc-id", own_sid)],
                                )
                        self.assertEqual(
                            err.exception.code(),
                            grpc.StatusCode.INVALID_ARGUMENT,
                        )
                        self._assert_warning_without_error(logs.records)
                    finally:
                        get_SessionManager().delete_session(own_sid)

            # Uploads can still use a relative resource address.
            ok_sid = "cwd-datasets-ok-00001"
            try:
                resp = await self.stub.EvalConfig(
                    eval_config_pb2.EvalConfigRequest(
                        yaml_config=yaml.safe_dump(
                            {"model_config": "datasets/ok.yaml"}
                        ).encode("utf-8"),
                        resources=[eval_config_pb2.Google3Resources(
                            address="datasets/ok.yaml",
                            content=b"model: gemini-2.5-pro\n",
                        )],
                    ),
                    metadata=[("client-rpc-id", ok_sid)],
                )
                self.assertEqual(resp.response, "ack")
            finally:
                get_SessionManager().delete_session(ok_sid)
        finally:
            os.chdir(orig_cwd)

    def test_realpath_symlink_oracle_closed(self):
        import eval_service
        from evalproto import eval_config_pb2

        victim_sid = "oracle-victim-sess-001"
        victim_dir = os.path.join(self._session_root, victim_sid)
        os.makedirs(victim_dir, exist_ok=True)
        outside_target = os.path.join(self._outside_tmp.name, "target.txt")
        with open(outside_target, "w", encoding="utf-8") as f:
            f.write("secret\n")
        vlink = os.path.join(victim_dir, "vlink")
        os.symlink(outside_target, vlink)

        sid = "oracle-caller-sess-001"
        for label, address, real_target in (
            ("proc_self_exe", "/proc/self/exe", os.path.realpath("/proc/self/exe")),
            ("victim_vlink", f"../{victim_sid}/vlink", os.path.realpath(vlink)),
        ):
            with self.subTest(case=label):
                msgs = []
                for ref in (real_target, "/nonexistent/probe/target"):
                    req = eval_config_pb2.EvalConfigRequest(
                        yaml_config=yaml.safe_dump(
                            {"simulated_user_model_config": ref}
                        ).encode("utf-8"),
                        resources=[
                            eval_config_pb2.Google3Resources(
                                address=address, content=b"bad: [yaml"
                            )
                        ],
                    )
                    with self.assertRaises(
                        eval_service._InvalidEvalConfigError
                    ) as err:
                        eval_service._apply_eval_config(req, sid)
                    msgs.append(str(err.exception))
                self.assertEqual(msgs[0], msgs[1])

    async def test_yaml_size_cap_consistency(self):
        import eval_service
        from evalproto import eval_config_pb2
        from util import get_SessionManager

        payload_300k = b"generator: claude_code\npad: " + (b"x" * (300 * 1024)) + b"\n"

        # Reused 300 KiB non-containerized YAML succeeds (under 32 MiB cap).
        nonc_sid = "noncontainer-300k-001"
        nonc_dir = os.path.join(self._session_root, nonc_sid)
        os.makedirs(nonc_dir, exist_ok=True)
        nonc_path = os.path.join(nonc_dir, "big.txt")
        with open(nonc_path, "wb") as f:
            f.write(payload_300k)
        try:
            resp = await self.stub.EvalConfig(
                eval_config_pb2.EvalConfigRequest(
                    yaml_config=yaml.safe_dump(
                        {"simulated_user_model_config": nonc_path}
                    ).encode("utf-8"),
                ),
                metadata=[("client-rpc-id", nonc_sid)],
            )
            self.assertEqual(resp.response, "ack")
            # Exceeding _MAX_YAML_RESOURCE_BYTES is rejected.
            with unittest.mock.patch.object(
                eval_service, "_MAX_YAML_RESOURCE_BYTES", 1024
            ):
                with self.assertLogs(level="WARNING") as logs:
                    with self.assertRaises(grpc.aio.AioRpcError) as err:
                        await self.stub.EvalConfig(
                            eval_config_pb2.EvalConfigRequest(
                                yaml_config=yaml.safe_dump(
                                    {"simulated_user_model_config": nonc_path}
                                ).encode("utf-8"),
                            ),
                            metadata=[("client-rpc-id", nonc_sid)],
                        )
                self.assertEqual(
                    err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
                )
                self._assert_warning_without_error(logs.records)
        finally:
            get_SessionManager().delete_session(nonc_sid)

        # Uploaded 300 KiB containerized model_config fails fast in EvalConfig.
        up_sid = "container-upload-300k"
        try:
            with self.assertLogs(level="WARNING") as logs:
                with self.assertRaises(grpc.aio.AioRpcError) as err:
                    await self.stub.EvalConfig(
                        eval_config_pb2.EvalConfigRequest(
                            yaml_config=yaml.safe_dump({
                                "containerization": True,
                                "model_config": "claude.yaml",
                            }).encode("utf-8"),
                            resources=[
                                eval_config_pb2.Google3Resources(
                                    address="claude.yaml", content=payload_300k
                                )
                            ],
                        ),
                        metadata=[("client-rpc-id", up_sid)],
                    )
            self.assertEqual(
                err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
            )
            self._assert_warning_without_error(logs.records)
        finally:
            get_SessionManager().delete_session(up_sid)

        # Reused 300 KiB containerized model_config also fails in EvalConfig.
        reuse_sid = "container-reuse-300k1"
        reuse_dir = os.path.join(self._session_root, reuse_sid)
        os.makedirs(reuse_dir, exist_ok=True)
        reuse_path = os.path.join(reuse_dir, "claude.yaml")
        with open(reuse_path, "wb") as f:
            f.write(payload_300k)
        try:
            with self.assertLogs(level="WARNING") as logs:
                with self.assertRaises(grpc.aio.AioRpcError) as err:
                    await self.stub.EvalConfig(
                        eval_config_pb2.EvalConfigRequest(
                            yaml_config=yaml.safe_dump({
                                "containerization": True,
                                "model_config": reuse_path,
                            }).encode("utf-8"),
                        ),
                        metadata=[("client-rpc-id", reuse_sid)],
                    )
            self.assertEqual(
                err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
            )
            self._assert_warning_without_error(logs.records)
        finally:
            get_SessionManager().delete_session(reuse_sid)

    async def test_containerized_empty_simulated_user_allowed_empty_model_rejected(
        self,
    ):
        from evalproto import eval_config_pb2
        from util import get_SessionManager

        ok_sid = "container-empty-sim-01"
        try:
            resp = await self.stub.EvalConfig(
                eval_config_pb2.EvalConfigRequest(
                    yaml_config=yaml.safe_dump({
                        "containerization": True,
                        "model_config": "claude.yaml",
                        "simulated_user_model_config": "",
                    }).encode("utf-8"),
                    resources=[
                        eval_config_pb2.Google3Resources(
                            address="claude.yaml",
                            content=b"generator: claude_code\n",
                        )
                    ],
                ),
                metadata=[("client-rpc-id", ok_sid)],
            )
            self.assertEqual(resp.response, "ack")
        finally:
            get_SessionManager().delete_session(ok_sid)

        bad_sid = "container-empty-mod-01"
        try:
            with self.assertLogs(level="WARNING") as logs:
                with self.assertRaises(grpc.aio.AioRpcError) as err:
                    await self.stub.EvalConfig(
                        eval_config_pb2.EvalConfigRequest(
                            yaml_config=yaml.safe_dump({
                                "containerization": True,
                                "model_config": "",
                            }).encode("utf-8"),
                        ),
                        metadata=[("client-rpc-id", bad_sid)],
                    )
            self.assertEqual(
                err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
            )
            self._assert_warning_without_error(logs.records)
        finally:
            get_SessionManager().delete_session(bad_sid)

    async def test_accepts_dot_normalized_upload_and_rejects_server_local_path(
        self,
    ):
        from evalproto import eval_config_pb2
        from util import get_SessionManager

        sid_upload = "dot-google3-upload-01"
        try:
            resp = await self.stub.EvalConfig(
                eval_config_pb2.EvalConfigRequest(
                    yaml_config=yaml.safe_dump(
                        {"simulated_user_model_config": "google3/./sim.txt"}
                    ).encode("utf-8"),
                    resources=[
                        eval_config_pb2.Google3Resources(
                            address="google3/sim.txt",
                            content=b"model: gemini-2.5-pro\n",
                        )
                    ],
                ),
                metadata=[("client-rpc-id", sid_upload)],
            )
            self.assertEqual(resp.response, "ack")
            # Two-step reuse of google3/./sim.txt already on disk.
            resp2 = await self.stub.EvalConfig(
                eval_config_pb2.EvalConfigRequest(
                    yaml_config=yaml.safe_dump(
                        {"simulated_user_model_config": "google3/./sim.txt"}
                    ).encode("utf-8"),
                ),
                metadata=[("client-rpc-id", sid_upload)],
            )
            self.assertEqual(resp2.response, "ack")
        finally:
            get_SessionManager().delete_session(sid_upload)

        # Server-local relative paths also fail in non-containerized mode.
        datasets_dir = os.path.join(
            self._outside_tmp.name, "datasets", "model_configs"
        )
        os.makedirs(datasets_dir, exist_ok=True)
        with open(
            os.path.join(datasets_dir, "test_model.yaml"), "w", encoding="utf-8"
        ) as f:
            f.write("model: gemini-2.5-pro\n")
        rel_model = "datasets/model_configs/test_model.yaml"
        sid_rel = "noncontainer-rel-0001"
        orig_cwd = os.getcwd()
        os.chdir(self._outside_tmp.name)
        try:
            with self.assertRaises(grpc.aio.AioRpcError) as err:
                await self.stub.EvalConfig(
                    eval_config_pb2.EvalConfigRequest(
                        yaml_config=yaml.safe_dump(
                            {"model_config": rel_model}
                        ).encode("utf-8"),
                    ),
                    metadata=[("client-rpc-id", sid_rel)],
                )
            self.assertEqual(err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
        finally:
            os.chdir(orig_cwd)
            get_SessionManager().delete_session(sid_rel)

    async def test_setup_directory_must_be_a_session_directory(self):
        from evalproto import eval_config_pb2
        from util import get_SessionManager

        for suffix, path, address in (
            ("outside", self._outside_tmp.name, "uploaded.txt"),
            ("relative", "setup", "uploaded.txt"),
            ("file", "uploaded.txt", "uploaded.txt"),
            ("parent-file", "google3/setup/child", "google3/setup"),
        ):
            sid = f"setup-directory-{suffix}-0001"
            self.addCleanup(get_SessionManager().delete_session, sid)
            with self.subTest(suffix=suffix):
                request = eval_config_pb2.EvalConfigRequest(
                    yaml_config=yaml.safe_dump({"setup_directory": path}).encode(),
                    resources=[eval_config_pb2.Google3Resources(
                        address=address, content=b"unused",
                    )],
                )
                with self.assertRaises(grpc.aio.AioRpcError) as err:
                    await self.stub.EvalConfig(
                        request, metadata=[("client-rpc-id", sid)]
                    )
                self.assertEqual(err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
                self.assertFalse(os.path.exists(os.path.join(
                    self._session_root, sid, address
                )))

    async def test_rejected_yaml_preserves_existing_configuration(self):
        from evalproto import eval_config_pb2
        from util import get_SessionManager

        sid = "yaml-preserves-config-0001"
        manager = get_SessionManager()
        self.addCleanup(manager.delete_session, sid)

        def request(config, address, content):
            return eval_config_pb2.EvalConfigRequest(
                yaml_config=yaml.safe_dump(config).encode("utf-8"),
                resources=[eval_config_pb2.Google3Resources(
                    address=address, content=content,
                )],
            )

        metadata = [("client-rpc-id", sid)]
        await self.stub.EvalConfig(
            request({"model_config": "model.yaml"}, "model.yaml",
                    b"generator: noop\n"),
            metadata=metadata,
        )
        before = dict(manager.get_session(sid)["config"])
        for label, config, address, content in (
            ("nested", {"scorers": {"judge": {"model_config": "local.yaml"}}},
             "unwritten.txt", b"unused"),
            ("invalid_yaml", {"model_config": "unwritten.yaml"},
             "unwritten.yaml", b"field: [test-marker\n"),
            ("invalid_db_shape", {"database_configs": ["unwritten.yaml"]},
             "unwritten.yaml", b"- not a mapping\n"),
        ):
            with self.subTest(case=label):
                with self.assertLogs(level="WARNING") as logs:
                    with self.assertRaises(grpc.aio.AioRpcError) as err:
                        await self.stub.EvalConfig(
                            request(config, address, content), metadata=metadata
                        )
                self.assertEqual(err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
                self.assertNotIn("test-marker", err.exception.details())
                self.assertNotIn("test-marker", "\n".join(logs.output))
                self.assertEqual(manager.get_session(sid)["config"], before)
                self.assertFalse(os.path.exists(os.path.join(
                    self._session_root, sid, address
                )))

    async def test_containerized_rejects_out_of_session_model_before_set_configs(
        self,
    ):
        import eval_service
        from evalproto import eval_config_pb2
        from util import get_SessionManager

        outside_model = os.path.join(self._outside_tmp.name, "model.yaml")
        with open(outside_model, "w", encoding="utf-8") as f:
            f.write("generator: claude_code\n")
        missing_model = os.path.join(self._outside_tmp.name, "missing.yaml")

        details = set()
        with unittest.mock.patch.object(
            eval_service,
            "set_session_configs",
            wraps=eval_service.set_session_configs,
        ) as set_configs_spy:
            for idx, (flag, key, value) in enumerate((
                (True, "model_config", outside_model),
                (True, "model_config", missing_model),
                ({"enabled": True}, "model_config", "datasets/model_configs/x.yaml"),
                (True, "simulated_user_model_config", outside_model),
                (True, "model_config", "google3/../../container-bad-0004/m.yaml"),
            )):
                sid = f"container-bad-{idx:04d}"
                with self.subTest(idx=idx, key=key, value=value):
                    try:
                        with self.assertLogs(level="WARNING") as logs:
                            with self.assertRaises(grpc.aio.AioRpcError) as err:
                                await self.stub.EvalConfig(
                                    eval_config_pb2.EvalConfigRequest(
                                        yaml_config=yaml.safe_dump({
                                            "containerization": flag,
                                            key: value,
                                        }).encode("utf-8"),
                                    ),
                                    metadata=[("client-rpc-id", sid)],
                                )
                        self.assertEqual(
                            err.exception.code(),
                            grpc.StatusCode.INVALID_ARGUMENT,
                        )
                        details.add(err.exception.details())
                        self._assert_warning_without_error(logs.records)
                    finally:
                        get_SessionManager().delete_session(sid)
            set_configs_spy.assert_not_called()
        self.assertEqual(len(details), 1, details)

    async def test_rpcs_reject_invalid_session_ids_and_propagate_context(self):
        import eval_service
        from evalproto import eval_config_pb2
        from util import context as ctx_mod

        servicer = eval_service.EvalServicer()
        self.assertTrue(ctx_mod.is_server_session_confinement_enabled())

        async def _empty():
            if False:
                yield None

        for bad_sid in (None, "", "default", "../escape"):
            with self.subTest(session_id=bad_sid):
                tok = ctx_mod.rpc_id_var.set(bad_sid)
                try:
                    # Eval
                    eval_ctx = unittest.mock.MagicMock()
                    with self.assertLogs(level="WARNING") as logs:
                        await servicer.Eval(_empty(), eval_ctx)
                    eval_ctx.set_code.assert_called_once_with(
                        grpc.StatusCode.INVALID_ARGUMENT
                    )
                    self._assert_warning_without_error(logs.records)
                    self.assertIsNone(ctx_mod.confined_session_dir_var.get())

                    # Interact
                    interact_ctx = unittest.mock.MagicMock()
                    with self.assertLogs(level="WARNING") as logs:
                        items = [
                            item
                            async for item in servicer.Interact(
                                _empty(), interact_ctx
                            )
                        ]
                    self.assertEqual(items, [])
                    interact_ctx.set_code.assert_called_once_with(
                        grpc.StatusCode.INVALID_ARGUMENT
                    )
                    self._assert_warning_without_error(logs.records)
                    self.assertIsNone(ctx_mod.confined_session_dir_var.get())

                    # AgentInteract
                    agent_ctx = unittest.mock.MagicMock()
                    with self.assertLogs(level="WARNING") as logs:
                        items = [
                            item
                            async for item in servicer.AgentInteract(
                                _empty(), agent_ctx
                            )
                        ]
                    self.assertEqual(items, [])
                    agent_ctx.set_code.assert_called_once_with(
                        grpc.StatusCode.INVALID_ARGUMENT
                    )
                    self._assert_warning_without_error(logs.records)
                    self.assertIsNone(ctx_mod.confined_session_dir_var.get())

                    # EvalConfig
                    cfg_ctx = unittest.mock.MagicMock()
                    cfg_ctx.abort = unittest.mock.AsyncMock()
                    with self.assertLogs(level="WARNING") as logs:
                        await servicer.EvalConfig(
                            eval_config_pb2.EvalConfigRequest(
                                yaml_config=b"{}\n"
                            ),
                            cfg_ctx,
                        )
                    cfg_ctx.abort.assert_awaited_once_with(
                        grpc.StatusCode.INVALID_ARGUMENT,
                        "Missing or invalid session_id",
                    )
                    self._assert_warning_without_error(logs.records)
                    self.assertIsNone(ctx_mod.confined_session_dir_var.get())
                finally:
                    ctx_mod.rpc_id_var.reset(tok)

        # Verify Eval propagates confined_session_dir_var to the worker thread
        # and resets it on return.
        valid_sid = "context-prop-session-01"
        expected_dir = os.path.normpath(
            os.path.join(self._session_root, valid_sid)
        )
        seen_dirs = []
        fake_orch = unittest.mock.MagicMock()
        fake_orch.evaluate.side_effect = lambda _ds: seen_dirs.append(
            ctx_mod.confined_session_dir_var.get()
        )
        fake_orch.process.return_value = ("job-1", "1s", None, None, None)
        fake_orch.expected_trials = {}
        fake_orch.incomplete_reason = None
        tok = ctx_mod.rpc_id_var.set(valid_sid)
        try:
            with (
                unittest.mock.patch.object(
                    eval_service.SESSIONMANAGER,
                    "acquire_execution_lock",
                    return_value={"streaming_eval": False},
                ),
                unittest.mock.patch.object(
                    eval_service,
                    "load_session_configs",
                    return_value=({}, [], {}, {}),
                ),
                unittest.mock.patch.object(
                    eval_service, "get_orchestrator", return_value=fake_orch
                ) as factory,
                unittest.mock.patch.object(
                    eval_service, "_process_results", return_value={}
                ),
            ):
                await servicer.Eval(_empty(), unittest.mock.MagicMock())
                self.assertFalse(factory.call_args.kwargs["report_progress"])
        finally:
            ctx_mod.rpc_id_var.reset(tok)
        self.assertEqual(seen_dirs, [expected_dir])
        self.assertIsNone(ctx_mod.confined_session_dir_var.get())

        # Verify Interact and AgentInteract propagate confined_session_dir_var
        # into get_orchestrator and orchestrator.evaluate, and closing the
        # async generator from another task after a yield raises no ValueError.
        import asyncio
        import contextvars
        import threading
        from evalproto import eval_agent_pb2, eval_request_pb2

        for rpc_name, generator_name, queue_key, outbound_msg, proc_ret in (
            (
                "Interact",
                "grpc_proxy",
                "grpc_out_queue",
                eval_request_pb2.EvalInputRequest(conversation_id="c1"),
                ("job-i", "1s", None, None, None),
            ),
            (
                "AgentInteract",
                "agent_grpc_proxy",
                "agent_out_queue",
                eval_agent_pb2.AgentStreamMessage(correlation_id="c1"),
                ("job-a", "1s", None, None, None),
            ),
        ):
            with self.subTest(rpc=rpc_name):
                seen_get_orch = []
                seen_eval = []
                release_eval = threading.Event()
                eval_finished = threading.Event()
                process_finished = threading.Event()

                def _make_orch(cfg, *_args, **kwargs):
                    self.assertFalse(kwargs["report_progress"])
                    seen_get_orch.append(ctx_mod.confined_session_dir_var.get())
                    out_q = cfg[queue_key]
                    orch = unittest.mock.MagicMock()

                    def _evaluate(_ds):
                        try:
                            seen_eval.append(
                                ctx_mod.confined_session_dir_var.get()
                            )
                            out_q.put(outbound_msg)
                            release_eval.wait(timeout=5.0)
                        finally:
                            eval_finished.set()

                    orch.evaluate.side_effect = _evaluate
                    orch.process.return_value = proc_ret
                    orch.expected_trials = {}
                    return orch

                tok = ctx_mod.rpc_id_var.set(valid_sid)
                try:
                    with (
                        unittest.mock.patch.object(
                            eval_service.SESSIONMANAGER,
                            "acquire_execution_lock",
                            return_value={"bidirectional_stream": True},
                        ),
                        unittest.mock.patch.object(
                            eval_service.SESSIONMANAGER,
                            "get_session",
                            return_value={"bidirectional_stream": True},
                        ),
                        unittest.mock.patch.object(
                            eval_service,
                            "load_session_configs",
                            return_value=(
                                {},
                                [],
                                {"generator": generator_name},
                                {},
                            ),
                        ),
                        unittest.mock.patch.object(
                            eval_service,
                            "_load_client_dataset",
                            return_value={},
                        ),
                        unittest.mock.patch.object(
                            eval_service,
                            "get_orchestrator",
                            side_effect=_make_orch,
                        ),
                        unittest.mock.patch.object(
                            eval_service,
                            "_process_results",
                            side_effect=lambda *_a, **_kw: (
                                process_finished.set() or {}
                            ),
                        ),
                        unittest.mock.patch.object(
                            eval_service,
                            "with_agent_version",
                            side_effect=lambda mc, _o: mc,
                        ),
                    ):
                        rpc_fn = getattr(servicer, rpc_name)
                        agen = rpc_fn(_empty(), unittest.mock.MagicMock())
                        try:
                            first = await asyncio.wait_for(
                                agen.__anext__(), timeout=5.0
                            )
                            self.assertIsNotNone(first)
                            self.assertIsNone(
                                ctx_mod.confined_session_dir_var.get()
                            )
                            closer = asyncio.create_task(
                                agen.aclose(),
                                context=contextvars.copy_context(),
                            )
                            await asyncio.wait_for(closer, timeout=5.0)
                        finally:
                            release_eval.set()
                            self.assertTrue(
                                await asyncio.to_thread(
                                    eval_finished.wait, 5.0
                                )
                            )
                            if rpc_name == "AgentInteract":
                                self.assertTrue(
                                    await asyncio.to_thread(
                                        process_finished.wait, 5.0
                                    )
                                )
                finally:
                    ctx_mod.rpc_id_var.reset(tok)
                self.assertEqual(seen_get_orch, [expected_dir])
                self.assertEqual(seen_eval, [expected_dir])
                self.assertIsNone(ctx_mod.confined_session_dir_var.get())

        # EvalConfig does not bind confined_session_dir_var.
        seen_cfg_dir = []
        tok = ctx_mod.rpc_id_var.set(valid_sid)
        try:
            with (
                unittest.mock.patch.object(
                    eval_service.SESSIONMANAGER,
                    "acquire_config_lock",
                    return_value={},
                ),
                unittest.mock.patch.object(
                    eval_service,
                    "_apply_eval_config",
                    side_effect=lambda *_a, **_kw: seen_cfg_dir.append(
                        ctx_mod.confined_session_dir_var.get()
                    ),
                ),
            ):
                await servicer.EvalConfig(
                    eval_config_pb2.EvalConfigRequest(yaml_config=b"{}\n"),
                    unittest.mock.MagicMock(),
                )
        finally:
            ctx_mod.rpc_id_var.reset(tok)
        self.assertEqual(seen_cfg_dir, [None])
        self.assertIsNone(ctx_mod.confined_session_dir_var.get())

    async def test_interact_rpcs_handle_confinement_errors_without_queue_leak(
        self,
    ):
        import eval_service
        from generators.models.agent_grpc_proxy import AGENT_GRPC_PROXY_QUEUES
        from generators.models.grpc_proxy import PROXY_QUEUES
        from util import context as ctx_mod
        from util.safepath import (
            ConfinedFileTooLargeError,
            SessionPathConfinementError,
        )

        servicer = eval_service.EvalServicer()

        async def _empty():
            if False:
                yield None

        for rpc_name, generator_name, queues in (
            ("Interact", "grpc_proxy", PROXY_QUEUES),
            ("AgentInteract", "agent_grpc_proxy", AGENT_GRPC_PROXY_QUEUES),
        ):
            for where, exc in (
                ("get_orchestrator", SessionPathConfinementError("escaped")),
                ("eval_task", SessionPathConfinementError("escaped")),
                ("eval_task_size", ConfinedFileTooLargeError("too large")),
            ):
                sid = f"interact-err-{rpc_name.lower()}-{where}"
                with self.subTest(rpc=rpc_name, where=where):
                    ctx = unittest.mock.MagicMock()
                    fake_orch = unittest.mock.MagicMock()
                    if where == "get_orchestrator":
                        orch_kwargs = {"side_effect": exc}
                    else:
                        fake_orch.evaluate.side_effect = exc
                        orch_kwargs = {"return_value": fake_orch}
                    tok = ctx_mod.rpc_id_var.set(sid)
                    try:
                        with (
                            unittest.mock.patch.object(
                                eval_service.SESSIONMANAGER,
                                "acquire_execution_lock",
                                return_value={"bidirectional_stream": True},
                            ),
                            unittest.mock.patch.object(
                                eval_service.SESSIONMANAGER,
                                "get_session",
                                return_value={"bidirectional_stream": True},
                            ),
                            unittest.mock.patch.object(
                                eval_service,
                                "load_session_configs",
                                return_value=(
                                    {},
                                    [],
                                    {"generator": generator_name},
                                    {},
                                ),
                            ),
                            unittest.mock.patch.object(
                                eval_service,
                                "_load_client_dataset",
                                return_value={},
                            ),
                            unittest.mock.patch.object(
                                eval_service, "get_orchestrator", **orch_kwargs
                            ),
                        ):
                            rpc_fn = getattr(servicer, rpc_name)
                            with self.assertLogs(level="WARNING") as logs:
                                items = [
                                    item async for item in rpc_fn(_empty(), ctx)
                                ]
                    finally:
                        ctx_mod.rpc_id_var.reset(tok)
                    self.assertEqual(items, [])
                    ctx.set_code.assert_called_once_with(
                        grpc.StatusCode.INVALID_ARGUMENT
                    )
                    self.assertIn(str(exc), ctx.set_details.call_args[0][0])
                    self._assert_warning_without_error(logs.records)
                    self.assertNotIn(sid, queues)
                    self.assertIsNone(ctx_mod.confined_session_dir_var.get())

    def test_eval_server_serve_enables_session_confinement_latch(self):
        import subprocess
        import textwrap

        script = textwrap.dedent("""\
            import asyncio
            import unittest.mock
            import eval_server
            from util import context as ctx_mod

            class _StopServe(Exception):
                pass

            eval_server.flags.FLAGS(["eval_server.py"])
            assert not ctx_mod.is_server_session_confinement_enabled()
            with (
                unittest.mock.patch.object(
                    eval_server, "disable_yaml_env_expansion"
                ),
                unittest.mock.patch.object(
                    eval_server.callerauth.CallerPolicy,
                    "from_env",
                    side_effect=_StopServe,
                ),
            ):
                try:
                    asyncio.run(eval_server._serve())
                except _StopServe:
                    pass
                else:
                    raise AssertionError("Expected _StopServe")
            assert ctx_mod.is_server_session_confinement_enabled()
        """)
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            (_EVALBENCH_DIR, os.path.dirname(_EVALBENCH_DIR))
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )


if __name__ == "__main__":
    unittest.main()

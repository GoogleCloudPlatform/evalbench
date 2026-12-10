"""Regression tests ensuring EvalConfig rejects !ENV tags without polluting yaml.SafeLoader."""

import os
import sys
import tempfile
import unittest

import grpc
import yaml

_EVALBENCH_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PROTO_DIR = os.path.join(_EVALBENCH_DIR, "evalproto")
for _path in (_EVALBENCH_DIR, _PROTO_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from util.config import load_yaml_config  # noqa: E402


async def _start_server():
    from eval_service import EvalServicer, SessionManagerInterceptor
    from evalproto import eval_service_pb2_grpc

    server = grpc.aio.server(
        interceptors=[SessionManagerInterceptor("SessionManagerInterceptor")]
    )
    eval_service_pb2_grpc.add_EvalServiceServicer_to_server(
        EvalServicer(), server)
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
            loaded = load_yaml_config(path)
            self.assertEqual(loaded["model"], "top-secret-value")
            with self.assertRaises(yaml.YAMLError):
                yaml.safe_load("model: !ENV ${EVAL_YAML_TEST_SECRET}\n")
            with self.assertRaises(yaml.YAMLError):
                load_yaml_config(path, expand_env=False)
        finally:
            os.unlink(path)


class TestEvalConfigRejectsEnvTags(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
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
            self.assertEqual(load_yaml_config(tmp_path)["value"], "top-secret-value")
        finally:
            os.unlink(tmp_path)
        self.server, self.channel, self.stub = await _start_server()

    async def asyncTearDown(self):
        await self.channel.close()
        await self.server.stop(grace=0)
        if self._old is None:
            os.environ.pop("EVAL_YAML_TEST_SECRET", None)
        else:
            os.environ["EVAL_YAML_TEST_SECRET"] = self._old

    async def test_eval_config_rejects_env_in_run_and_resource_configs(self):
        from evalproto import eval_config_pb2
        from util import get_SessionManager

        env_payload = b"model: !ENV ${EVAL_YAML_TEST_SECRET}\n"
        cases = [
            (
                "run_config",
                b"model: !ENV ${EVAL_YAML_TEST_SECRET}\n",
                [],
            ),
            (
                "yaml_ext",
                yaml.dump({"model_config": "model.yaml"}).encode("utf-8"),
                [eval_config_pb2.Google3Resources(
                    address="model.yaml", content=env_payload)],
            ),
            (
                "yml_ext",
                yaml.dump({"model_config": "model.yml"}).encode("utf-8"),
                [eval_config_pb2.Google3Resources(
                    address="model.yml", content=env_payload)],
            ),
            (
                "upper_yaml_ext",
                yaml.dump({"model_config": "model.YAML"}).encode("utf-8"),
                [eval_config_pb2.Google3Resources(
                    address="model.YAML", content=env_payload)],
            ),
            (
                "non_yaml_model_config",
                yaml.dump({"model_config": "model.txt"}).encode("utf-8"),
                [eval_config_pb2.Google3Resources(
                    address="model.txt", content=env_payload)],
            ),
            (
                "non_yaml_simulated_user",
                yaml.dump(
                    {"simulated_user_model_config": "sim.txt"}
                ).encode("utf-8"),
                [eval_config_pb2.Google3Resources(
                    address="sim.txt", content=env_payload)],
            ),
            (
                "non_yaml_db_config",
                yaml.dump({"database_configs": ["db.txt"]}).encode("utf-8"),
                [eval_config_pb2.Google3Resources(
                    address="db.txt", content=env_payload)],
            ),
        ]
        for idx, (label, run_yaml, resources) in enumerate(cases):
            session_id = f"envtagtest{idx}"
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

    async def test_eval_config_accepts_plain_yml_model_config(self):
        from evalproto import eval_config_pb2
        from util import get_SessionManager

        session_id = "plainymltest"
        request = eval_config_pb2.EvalConfigRequest(
            yaml_config=yaml.dump(
                {"model_config": "model.yml"}
            ).encode("utf-8"),
            resources=[
                eval_config_pb2.Google3Resources(
                    address="model.yml",
                    content=b"model: gemini-2.5-pro\n",
                )
            ],
        )
        try:
            response = await self.stub.EvalConfig(
                request, metadata=[("client-rpc-id", session_id)])
            self.assertEqual(response.response, "ack")
            session = get_SessionManager().get_session(session_id)
            self.assertEqual(
                session["model_config"], {"model": "gemini-2.5-pro"})
        finally:
            get_SessionManager().delete_session(session_id)
            get_SessionManager().prune_resource_files(session_id)


if __name__ == "__main__":
    unittest.main()

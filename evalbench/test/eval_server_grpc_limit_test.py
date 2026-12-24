"""Tests eval_server's 32 MiB gRPC receive limit and EvalConfig offloading."""

import asyncio
import importlib.util
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
import unittest.mock

_EVALBENCH_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PROTO_DIR = os.path.join(_EVALBENCH_DIR, "evalproto")
_EXPECTED_MAX_RECEIVE_BYTES = 32 * 1024 * 1024
_ACCEPTED_PAYLOAD_BYTES = 5 * 1024 * 1024
_REJECTED_PAYLOAD_BYTES = _EXPECTED_MAX_RECEIVE_BYTES + 1024


def _isolate_session_manager(session_root: str) -> None:
    """Preloads util.sessionmgr at session_root before util instantiates it."""
    sessionmgr_path = os.path.join(_EVALBENCH_DIR, "util", "sessionmgr.py")
    spec = importlib.util.spec_from_file_location("util.sessionmgr", sessionmgr_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.SESSION_RESOURCES_PATH = session_root
    sys.modules["util.sessionmgr"] = module


def _install_stub_eval_service() -> None:
    """Stubs eval_service so importing eval_server skips heavy ML/DB deps."""
    import grpc
    from evalproto import eval_response_pb2
    from evalproto import eval_service_pb2_grpc

    class _PassThroughInterceptor(grpc.aio.ServerInterceptor):
        def __init__(self, tag: str, caller_policy=None) -> None:
            pass

        async def intercept_service(self, continuation, handler_call_details):
            return await continuation(handler_call_details)

    class _AckEvalServicer(eval_service_pb2_grpc.EvalServiceServicer):
        def __init__(self, caller_policy=None) -> None:
            pass

        async def EvalConfig(self, request, context):
            received = sum(len(r.content) for r in request.resources)
            return eval_response_pb2.EvalResponse(response="ack", session_id=str(received))

    stub_module = types.ModuleType("eval_service")
    stub_module.EvalServicer = _AckEvalServicer
    stub_module.SessionManagerInterceptor = _PassThroughInterceptor
    sys.modules["eval_service"] = stub_module


async def _send_eval_config_requests(port: int) -> None:
    import grpc
    from evalproto import eval_config_pb2
    from evalproto import eval_service_pb2_grpc

    def _make_request(payload_bytes: int):
        return eval_config_pb2.EvalConfigRequest(
            yaml_config=b"experiment_name: grpc_limit_test\n",
            resources=[
                eval_config_pb2.Google3Resources(
                    address="skills/payload.bin", content=b"a" * payload_bytes
                )
            ],
        )

    async with grpc.aio.insecure_channel(
        f"127.0.0.1:{port}", options=(("grpc.enable_http_proxy", 0),)
    ) as channel:
        stub = eval_service_pb2_grpc.EvalServiceStub(channel)
        response = await stub.EvalConfig(_make_request(_ACCEPTED_PAYLOAD_BYTES))
        assert (
            response.response == "ack"
            and response.session_id == str(_ACCEPTED_PAYLOAD_BYTES)
        ), f"Unexpected EvalConfig response: {response}"

        try:
            await stub.EvalConfig(_make_request(_REJECTED_PAYLOAD_BYTES))
        except grpc.aio.AioRpcError as err:
            assert err.code() == grpc.StatusCode.RESOURCE_EXHAUSTED, (
                f"Expected RESOURCE_EXHAUSTED, got {err.code()}: {err.details()}"
            )
        else:
            raise AssertionError("Expected >32 MiB EvalConfig to fail")


def _run_eval_server_check() -> None:
    """Runs eval_server.main() in an isolated child to verify receive limits."""
    with tempfile.TemporaryDirectory() as tmp_sessions:
        session_root = tmp_sessions + os.sep
        _isolate_session_manager(session_root)
        _install_stub_eval_service()

        import eval_server
        import grpc

        assert sys.modules["util.config"].SESSION_RESOURCES_PATH == session_root

        eval_server.flags.FLAGS(["eval_server.py", "--localhost"])
        real_grpc_server = grpc.aio.server
        exercised = False

        def _spy_grpc_server(*args, **kwargs):
            options = dict(kwargs.get("options") or ())
            assert options.get("grpc.max_receive_message_length") == _EXPECTED_MAX_RECEIVE_BYTES, (
                f"Unexpected server options: {kwargs.get('options')!r}"
            )
            assert "grpc.max_send_message_length" not in options, (
                f"Expected grpc.max_send_message_length unset, got {kwargs.get('options')!r}"
            )
            server = real_grpc_server(*args, **kwargs)
            real_add_port = server.add_insecure_port
            bound_port = 0

            def _add_insecure_port(address):
                nonlocal bound_port
                bound_port = real_add_port(address)
                return bound_port

            async def _wait_for_termination():
                nonlocal exercised
                await _send_eval_config_requests(bound_port)
                exercised = True

            server.add_insecure_port = _add_insecure_port
            server.wait_for_termination = _wait_for_termination
            return server

        with (
            unittest.mock.patch.object(
                eval_server.health, "start_health_server", return_value=None, autospec=True
            ),
            unittest.mock.patch.object(
                grpc.aio, "server", side_effect=_spy_grpc_server, autospec=True
            ),
        ):
            eval_server.main(["eval_server.py"])
        assert exercised, "eval_server._serve() did not run server check"


class EvalServerGrpcLimitTest(unittest.TestCase):

    def test_eval_server_enforces_32mib_receive_limit(self):
        # Run in a subprocess so eval_server's module-level absl logging/flag
        # setup does not leak into the shared pytest process.
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (_EVALBENCH_DIR, _PROTO_DIR, env.get("PYTHONPATH")) if p
        )
        env["PORT"] = "0"
        for var in ("CLOUD_RUN", "EVALBENCH_HOST", "PYTHONOPTIMIZE"):
            env.pop(var, None)

        result = subprocess.run(
            [sys.executable, os.path.abspath(__file__), "--run-server-check"],
            env=env, capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertEqual(
            result.returncode, 0,
            f"eval_server check failed:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )


class EvalConfigOffloadingTest(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        if _EVALBENCH_DIR not in sys.path:
            sys.path.insert(0, _EVALBENCH_DIR)

        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        self._session_root = tmp_dir.name + os.sep

        import eval_service
        from util import config as config_mod
        from util import sessionmgr

        self._eval_service = eval_service
        for mod in (sessionmgr, config_mod, eval_service):
            patcher = unittest.mock.patch.object(
                mod, "SESSION_RESOURCES_PATH", self._session_root
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_eval_config_runs_yaml_and_writes_off_event_loop(self):
        import yaml
        from evalproto import eval_config_pb2
        from util.context import rpc_id_var

        session_id = "evalconfig_offload"
        mgr = self._eval_service.SESSIONMANAGER
        rpc_id_var.set(session_id)
        mgr.create_session(session_id)
        self.addCleanup(mgr.delete_session, session_id)

        loop = asyncio.get_running_loop()
        loop_thread = threading.current_thread()
        entered = asyncio.Event()
        release = threading.Event()
        yaml_threads = []
        worker_rpc_ids = []
        write_threads = []
        real_safe_load = yaml.safe_load
        real_write = mgr.write_resource_files

        def _gated_safe_load(stream):
            yaml_threads.append(threading.current_thread())
            worker_rpc_ids.append(rpc_id_var.get())
            if len(yaml_threads) == 1:
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(timeout=5):
                    raise TimeoutError("Event loop stayed blocked during YAML parse")
            return real_safe_load(stream)

        def _track_write(sid, resources):
            write_threads.append(threading.current_thread())
            return real_write(sid, resources)

        async def _release_on_loop():
            await asyncio.wait_for(entered.wait(), timeout=5)
            release.set()

        request = eval_config_pb2.EvalConfigRequest(
            yaml_config=b"experiment_name: offload_test\n",
            resources=[
                eval_config_pb2.Google3Resources(
                    address="skills/config.yaml", content=b"key: value\n"
                )
            ],
        )
        servicer = self._eval_service.EvalServicer()
        with (
            unittest.mock.patch.object(
                self._eval_service.yaml, "safe_load", side_effect=_gated_safe_load, autospec=True
            ),
            unittest.mock.patch.object(
                mgr, "write_resource_files", side_effect=_track_write
            ),
        ):
            try:
                response, _ = await asyncio.gather(
                    servicer.EvalConfig(request, context=None),
                    _release_on_loop(),
                )
            finally:
                release.set()

        written = os.path.join(self._session_root, session_id, "skills", "config.yaml")
        with open(written, encoding="utf-8") as f:
            written_yaml = yaml.safe_load(f)

        self.assertEqual(response.response, "ack")
        self.assertEqual(response.session_id, session_id)
        self.assertEqual(written_yaml, {"key": "value"})
        self.assertEqual(set(worker_rpc_ids), {session_id})
        self.assertEqual(len(yaml_threads), 2)
        self.assertEqual(len(write_threads), 1)
        for thread in yaml_threads + write_threads:
            self.assertIsNot(thread, loop_thread)
            self.assertTrue(thread.name.startswith("evalbench-config"))


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "--run-server-check":
        _run_eval_server_check()
    else:
        unittest.main()
